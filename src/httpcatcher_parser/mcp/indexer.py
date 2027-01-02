"""Build the SQLite search index from length-prefixed HTTP Catcher frames."""

from __future__ import annotations

import hashlib
import os
import sqlite3
import stat
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from pathlib import Path
from typing import BinaryIO, Literal
from urllib.parse import urlsplit

from ..content import DEFAULT_MAX_DECODED_BYTES, ContentError, decode_content
from ..frames import FrameType, iter_frames
from ..session import BodyIndex, Exchange, Session
from .body_store import EXTERNAL_THRESHOLD, PREVIEW_BYTES, Body, fingerprint
from .content_analyzer import categorize_content_type
from .database import transaction
from .errors import ToolError
from .file_tracker import FileTracker
from .projection import MAX_STRUCTURED_BYTES, Projection, public_name
from .shapes import ShapeIndex


def _parse_cookies_from_headers(
    headers: list[tuple[str, str]],
) -> list[tuple[str, str]]:
    """Extract cookies from Cookie headers."""
    cookies: list[tuple[str, str]] = []
    for k, v in headers:
        if k.lower() == "cookie":
            parts = [p.strip() for p in v.split(";") if p.strip()]
            for part in parts:
                if "=" in part:
                    name, val = part.split("=", 1)
                    cookies.append((name.strip(), val.strip()))
    return cookies


def _parse_set_cookies(headers: list[tuple[str, str]]) -> list[dict]:
    """Parse Set-Cookie headers into cookie dicts."""
    cookies: list[dict] = []
    for k, v in headers:
        if k.lower() != "set-cookie":
            continue

        parts = [p.strip() for p in v.split(";")]
        if not parts or "=" not in parts[0]:
            continue

        cname, cval = parts[0].split("=", 1)
        cookie = {
            "name": cname.strip(),
            "value": cval.strip(),
            "domain": None,
            "path": None,
            "expires": None,
            "http_only": False,
            "secure": False,
            "same_site": None,
        }

        for attr in parts[1:]:
            if not attr:
                continue
            kv = attr.split("=", 1)
            aname = kv[0].strip().lower()
            aval = kv[1].strip() if len(kv) == 2 else None

            if aname == "path" and aval:
                cookie["path"] = aval
            elif aname == "domain" and aval:
                cookie["domain"] = aval
            elif aname == "expires" and aval:
                cookie["expires"] = aval
            elif aname == "samesite" and aval:
                cookie["same_site"] = aval
            elif aname == "httponly":
                cookie["http_only"] = True
            elif aname == "secure":
                cookie["secure"] = True

        cookies.append(cookie)

    return cookies


def _read_frames(bodies: BodyIndex) -> Session:
    session = Session(keep_bodies=False)
    for frame in iter_frames(bodies.source):
        session.add(frame)
        bodies.add(frame)
    return session


def _endpoint(exchange: Exchange) -> tuple[str | None, int | None, str | None]:
    target = exchange.target
    path = target if target.startswith("/") else None
    dest = exchange.connection.destination if exchange.connection else None
    host = dest.host.decode("utf-8", "replace") if dest and dest.host else None
    port = dest.port if dest else None
    try:
        if path is None and "://" in target:
            parts = urlsplit(target)
            path = (parts.path or "/") + ("?" + parts.query if parts.query else "")
            host = parts.hostname or host
            port = parts.port if parts.port is not None else port
        elif host is None and (authority := exchange.request.header("Host")):
            parts = urlsplit("//" + authority)
            host, port = parts.hostname, parts.port
    except ValueError:
        # Keep the raw target even if a captured authority is malformed.
        pass
    return host, port, path


def _timestamp(value: int | None) -> int | None:
    # Unsigned wire timestamps may exceed SQLite's signed INTEGER range.
    return value if value is not None and value < 2**63 else None


def _body(bodies: BodyIndex, exchange: Exchange, kind: FrameType) -> Body:
    message = exchange.request if kind is FrameType.REQUEST_BODY else exchange.response
    encoding = message.content_encoding
    if encoding and message.body_size:
        try:
            size, data = decode_content(
                bodies.chunks(exchange.id, kind),
                encoding,
                limit=DEFAULT_MAX_DECODED_BYTES,
                include_payload=True,
            )
            return Body(size, iter((data or b"",)))
        except ContentError:
            # Decoding can consume part of the stream. Reopen the original ranges.
            pass
    ranges = None
    if message.body_size >= EXTERNAL_THRESHOLD and message.header("Content-Encoding") is None:
        ranges = bodies.ranges[exchange.id, kind]
    return Body(message.body_size, bodies.chunks(exchange.id, kind), encoding or None, ranges)


