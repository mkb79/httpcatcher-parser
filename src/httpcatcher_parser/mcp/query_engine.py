"""Validated, parameterized searches shared by CLI and MCP."""

import sqlite3
from typing import Annotated, Literal, Self, get_args

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .database import transaction
from .errors import ToolError
from .shapes import canonical_path

MAX_INT = 2**63 - 1
PositiveID = Annotated[int, Field(ge=1, le=MAX_INT)]
Offset = Annotated[int, Field(ge=0, le=MAX_INT)]
Term = Annotated[str, Field(min_length=1, max_length=4096, pattern=r"^[^\x00]+$")]
Status = Annotated[int, Field(ge=100, le=999)]
KeyType = Literal["header", "cookie"]
SecretRef = Annotated[
    str, Field(pattern=r"^(?:[0-9a-f]{32}|secret:[0-9a-f]{32}|\[secret:[0-9a-f]{32}\])$")
]


def reference_id(marker: str) -> str:
    return marker.strip("[]").removeprefix("secret:")


Column = Literal[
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
    "connection_id",
    "port",
    "req_content_type",
    "resp_content_type",
    "resp_content_category",
    "req_body_size",
    "resp_body_size",
    "req_stored_encoding",
    "resp_stored_encoding",
]
MINIMAL = ("id", "method", "url", "status_code")
STANDARD = MINIMAL + (
    "host",
    "path",
    "req_content_type",
    "resp_content_type",
    "resp_content_category",
)
PRESETS = {
    "minimal": MINIMAL,
    "standard": STANDARD,
    "extended": STANDARD + ("req_timestamp", "resp_timestamp", "duration_ms"),
    "full": get_args(Column),
}


