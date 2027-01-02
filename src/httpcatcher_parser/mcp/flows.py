"""Read-only views of observed exchange order and masked reference reuse."""

import sqlite3
from collections import deque
from typing import Literal

from pydantic import Field

from .errors import ToolError, UnknownRequest
from .query_engine import Arguments, Offset, PositiveID, Term


class ExchangeSummary(Arguments):
    request_id: int
    file_id: int
    connection_id: int | None
    method: str | None
    host: str | None
    endpoint: str | None
    status_code: int | None
    req_timestamp: int | None
    resp_timestamp: int | None
    duration_ms: int | None


_SUMMARY = """
SELECT r.id AS request_id,r.file_id,r.connection_id,r.method,r.host,a.endpoint,
       r.status_code,r.req_timestamp,r.resp_timestamp,r.duration_ms
FROM mcp_requests r JOIN request_analysis a ON a.request_id=r.id
"""


def _summary(db: sqlite3.Connection, request_id: int) -> dict:
    row = db.execute(_SUMMARY + " WHERE r.id=?", (request_id,)).fetchone()
    if row is None:
        raise UnknownRequest()
    return dict(row)


class Timeline(Arguments):
    request_id: PositiveID
    before: int = Field(10, ge=0, le=100)
    after: int = Field(10, ge=0, le=100)
    same_session: bool = True


class TimelineEntry(ExchangeSummary):
    offset_ms: int


class TimelineResult(Arguments):
    request_id: int
    events: list[TimelineEntry]
    has_more_before: bool
    has_more_after: bool


def _time(row: dict) -> int:
    stamp = row["req_timestamp"]
    if stamp is None:
        stamp = row["resp_timestamp"]
    if stamp is None:
        raise ToolError("No recorded timestamp")
    return stamp


def timeline(db: sqlite3.Connection, args: Timeline) -> dict:
    anchor = _summary(db, args.request_id)
    stamp = _time(anchor)

    def neighbors(before: bool, limit: int) -> tuple[list[dict], bool]:
        op, order = ("<", "DESC") if before else (">", "ASC")
        clock = "coalesce(r.req_timestamp,r.resp_timestamp)"
        # A scalar bound lets SQLite seek on the expression index. The pair
        # comparison then orders equal timestamps deterministically by ID.
        query = _SUMMARY + f" WHERE {clock} {op}= ? AND ({clock},r.id) {op} (?,?)"
        params = [stamp, stamp, args.request_id]
        if args.same_session:
            query += " AND r.file_id=?"
            params.append(anchor["file_id"])
        query += f" ORDER BY {clock} {order},r.id {order} LIMIT ?"
        rows = [dict(row) for row in db.execute(query, (*params, limit + 1))]
        return rows[:limit], len(rows) > limit

    earlier, more_before = neighbors(True, args.before)
    later, more_after = neighbors(False, args.after)
    events = [*reversed(earlier), anchor, *later]
    return dict(
        request_id=args.request_id,
        events=[dict(row, offset_ms=_time(row) - stamp) for row in events],
        has_more_before=more_before,
        has_more_after=more_after,
    )


class Endpoints(Arguments):
    file_id: PositiveID | None = None
    host: Term | None = Field(None, description="Exact host, case insensitive.")
    method: Term | None = None
    limit: int = Field(50, ge=1, le=500)
    offset: Offset = 0


class Endpoint(Arguments):
    host: str | None
    port: int | None
    method: str | None
    endpoint: str
    requests: int
    auth_signals: list[str]
    with_auth: int
    with_cookies: int
    unanswered: int
    errors: int
    error_rate: float | None
    avg_duration_ms: float | None
    example_request_id: int


class EndpointPage(Arguments):
    endpoints: list[Endpoint]
    next_offset: int | None


def list_endpoints(db: sqlite3.Connection, args: Endpoints) -> dict:
    filters = ["a.endpoint IS NOT NULL"]
    values = []
    for condition, value in (
        ("r.file_id=?", args.file_id),
        ("r.host=? COLLATE NOCASE", args.host),
        ("r.method=?", args.method.upper() if args.method else None),
    ):
        if value is not None:
            filters.append(condition)
            values.append(value)
    query = f"""
        SELECT lower(r.host) AS host,r.port,r.method,a.endpoint,count(*) AS requests,
               group_concat(distinct a.auth) AS auth_signals,sum(a.auth!='') AS with_auth,
               sum(a.has_cookies) AS with_cookies,sum(r.status_code IS NULL) AS unanswered,
               count(*) FILTER(WHERE r.status_code BETWEEN 400 AND 599) AS errors,
               avg(r.duration_ms) AS avg_duration_ms,min(r.id) AS example_request_id
        FROM mcp_requests r JOIN request_analysis a ON a.request_id=r.id
        WHERE {" AND ".join(filters)}
        GROUP BY lower(r.host),r.port,r.method,a.endpoint
        ORDER BY requests DESC,lower(r.host),r.port,r.method,a.endpoint LIMIT ? OFFSET ?
    """
    rows = []
    for row in db.execute(query, (*values, args.limit + 1, args.offset)):
        answered = row["requests"] - row["unanswered"]
        signals = sorted(set(row["auth_signals"].split(",")) - {""})
        rows.append(
            dict(
                row, auth_signals=signals, error_rate=row["errors"] / answered if answered else None
            )
        )
    return dict(
        endpoints=rows[: args.limit],
        next_offset=args.offset + args.limit if len(rows) > args.limit else None,
    )