def _open_session(path: Path, roots: tuple[Path, ...] | None) -> BinaryIO:
    if roots is None:  # Local management commands also support explicitly linked files.
        if not path.is_file():
            raise ToolError("Expected a regular session file")
        return path.open("rb")

    if (
        not path.is_absolute()
        or ".." in path.parts
        or not any(root in path.parents for root in roots)
    ):
        raise ToolError("Expected an absolute path under an allowed import directory")
    try:
        if os.open not in os.supports_dir_fd:
            if path.resolve(strict=True) != path or not path.is_file():
                raise ToolError("Expected a regular session file without symlinks")
            return path.open("rb")

        # Pin each directory while opening its child. A path check followed by
        # a normal open would allow an intermediate directory to become a link.
        flags = os.O_RDONLY | os.O_NOFOLLOW
        parent = os.open(path.anchor, flags | os.O_DIRECTORY)
        try:
            for name in path.parts[1:-1]:
                child = os.open(name, flags | os.O_DIRECTORY, dir_fd=parent)
                os.close(parent)
                parent = child
            fd = os.open(path.name, flags | os.O_NONBLOCK, dir_fd=parent)
        finally:
            os.close(parent)
        return os.fdopen(fd, "rb")
    except OSError:
        raise ToolError(
            "Cannot open session. Check permissions, existence and symlinks, including parent directories."
        ) from None


