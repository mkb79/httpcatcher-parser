"""Typed contracts and operations shared by the MCP transport and CLI."""

import re
import sqlite3
from pathlib import Path
from typing import Literal, Self

from pydantic import Field, field_validator, model_validator

from .database import transaction
from .detail_fetcher import DetailFetcher, DetailLevel, encode_body
from .errors import ToolError, UnknownRequest
from .file_tracker import FileTracker
from .flows import (
    EndpointPage,
    Endpoints,
    Graph,
    RequestTrace,
    Timeline,
    TimelineResult,
    list_endpoints,
    timeline,
    trace_request,
)
from .indexer import Indexer
from .inspection import (
    Compare,
    Comparison,
    SchemaOptions,
    SchemaPage,
    compare_requests,
    get_body_schema,
)
from .query_engine import (
    Arguments,
    KeyType,
    Offset,
    PositiveID,
    QueryEngine,
    SearchFilters,
    SecretRef,
    StatsOptions,
    Term,
    reference_id,
)


class ServerOptions(Arguments):
    import_roots: tuple[Path, ...] | None = None
    secret_prefix_chars: int = Field(0, ge=0, le=4)
    max_file_size_mb: int = Field(1024, ge=1)
    calls_per_minute: int = Field(120, ge=1, le=10000)
    max_response_bytes: int = Field(1048576, ge=4096, le=16777216)

    @field_validator("import_roots")
    @classmethod
    def absolute_roots(cls, roots: tuple[Path, ...] | None) -> tuple[Path, ...] | None:
        if roots and any(not root.is_absolute() or ".." in root.parts for root in roots):
            raise ValueError("Import roots must be absolute paths without '..'")
        return roots


class SearchPage(Arguments):
    results: list[dict[str, str | int | None]]
    count: int
    total: int | None = None
    limit: int
    offset: int
    has_more: bool
    next_offset: int | None


class Statistics(Arguments):
    total_requests: int
    duration: dict[str, int | float | None] | None = None
    body_sizes: dict[str, int | float] | None = None
    time_range: dict[str, int | None] | None = None
    top_hosts: dict[str, int] | None = None
    by_method: dict[str, int] | None = None
    by_status: dict[str, int] | None = None
    by_content_category: dict[str, int] | None = None


class FileOptions(Arguments):
    sort_by: Literal["name", "date", "requests", "size"] = "date"
    offset: Offset = 0
    limit: int = Field(100, ge=1, le=500)


class FileInfo(Arguments):
    id: int
    filename: str
    file_size: int
    indexed_at: int
    last_modified: int
    request_count: int


class Files(Arguments):
    files: list[FileInfo]
    next_offset: int | None


class Keys(Arguments):
    key_type: KeyType
    limit: int = Field(100, ge=1, le=500)
    offset: Offset = 0


class Key(Arguments):
    name: str
    usage_count: int


class KeyPage(Arguments):
    keys: list[Key]
    next_offset: int | None


class Completion(Arguments):
    key_type: KeyType
    prefix: Term
    limit: int = Field(20, ge=1, le=100)


class Suggestions(Arguments):
    names: list[str]


class Import(Arguments):
    file_path: Term
    force_reindex: bool = False
    relocate_from: PositiveID | None = Field(
        None, description="Explicit file ID for a verified move. The old path must be missing."
    )

    @model_validator(mode="after")
    def check_relocation(self) -> Self:
        if self.force_reindex and self.relocate_from is not None:
            raise ToolError("Use either force_reindex or relocate_from.")
        return self


class ImportResult(Arguments):
    file_id: int
    indexed: bool
    requests_added: int
    reason: Literal["unchanged", "duplicate", "relocated"] | None = None


class Trace(Arguments):
    secret_ref: SecretRef
    file_id: PositiveID | None = None
    limit: int = Field(50, ge=1, le=500)
    offset: Offset = 0


class Occurrence(Arguments):
    request_id: int
    original_request_id: int
    file_id: int
    timestamp: int | None
    direction: Literal["request", "response"]
    field: str
    prefix: str | None = None


class TracePage(Arguments):
    secret_ref: str
    occurrences: list[Occurrence]
    next_offset: int | None