class RequestTrace(Arguments):
    request_id: PositiveID
    direction: Literal["upstream", "downstream", "both"] = "both"
    max_depth: int = Field(2, ge=1, le=5)
    same_session: bool = True
    limit: int = Field(50, ge=1, le=200, description="Total number of candidate links to return.")


class Link(Arguments):
    source_request_id: int
    target_request_id: int
    response_field: str
    request_field: str
    secret_ref: str
    elapsed_ms: int
    depth: int


class Graph(Arguments):
    request_id: int
    requests: list[ExchangeSummary]
    links: list[Link]
    truncated: bool
    untimed_fields: bool


# Limit fan-out even when values occur in thousands of unrelated exchanges.
_MAX_FIELDS = 32
_MAX_MATCHES = 16
_MAX_LOOKUPS = 512


def trace_request(db: sqlite3.Connection, args: RequestTrace) -> dict:
    root = _summary(db, args.request_id)
    nodes = {args.request_id: root}
    links = []
    seen = set()
    queue = deque(
        (args.request_id, upstream, 0)
        for upstream in (True, False)
        if args.direction == "both" or (args.direction == "upstream") == upstream
    )
    visited = {(n, up) for n, up, _ in queue}
    truncated = untimed = False
    lookups = 0
    while queue:
        request_id, up, depth = queue.popleft()
        here, other = ("request", "response") if up else ("response", "request")
        fields = db.execute(
            """SELECT secret_ref,field,timestamp FROM secret_occurrences
               WHERE request_id=? AND direction=?
               ORDER BY CASE WHEN field LIKE 'cookie.%' OR field LIKE 'header.authorization'
                             THEN 0 WHEN field LIKE 'url.path%' THEN 2 ELSE 1 END,id LIMIT ?""",
            (request_id, here, _MAX_FIELDS + 1),
        )
        for i, (ref, field, stamp) in enumerate(fields):
            if i >= _MAX_FIELDS or lookups >= _MAX_LOOKUPS:
                truncated = True
                break
            if stamp is None:
                untimed = True
                continue
            lookups += 1
            cmp, order = ("<", "DESC") if up else (">", "ASC")
            sql = f"""SELECT s.request_id,s.field,s.timestamp FROM secret_occurrences s
                     JOIN requests r ON r.id=s.request_id
                     WHERE s.secret_ref=? AND s.direction=? AND s.timestamp {cmp} ?
                     AND s.request_id!=?"""
            params = [ref, other, stamp, request_id]
            if args.same_session:
                sql += " AND r.file_id=?"
                params.append(root["file_id"])
            sql += f" ORDER BY s.timestamp {order},s.request_id {order},s.id {order} LIMIT ?"
            for j, (peer, peer_field, when) in enumerate(
                db.execute(sql, (*params, _MAX_MATCHES + 1))
            ):
                if j >= _MAX_MATCHES:
                    truncated = True
                    break
                source, target = (peer, request_id) if up else (request_id, peer)
                sent, received = (field, peer_field) if up else (peer_field, field)
                key = (source, target, ref, sent, received)
                if key in seen:
                    continue
                if len(links) >= args.limit:
                    return dict(
                        request_id=args.request_id,
                        requests=list(nodes.values()),
                        links=links,
                        truncated=True,
                        untimed_fields=untimed,
                    )
                seen.add(key)
                if peer not in nodes:
                    nodes[peer] = _summary(db, peer)
                links.append(
                    dict(
                        source_request_id=source,
                        target_request_id=target,
                        request_field=sent,
                        response_field=received,
                        secret_ref=ref,
                        elapsed_ms=abs(when - stamp),
                        depth=depth + 1,
                    )
                )
                if depth + 1 < args.max_depth and (peer, up) not in visited:
                    queue.append((peer, up, depth + 1))
                    visited.add((peer, up))
    return dict(
        request_id=args.request_id,
        requests=list(nodes.values()),
        links=links,
        truncated=truncated,
        untimed_fields=untimed,
    )
