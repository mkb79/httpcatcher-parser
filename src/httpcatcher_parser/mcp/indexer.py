"""Build the SQLite search index from length-prefixed HTTP Catcher frames."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from ..content import DEFAULT_MAX_DECODED_BYTES, ContentError, decode_content
from ..frames import FrameType, iter_frames
from ..session import BodyIndex, Exchange, Session
from .content_analyzer import categorize_content_type
from .database import Database
from .file_tracker import FileTracker, compute_file_hash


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


def _body(bodies: BodyIndex, exchange: Exchange, kind: FrameType) -> bytes:
    message = exchange.request if kind is FrameType.REQUEST_BODY else exchange.response
    if not message.body_size:
        return b""
    if encoding := message.content_encoding:
        try:
            _, data = decode_content(
                bodies.chunks(exchange.id, kind),
                encoding,
                limit=DEFAULT_MAX_DECODED_BYTES,
                include_payload=True,
            )
            return data or b""
        except ContentError:
            # Decoding can consume part of the stream. Read the original ranges again.
            pass
    return b"".join(bodies.chunks(exchange.id, kind))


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


def _pairs_json(pairs: list[tuple[str, str]]) -> str:
    return json.dumps([{"name": name, "value": value} for name, value in pairs])


class Indexer:
    """Replace one file and its search data in a single transaction."""

    def __init__(self, db: Database):
        self.db = db

    async def index_file(
        self, file_path: Path, force_reindex: bool = False, *, reject_duplicate: bool = False
    ) -> dict:
        file_path = file_path.absolute()
        before = file_path.stat()
        file_hash = await compute_file_hash(file_path)
        tracker = FileTracker(self.db)

        # A shared SQLite connection has one transaction, even across asyncio tasks.
        async with self.db.index_lock:
            conn = await self.db.connect()
            if not force_reindex:
                existing = await tracker.indexed_id(file_path, file_hash)
                if existing is not None:
                    return {
                        "indexed": False,
                        "requests_added": 0,
                        "file_id": existing,
                        "reason": "unchanged",
                    }

            with file_path.open("rb") as source:
                bodies = BodyIndex(source)
                session = await asyncio.to_thread(_read_frames, bodies)
                try:
                    await conn.execute("BEGIN IMMEDIATE")
                    if reject_duplicate and (
                        duplicate := await tracker.find_duplicate_by_hash(file_hash)
                    ):
                        raise ValueError(f"Duplicate of {duplicate['file_path']}")
                    file_id = await tracker.record_file(file_path, file_hash)
                    await conn.execute("DELETE FROM requests WHERE file_id = ?", (file_id,))
                    await self._bulk_insert(file_id, session, bodies)
                    after = file_path.stat()
                    if (
                        (before.st_dev, before.st_ino) != (after.st_dev, after.st_ino)
                        or before.st_size != after.st_size
                        or before.st_mtime_ns != after.st_mtime_ns
                    ):
                        raise OSError("Session changed during indexing")
                    await conn.commit()
                except BaseException:
                    await conn.rollback()
                    raise

        return {"indexed": True, "requests_added": len(session.exchanges), "file_id": file_id}

    async def _key_ids(
        self, table: Literal["header_keys", "cookie_keys"], names: set[str]
    ) -> dict[str, int]:
        """Resolve normalized names in bulk within the file transaction."""
        if not names:
            return {}
        conn = await self.db.connect()
        await conn.executemany(
            f"INSERT OR IGNORE INTO {table} (name, name_lower) VALUES (?, ?)",
            ((name, name.lower()) for name in sorted(names)),
        )
        cursor = await conn.execute(f"SELECT name, id FROM {table}")
        return {name: key_id async for name, key_id in cursor if name in names}

    async def _bulk_insert(self, file_id: int, session: Session, bodies: BodyIndex) -> None:
        if not session.exchanges:
            return

        header_names: set[str] = set()
        cookie_names: set[str] = set()
        cookies_data = {}

        def rows() -> Iterator[tuple]:
            # SQLite consumes this iterator on aiosqlite's worker thread. Only the
            # current exchange needs its decoded bodies in memory.
            for exchange in session.exchanges.values():
                req, resp = exchange.request, exchange.response
                host, port, path = _endpoint(exchange)
                sent = _timestamp(req.first_ms)
                received = _timestamp(exchange.response_ms)
                duration = None
                if sent is not None and received is not None and received >= sent:
                    duration = received - sent
                req_cookies = _parse_cookies_from_headers(req.headers)
                resp_cookies = _parse_set_cookies(resp.headers)
                cookies_data[exchange.id] = (req_cookies, resp_cookies)
                header_names.update(name for name, _ in req.headers)
                header_names.update(name for name, _ in resp.headers)
                cookie_names.update(name for name, _ in req_cookies)
                cookie_names.update(cookie["name"] for cookie in resp_cookies)
                req_body = _body(bodies, exchange, FrameType.REQUEST_BODY)
                resp_body = _body(bodies, exchange, FrameType.RESPONSE_BODY)
                resp_type = resp.header("Content-Type")
                yield (
                    file_id,
                    exchange.id,
                    exchange.method or None,
                    exchange.url or None,
                    host,
                    path,
                    exchange.status,
                    sent,
                    received,
                    duration,
                    exchange.connection.id if exchange.connection else None,
                    port,
                    req.header("Content-Type"),
                    resp_type,
                    categorize_content_type(resp_type),
                    _pairs_json(req.headers),
                    _pairs_json(resp.headers),
                    _pairs_json(req_cookies),
                    json.dumps(resp_cookies),
                    len(req_body),
                    len(resp_body),
                    req_body or None,
                    resp_body or None,
                    req_body[:500].decode("utf-8", "replace") if req_body else None,
                    resp_body[:500].decode("utf-8", "replace") if resp_body else None,
                )

        conn = await self.db.connect()
        await conn.executemany(
            """
            INSERT INTO requests (
                file_id, original_request_id, method, url, host, path, status_code,
                req_timestamp, resp_timestamp, duration_ms, connection_id, port,
                req_content_type, resp_content_type, resp_content_category,
                req_headers_json, resp_headers_json, req_cookies_json, resp_cookies_json,
                req_body_size, resp_body_size, req_body_blob, resp_body_blob,
                req_body_preview, resp_body_preview
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows(),
        )

        # Get the mapping of original_request_id -> new db id
        cursor = await conn.execute(
            "SELECT id, original_request_id FROM requests WHERE file_id = ?", (file_id,)
        )
        id_mapping = {orig_id: db_id async for db_id, orig_id in cursor}

        header_ids = await self._key_ids("header_keys", header_names)
        cookie_ids = await self._key_ids("cookie_keys", cookie_names)
        req_headers_batch = []
        resp_headers_batch = []
        req_cookies_batch = []
        resp_cookies_batch = []

        for orig_req_id, exchange in session.exchanges.items():
            db_id = id_mapping[orig_req_id]
            req_headers = exchange.request.headers
            resp_headers = exchange.response.headers
            req_cookies, resp_cookies_list = cookies_data[orig_req_id]

            # Insert headers with normalized keys
            for name, value in req_headers:
                key_id = header_ids[name]
                req_headers_batch.append((db_id, key_id, value))

            for name, value in resp_headers:
                key_id = header_ids[name]
                resp_headers_batch.append((db_id, key_id, value))

            # Insert cookies with normalized keys
            for name, value in req_cookies:
                key_id = cookie_ids[name]
                req_cookies_batch.append((db_id, key_id, value))

            for cookie in resp_cookies_list:
                key_id = cookie_ids[cookie["name"]]
                resp_cookies_batch.append(
                    (
                        db_id,
                        key_id,
                        cookie["value"],
                        cookie.get("domain"),
                        cookie.get("path"),
                        cookie.get("expires"),
                        cookie.get("http_only", False),
                        cookie.get("secure", False),
                        cookie.get("same_site"),
                    )
                )

        # Insert headers and cookies
        if req_headers_batch:
            await conn.executemany(
                "INSERT INTO request_headers (request_id, key_id, value) VALUES (?, ?, ?)",
                req_headers_batch,
            )

        if resp_headers_batch:
            await conn.executemany(
                "INSERT INTO response_headers (request_id, key_id, value) VALUES (?, ?, ?)",
                resp_headers_batch,
            )

        if req_cookies_batch:
            await conn.executemany(
                "INSERT INTO request_cookies (request_id, key_id, value) VALUES (?, ?, ?)",
                req_cookies_batch,
            )

        if resp_cookies_batch:
            await conn.executemany(
                """
                INSERT INTO response_cookies
                (request_id, key_id, value, domain, path, expires, http_only, secure, same_site)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                resp_cookies_batch,
            )
