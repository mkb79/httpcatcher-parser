"""Measure warm read-only queries without printing any captured content."""

import argparse
import sqlite3
from collections.abc import Callable
from functools import partial
from pathlib import Path
from statistics import median
from time import perf_counter_ns

from httpcatcher_parser.mcp.database import open_database
from httpcatcher_parser.mcp.detail_fetcher import DetailFetcher, DetailLevel
from httpcatcher_parser.mcp.query_engine import PairFilter, QueryEngine, SearchFilters, StatsOptions
from httpcatcher_parser.mcp.tools import TOOLS, ServerOptions, Trace, execute, trace_secret


def measure(action: Callable, repeats: int) -> float:
    action()
    samples = []
    for _ in range(repeats):
        start = perf_counter_ns()
        action()
        samples.append(perf_counter_ns() - start)
    return median(samples) / 1e6


def benchmark(db: sqlite3.Connection, repeats: int) -> None:
    engine = QueryEngine(db)
    largest = db.execute(
        "SELECT file_id FROM requests GROUP BY file_id ORDER BY count(*) DESC, file_id LIMIT 1"
    ).fetchone()
    if largest is None:
        raise ValueError("The index has no requests")
    cases = {
        "Unfiltered": {},
        "Status 200": {"status_codes": [200]},
        "Largest session": {"file_ids": [largest[0]]},
        "Duration": {"sort_by": "duration_ms"},
        "Missing host": {"host": "not-present.invalid"},
        "Response header": {
            "headers": [PairFilter(key="Content-Type", value="json", request=False)]
        },
        "Method POST": {"method": "POST"},
        "Body preview miss": {"body_search": "zzzznonexistentterm"},
    }
    print(f"SQLite {sqlite3.sqlite_version}, warm medians over {repeats} runs (ms)")
    print(f"{'Filter':<22} {'10 rows':>10} {'Count':>10} {'Page + total':>14}")
    for label, kwargs in cases.items():
        filters = SearchFilters(fields="full", limit=10, include_total=True, **kwargs)
        page = measure(partial(engine.search_requests, filters), repeats)
        count = measure(partial(engine.count_requests, filters), repeats)
        combined = measure(partial(engine.page, filters), repeats)
        print(f"{label:<22} {page:10.3f} {count:10.3f} {combined:14.3f}")
    for compact in (True, False):
        stats = partial(engine.get_stats, StatsOptions(compact=compact))
        print(f"Statistics ({compact=}): {measure(stats, repeats):.3f}")
    row = db.execute(
        "SELECT id,resp_body_size FROM requests WHERE resp_body_size>0 ORDER BY resp_body_size DESC LIMIT 1"
    ).fetchone()
    if row:
        detail = partial(
            DetailFetcher(db).get_request_details,
            row[0],
            DetailLevel.RESPONSE_ONLY,
            body_limit=2000,
            include_preview=False,
            include_headers=False,
            include_cookies=False,
        )
        print(f"Largest response, first 2000 bytes: {measure(detail, repeats):.3f}")
        tail = partial(detail, body_offset=max(0, row[1] - 2000))
        print(f"Largest response, last 2000 bytes: {measure(tail, repeats):.3f}")
    protected = QueryEngine(db, protected=True)
    for label, params in (
        ("minimal", {}),
        ("preview miss", {"body_search": "zzzznonexistentterm"}),
    ):
        page = partial(protected.page, SearchFilters(**params))
        print(f"Masked {label}: {measure(page, repeats):.3f}")
    for label, params in (
        ("GET", {"method": "GET"}),
        ("POST", {"method": "POST"}),
        ("HEAD", {"method": "HEAD"}),
        ("host miss", {"host": "not-present.invalid"}),
    ):
        query = SearchFilters(**params)
        for operation, func in (
            ("page", protected.search_requests),
            ("count", protected.count_requests),
        ):
            print(f"Masked {label} {operation}: {measure(partial(func, query), repeats):.3f}")
    for kind in ("header", "cookie"):
        print(
            f"Masked {kind} keys: {measure(partial(protected.get_available_keys, kind), repeats):.3f}"
        )
    row = db.execute("""SELECT secret_ref FROM secret_occurrences
                      GROUP BY secret_ref HAVING count(*)>=2 LIMIT 1""").fetchone()
    if row:
        trace = partial(trace_secret, db, Trace(secret_ref=row[0]), ServerOptions())
        print(f"Reference with repeated observations: {measure(trace, repeats):.3f}")

    for name, params in analysis_cases(db):
        inputs = TOOLS[name][0].model_validate(params)
        action = partial(execute, db, inputs, ServerOptions())
        label = name if name != "search_requests" else "search by " + next(iter(params))
        print(f"{label}: {measure(action, repeats):.3f}")


def analysis_cases(db: sqlite3.Connection):
    """Choose local samples without including any identifiers in benchmark output."""
    yield "list_endpoints", {}
    timed = db.execute("""SELECT id FROM requests WHERE req_timestamp IS NOT NULL
                         ORDER BY id LIMIT 2""").fetchall()
    if timed:
        yield "get_timeline", dict(request_id=timed[0][0])
    if len(timed) == 2:
        yield "compare_requests", dict(request_ids=[x[0] for x in timed])
    shape = db.execute("""SELECT request_id FROM json_fields GROUP BY request_id
                        HAVING count(*)>=10 ORDER BY request_id LIMIT 1""").fetchone()
    if shape:
        yield "get_body_schema", dict(request_id=shape[0])
        yield "search_requests", dict(json_path="$", include_total=True)
    yield "search_requests", dict(has_auth=True, has_cookies=True)
    signal = db.execute("""SELECT s.request_id,s.secret_ref
      FROM secret_occurrences s JOIN requests r ON s.request_id=r.id
      WHERE s.direction='request' AND s.field GLOB 'cookie.*' AND EXISTS (
        SELECT 1 FROM secret_occurrences prior JOIN requests p ON prior.request_id=p.id
        WHERE prior.secret_ref=s.secret_ref AND prior.direction='response'
        AND prior.timestamp<s.timestamp AND p.file_id=r.file_id AND p.id!=r.id)
      ORDER BY s.id LIMIT 1""").fetchone()
    if signal:
        yield "trace_request", dict(request_id=signal[0], direction="upstream", max_depth=2)
        yield "search_requests", dict(secret_ref=signal[1])


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path)
    parser.add_argument("--repeats", type=int, default=5)
    args = parser.parse_args()
    if args.repeats < 1:
        parser.error("--repeats must be positive")
    with open_database(args.database, readonly=True) as db:
        benchmark(db, args.repeats)


if __name__ == "__main__":
    main()