class Arguments(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class PairFilter(Arguments):
    key: Term | None = Field(
        None, description="Exact name. Header names ignore case. Cookie names are case-sensitive."
    )
    value: Term | None = Field(None, description="Literal substring of the field value.")
    request: bool = True

    @model_validator(mode="after")
    def require_field(self) -> Self:
        if self.key is None and self.value is None:
            raise ToolError("Provide a key, a value or both")
        return self


class SearchFilters(Arguments):
    connection_id: Offset | None = Field(
        None, description="Connection ID within a capture. Use file_ids to scope it."
    )
    has_auth: bool | None = Field(
        None,
        description="Observed request authentication signals, not proof of successful authentication.",
    )
    has_cookies: bool | None = Field(None, description="Request sent at least one cookie.")
    has_response: bool | None = Field(None, description="A response status was recorded.")
    duration_min_ms: Offset | None = None
    body_size_min: Offset | None = Field(
        None, description="Minimum stored bytes in either selected direction."
    )
    json_path: Term | None = Field(
        None,
        description="Presence of a public JSON path, e.g. $.items[*].name. Uses body_in_request and body_in_response.",
    )
    secret_ref: SecretRef | None = Field(
        None, description="A masked reference anywhere in the exchange."
    )
    method: Term | None = None
    url: Term | None = None
    host: Term | None = None
    path: Term | None = None
    status_codes: list[Status] | None = Field(None, min_length=1, max_length=100)
    status_min: Status | None = None
    status_max: Status | None = None
    req_content_type: Term | None = None
    resp_content_type: Term | None = None
    resp_content_category: Term | None = None
    time_start: Offset | None = Field(None, description="Inclusive Unix time in milliseconds.")
    time_end: Offset | None = Field(None, description="Inclusive Unix time in milliseconds.")
    headers: list[PairFilter] = Field(default_factory=list, max_length=16)
    cookies: list[PairFilter] = Field(default_factory=list, max_length=16)
    body_search: Term | None = Field(
        None, description="Literal substring in the first 500 masked bytes per direction."
    )
    body_in_request: bool = True
    body_in_response: bool = True
    file_ids: list[PositiveID] | None = Field(None, min_length=1, max_length=500)
    limit: int = Field(10, ge=1, le=500)
    offset: Offset = 0
    sort_by: Literal["req_timestamp", "resp_timestamp", "duration_ms", "status_code"] = (
        "req_timestamp"
    )
    sort_desc: bool = True
    fields: Literal["minimal", "standard", "extended", "full", "custom"] = Field(
        "minimal",
        description="Full returns all searchable metadata. Fetch headers and bodies with get_request_details.",
    )
    custom_fields: list[Column] | None = Field(None, min_length=1, max_length=len(get_args(Column)))
    include_total: bool = Field(
        False, description="Count all matches. Omit for faster pagination using has_more."
    )

    @model_validator(mode="after")
    def check_ranges(self) -> Self:
        for start, end in ((self.time_start, self.time_end), (self.status_min, self.status_max)):
            if start is not None and end is not None and start > end:
                raise ToolError("Range minimum exceeds maximum")
        if self.json_path:
            canonical_path(self.json_path)
        if (self.body_search or self.json_path or self.body_size_min is not None) and not (
            self.body_in_request or self.body_in_response
        ):
            raise ToolError("Choose at least one body direction")
        if (self.fields == "custom") != (self.custom_fields is not None):
            raise ToolError("Use custom_fields and fields='custom' together")
        return self


class StatsOptions(Arguments):
    file_id: PositiveID | None = None
    compact: bool = Field(False, description="Only count matching requests.")
    top_n: int = Field(10, ge=1, le=100)
    include_breakdowns: bool = True
    include_time_range: bool = True


def _literal(term: str) -> str:
    return term.replace("!", "!!").replace("%", "!%").replace("_", "!_")


def _contains(term: str) -> str:
    return f"%{_literal(term)}%"


class QueryEngine:
    def __init__(self, db: sqlite3.Connection, *, protected: bool = False):
        self.protected = protected
        self.source = "mcp_requests" if protected else "requests"
        self.db = db

    def _build_query(
        self, filters: SearchFilters, *, count_only: bool = False, extra: int = 0
    ) -> tuple[str, list]:
        conditions = []
        params = []

        def where(condition, *values):
            conditions.append(condition)
            params.extend(values)

        for column, op, value in (
            ("connection_id", "=", filters.connection_id),
            ("duration_ms", ">=", filters.duration_min_ms),
            ("method", "=", filters.method.upper() if filters.method else None),
            ("resp_content_category", "=", filters.resp_content_category),
            ("status_code", ">=", filters.status_min),
            ("status_code", "<=", filters.status_max),
            ("req_timestamp", ">=", filters.time_start),
            ("req_timestamp", "<=", filters.time_end),
        ):
            if value is not None:
                where(f"r.{column} {op} ?", value)
        for column in ("url", "host", "path", "req_content_type", "resp_content_type"):
            if term := getattr(filters, column):
                where(f"r.{column} LIKE ? ESCAPE '!'", _contains(term))
        for column, values in (
            ("file_id", filters.file_ids),
            ("status_code", filters.status_codes),
        ):
            if values:
                where(f"r.{column} IN ({','.join('?' * len(values))})", *values)

        if filters.has_response is not None:
            where("r.status_code IS NOT NULL" if filters.has_response else "r.status_code IS NULL")
        if filters.has_auth is not None:
            where("(a.auth <> '') = ?", filters.has_auth)
        if filters.has_cookies is not None:
            where("a.has_cookies = ?", filters.has_cookies)
        if filters.secret_ref:
            where(
                "r.id IN (SELECT request_id FROM secret_occurrences WHERE secret_ref=?)",
                reference_id(filters.secret_ref),
            )
        if filters.body_size_min is not None:
            tests = []
            if filters.body_in_request:
                tests.append("r.req_body_size>=?")
            if filters.body_in_response:
                tests.append("r.resp_body_size>=?")
            where("(" + " OR ".join(tests) + ")", *[filters.body_size_min] * len(tests))
        if filters.json_path:
            query = """r.id IN (SELECT f.request_id FROM json_fields f
                        JOIN json_paths p ON f.path_id=p.id WHERE p.path=?"""
            paths = [canonical_path(filters.json_path)]
            if not (filters.body_in_request and filters.body_in_response):
                query += " AND f.side=?"
                paths.append("request" if filters.body_in_request else "response")
            where(query + ")", *paths)

        for kind, pairs in (("header", filters.headers), ("cookie", filters.cookies)):
            for pair in pairs:
                side = "request" if pair.request else "response"
                parts = []
                args = []
                source = f"{side}_{kind}s h"
                if pair.key:
                    source += f" JOIN {kind}_keys k ON k.id=h.key_id"
                    if kind == "header":
                        parts.append(
                            "lower(k.public_name)=?" if self.protected else "k.name_lower=?"
                        )
                        args.append(pair.key.lower())
                    else:
                        parts.append("k.public_name=?" if self.protected else "k.name=?")
                        args.append(pair.key)
                if pair.value:
                    column = "h.masked_value" if self.protected else "h.value"
                    parts.append(f"{column} LIKE ? ESCAPE '!'")
                    args.append(_contains(pair.value))
                predicate = " AND ".join(parts)
                if count_only:
                    where(f"r.id IN (SELECT h.request_id FROM {source} WHERE {predicate})", *args)
                else:
                    where(
                        f"EXISTS (SELECT 1 FROM {source} WHERE h.request_id=r.id AND {predicate})",
                        *args,
                    )

        if filters.body_search:
            preview_table = "mcp_previews" if self.protected else "request_previews"
            previews = []
            if filters.body_in_request:
                previews.append("req_body_preview LIKE ? ESCAPE '!'")
            if filters.body_in_response:
                previews.append("resp_body_preview LIKE ? ESCAPE '!'")
            where(
                f"r.id IN (SELECT request_id FROM {preview_table} WHERE "
                + " OR ".join(previews)
                + ")",
                *[_contains(filters.body_search)] * len(previews),
            )

        fields = filters.custom_fields or PRESETS[filters.fields]
        select = (
            "COUNT(*)" if count_only else ", ".join(f"r.{key}" for key in dict.fromkeys(fields))
        )
        sql = f"SELECT {select} FROM {self.source} r"
        if filters.has_auth is not None or filters.has_cookies is not None:
            sql += " JOIN request_analysis a ON a.request_id=r.id"
        if conditions:
            sql += " WHERE " + " AND ".join(conditions)
        if not count_only:
            direction = "DESC" if filters.sort_desc else "ASC"
            sql += f" ORDER BY r.{filters.sort_by} {direction}, r.id {direction} LIMIT ? OFFSET ?"
            params.extend((filters.limit + extra, filters.offset))
        return sql, params

    def search_requests(self, filters: SearchFilters, *, extra: int = 0) -> list[dict]:
        return [dict(row) for row in self.db.execute(*self._build_query(filters, extra=extra))]

    def count_requests(self, filters: SearchFilters) -> int:
        return self.db.execute(*self._build_query(filters, count_only=True)).fetchone()[0]

    def page(self, filters: SearchFilters) -> dict:
        with transaction(self.db):
            rows = self.search_requests(filters, extra=1)
            more = len(rows) > filters.limit
            if more:
                rows.pop()
            page = dict(
                results=rows,
                count=len(rows),
                limit=filters.limit,
                offset=filters.offset,
                has_more=more,
                next_offset=filters.offset + len(rows) if more else None,
            )
            if filters.include_total:
                page["total"] = self.count_requests(filters)
            return page

    def get_stats(self, options: StatsOptions) -> dict:
        where = " WHERE file_id=?" if options.file_id is not None else ""
        args = (options.file_id,) if options.file_id is not None else ()
        source = f" FROM {self.source}" + where
        if options.compact:
            return {
                "total_requests": self.db.execute(
                    "SELECT COUNT(*) FROM requests" + where, args
                ).fetchone()[0]
            }
        with transaction(self.db):
            times = ",MIN(req_timestamp), MAX(req_timestamp)" if options.include_time_range else ""
            row = self.db.execute(
                """SELECT count(*), avg(duration_ms),min(duration_ms),max(duration_ms),
                sum(req_body_size),sum(resp_body_size),avg(req_body_size),avg(resp_body_size)"""
                + times
                + source,
                args,
            ).fetchone()
            result = dict(
                total_requests=row[0],
                duration=dict(avg_ms=row[1], min_ms=row[2], max_ms=row[3]),
                body_sizes=dict(
                    total_req_bytes=row[4] or 0,
                    total_resp_bytes=row[5] or 0,
                    avg_req_bytes=row[6] or 0,
                    avg_resp_bytes=row[7] or 0,
                ),
            )
            if options.include_time_range:
                result["time_range"] = dict(start=row[8], end=row[9])
            groups = {"top_hosts": "host"}
            if options.include_breakdowns:
                groups.update(
                    by_method="method",
                    by_status="status_code",
                    by_content_category="resp_content_category",
                )
            for key, column in groups.items():
                sql = f"SELECT {column}, COUNT(*) AS n{source} GROUP BY {column} ORDER BY n DESC, {column}"
                if key == "top_hosts":
                    cursor = self.db.execute(sql + " LIMIT ?", (*args, options.top_n))
                else:
                    cursor = self.db.execute(sql, args)
                result[key] = {
                    str(name) if name is not None else "(unknown)": n for name, n in cursor
                }
            return result

    def get_available_keys(
        self, key_type: KeyType = "header", *, prefix: str = "", limit: int = 500, offset: int = 0
    ) -> list[dict]:
        if key_type not in ("header", "cookie"):
            raise ToolError("Expected header or cookie")
        name = "public_name" if self.protected else "name"
        lower = "lower(public_name)" if self.protected else "name_lower"
        rows = self.db.execute(
            f"""
            WITH counts AS MATERIALIZED (
                SELECT {name} AS display_name,
                    (SELECT COUNT(*) FROM request_{key_type}s WHERE key_id=k.id) +
                    (SELECT COUNT(*) FROM response_{key_type}s WHERE key_id=k.id) AS n
                FROM {key_type}_keys k WHERE {lower} LIKE ? ESCAPE '!'
            )
            SELECT display_name AS name, SUM(n) AS usage_count
            FROM counts WHERE n>0 GROUP BY display_name
            ORDER BY usage_count DESC,display_name LIMIT ? OFFSET ?
        """,
            (_literal(prefix.lower()) + "%", limit, offset),
        )
        return [dict(row) for row in rows]
