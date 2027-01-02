"""Export reconstructed HTTP Catcher exchanges as HAR."""

import argparse
import base64
import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from email.message import Message as MimeMessage
from email.utils import parsedate_to_datetime
from importlib.metadata import PackageNotFoundError, version
from ipaddress import ip_address
from pathlib import Path
from urllib.parse import parse_qsl, quote, urlsplit, urlunsplit

from .content import DEFAULT_MAX_DECODED_BYTES, ContentError, decode_content
from .frames import DecodeError, Frame, FrameType, iter_frames
from .privacy import private_opener, redact_fields, redact_url
from .session import BodyIndex, Exchange, Message, Session

try:
    _VERSION = version("httpcatcher-parser")
except PackageNotFoundError:
    _VERSION = "source"


def _iso(ts_ms: int | None) -> str | None:
    if ts_ms is None:
        return None
    try:
        return datetime.fromtimestamp(ts_ms / 1000, UTC).isoformat(timespec="milliseconds")
    except (OverflowError, OSError, ValueError):
        return None


@dataclass(slots=True)
class _Bodies:
    """Index the frame ranges and fetch requested chunks in recorded order."""

    data: BodyIndex
    include_payload: bool
    decompress: bool
    limit: int

    def index(self, frame: Frame, exchange: Exchange) -> None:
        if not self.include_payload:
            if not self.decompress or frame.type is FrameType.REQUEST_BODY:
                return
            # Keep ranges if the response headers have yet to arrive.
            response = exchange.response
            if response.header_size and not response.header("Content-Encoding"):
                return
        self.data.add(frame)


def _payload(data: bytes, mime: str, *, request: bool = False) -> dict:
    """Represent binary response data using HAR encoding and binary uploads via an extension."""
    content_type = MimeMessage()
    content_type["Content-Type"] = mime
    charset = content_type.get_content_charset() or "utf-8"
    try:
        text = data.decode(charset)
        if request and content_type.get_content_type() == "application/x-www-form-urlencoded":
            return {"params": _pairs(text, charset)}
        if not re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]", text):
            return {"text": text}
    except (LookupError, UnicodeError, ValueError):
        pass
    encoding_key = "_encoding" if request else "encoding"
    return {"text": base64.b64encode(data).decode("ascii"), encoding_key: "base64"}


def _pairs(query: str, charset: str = "utf-8") -> list[dict[str, str]]:
    return [
        {"name": key, "value": value}
        for key, value in parse_qsl(query, keep_blank_values=True, encoding=charset)
    ]


def _parse_request_cookies(headers: list[tuple[str, str]]) -> list[dict[str, str]]:
    cookies = []
    for key, value in headers:
        if key.lower() == "cookie":
            for pair in value.split(";"):
                name, separator, content = pair.partition("=")
                if separator:
                    cookies.append({"name": name.strip(), "value": content.strip()})
    return cookies


def _parse_set_cookie(headers: list[tuple[str, str]]) -> list[dict]:
    cookies = []
    for key, value in headers:
        if key.lower() != "set-cookie":
            continue
        first, *attributes = value.split(";")
        name, separator, content = first.partition("=")
        if not separator:
            continue
        cookie: dict = {"name": name.strip(), "value": content.strip()}
        for attribute in attributes:
            field, separator, data = attribute.partition("=")
            field = field.strip().lower()
            data = data.strip()
            match field:
                case "secure":
                    cookie["secure"] = True
                case "httponly":
                    cookie["httpOnly"] = True
                case "path" | "domain" if separator:
                    cookie[field] = data
                case "samesite" if separator:
                    cookie["_sameSite"] = data
                case "expires" if separator:
                    try:
                        date = parsedate_to_datetime(data)
                        if date.tzinfo is None:
                            date = date.replace(tzinfo=UTC)
                        cookie["expires"] = date.astimezone(UTC).isoformat()
                    except (TypeError, ValueError, OverflowError):
                        continue
        cookies.append(cookie)
    return cookies


def _uri_component(value: str) -> str:
    """Preserve existing escapes while encoding characters outside RFC 3986."""
    value = re.sub(r"%(?![a-fA-F0-9]{2})", "%25", value)
    return quote(value, safe="/?:@!$&'()*+,;=%")