def trace_secret(db: sqlite3.Connection, args: Trace, config: ServerOptions) -> dict:
    ref = reference_id(args.secret_ref)
    params = [ref]
    condition = ""
    if args.file_id is not None:
        condition = " AND r.file_id=?"
        params.append(args.file_id)
    rows = db.execute(
        f"""SELECT s.request_id,r.original_request_id,r.file_id,s.timestamp,s.direction,s.field,s.prefix
            FROM secret_occurrences s JOIN requests r ON r.id=s.request_id
            WHERE s.secret_ref=?{condition}
            ORDER BY s.timestamp IS NULL,s.timestamp,s.request_id,s.id LIMIT ? OFFSET ?""",
        (*params, args.limit + 1, args.offset),
    )
    items = []
    for row in rows:
        item = dict(row)
        prefix = item.pop("prefix")
        if config.secret_prefix_chars and prefix:
            item["prefix"] = prefix[: config.secret_prefix_chars]
        items.append(item)
    return dict(
        secret_ref=ref,
        occurrences=items[: args.limit],
        next_offset=args.offset + args.limit if len(items) > args.limit else None,
    )


class Details(Arguments):
    request_id: PositiveID
    detail_level: Literal["metadata", "headers_only", "request_only", "response_only", "full"] = (
        "metadata"
    )
    body_format: Literal["none", "preview", "chunk"] = "chunk"
    max_body_size: int = Field(
        2000, ge=1, le=65536, description="Maximum masked bytes per direction in chunk mode."
    )
    body_offset: Offset = Field(0, description="Byte offset into each masked body in chunk mode.")
    include_headers: bool = True
    include_cookies: bool = True

    @model_validator(mode="after")
    def check_chunk(self) -> Self:
        if (self.body_offset or "max_body_size" in self.model_fields_set) and (
            self.body_format != "chunk" or self.detail_level in {"metadata", "headers_only"}
        ):
            raise ToolError("Body offsets and sizes require a body direction and chunk mode")
        return self


class BodyChunk(Arguments):
    encoding: Literal["utf-8", "base64"]
    data: str
    offset: int
    next_offset: int | None


class Side(Arguments):
    body_size: int
    display_size: int | None = None
    headers: list[dict[str, str]] | None = None
    cookies: list[dict[str, str | bool | None]] | None = None
    body_preview: str | None = None
    body: BodyChunk | None = None


class RequestDetails(Arguments):
    id: int
    file_id: int
    original_request_id: int
    connection_id: int | None
    method: str | None
    url: str | None
    host: str | None
    path: str | None
    port: int | None
    status_code: int | None
    req_timestamp: int | None
    resp_timestamp: int | None
    duration_ms: int | None
    req_content_type: str | None
    resp_content_type: str | None
    resp_content_category: str
    req_body_size: int
    resp_body_size: int
    req_stored_encoding: str | None
    resp_stored_encoding: str | None
    request: Side | None = None
    response: Side | None = None


def get_details(db: sqlite3.Connection, args: Details) -> dict:
    data = DetailFetcher(db, protected=True).get_request_details(
        args.request_id,
        DetailLevel(args.detail_level),
        body_limit=args.max_body_size if args.body_format == "chunk" else 0,
        body_offset=args.body_offset,
        include_preview=args.body_format == "preview",
        include_headers=args.include_headers,
        include_cookies=args.include_cookies,
    )
    if data is None:
        raise UnknownRequest()
    for name in ("request", "response"):
        side = data.get(name)
        if side and "body" in side:
            raw = side["body"]
            end = args.body_offset + len(raw)
            side["body"] = dict(
                **encode_body(raw, None),
                offset=args.body_offset,
                next_offset=end if end < side["display_size"] else None,
            )
    return data


_ANALYSIS_HANDLERS = {
    RequestTrace: trace_request,
    Timeline: timeline,
    Endpoints: list_endpoints,
    Compare: compare_requests,
    SchemaOptions: get_body_schema,
}


