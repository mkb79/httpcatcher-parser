"""Structural summaries and differences using only MCP-visible fields."""

import sqlite3
from collections import defaultdict
from typing import Literal, Self

from pydantic import Field, model_validator

from .detail_fetcher import DetailFetcher
from .errors import ToolError, UnknownRequest
from .query_engine import Arguments, Offset, PositiveID

Direction = Literal["request", "response"]


class SchemaOptions(Arguments):
    request_id: PositiveID | None = None
    request_ids: list[PositiveID] | None = Field(None, min_length=1, max_length=10)
    direction: Literal["request", "response", "both"] = "both"
    limit: int = Field(100, ge=1, le=500)
    offset: Offset = 0

    @model_validator(mode="after")
    def check_selection(self) -> Self:
        if (self.request_id is None) == (self.request_ids is None):
            raise ToolError("Provide either request_id or request_ids")
        if self.request_ids and len(self.request_ids) != len(set(self.request_ids)):
            raise ToolError("Duplicate request IDs")
        return self


class BodyState(Arguments):
    request_id: int
    direction: Direction
    state: Literal["empty", "json", "not_json", "encoded", "too_large", "unavailable"]


class SchemaField(Arguments):
    direction: Direction
    path: str
    types: list[str]
    occurrences: int
    bodies: int
    optional: bool
    protected: bool


class SchemaPage(Arguments):
    bodies: list[BodyState]
    fields: list[SchemaField]
    next_offset: int | None


def get_body_schema(db: sqlite3.Connection, args: SchemaOptions) -> dict:
    ids = args.request_ids or [args.request_id]
    sides = ["request", "response"] if args.direction == "both" else [args.direction]
    states = []
    json_counts = defaultdict(int)
    for request_id in ids:
        row = db.execute(
            "SELECT request_shape,response_shape FROM request_analysis WHERE request_id=?",
            (request_id,),
        ).fetchone()
        if row is None:
            raise UnknownRequest()
        for side in sides:
            state = row[f"{side}_shape"]
            states.append(dict(request_id=request_id, direction=side, state=state))
            if state == "json":
                json_counts[side] += 1
    fields = []
    rows = db.execute(
        f"""SELECT f.side,p.path,group_concat(f.types),sum(f.occurrences),count(*),
                   max(f.optional),max(f.protected)
            FROM json_fields f JOIN json_paths p ON f.path_id=p.id
            WHERE f.request_id IN ({",".join("?" for _ in ids)}) AND f.side IN ({",".join("?" for _ in sides)})
            GROUP BY f.side,p.path ORDER BY f.side,p.path LIMIT ? OFFSET ?""",
        (*ids, *sides, args.limit + 1, args.offset),
    )
    for side, path, types, hits, bodies, optional, protected in rows:
        fields.append(
            dict(
                direction=side,
                path=path,
                types=sorted(set(types.split(","))),
                occurrences=hits,
                bodies=bodies,
                optional=bool(optional or bodies < json_counts[side]),
                protected=bool(protected),
            )
        )
    return dict(
        bodies=states,
        fields=fields[: args.limit],
        next_offset=args.offset + args.limit if len(fields) > args.limit else None,
    )


class Compare(Arguments):
    request_ids: list[PositiveID] = Field(
        min_length=2, max_length=10, description="Compare each subsequent ID with the first."
    )
    ignore_volatile: bool = True
    limit: int = Field(100, ge=1, le=500)
    offset: Offset = 0

    @model_validator(mode="after")
    def distinct_ids(self) -> Self:
        if len(set(self.request_ids)) != len(self.request_ids):
            raise ToolError("Duplicate request IDs")
        return self


class Change(Arguments):
    request_id: int
    field: str
    change: Literal["added", "removed", "changed"]
    before: str | int | None
    after: str | int | None


class Comparison(Arguments):
    baseline_id: int
    changes: list[Change]
    total: int
    next_offset: int | None


_VOLATILE = {
    "date",
    "age",
    "x-request-id",
    "x-correlation-id",
    "server-timing",
    "traceparent",
    "tracestate",
}


def _snapshot(db: sqlite3.Connection, request_id: int, ignore_volatile: bool) -> tuple[dict, dict]:
    row = db.execute(
        """SELECT method, url, host, port, status_code, duration_ms, req_body_size,resp_body_size,
                  req_content_type,resp_content_type,request_shape,response_shape
           FROM mcp_requests r JOIN request_analysis a ON r.id=a.request_id WHERE r.id=?""",
        (request_id,),
    ).fetchone()
    if row is None:
        raise UnknownRequest()
    snapshot = dict(row)
    # Position is local to each name, so reordering unrelated headers is immaterial.
    values = defaultdict(list)
    fetcher = DetailFetcher(db, protected=True)
    tags = {}
    for side in ("request", "response"):
        for name, value, tag in db.execute(
            f"""SELECT lower(k.public_name),h.masked_value,h.comparison_tag
                FROM {side}_headers h JOIN header_keys k ON k.id=h.key_id
                WHERE h.request_id=? ORDER BY h.position""",
            (request_id,),
        ):
            if ignore_volatile and name in _VOLATILE:
                continue
            field = f"{side}.header.{name}"
            values[field].append(value)
            if tag is not None:
                index = len(values[field])
                tags[field if index == 1 else f"{field}#{index}"] = tag
        for pair in fetcher.fields(request_id, side, "cookie"):
            value = pair["value"]
            if pair.get("secure"):
                value += "; Secure"
            if pair.get("http_only"):
                value += "; HttpOnly"
            values[f"{side}.cookie.{pair['name']}"].append(value)
    for side, field, ref in db.execute(
        """SELECT direction,field,secret_ref FROM secret_occurrences
           WHERE request_id=? AND (field='body' OR field GLOB 'body.*' OR field GLOB 'body[[]*')
           ORDER BY id""",
        (request_id,),
    ):
        values[f"{side}.{field}"].append(f"[secret:{ref}]")
    for field, items in values.items():
        for i, value in enumerate(items):
            snapshot[field if i == 0 else f"{field}#{i + 1}"] = value
    for side, path, types, optional in db.execute(
        """SELECT f.side,p.path,f.types,f.optional FROM json_fields f
           JOIN json_paths p ON f.path_id=p.id WHERE f.request_id=?""",
        (request_id,),
    ):
        snapshot[f"{side}.schema.{path}"] = types + (" (optional)" if optional else "")
    return snapshot, tags


def compare_requests(db: sqlite3.Connection, args: Compare) -> dict:
    first, *others = args.request_ids
    baseline, base_tags = _snapshot(db, first, args.ignore_volatile)
    changes = []
    count = 0
    for request_id in others:
        current, current_tags = _snapshot(db, request_id, args.ignore_volatile)
        for key in sorted(baseline.keys() | current.keys()):
            if key not in baseline:
                change = "added"
            elif key not in current:
                change = "removed"
            elif baseline[key] != current[key] or base_tags.get(key) != current_tags.get(key):
                change = "changed"
            else:
                continue
            if args.offset <= count < args.offset + args.limit:
                changes.append(
                    dict(
                        request_id=request_id,
                        field=key,
                        change=change,
                        before=baseline.get(key),
                        after=current.get(key),
                    )
                )
            count += 1
    return dict(
        baseline_id=first,
        changes=changes,
        total=count,
        next_offset=args.offset + args.limit if count > args.offset + args.limit else None,
    )
