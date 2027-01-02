"""Management commands for the shared SQLite index."""

import argparse
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from threading import Lock

from pydantic import ValidationError
from tqdm import tqdm

from ..privacy import REDACTED, redact_fields, redact_url
from .database import database_stats, open_database, transaction
from .detail_fetcher import DetailFetcher, DetailLevel, encode_body
from .file_tracker import FileTracker, compute_file_hash
from .imports import import_file, rebuild, remove_managed_file
from .indexer import Indexer
from .query_engine import PairFilter, QueryEngine, SearchFilters, StatsOptions
from .tools import ServerOptions

DEFAULT_DATA_DIR = Path.home() / ".http_catcher"


def _print(data) -> None:
    print(json.dumps(data, indent=2, ensure_ascii=False))


def _batch(db_path: Path, paths: list[Path], sessions: Path, args: argparse.Namespace) -> None:
    reindex = args.files_command == "reindex"
    # Allow parsing and copies to overlap without starting SQLite's busy
    # timeout while a sibling worker still owns the single writer slot.
    writer = Lock()

    def process(path):
        with open_database(db_path) as db:
            if reindex:
                return Indexer(db, writer=writer).index_file(
                    path, force_reindex=True, reject_duplicate=True
                )
            return import_file(
                db, path, sessions / path.name, move=args.move, link=args.link, writer=writer
            )

    failures = 0
    count = 0
    with ThreadPoolExecutor(max_workers=4) as executor:
        futures = {executor.submit(process, p): p for p in paths}
        label = "Reindexing files" if reindex else "Processing files"
        for future in tqdm(as_completed(futures), total=len(paths), desc=label, unit="file"):
            path = futures[future]
            try:
                result = future.result()
            except (OSError, ValueError, sqlite3.Error) as error:
                failures += 1
                tqdm.write(f"[failed] {path.name}: {error}")
            else:
                count += result["requests_added"]
                tqdm.write(f"[ok] {path.name}: {result['requests_added']} requests")
    print(f"Success: {len(paths) - failures}  Failed: {failures}  Total requests: {count:,}")
    if failures:
        raise SystemExit(1)


def _files(db: sqlite3.Connection, path: Path, sessions: Path, args: argparse.Namespace) -> None:
    tracker = FileTracker(db)
    match args.files_command:
        case "list":
            files = tracker.list_files(sort_by=args.sort)
            if args.format == "json":
                _print(files)
                return
            print(f"{'ID':>6} {'Requests':>10} {'Size (MiB)':>12} Filename")
            for f in files:
                print(
                    f"{f['id']:>6} {f['request_count']:>10} {f['file_size'] / 2**20:>12.2f} {f['filename']}"
                )
        case "add":
            name = args.name if args.name is not None else args.path.name
            if not name or Path(name).name != name or name in (".", ".."):
                raise ValueError("Expected a filename without directory components")
            _print(import_file(db, args.path, sessions / name, move=args.move, link=args.link))
        case "add-dir":
            if not args.directory.is_dir():
                raise ValueError("Expected a directory")
            scan = args.directory.rglob if args.recursive else args.directory.glob
            paths = sorted(p for p in scan(args.pattern) if p.is_file())
            _batch(path, paths, sessions, args)
        case "reindex":
            if args.all == bool(args.identifier):
                raise ValueError("Specify one file or --all")
            files = tracker.list_files() if args.all else [tracker.require_file(args.identifier)]
            _batch(path, [Path(f["file_path"]) for f in files], sessions, args)
        case "relocate":
            _print(Indexer(db).index_file(args.path, relocate_from=args.file_id))
        case "remove":
            if args.delete_file:
                count = remove_managed_file(db, args.identifier)
            else:
                count = tracker.remove_file(tracker.require_file(args.identifier)["id"])
            print(f"Removed {count} requests")
        case "info":
            file = tracker.require_file(args.identifier)
            _print(
                dict(file=file, stats=QueryEngine(db).get_stats(StatsOptions(file_id=file["id"])))
            )
        case "check":
            failed = False
            issues = 0
            for file in tracker.list_files():
                source = Path(file["file_path"])
                try:
                    if not source.exists():
                        issues += 1
                        print(f"Missing: {source}")
                        if args.fix:
                            tracker.remove_file(file["id"])
                    elif compute_file_hash(source) != file["file_hash"]:
                        issues += 1
                        print(f"Modified: {source}")
                        if args.fix:
                            Indexer(db).index_file(source, reject_duplicate=True)
                except (OSError, ValueError, sqlite3.Error) as error:
                    failed = True
                    print(f"{source}: {error}")
            if failed:
                raise SystemExit(1)
            print(f"Issues found: {issues}")


def _pair(text: str) -> PairFilter:
    key, separator, value = text.partition(":")
    if not separator:
        raise ValueError("Expected a key:value filter")
    return PairFilter(key=key or None, value=value or None)


def _redact_metadata(data: dict) -> None:
    if data["url"]:
        data["url"] = redact_url(data["url"])
    if data["path"]:
        data["path"] = "/"
    for key in (
        "req_content_type",
        "resp_content_type",
        "req_stored_encoding",
        "resp_stored_encoding",
    ):
        if data[key]:
            data[key] = REDACTED