def execute(db: sqlite3.Connection, args: Arguments, config: ServerOptions) -> dict:
    if handler := _ANALYSIS_HANDLERS.get(type(args)):
        # Keep every component of a graph, diff or page in one read snapshot.
        with transaction(db):
            return handler(db, args)
    query = QueryEngine(db, protected=True)
    match args:
        case SearchFilters():
            return query.page(args)
        case Trace():
            return trace_secret(db, args, config)
        case Details():
            return get_details(db, args)
        case StatsOptions():
            return query.get_stats(args)
        case FileOptions():
            files = FileTracker(db).list_files(
                sort_by=args.sort_by, limit=args.limit + 1, offset=args.offset
            )
            for file in files:
                del file["file_path"], file["file_hash"]
                if not re.fullmatch(
                    r"[0-9]{4}_[0-9]{2}_[0-9]{2}__[0-9]{2}_[0-9]{2}_[0-9]{2}", file["filename"]
                ):
                    file["filename"] = f"session-{file['id']}"
            return dict(
                files=files[: args.limit],
                next_offset=args.offset + args.limit if len(files) > args.limit else None,
            )
        case Keys():
            rows = query.get_available_keys(args.key_type, offset=args.offset, limit=args.limit + 1)
            return dict(
                keys=rows[: args.limit],
                next_offset=args.offset + args.limit if len(rows) > args.limit else None,
            )
        case Completion():
            rows = query.get_available_keys(args.key_type, prefix=args.prefix, limit=args.limit)
            return dict(names=[r["name"] for r in rows])
        case Import():
            return Indexer(db).index_file(
                Path(args.file_path),
                args.force_reindex,
                relocate_from=args.relocate_from,
                max_bytes=config.max_file_size_mb * 1024**2,
                import_roots=config.import_roots or (),
            )
        case _:
            raise TypeError("Unsupported tool arguments")


# A single registry supplies the SDK descriptors and both validators.
TOOLS = {
    "trace_request": (
        RequestTrace,
        Graph,
        "Follow candidate links from earlier responses to later requests sharing masked references. Bounded by depth and fan-out. Matches do not prove causation.",
    ),
    "get_timeline": (
        Timeline,
        TimelineResult,
        "List timed exchanges around a request, ordered by first send or response fallback. Defaults to the same capture. Offsets are milliseconds.",
    ),
    "list_endpoints": (
        Endpoints,
        EndpointPage,
        "Group by host, port, method and masked path template. Includes observed auth signals and error fraction among answered requests. Templates may merge routes.",
    ),
    "compare_requests": (
        Compare,
        Comparison,
        "Compare masked request/response fields, observed JSON structures and timings against the first request. Hidden header values can differ even when their displayed masks are identical.",
    ),
    "get_body_schema": (
        SchemaOptions,
        SchemaPage,
        "Inspect JSON paths and original types without values. Supply request_id or request_ids. Optional means absent from some observed objects or JSON bodies.",
    ),
    "search_requests": (
        SearchFilters,
        SearchPage,
        "Search masked metadata, previews, observed JSON paths and exact secret references. Use file_ids to scope connection_id.",
    ),
    "get_request_details": (
        Details,
        RequestDetails,
        "Read masked headers and bodies. Use next_offset for masked chunks. Unknown formats are withheld. Follow [secret:...] with trace_secret.",
    ),
    "trace_secret": (
        Trace,
        TracePage,
        "Follow a [secret:...] reference across indexed requests and responses. Pass the marker or its 32 hex digits. Earliest observation does not prove origin. Untimed occurrences come last.",
    ),
    "get_stats": (
        StatsOptions,
        Statistics,
        "Count requests, optionally by file. Compact skips all breakdowns and aggregates.",
    ),
    "list_files": (FileOptions, Files, "List indexed sessions with request counts and file IDs."),
    "get_available_keys": (Keys, KeyPage, "List header or cookie names by frequency."),
    "autocomplete_key": (
        Completion,
        Suggestions,
        "Complete a literal header or cookie name prefix.",
    ),
    "index_file": (
        Import,
        ImportResult,
        "Index an absolute session path under an allowed import directory. Symlinks are refused. Duplicates return the existing file ID. Use relocate_from for a confirmed move. Reindexing replaces request IDs.",
    ),
}