def _absolute_url(exchange: Exchange) -> str | None:
    """Convert authority and asterisk targets to absolute URIs for HAR only."""
    url = exchange.url
    conn = exchange.connection
    if exchange.method == "CONNECT" and "://" not in url and not url.startswith("/"):
        if not conn or not conn.setup:
            return None
        scheme = "https" if conn.setup.tls_start_ms else "http"
        url = f"{scheme}://{url}"
    elif url == "*" and conn and exchange.metadata:
        url = conn.origin(exchange.metadata.category) or ""

    try:
        parts = urlsplit(url)
        if not parts.scheme or not parts.hostname:
            return None
        _ = parts.port  # urlsplit validates a port only when accessed.
        authority = parts.netloc
        if not authority.isascii():
            host = parts.hostname.encode("idna").decode("ascii")
            credentials, separator, _ = authority.rpartition("@")
            port = f":{parts.port}" if parts.port is not None else ""
            authority = credentials + separator + host + port
        if re.search(r"[^a-zA-Z0-9._~!$&'()*+,;=:@\[\]%-]|%(?![0-9a-fA-F]{2})", authority):
            return None
    except (ValueError, UnicodeError):
        return None
    return urlunsplit(
        (parts.scheme, authority, _uri_component(parts.path), _uri_component(parts.query), "")
    )


def _message_fields(message: Message, *, no_body: bool = False) -> dict:
    size = message.body_size
    if no_body:
        size = 0
    elif not message.header_size and not size:
        size = -1
    elif message.header_size and message.transferred_bytes > message.total_header_size:
        # A capture can retain byte counts while omitting the actual body.
        size = max(size, message.transferred_bytes - message.total_header_size)
    return {
        "headers": [{"name": k, "value": v} for k, v in message.headers],
        "headersSize": message.header_size or -1,
        "bodySize": size,
        "_transferredBytes": message.transferred_bytes,
        "_storedBodyBytes": message.body_size,
    }


def _request(exchange: Exchange, url: str, bodies: _Bodies) -> dict:
    request = exchange.request
    metadata = exchange.metadata
    if metadata:
        http_version = f"HTTP/{metadata.http_major}.{metadata.http_minor}"
    else:
        http_version = request.start_line.rpartition(" ")[2]

    # Events after an upgrade can count tunnel data in both directions.
    no_body = exchange.method == "CONNECT" or exchange.status == 101
    result = {
        **_message_fields(request, no_body=no_body),
        "method": exchange.method,
        "url": url,
        "httpVersion": http_version,
        "cookies": _parse_request_cookies(request.headers),
        "queryString": _pairs(urlsplit(url).query),
    }
    if exchange.method == "CONNECT" or exchange.target == "*":
        result["_requestTarget"] = exchange.target
    if bodies.include_payload and request.body_size and not no_body:
        mime = request.header("Content-Type") or "application/octet-stream"
        result["postData"] = {
            "mimeType": mime,
            **_payload(
                b"".join(bodies.data.chunks(exchange.id, FrameType.REQUEST_BODY)),
                mime,
                request=True,
            ),
        }
    return result


def _content(exchange: Exchange, size: int, bodies: _Bodies) -> dict:
    response = exchange.response
    mime = response.header("Content-Type") or ""
    content = {"size": max(0, size), "mimeType": mime}
    if size <= 0:
        return content

    encoding = response.content_encoding
    chunks = bodies.data.chunks(exchange.id, FrameType.RESPONSE_BODY)
    if encoding:
        try:
            if not bodies.decompress:
                raise ContentError("Content decoding disabled")
            if response.body_size != size:
                raise ContentError("Incomplete stored body")
            decoded_size, data = decode_content(
                chunks, encoding, limit=bodies.limit, include_payload=bodies.include_payload
            )
        except ContentError as error:
            content["comment"] = f"{error}. Size is the encoded byte count."
            if bodies.include_payload and response.body_size:
                original = b"".join(bodies.data.chunks(exchange.id, FrameType.RESPONSE_BODY))
                content["_encodedBodyBase64"] = base64.b64encode(original).decode("ascii")
            return content
        content["size"] = decoded_size
        content["compression"] = decoded_size - size
    elif bodies.include_payload and response.body_size:
        data = b"".join(chunks)
    else:
        return content
    if data is not None:
        content.update(_payload(data, mime))
    return content


