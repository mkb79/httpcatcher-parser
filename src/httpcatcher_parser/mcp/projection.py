"""Build the MCP-visible representation before any filtering, previews or chunking."""

import hmac
import json
import re
import sqlite3
from urllib.parse import parse_qsl, unquote, urlsplit

from ..privacy import REDACTED
from ..session import decode_target
from .body_store import PREVIEW_BYTES
from .shapes import IntegerText, NumberText, Shape, invalid_constant, member

MAX_STRUCTURED_BYTES = 1024**2
MAX_FIELDS = 16384
_SAFE_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9._-]{0,63}")
_OPAQUE = re.compile(r"[A-Za-z0-9_~./+=-]{16,}")
_SENSITIVE = re.compile(
    r"token|secret|auth|api.?key|access.?key|credential|session|signature|cookie|"
    r"csrf|xsrf|password|passwd|passcode|private.?key|nonce|refresh|jwt|bearer|"
    r"^(?:sid|code|pin|otp|pwd|key|sig|ticket|assertion|samlresponse|state)$",
    re.I,
)
_NO_PREFIX = re.compile(r"pass|pwd|pin|otp|code|basic|private|credential", re.I)
_MIME = re.compile(r"[a-z0-9-]+/[a-z0-9.+-]{1,80}")
_METHODS = frozenset(
    "GET POST PUT PATCH DELETE HEAD OPTIONS CONNECT TRACE PROPFIND PROPPATCH REPORT "
    "ACL COPY LOCK MKCOL MOVE UNLOCK SEARCH CHECKOUT MERGE MKACTIVITY VERSION-CONTROL "
    "BIND REBIND UNBIND MKCALENDAR ORDERPATCH LINK UNLINK PURGE QUERY".split()
)
_ROUTES = frozenset(
    "api auth oauth oauth2 login logout register account accounts me user users session sessions "
    "refresh token authorize callback data search profile settings status health graphql index "
    "static assets images download upload files events sync public private connect".split()
)


def public_name(name: str) -> str:
    if _SAFE_NAME.fullmatch(name) and not re.search(r"[A-Za-z0-9]{28}", name):
        return name
    return REDACTED


def _field_name(field: str) -> str:
    """Test the logical leaf name, independent of JSON bracket notation."""
    if field.endswith('"]'):
        field = field.rsplit('["', 1)[-1][:-2]
    return field.rsplit(".", 1)[-1]


def media_type(value: str | None) -> str | None:
    if not value:
        return None
    mime = value.partition(";")[0].strip().lower()
    return mime if _MIME.fullmatch(mime) else REDACTED


def coding(value: str | None) -> str | None:
    if not value:
        return None
    return value if value in ("gzip", "deflate", "br", "identity", "zstd") else REDACTED


def public_host(host: str | None) -> str | None:
    if not host:
        return None
    return host if re.fullmatch(r"[a-zA-Z0-9.:%_-]{1,253}", host) else REDACTED


class _Pairs(list):
    """Distinguish JSON objects from arrays and retain repeated field observations."""


