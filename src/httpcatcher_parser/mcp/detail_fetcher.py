"""Read request metadata, ordered fields and bounded body slices in a single snapshot."""

import base64
import sqlite3
from enum import StrEnum

from .body_store import read_body
from .database import transaction


class DetailLevel(StrEnum):
    FULL = "full"
    HEADERS_ONLY = "headers_only"
    REQUEST_ONLY = "request_only"
    RESPONSE_ONLY = "response_only"
    METADATA = "metadata"


def encode_body(data: bytes, stored_encoding: str | None) -> dict[str, str]:
    """Preserve the exact bytes for binary, encoded or split UTF-8 data."""
    if not stored_encoding:
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            pass
        else:
            if all(ch.isprintable() or ch in "\r\n\t" for ch in text):
                return {"encoding": "utf-8", "data": text}
    return {"encoding": "base64", "data": base64.b64encode(data).decode("ascii")}


class DetailFetcher:
    def __init__(self, db: sqlite3.Connection, *, protected: bool = False):
        self.protected = protected
        self.db = db

    def fields(self, request_id: int, side: str, kind: str) -> list[dict]:
        attributes = side == "response" and kind == "cookie"
        extra = ",v.domain,v.path,v.expires,v.http_only,v.secure,v.same_site" if attributes else ""
        columns = "k.name,v.value"
        if self.protected:
            columns = "k.public_name AS name,v.masked_value AS value"
            extra = ",v.http_only,v.secure" if attributes else ""
        rows = self.db.execute(
            f"""SELECT {columns}{extra} FROM {side}_{kind}s v
            JOIN {kind}_keys k ON v.key_id=k.id
            WHERE v.request_id=? ORDER BY v.position""",
            (request_id,),
        )
        result = [dict(row) for row in rows]
        if attributes:
            for cookie in result:
                cookie["http_only"] = bool(cookie["http_only"])
                cookie["secure"] = bool(cookie["secure"])
        return result

    def get_request_details(
        self,
        request_id: int,
        detail_level: DetailLevel = DetailLevel.FULL,
        *,
        body_limit: int | None = None,
        body_offset: int = 0,
        include_preview: bool = True,
        include_headers: bool = True,
        include_cookies: bool = True,
    ) -> dict | None:
        if body_offset < 0 or (body_limit is not None and body_limit < 0):
            raise ValueError("Body offset and limit must be nonnegative")
        with transaction(self.db):
            metadata = "mcp_requests" if self.protected else "requests"
            previews = "mcp_previews" if self.protected else "request_previews"
            row = self.db.execute(f"SELECT * FROM {metadata} WHERE id=?", (request_id,)).fetchone()
            if row is None:
                return None
            result = dict(row)
            if detail_level == DetailLevel.METADATA:
                return result
            preview = None
            if include_preview and detail_level != DetailLevel.HEADERS_ONLY:
                preview = self.db.execute(
                    f"SELECT * FROM {previews} WHERE request_id=?", (request_id,)
                ).fetchone()
            for name, prefix, skip in (
                ("request", "req", DetailLevel.RESPONSE_ONLY),
                ("response", "resp", DetailLevel.REQUEST_ONLY),
            ):
                if detail_level == skip:
                    continue
                size = row[f"{prefix}_body_size"]
                side = {"body_size": size}
                result[name] = side
                if include_headers:
                    side["headers"] = self.fields(request_id, name, "header")
                if include_cookies:
                    side["cookies"] = self.fields(request_id, name, "cookie")
                if detail_level == DetailLevel.HEADERS_ONLY:
                    continue
                if preview:
                    side["body_preview"] = preview[f"{prefix}_body_preview"]
                if not size or body_limit == 0:
                    continue
                if self.protected:
                    # Offsets address the protected representation, never the captured bytes.
                    with self.db.blobopen(
                        "mcp_bodies", f"{prefix}_body", request_id, readonly=True
                    ) as blob:
                        side["display_size"] = len(blob)
                        if body_offset < len(blob):
                            blob.seek(body_offset)
                            side["body"] = blob.read(-1 if body_limit is None else body_limit)
                elif body_offset < size:
                    side["body"] = read_body(
                        self.db, request_id, prefix, size, body_offset, body_limit
                    )
            return result