def _response(exchange: Exchange, bodies: _Bodies) -> dict:
    response = exchange.response
    status = exchange.status or 0
    http_version, _, rest = response.start_line.partition(" ")
    no_body = (
        (exchange.method == "HEAD" and status != 0)
        or 100 <= status < 200
        or status in (204, 304)
        or (exchange.method == "CONNECT" and 200 <= status < 300)
    )
    fields = _message_fields(response, no_body=no_body)
    if response.total_header_size > response.header_size:
        fields["_additionalHeaderBytes"] = response.total_header_size - response.header_size
    return {
        **fields,
        "status": status,
        "statusText": rest.partition(" ")[2],
        "httpVersion": http_version,
        "cookies": _parse_set_cookie(response.headers),
        "content": _content(exchange, fields["bodySize"], bodies),
        "redirectURL": (response.header("Location") or "") if 300 <= status < 400 else "",
    }


def _entry(
    exchange: Exchange, first_send: int, url: str, bodies: _Bodies, *, include_setup: bool
) -> dict:
    durations = exchange.transfer_timings(http_only=True)
    if include_setup and exchange.connection:
        durations.update(exchange.connection.timings())
    else:
        durations.update(dns=None, connect=None, ssl=None)
    # Anchor the HTTP phases at the measured send. No queueing delay was recorded.
    started = first_send - (durations["dns"] or 0) - (durations["connect"] or 0)
    if started < 0:
        # A corrupt setup interval cannot precede the unsigned timestamp epoch.
        durations.update(dns=None, connect=None, ssl=None)
        started = first_send
    required = ("send", "wait", "receive")
    unavailable = [name for name in required if durations[name] is None]
    timings = {
        name: ms if ms is not None else (0 if name in required else -1)
        for name, ms in durations.items()
    }
    # The TLS interval is already included in connect.
    total = sum(value for key, value in timings.items() if key != "ssl" and value >= 0)
    entry: dict = {
        "startedDateTime": _iso(started),
        "_firstSendMs": first_send,
        "time": total,
        "request": _request(exchange, url, bodies),
        "response": _response(exchange, bodies),
        "cache": {},
        "timings": timings,
        "_requestId": exchange.id,
        "_completed": exchange.completed,
    }
    if unavailable:
        entry["_unavailableTimings"] = unavailable
    if connection := exchange.connection:
        entry["connection"] = str(connection.id)
        if connection.destination and connection.destination.address:
            try:
                entry["serverIPAddress"] = str(
                    ip_address(connection.destination.address.decode("ascii"))
                )
            except ValueError:
                pass
    return entry


def har_from_session(
    session_path: str | Path,
    *,
    include_payload: bool = False,
    redact: bool = False,
    decompress_response: bool = True,
    max_decoded_bytes: int = DEFAULT_MAX_DECODED_BYTES,
    allow_partial: bool = False,
) -> dict:
    """Export HAR 1.2, optionally keeping decoded frames before the first error."""
    if max_decoded_bytes <= 0:
        raise ValueError("max_decoded_bytes must be positive")
    if redact and include_payload:
        raise ValueError("Redacted exports cannot include payloads")
    session = Session(keep_bodies=False)
    failure = None
    with Path(session_path).open("rb") as source:
        bodies = _Bodies(BodyIndex(source), include_payload, decompress_response, max_decoded_bytes)
        try:
            for frame in iter_frames(source):
                session.add(frame)
                if frame.type in (FrameType.REQUEST_BODY, FrameType.RESPONSE_BODY):
                    bodies.index(frame, session.exchanges[frame.id])
        except DecodeError as error:
            if not allow_partial or not session.exchanges:
                raise
            failure = {"offset": error.offset, "message": str(error)}
        log = _build_log(session, bodies)
    if redact:
        for entry in log["entries"]:
            request, response = entry["request"], entry["response"]
            redact_fields(request)
            redact_fields(response)
            request["url"] = redact_url(request["url"])
            request["queryString"] = []
            request.pop("_requestTarget", None)
            response["redirectURL"] = ""
            response["statusText"] = ""
            response["content"]["mimeType"] = ""
            response["content"].pop("comment", None)
        log["_redacted"] = True
    if failure:
        log["_decodeError"] = failure
    return {"log": log}