class Indexer:
    """Replace a session and all its derived rows atomically."""

    def __init__(self, db: sqlite3.Connection, *, writer: AbstractContextManager | None = None):
        self.db = db
        self.writer = writer or nullcontext()

    def index_file(
        self,
        file_path: Path,
        force_reindex: bool = False,
        *,
        reject_duplicate: bool = False,
        relocate_from: int | None = None,
        before_commit: Callable[[], None] | None = None,
        max_bytes: int | None = None,
        import_roots: tuple[Path, ...] | None = None,
    ) -> dict:
        path = file_path.absolute() if import_roots is None else file_path
        tracker = FileTracker(self.db)
        with _open_session(path, import_roots) as source:
            before = os.fstat(source.fileno())
            if not stat.S_ISREG(before.st_mode):
                raise ToolError("Expected a regular session file")
            if max_bytes is not None and before.st_size > max_bytes:
                raise ToolError("Session exceeds the configured file size limit.")

            def check_file() -> None:
                if fingerprint(before) != fingerprint(os.fstat(source.fileno())) or fingerprint(
                    before
                ) != fingerprint(path.stat()):
                    raise OSError("Session changed during indexing")

            check_file()
            digest = hashlib.file_digest(source, "sha256").hexdigest()
            check_file()

            def finish() -> None:
                check_file()
                if before_commit is not None:
                    before_commit()

            if relocate_from is not None:
                with self.writer, transaction(self.db, write=True):
                    check_file()
                    tracker.relocate(relocate_from, path, digest, import_roots)
                    finish()
                return dict(
                    indexed=False, requests_added=0, file_id=relocate_from, reason="relocated"
                )

            # Avoid parsing known files, but repeat the decision in the write
            # transaction. A concurrent importer may have replaced the entry.
            def find_digest() -> sqlite3.Row | None:
                return self.db.execute(
                    "SELECT id, file_path FROM session_files WHERE file_hash=?", (digest,)
                ).fetchone()

            known = not force_reindex and find_digest() is not None
            if not known:
                source.seek(0)
                bodies = BodyIndex(source)
                session = _read_frames(bodies)
            with self.writer, transaction(self.db, write=True):
                check_file()
                existing = find_digest()
                if existing is not None:
                    file_id = existing["id"]
                    if existing["file_path"] != str(path):
                        if reject_duplicate:
                            raise ValueError(f"Duplicate of file ID {file_id}")
                        return dict(
                            indexed=False, requests_added=0, file_id=file_id, reason="duplicate"
                        )
                    if not force_reindex:
                        tracker.refresh_stamp(file_id, before)
                        finish()
                        return dict(
                            indexed=False, requests_added=0, file_id=file_id, reason="unchanged"
                        )
                if known:
                    raise ToolError("Index changed during import. Retry the operation.")
                file_id = tracker.record_file(path, digest)
                self.db.execute("DELETE FROM requests WHERE file_id=?", (file_id,))
                self._insert(file_id, session, bodies)
                finish()
        return dict(indexed=True, requests_added=len(session.exchanges), file_id=file_id)

    def _keys(self, kind: Literal["header", "cookie"], names: set[str]) -> dict[str, int]:
        table = f"{kind}_keys"
        keys = sorted(names)
        self.db.executemany(
            f"INSERT OR IGNORE INTO {table}(name,name_lower,public_name) VALUES(?,?,?)",
            ((key, key.lower(), public_name(key)) for key in keys),
        )
        ids = {}
        for start in range(0, len(keys), 500):
            batch = keys[start : start + 500]
            placeholders = ",".join("?" * len(batch))
            ids.update(
                self.db.execute(
                    f"SELECT name,id FROM {table} WHERE name IN ({placeholders})", batch
                )
            )
        return ids

    def _insert(self, file_id: int, session: Session, bodies: BodyIndex) -> None:
        exchanges = session.exchanges.values()
        header_ids = self._keys(
            "header",
            {
                name
                for item in exchanges
                for side in (item.request, item.response)
                for name, _ in side.headers
            },
        )
        cookies = {
            item.id: (
                _parse_cookies_from_headers(item.request.headers),
                _parse_set_cookies(item.response.headers),
            )
            for item in exchanges
        }
        cookie_ids = self._keys(
            "cookie",
            {key for req, _ in cookies.values() for key, _ in req}
            | {entry["name"] for _, resp in cookies.values() for entry in resp},
        )
        shapes = ShapeIndex(self.db)
        reference_key = self.db.execute("SELECT key FROM reference_key").fetchone()[0]
        for item in exchanges:
            req, resp = item.request, item.response
            host, port, path = _endpoint(item)
            sent, received = _timestamp(req.first_ms), _timestamp(item.response_ms)
            duration = None
            if sent is not None and received is not None and received >= sent:
                duration = received - sent
            req_body = _body(bodies, item, FrameType.REQUEST_BODY)
            resp_body = _body(bodies, item, FrameType.RESPONSE_BODY)
            content_type = resp.header("Content-Type")
            row_id = self.db.execute(
                """INSERT INTO requests(
                    file_id, original_request_id, method, url, host, path, status_code,
                    req_timestamp, resp_timestamp, duration_ms, connection_id, port,
                    req_content_type, resp_content_type, resp_content_category,
                    req_body_size, resp_body_size, req_stored_encoding, resp_stored_encoding
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    file_id,
                    item.id,
                    item.method or None,
                    item.url or None,
                    host,
                    path,
                    item.status,
                    sent,
                    received,
                    duration,
                    item.connection.id if item.connection else None,
                    port,
                    req.header("Content-Type"),
                    content_type,
                    categorize_content_type(content_type),
                    req_body.size,
                    resp_body.size,
                    req_body.stored_encoding,
                    resp_body.stored_encoding,
                ),
            ).lastrowid
            assert row_id is not None
            safe = Projection(reference_key, row_id, sent, received)
            projected = [None, None]
            if req_body.size or resp_body.size:
                self.db.execute(
                    "INSERT INTO request_bodies VALUES (?,zeroblob(?),zeroblob(?))",
                    (row_id, req_body.blob_size, resp_body.blob_size),
                )
                previews = []
                for i, (side, prefix, body, message) in enumerate(
                    (("request", "req", req_body, req), ("response", "resp", resp_body, resp))
                ):
                    sample = body.write(self.db, row_id, prefix, MAX_STRUCTURED_BYTES)
                    previews.append(
                        sample[:PREVIEW_BYTES].decode("utf-8", "replace") if sample else None
                    )
                    projected[i] = safe.body(
                        side,
                        sample,
                        body.size,
                        message.header("Content-Type"),
                        body.stored_encoding,
                    )
                self.db.execute("INSERT INTO request_previews VALUES (?,?,?)", (row_id, *previews))

            for side, headers in (("request", req.headers), ("response", resp.headers)):
                self.db.executemany(
                    f"INSERT INTO {side}_headers VALUES (?,?,?,?,?,?)",
                    (
                        (row_id, i, header_ids[k], v, *safe.header_fields(k, v, side))
                        for i, (k, v) in enumerate(headers)
                    ),
                )
            sent_cookies, received_cookies = cookies[item.id]
            self.db.executemany(
                "INSERT INTO request_cookies VALUES (?,?,?,?,?)",
                (
                    (
                        row_id,
                        i,
                        cookie_ids[k],
                        v,
                        safe.reference(v, "request", "cookie." + public_name(k), prefix=True),
                    )
                    for i, (k, v) in enumerate(sent_cookies)
                ),
            )
            self.db.executemany(
                "INSERT INTO response_cookies VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (
                    (
                        row_id,
                        i,
                        cookie_ids[c["name"]],
                        c["value"],
                        safe.reference(
                            c["value"], "response", "cookie." + public_name(c["name"]), prefix=True
                        ),
                        c["domain"],
                        c["path"],
                        c["expires"],
                        c["http_only"],
                        c["secure"],
                        c["same_site"],
                    )
                    for i, c in enumerate(received_cookies)
                ),
            )
            shapes.save(row_id, safe.shapes)
            safe.save(
                self.db,
                method=item.method,
                host=host,
                url=item.url,
                path=path,
                content_types=(req.header("Content-Type"), content_type),
                encodings=(req_body.stored_encoding, resp_body.stored_encoding),
                bodies=tuple(projected),
                has_cookies=bool(sent_cookies),
            )