def _search(db: sqlite3.Connection, args: argparse.Namespace) -> None:
    tracker = FileTracker(db)
    filters = SearchFilters(
        method=args.method,
        url=args.url,
        host=args.host,
        path=args.path,
        limit=args.limit,
        offset=args.offset,
        sort_desc=not args.asc,
        body_search=args.body,
        fields="full",
        sort_by={"time": "req_timestamp", "duration": "duration_ms", "status": "status_code"}[
            args.sort
        ],
        status_codes=[args.status] if args.status is not None else None,
        status_min=args.status_min,
        status_max=args.status_max,
        headers=[_pair(text) for text in args.header or []],
        cookies=[_pair(text) for text in args.cookie or []],
        file_ids=[tracker.require_file(f)["id"] for f in args.file] if args.file else None,
        include_total=True,
    )
    page = QueryEngine(db).page(filters)
    if args.redact:
        for row in page["results"]:
            _redact_metadata(row)
    if args.format == "json":
        _print(page)
        return
    for row in page["results"]:
        print(
            f"{row['id']:>8} {row['method'] or '-':<8} {row['status_code'] or '-'} {row['url'] or '-'}"
        )
    print(f"Showing {page['count']} of {page['total']} requests")


def _details(db: sqlite3.Connection, args: argparse.Namespace) -> None:
    level = {
        "full": DetailLevel.FULL,
        "headers": DetailLevel.HEADERS_ONLY,
        "request": DetailLevel.REQUEST_ONLY,
        "response": DetailLevel.RESPONSE_ONLY,
        "metadata": DetailLevel.METADATA,
    }[args.level]
    limit = None if args.full_body else 1000
    data = DetailFetcher(db).get_request_details(
        args.request_id, level, body_limit=0 if args.redact else limit, include_preview=False
    )
    if data is None:
        raise ValueError(f"Unknown request ID {args.request_id}")
    if args.redact:
        _redact_metadata(data)
        for name in ("request", "response"):
            if name in data:
                redact_fields(data[name])
    for name, prefix in (("request", "req"), ("response", "resp")):
        if (side := data.get(name)) and "body" in side:
            raw = side["body"]
            body = encode_body(raw, data[f"{prefix}_stored_encoding"])
            side["body"] = dict(**body, truncated=len(raw) < side["body_size"])
            if args.format == "pretty" and args.pretty_json and body["encoding"] == "utf-8":
                try:
                    side["body"]["data"] = json.loads(body["data"])
                except json.JSONDecodeError:
                    pass
    if args.format == "json":
        _print(data)
        return
    for name in ("request", "response"):
        if (side := data.pop(name, None)) is not None:
            print(name.upper())
            for entry in side["headers"]:
                print(f"{entry['name']}: {entry['value']}")
            _print({k: v for k, v in side.items() if k != "headers"})
    _print(data)


def run(args: argparse.Namespace) -> None:
    root = args.data_dir.absolute()
    path = root / "index.db"
    sessions = root / "sessions"
    if args.command == "server":
        from .server import main

        try:
            options = (
                ServerOptions.model_validate_json(args.config.read_bytes())
                if args.config
                else ServerOptions()
            )
        except ValidationError as error:
            issue = error.errors(include_input=False, include_url=False)[0]
            raise ValueError(f"Invalid server configuration ({issue['type']})") from None
        main(args.db_path or path, options, args.log_level)
        return
    if args.command == "init":
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        sessions.mkdir(mode=0o700, exist_ok=True)
        with open_database(path, create=True):
            print(f"Index ready: {path}")
        return
    if args.command == "db" and args.db_command == "rebuild":
        count = rebuild(sessions, args.output, pattern=args.pattern)
        print(f"Built {args.output} from {count} files")
        return
    with open_database(path) as db:
        match args.command:
            case "db":
                match args.db_command:
                    case "status":
                        _print(database_stats(db))
                    case "stats":
                        _print(
                            dict(
                                **database_stats(db),
                                bytes=path.stat().st_size,
                                statistics=QueryEngine(db).get_stats(StatsOptions()),
                            )
                        )
                    case "vacuum":
                        db.execute("VACUUM")
                        db.execute("PRAGMA optimize=0x10002")
                    case "reset":
                        if args.confirm or input("Clear all indexed data? [y/N] ").lower() == "y":
                            with transaction(db, write=True):
                                for table in (
                                    "session_files",
                                    "header_keys",
                                    "cookie_keys",
                                    "json_paths",
                                ):
                                    db.execute(f"DELETE FROM {table}")
            case "files":
                _files(db, path, sessions, args)
                if args.files_command not in {"list", "info"}:
                    db.execute("PRAGMA optimize=0x10002")
            case "search":
                _search(db, args)
            case "details":
                _details(db, args)
            case "stats":
                file_id = FileTracker(db).require_file(args.file)["id"] if args.file else None
                stats = QueryEngine(db).get_stats(StatsOptions(file_id=file_id))
                if args.format == "json":
                    _print(stats)
                else:
                    for name, value in stats.items():
                        print(f"{name.replace('_', ' ').title()}:")
                        if isinstance(value, dict):
                            for key, n in value.items():
                                print(f"  {key}: {n}")
                        else:
                            print(f"  {value}")
            case "keys":
                if args.limit < 1:
                    raise ValueError("Expected a positive limit")
                for key in QueryEngine(db).get_available_keys(
                    args.type, prefix=args.prefix or "", limit=args.limit
                ):
                    print(f"{key['name']}  {key['usage_count']}")