def _build_log(session: Session, bodies: _Bodies) -> dict:
    candidates = []
    omitted = []
    for exchange in session.exchanges.values():
        first_send = exchange.request.first_ms
        url = _absolute_url(exchange)
        if first_send is None or not _iso(first_send) or not url or not exchange.method:
            omitted.append(
                {
                    "requestId": exchange.id,
                    "reason": "Missing request method, absolute URL or valid send timestamp",
                }
            )
            continue
        candidates.append((first_send, exchange, url))

    entries = []
    seen: set[int] = set()
    for first_send, exchange, url in sorted(candidates, key=lambda row: row[0]):
        conn = exchange.connection
        first = conn is not None and conn.id not in seen
        entries.append(_entry(exchange, first_send, url, bodies, include_setup=first))
        if conn:
            seen.add(conn.id)
    entries.sort(key=lambda entry: entry["startedDateTime"])
    log = {
        "version": "1.2",
        "creator": {"name": "httpcatcher-parser", "version": _VERSION},
        "entries": entries,
    }
    if omitted:
        log["_omitted"] = omitted
    return log


def main() -> None:
    """Write a UTF-8 HAR file after a successful decode."""
    parser = argparse.ArgumentParser(description="Export HAR 1.2 from an HTTP Catcher session.")
    parser.add_argument("session", type=Path, help="Binary session file")
    parser.add_argument("--outdir", type=Path, help="Output directory (default: result_<stem>)")
    parser.add_argument("--outfile", help="Output HAR filename (default: <stem>.har)")
    payload = parser.add_mutually_exclusive_group()
    payload.add_argument("--include-payload", action="store_true", help="Include stored bodies")
    payload.add_argument(
        "--redact", action="store_true", help="Limit URLs to origins, mask fields and omit bodies"
    )
    parser.add_argument("--no-decompress", action="store_true", help="Keep encoded response bodies")
    parser.add_argument(
        "--max-decoded-bytes",
        type=int,
        default=DEFAULT_MAX_DECODED_BYTES,
        help="Maximum output per response coding layer (default: 64 MiB)",
    )
    parser.add_argument(
        "--allow-partial",
        action="store_true",
        help="Export frames preceding a decoding error and exit with status 1",
    )
    args = parser.parse_args()
    if args.max_decoded_bytes <= 0:
        parser.error("--max-decoded-bytes must be positive")
    stem = args.session.stem
    outdir = args.outdir or Path(f"result_{stem}")
    output = outdir / (args.outfile or f"{stem}.har")
    try:
        if output.exists() and output.samefile(args.session):
            parser.error("output would overwrite the input session")
        har = har_from_session(
            args.session,
            include_payload=args.include_payload,
            redact=args.redact,
            decompress_response=not args.no_decompress,
            max_decoded_bytes=args.max_decoded_bytes,
            allow_partial=args.allow_partial,
        )
        outdir.mkdir(mode=0o700, parents=True, exist_ok=True)
        with open(output, "w", encoding="utf-8", opener=private_opener) as file:
            json.dump(har, file, ensure_ascii=False, indent=2, allow_nan=False)
            file.write("\n")
    except (DecodeError, OSError) as error:
        parser.exit(1, f"{parser.prog}: {error}\n")
    if omitted := har["log"].get("_omitted"):
        print(f"Omitted {len(omitted)} exchanges. See log._omitted for details.")
    if failure := har["log"].get("_decodeError"):
        parser.exit(1, f"{parser.prog}: {failure['message']}. Wrote partial HAR to {output}\n")
    print(f"Wrote HAR: {output}")


if __name__ == "__main__":
    main()
