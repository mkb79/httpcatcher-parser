"""Async request detail fetcher with lazy body loading."""

from __future__ import annotations

import json
from enum import Enum

from .database import Database


class DetailLevel(Enum):
    """Level of detail to fetch."""

    FULL = "full"  # All data including headers, cookies, bodies
    HEADERS_ONLY = "headers_only"  # Request/response lines and headers
    REQUEST_ONLY = "request_only"  # Only request data
    RESPONSE_ONLY = "response_only"  # Only response data
    METADATA = "metadata"  # Only method, URL, status, timestamps


class DetailFetcher:
    """Fetch request details with lazy body loading (async version)."""

    def __init__(self, db: Database):
        """Initialize detail fetcher.

        Args:
            db: Database instance
        """
        self.db = db

    async def get_request_details(
        self,
        request_id: int,
        detail_level: DetailLevel = DetailLevel.FULL,
        *,
        body_limit: int | None = None,
    ) -> dict | None:
        """Get request details with optional body loading.

        Args:
            request_id: Request ID
            detail_level: Level of detail to fetch
            body_limit: Maximum bytes per BLOB. Zero selects only the preview.

        Returns:
            Dict with request details or None if not found
        """
        if body_limit is not None and body_limit < 0:
            raise ValueError("Body limit must be nonnegative")
        columns = [
            "id",
            "file_id",
            "original_request_id",
            "method",
            "url",
            "host",
            "path",
            "status_code",
            "req_timestamp",
            "resp_timestamp",
            "duration_ms",
            "req_body_size",
            "resp_body_size",
        ]
        if detail_level != DetailLevel.METADATA:
            columns.extend(
                [
                    "connection_id",
                    "port",
                    "req_content_type",
                    "resp_content_type",
                    "resp_content_category",
                ]
            )
        sides = {}
        if detail_level not in (DetailLevel.METADATA, DetailLevel.RESPONSE_ONLY):
            sides["request"] = "req"
        if detail_level not in (DetailLevel.METADATA, DetailLevel.REQUEST_ONLY):
            sides["response"] = "resp"

        selected = columns.copy()
        params = []
        for prefix in sides.values():
            selected.extend([f"{prefix}_headers_json", f"{prefix}_cookies_json"])
            if detail_level != DetailLevel.HEADERS_ONLY:
                selected.append(f"{prefix}_body_preview")
                blob = f"{prefix}_body_blob"
                if body_limit is None:
                    selected.append(blob)
                elif body_limit > 0:
                    selected.append(f"substr({blob}, 1, ?) AS {blob}")
                    params.append(body_limit)

        conn = await self.db.connect()
        cursor = await conn.execute(
            f"SELECT {', '.join(selected)} FROM requests WHERE id = ?", (*params, request_id)
        )
        row = await cursor.fetchone()
        if row is None:
            return None

        details = {column: row[column] for column in columns}
        for name, prefix in sides.items():
            side = {
                "headers": json.loads(row[f"{prefix}_headers_json"]),
                "cookies": json.loads(row[f"{prefix}_cookies_json"]),
                "body_size": row[f"{prefix}_body_size"],
            }
            if detail_level != DetailLevel.HEADERS_ONLY:
                side["body_preview"] = row[f"{prefix}_body_preview"]
                if body_limit != 0 and (body := row[f"{prefix}_body_blob"]) is not None:
                    side["body"] = body
            details[name] = side
        return details

    async def get_request_body(
        self, request_id: int, request: bool = True, encoding: str | None = "utf-8"
    ) -> str | bytes | None:
        """Read a reconstructed body. Pass encoding=None for the stored bytes."""
        column = "req_body_blob" if request else "resp_body_blob"
        conn = await self.db.connect()
        cursor = await conn.execute(f"SELECT {column} FROM requests WHERE id = ?", (request_id,))
        row = await cursor.fetchone()
        if row is None or row[0] is None:
            return None
        return row[0].decode(encoding, errors="replace") if encoding else row[0]

    @staticmethod
    def format_headers(headers: list[dict]) -> str:
        """Format headers for display.

        Args:
            headers: List of header dicts with 'name' and 'value'

        Returns:
            Formatted string
        """
        if not headers:
            return "(no headers)"

        lines = []
        for h in headers:
            name = h.get("name", "Unknown")
            value = h.get("value", "")
            lines.append(f"  {name}: {value}")

        return "\n".join(lines)

    @staticmethod
    def format_cookies(cookies: list[dict]) -> str:
        """Format cookies for display.

        Args:
            cookies: List of cookie dicts

        Returns:
            Formatted string
        """
        if not cookies:
            return "(no cookies)"

        lines = []
        for c in cookies:
            name = c.get("name", "Unknown")
            value = c.get("value", "")
            # Truncate long values
            if len(value) > 50:
                value = value[:47] + "..."
            lines.append(f"  {name} = {value}")

            # Show attributes for response cookies
            if "domain" in c and c["domain"]:
                lines.append(f"    Domain: {c['domain']}")
            if "path" in c and c["path"]:
                lines.append(f"    Path: {c['path']}")
            if c.get("http_only"):
                lines.append("    HttpOnly")
            if c.get("secure"):
                lines.append("    Secure")
            if c.get("same_site"):
                lines.append(f"    SameSite: {c['same_site']}")

        return "\n".join(lines)