class Projection:
    """One exchange. Keep secret values only in the local raw tables."""

    def __init__(self, key: bytes, request_id: int, sent: int | None, received: int | None):
        self.key = key
        self.request_id = request_id
        self.times = {"request": sent, "response": received}
        self.events: list[tuple] = []
        self.shapes: dict[str, Shape] = {}
        self.states = {"request": "empty", "response": "empty"}
        self.auth: set[str] = set()
        self.endpoint: str | None = None

    def _ref(self, value: str) -> str:
        # A plain value digest would let clients check guesses offline.
        return hmac.digest(self.key, value.encode("utf-8", "surrogatepass"), "sha256")[:16].hex()

    def reference(self, value: str, side: str, field: str, *, prefix: bool = False) -> str:
        if not value:
            return ""
        ref = self._ref(value)
        visible = None
        if (
            prefix
            and len(value) >= 32
            and _OPAQUE.fullmatch(value)
            and not value.isdecimal()
            and not _NO_PREFIX.search(field)
        ):
            visible = value[:4]
        self.events.append((self.request_id, ref, side, field, self.times[side], visible))
        return f"[secret:{ref}]"

    def _parameter(self, key: str, value: str, side: str, field: str) -> str:
        name = public_name(key)
        alias = self.reference(value, side, f"{field}.{name}", prefix=bool(_SENSITIVE.search(key)))
        return f"{name}={alias}"

    def parameters(self, data: str, side: str, field: str) -> str:
        if data.count("&") >= MAX_FIELDS:
            raise ValueError("Too many parameters")
        # A bare query/form component can itself be a credential.
        pieces = []
        for component in data.split("&"):
            if not component:
                continue
            if "=" not in component:
                pieces.append(self.reference(unquote(component), side, field))
            else:
                ((key, value),) = parse_qsl(component, keep_blank_values=True)
                pieces.append(self._parameter(key, value, side, field))
        return "&".join(pieces) or REDACTED

    def url(self, url: str, side: str, field: str) -> tuple[str, str]:
        try:
            parts = urlsplit(url)
            host, port = parts.hostname, parts.port
            if parts.username:
                self.reference(unquote(parts.username), side, field + ".username")
            if parts.password:
                self.reference(unquote(parts.password), side, field + ".password")
            origin = ""
            if host and parts.scheme in ("https", "http", "ws", "wss", ""):
                name = public_host(host)
                if ":" in host:
                    name = f"[{name}]"
                origin = (parts.scheme + ":" if parts.scheme else "") + "//" + str(name)
                if port is not None:
                    origin += f":{port}"
            segments = []
            route = []
            for part in parts.path.split("/"):
                if not part or part.lower() in _ROUTES or re.fullmatch(r"v[0-9]{1,2}", part):
                    segments.append(part)
                    route.append(part)
                else:
                    decoded = unquote(part)
                    marker = self.reference(decoded, side, f"{field}.path[{len(segments)}]")
                    segments.append(marker)
                    # Distinguish unrecognized route names without publishing their text.
                    if re.fullmatch(r"[a-zA-Z][a-zA-Z_-]{0,23}", decoded):
                        route.append("{route:" + marker[8:24] + "}")
                    else:
                        route.append("{id}")
            path = "/".join(segments) or "/"
            if parts.query:
                path += "?" + self.parameters(parts.query, side, field + ".query")
            if parts.fragment:
                path += "#" + self.reference(parts.fragment, side, field + ".fragment")
            if field == "url":
                self.endpoint = "/".join(route) or "/"
            return origin + path, path
        except ValueError:
            return REDACTED, REDACTED

    def header_fields(self, name: str, value: str, side: str) -> tuple[str, bytes | None]:
        """Only masked text leaves the server. An internal tag detects hidden changes."""
        masked = self.header(name, value, side)
        tag = None
        if masked != value:
            tag = hmac.digest(self.key, b"header-comparison\x00" + value.encode("utf-8"), "sha256")[
                :16
            ]
        return masked, tag

    def header(self, name: str, value: str, side: str) -> str:
        lower = name.lower()
        field = "header." + public_name(name)
        if lower == "content-type":
            return media_type(value) or ""
        if lower == "content-encoding":
            return coding(value) or ""
        if lower == "content-length" and re.fullmatch(r"[0-9]{1,12}", value):
            return value
        if lower == "host":
            return public_host(value) or ""
        if lower in ("cookie", "set-cookie"):
            # Parsed cookies record the occurrence once. Omit Set-Cookie attributes.
            pairs = []
            for part in value.split(";") if lower == "cookie" else [value.partition(";")[0]]:
                key, sep, data = part.strip().partition("=")
                if sep and key.strip() and data.strip():
                    pairs.append(f"{public_name(key.strip())}=[secret:{self._ref(data.strip())}]")
            return "; ".join(pairs) if pairs else REDACTED
        if lower in ("authorization", "proxy-authorization"):
            scheme, sep, rest = value.partition(" ")
            if side == "request" and value.strip():
                self.auth.add(
                    scheme.lower()
                    if scheme.lower() in ("basic", "bearer", "token", "digest")
                    else "authorization"
                )
            if sep and scheme.lower() in ("basic", "bearer", "token"):
                alias = self.reference(rest.strip(), side, field, prefix=scheme.lower() != "basic")
                return f"{scheme} {alias}"
        if lower in ("location", "referer", "content-location"):
            # Header strings preserve the wire bytes via Latin-1. Decode URI bytes
            # like request targets, leaving non-URI header values untouched.
            return self.url(decode_target(value), side, field)[0]
        if _SENSITIVE.search(name) or lower.startswith("x-"):
            return self.reference(value, side, field, prefix=bool(_SENSITIVE.search(name)))
        return REDACTED

    def _json(self, data: str, side: str) -> str:
        remaining = MAX_FIELDS

        shape = Shape()

        def visit(item, field: str, depth: int, path: str, parent: str):
            nonlocal remaining
            remaining -= 1
            if remaining < 0 or depth > 40:
                raise ValueError("Body too complex")
            if isinstance(item, _Pairs):
                shape.add(path, parent, "object")
                result = {}
                for key, value in item:
                    name = public_name(key)
                    if name == REDACTED:
                        # Keep distinct hidden keys addressable without exposing their text.
                        tag = hmac.digest(
                            self.key,
                            b"json-key\x00" + key.encode("utf-8", "surrogatepass"),
                            "sha256",
                        )[:16]
                        name = f"[key:{tag.hex()}]"
                    result[name] = visit(
                        value, member(field, name), depth + 1, member(path, name), path
                    )
                return result
            if isinstance(item, list):
                shape.add(path, parent, "array")
                return [
                    visit(v, f"{field}[{i}]", depth + 1, path + "[*]", path)
                    for i, v in enumerate(item)
                ]
            if item is None or isinstance(item, bool):
                shape.add(path, parent, "null" if item is None else "boolean")
                return item
            kind = (
                "integer"
                if isinstance(item, IntegerText)
                else "number"
                if isinstance(item, NumberText)
                else "string"
            )
            shape.add(path, parent, kind, protected=True)
            sensitive = bool(_SENSITIVE.search(_field_name(field)))
            if sensitive or _OPAQUE.fullmatch(item) or depth == 0:
                return self.reference(item, side, field, prefix=sensitive)
            return REDACTED

        parsed = json.loads(
            data,
            object_pairs_hook=_Pairs,
            parse_int=IntegerText,
            parse_float=NumberText,
            parse_constant=invalid_constant,
        )
        output = json.dumps(
            visit(parsed, "body", 0, "$", ""), ensure_ascii=True, separators=(",", ":")
        )
        self.shapes[side] = shape
        self.states[side] = "json"
        return output

    def body(
        self, side: str, data: bytes, size: int, mime: str | None, encoded: str | None
    ) -> bytes | None:
        if not size:
            return None
        self.states[side] = "not_json"
        if encoded or len(data) != size or size > MAX_STRUCTURED_BYTES:
            self.states[side] = "encoded" if encoded else "too_large"
            return REDACTED.encode()
        start = len(self.events)
        try:
            mime = media_type(mime) or ""
            if mime.endswith(("/json", "+json")):
                self.states[side] = "unavailable"
            text = data.decode("utf-8-sig")
            if mime.endswith(("/json", "+json")) or text.lstrip().startswith(("{", "[")):
                self.states[side] = "unavailable"
                return self._json(text, side).encode()
            if mime == "application/x-www-form-urlencoded":
                return self.parameters(text, side, "body").encode()
            if mime in ("", "text/plain") and re.fullmatch(r"[A-Za-z0-9_~./+=-]{1,16384}", text):
                return self.reference(text, side, "body").encode()
        except (ValueError, RecursionError):
            del self.events[start:]
        return REDACTED.encode()

    def save(
        self,
        db: sqlite3.Connection,
        *,
        method: str,
        host: str | None,
        url: str,
        path: str | None,
        content_types: tuple,
        encodings: tuple,
        bodies: tuple,
        has_cookies: bool,
    ) -> None:
        safe_url, safe_path = self.url(url, "request", "url")
        endpoint = self.endpoint if path is not None else None
        if url == "*":
            endpoint = "*"
        elif method == "CONNECT" and path is None:
            endpoint = "{authority}"
        for _, _, direction, field, _, _ in self.events:
            if direction != "request":
                continue
            key = _field_name(field).lower().replace("-", "").replace("_", "")
            if field.startswith("cookie."):
                if key in {
                    "sid",
                    "session",
                    "sessionid",
                    "auth",
                    "authsession",
                    "jwt",
                    "token",
                    "accesstoken",
                    "jsessionid",
                    "phpsessid",
                }:
                    self.auth.add("cookie")
            elif key in {"apikey", "xapikey", "accesskey", "xaccesskey"}:
                self.auth.add("api_key")
            elif key in {
                "token",
                "accesstoken",
                "idtoken",
                "refreshtoken",
                "authtoken",
                "xauthtoken",
                "xsessiontoken",
                "xservicetoken",
                "jwt",
            }:
                self.auth.add("token")
            elif key in {"password", "passwd", "pwd", "clientsecret"}:
                self.auth.add("credentials")
        db.execute(
            "INSERT INTO request_analysis VALUES (?,?,?,?,?,?)",
            (
                self.request_id,
                endpoint,
                ",".join(sorted(self.auth)),
                has_cookies,
                self.states["request"],
                self.states["response"],
            ),
        )
        db.execute(
            "INSERT INTO mcp_metadata VALUES (?,?,?,?,?,?,?,?,?)",
            (
                self.request_id,
                method if method in _METHODS else None,
                public_host(host),
                safe_url if url else None,
                safe_path if path is not None else None,
                *(media_type(m) for m in content_types),
                *(coding(v) for v in encodings),
            ),
        )
        if any(bodies):
            db.execute("INSERT INTO mcp_bodies VALUES (?,?,?)", (self.request_id, *bodies))
            db.execute(
                "INSERT INTO mcp_previews VALUES (?,?,?)",
                (self.request_id, *(v[:PREVIEW_BYTES].decode() if v else None for v in bodies)),
            )
        db.executemany(
            """INSERT INTO secret_occurrences(request_id,secret_ref,direction,field,timestamp,prefix)
               VALUES (?,?,?,?,?,?)""",
            self.events,
        )
