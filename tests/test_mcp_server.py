"""Integration tests for the optional SQLite index, CLI and MCP stdio server."""

import asyncio
import gzip
import json
import os
import sqlite3
import subprocess
import sys
import threading
import zlib
from concurrent.futures import ThreadPoolExecutor
from importlib.metadata import version
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase, SkipTest, TestCase
from unittest.mock import patch

from httpcatcher_parser import DecodeError
from tests.fixtures import AUTH_FLOW, EXAMPLE, PREFIX, connection, event, frame, metadata

if any(find_spec(name) is None for name in ("mcp", "tqdm")):
    raise SkipTest("Install the mcp extra to run the MCP integration tests")

from jsonschema import Draft202012Validator
from mcp import Client, JSONRPCRequest, StdioServerParameters, stdio_client
from mcp.shared.message import SessionMessage

from httpcatcher_parser.mcp.database import open_database
from httpcatcher_parser.mcp.detail_fetcher import DetailFetcher, DetailLevel
from httpcatcher_parser.mcp.file_tracker import FileTracker
from httpcatcher_parser.mcp.imports import import_file
from httpcatcher_parser.mcp.indexer import Indexer
from httpcatcher_parser.mcp.query_engine import (
    PairFilter,
    QueryEngine,
    SearchFilters,
    StatsOptions,
)


class IndexTests(TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.path = root / "example.session"
        self.path.write_bytes(EXAMPLE)
        self.db = self.enterContext(open_database(root / "index.db", create=True))
        self.indexer = Indexer(self.db)
        self.query = QueryEngine(self.db)
        self.details = DetailFetcher(self.db)
        self.tracker = FileTracker(self.db)

    def test_example(self):
        result = self.indexer.index_file(self.path)
        self.assertEqual(result["requests_added"], 1)
        self.assertEqual((self.indexer.index_file(self.path))["reason"], "unchanged")
        (row,) = self.query.search_requests(SearchFilters(fields="full", body_search="OK"))
        self.assertEqual(row["file_id"], result["file_id"])
        self.assertEqual(row["url"], "https://example.test/")
        self.assertEqual(row["req_timestamp"], 1040)
        self.assertEqual(row["resp_timestamp"], 1060)
        self.assertEqual(row["duration_ms"], 20)
        data = self.details.get_request_details(row["id"])
        self.assertEqual(data["original_request_id"], 1)
        self.assertEqual(data["connection_id"], 1)
        self.assertEqual(data["port"], 443)
        self.assertEqual(data["request"]["body"], b"Hi")
        self.assertEqual(data["response"]["body"], b"OK")
        metadata_only = self.details.get_request_details(row["id"], DetailLevel.METADATA)
        self.assertEqual(metadata_only["req_body_size"], 2)
        self.assertNotIn("request", metadata_only)

    def test_reindex_preserves_file_id_sequence(self):
        first = self.indexer.index_file(self.path)
        file_id = first["file_id"]
        conn = self.db

        for force in (True, False):
            with self.subTest(force=force):
                if not force:
                    self.path.write_bytes(EXAMPLE.replace(b"POST", b"HEAD"))
                result = self.indexer.index_file(self.path, force_reindex=force)
                self.assertTrue(result["indexed"])
                self.assertEqual(result["file_id"], file_id)
                cursor = conn.execute("SELECT seq FROM sqlite_sequence WHERE name='session_files'")
                self.assertEqual((cursor.fetchone())[0], file_id)

        self.assertEqual((self.indexer.index_file(self.path))["reason"], "unchanged")
        other = self.path.with_name("another.session")
        other.write_bytes(EXAMPLE)
        self.assertEqual((self.indexer.index_file(other))["file_id"], file_id + 1)

    def test_reordered_frames_interim_response_and_duplicate_headers(self):
        headers = b"POST /a?q=1 HTTP/1.1\r\nX-Item: a\r\nX-Item: b\r\nCookie: a=1; b=2\r\n\r\n"
        interim = b"HTTP/1.1 100 Continue\r\n\r\n"
        final = b"HTTP/1.1 201 Created\r\nSet-Cookie: c=3; HttpOnly; Secure\r\n\r\n"
        self.path.write_bytes(
            PREFIX
            + frame(3, headers)
            + event(5, 0, len(headers))
            + frame(6, interim)
            + event(8, 1, len(interim))
            + frame(4, b"start")
            + frame(3, b"GET /socket HTTP/1.1\r\n\r\n", 2)
            + metadata(2, flags=0x81)
            + frame(4, b"-end")
            + frame(6, final)
            + event(8, 8, len(final))
            + metadata()
            + connection(b"2001:db8::1", 8080, tls=0)
        )
        self.indexer.index_file(self.path)
        filters = SearchFilters(
            fields="full",
            headers=[PairFilter(key="x-item")],
            cookies=[PairFilter(key="b", value="2"), PairFilter(key="c", request=False)],
        )
        self.assertEqual(self.query.count_requests(filters), 1)
        (row,) = self.query.search_requests(filters)
        self.assertEqual(row["url"], "http://[2001:db8::1]:8080/a?q=1")
        self.assertEqual(row["path"], "/a?q=1")
        self.assertEqual(row["status_code"], 201)
        self.assertEqual(row["duration_ms"], 8)
        self.assertEqual(row["resp_timestamp"], 8)
        data = self.details.get_request_details(row["id"])
        self.assertEqual(data["request"]["body"], b"start-end")
        self.assertEqual([h["value"] for h in data["request"]["headers"][:2]], ["a", "b"])
        self.assertTrue(data["response"]["cookies"][0]["http_only"])
        (second,) = self.query.search_requests(SearchFilters(fields="full", method="GET"))
        self.assertEqual(second["url"], "ws://[2001:db8::1]:8080/socket")
        self.assertIsNone(second["status_code"])
        self.assertIsNone(second["duration_ms"])
        self.assertEqual(self.query.count_requests(SearchFilters(fields="full", time_end=0)), 1)

    def test_sparse_ids_missing_setup_and_absolute_target(self):
        self.path.write_bytes(
            PREFIX
            + frame(2, bytes.fromhex("01010000000000"), 0)
            + frame(3, b"GET /raw HTTP/1.1\r\nHost: test.invalid:81\r\n\r\n", 0)
            + frame(3, b"GET https://example.test:9443/a?b=c HTTP/1.1\r\n\r\n", 42)
            + event(5, 2**64 - 1, 1, 42)
            + frame(6, b"HTTP/1.1 404 Missing\r\n\r\n", 99)
        )
        self.indexer.index_file(self.path)
        rows = self.query.search_requests(SearchFilters(fields="full"))
        self.assertEqual(len(rows), 3)
        data = {row["url"]: self.details.get_request_details(row["id"]) for row in rows}
        self.assertEqual(data["/raw"]["connection_id"], 0)
        self.assertEqual(data["/raw"]["original_request_id"], 0)
        self.assertEqual(data["/raw"]["port"], 81)
        self.assertEqual(data[None]["status_code"], 404)
        absolute = data["https://example.test:9443/a?b=c"]
        self.assertEqual(absolute["path"], "/a?b=c")
        self.assertEqual(absolute["port"], 9443)
        self.assertIsNone(absolute["req_timestamp"])

    def test_layered_bodies_before_headers_and_size_limit(self):
        raw = b"payload" * 100
        encoded = zlib.compress(gzip.compress(raw))
        headers = b"Content-Encoding: gzip\r\nContent-Encoding: deflate\r\n\r\n"
        self.path.write_bytes(
            PREFIX
            + frame(4, encoded[:7])
            + frame(7, encoded[:5])
            + frame(3, b"POST / HTTP/1.1\r\n" + headers)
            + frame(6, b"HTTP/1.1 200 OK\r\n" + headers)
            + frame(4, encoded[7:])
            + frame(7, encoded[5:])
        )
        for limit, expected in ((1024, raw), (64, encoded)):
            with (
                self.subTest(limit=limit),
                patch("httpcatcher_parser.mcp.indexer.DEFAULT_MAX_DECODED_BYTES", limit),
            ):
                self.indexer.index_file(self.path, force_reindex=True)
                (row,) = self.query.search_requests(SearchFilters(fields="full"))
                data = self.details.get_request_details(row["id"])
                for side in ("request", "response"):
                    self.assertEqual(data[side]["body"], expected)
                    self.assertEqual(data[side]["body_size"], len(expected))
                    self.assertEqual(
                        data[side]["body_preview"], expected[:500].decode("utf-8", "replace")
                    )

    def test_strict_failure_preserves_previous_index(self):
        result = self.indexer.index_file(self.path)
        initial = self.tracker.list_files()
        self.path.write_bytes(EXAMPLE + b"\x00")
        with self.assertRaises(DecodeError) as raised:
            self.indexer.index_file(self.path)
        self.assertEqual(raised.exception.offset, len(EXAMPLE))
        self.assertEqual(self.tracker.list_files(), initial)
        self.assertEqual(self.query.count_requests(SearchFilters(fields="full", method="POST")), 1)
        self.path.write_bytes(PREFIX)
        self.assertEqual((self.indexer.index_file(self.path))["file_id"], result["file_id"])
        self.assertEqual(self.query.count_requests(SearchFilters(fields="full")), 0)
        self.assertEqual(self.query.get_available_keys(), [])

    def test_sql_failure_rolls_back_replacement(self):
        self.indexer.index_file(self.path)
        initial = self.tracker.list_files()
        conn = self.db
        conn.execute("""
            CREATE TRIGGER reject_insert BEFORE INSERT ON request_headers BEGIN
                SELECT RAISE(ABORT, 'test failure');
            END
        """)
        self.path.write_bytes(EXAMPLE.replace(b"POST", b"HEAD"))
        with self.assertRaisesRegex(sqlite3.IntegrityError, "test failure"):
            self.indexer.index_file(self.path)
        self.assertEqual(self.tracker.list_files(), initial)
        self.assertEqual(self.query.count_requests(SearchFilters(fields="full", method="POST")), 1)
        self.assertFalse(conn.in_transaction)

    def test_filename_lookup_is_literal_and_unambiguous(self):
        first = self.path.with_name("a_b.session")
        second = self.path.parent / "other" / first.name
        second.parent.mkdir()
        # Ambiguous basenames require different contents, since identical files share one entry.
        first.write_bytes(EXAMPLE)
        second.write_bytes(EXAMPLE.replace(b"POST", b"HEAD"))
        for path in (first, second):
            self.indexer.index_file(path)
        self.assertIsNone(self.tracker.resolve_file_id("%.session"))
        with self.assertRaisesRegex(ValueError, "Ambiguous"):
            self.tracker.require_file(first.name)
        with self.assertRaises(FileNotFoundError):
            self.tracker.require_file("missing.session")
        self.assertEqual((self.tracker.require_file(str(first)))["file_path"], str(first))

    def test_parallel_imports_share_keys_and_isolate_failures(self):
        paths = [self.path.with_name(f"sample-{n}.session") for n in range(5)]
        for n, path in enumerate(paths):
            path.write_bytes(EXAMPLE + frame(9, identifier=n + 2))
        paths[-1].write_bytes(EXAMPLE[:-1])

        def worker(path):
            with open_database(self.path.parent / "index.db") as db:
                return Indexer(db).index_file(path)

        with ThreadPoolExecutor(max_workers=4) as executor:
            jobs = [executor.submit(worker, path) for path in paths]
        results = [job.result() for job in jobs[:-1]]
        self.assertIsInstance(jobs[-1].exception(), DecodeError)
        self.assertEqual(len(self.tracker.list_files()), 4)
        self.assertEqual(self.query.count_requests(SearchFilters()), 8)
        self.assertEqual(
            self.query.get_available_keys(),
            [
                {"name": "Content-Length", "usage_count": 8},
                {"name": "Host", "usage_count": 4},
            ],
        )
        self.tracker.remove_file(results[0]["file_id"])
        self.assertEqual(self.query.count_requests(SearchFilters()), 6)

    def test_simultaneous_same_file_is_indexed_once(self):
        from httpcatcher_parser.mcp import indexer

        barrier = threading.Barrier(2, timeout=10)
        read = indexer._read_frames

        def together(bodies):
            session = read(bodies)
            barrier.wait()
            return session

        def worker():
            with open_database(self.path.parent / "index.db") as db:
                return Indexer(db).index_file(self.path)

        with patch.object(indexer, "_read_frames", together), ThreadPoolExecutor(2) as pool:
            jobs = [pool.submit(worker) for _ in range(2)]
        results = [j.result() for j in jobs]
        self.assertEqual(sum(r["indexed"] for r in results), 1)
        self.assertEqual({r["file_id"] for r in results}, {1})
        self.assertEqual(self.db.execute("SELECT id FROM requests").fetchone()[0], 1)

    def test_exact_names_literal_values_and_stable_pages(self):
        self.path.write_bytes(
            PREFIX
            + b"".join(
                frame(
                    3,
                    f"GET /a_{n}%20b HTTP/1.1\r\nX-Forwarded-Host: example.test\r\nCookie: sid=hello\r\n\r\n".encode(),
                    n,
                )
                + frame(4, b"100%_!" if n == 3 else b"10000!", n)
                for n in range(1, 21)
            )
        )
        self.indexer.index_file(self.path)
        for kwargs, count in [
            (dict(url="/a_3%20b"), 1),
            (dict(path="a%20"), 0),
            (dict(body_search="100%_!"), 1),
            (dict(headers=[PairFilter(key="host")]), 0),
            (dict(headers=[PairFilter(key="x-Forwarded-HOST")]), 20),
            (dict(cookies=[PairFilter(key="id")]), 0),
            (dict(cookies=[PairFilter(key="SID")]), 0),
        ]:
            f = SearchFilters(limit=50, **kwargs)
            self.assertEqual(self.query.count_requests(f), count)
            self.assertEqual(len(self.query.search_requests(f)), count)
        ids = []
        for offset in range(0, 20, 7):
            page = self.query.page(SearchFilters(limit=7, offset=offset))
            ids.extend(row["id"] for row in page["results"])
            self.assertNotIn("total", page)
            self.assertEqual(page["next_offset"], offset + 7 if offset < 14 else None)
        self.assertEqual(ids, list(range(20, 0, -1)))
        self.db.executemany(
            "UPDATE requests SET host=? WHERE id=?", [(f"{i}.test", i) for i in ids]
        )
        self.assertEqual(len(self.query.get_stats(StatsOptions(top_n=19))["top_hosts"]), 19)
        self.assertEqual(self.query.get_stats(StatsOptions(compact=True)), {"total_requests": 20})

    def test_schema_refuses_existing_unversioned_databases(self):
        other = self.path.with_name("older.db")
        db = sqlite3.connect(other)
        db.execute("CREATE TABLE old(data)")
        db.close()
        with (
            self.assertRaisesRegex(ValueError, "Incompatible index"),
            open_database(other, create=True),
        ):
            self.fail("Unexpected upgrade")

    def test_stored_encoding_and_chunk_offset(self):
        self.path.write_bytes(
            PREFIX
            + frame(3, b"POST / HTTP/1.1\r\nContent-Encoding: unsupported\r\n\r\n")
            + frame(4, b"abcdef")
        )
        self.indexer.index_file(self.path)
        data = self.details.get_request_details(1, body_limit=2, body_offset=3)
        self.assertEqual(data["req_stored_encoding"], "unsupported")
        self.assertEqual(data["request"]["body"], b"de")
        self.tracker.remove_file(1)
        for table in ("request_bodies", "request_previews"):
            self.assertEqual(self.db.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0)


class StdioTests(IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.root = root
        self.path = root / "sessions" / "example.session"
        self.path.parent.mkdir()
        self.path.write_bytes(EXAMPLE)
        with open_database(root / "test.db", create=True):
            pass
        self.params = StdioServerParameters(
            command=sys.executable,
            args=[
                "-B",
                "-m",
                "httpcatcher_parser.mcp.cli",
                "--data-dir",
                str(root),
                "server",
                "--db-path",
                str(root / "test.db"),
                "--log-level",
                "warning",
            ],
            env={"PYTHONPATH": os.environ.get("PYTHONPATH", "")},
        )

    async def test_mcp_stdio_roundtrip(self):
        async with asyncio.timeout(30), Client(self.params) as client:
            self.assertEqual(client.protocol_version, "2026-07-28")
            self.assertEqual(client.server_info.version, version("httpcatcher-parser"))
            tools = (await client.list_tools()).tools
            self.assertEqual(len(tools), 13)
            validators = {}
            for tool in tools:
                self.assertEqual(tool.annotations.read_only_hint, tool.name != "index_file")
                self.assertFalse(tool.input_schema["additionalProperties"])
                Draft202012Validator.check_schema(tool.output_schema)
                validators[tool.name] = Draft202012Validator(tool.output_schema)

            async def call(name, **kwargs):
                response = await client.call_tool(name, kwargs)
                self.assertFalse(response.is_error, response.content)
                self.assertEqual(json.loads(response.content[0].text), response.structured_content)
                validators[name].validate(response.structured_content)
                return response.structured_content

            result = await call("index_file", file_path=str(self.path))
            self.assertEqual(result["requests_added"], 1)
            files = (await call("list_files"))["files"]
            self.assertEqual(files[0]["request_count"], 1)
            search = await call(
                "search_requests",
                file_ids=[files[0]["id"]],
                body_search="[secret:",
                fields="extended",
                include_total=True,
            )
            self.assertEqual(search["total"], 1)
            row = search["results"][0]
            self.assertEqual(row["duration_ms"], 20)
            custom = await call("search_requests", fields="custom", custom_fields=["connection_id"])
            self.assertEqual(custom["results"], [{"connection_id": 1}])
            data = await call("get_request_details", request_id=row["id"], detail_level="full")
            masked = data["response"]["body"]["data"]
            self.assertRegex(masked, r"^\[secret:[a-f0-9]{32}\]$")
            for offset in (0, len(masked) - 1):
                data = await call(
                    "get_request_details",
                    request_id=row["id"],
                    detail_level="response_only",
                    body_offset=offset,
                    max_body_size=1,
                )
                side = data["response"]
                self.assertNotIn("body_preview", side)
                self.assertEqual(side["body"]["data"], masked[offset])
                self.assertEqual(side["body"]["next_offset"], 1 if offset == 0 else None)
            for mode in ("none", "preview"):
                data = await call(
                    "get_request_details",
                    request_id=row["id"],
                    detail_level="full",
                    include_headers=False,
                    include_cookies=False,
                    body_format=mode,
                )
                self.assertEqual(
                    data["response"],
                    {"body_size": 2, "body_preview": masked}
                    if mode == "preview"
                    else {"body_size": 2},
                )
            self.assertEqual((await call("get_stats"))["total_requests"], 1)
            self.assertEqual(len((await call("get_available_keys", key_type="header"))["keys"]), 2)
            self.assertEqual(
                (await call("autocomplete_key", key_type="header", prefix="ho"))["names"], ["Host"]
            )
            self.path.write_bytes(b"bad")
            error = await client.call_tool("index_file", {"file_path": str(self.path)})
            self.assertTrue(error.is_error)
            self.assertIn("0x0", error.content[0].text)
            self.assertEqual((await call("get_stats", compact=True)), {"total_requests": 1})

    async def test_direct_modern_requests_and_validation(self):
        async with asyncio.timeout(30), Client(self.params, mode="2026-07-28") as client:
            self.assertEqual(len((await client.list_tools()).tools), 13)
            for kwargs in (
                {"hostt": "test"},
                {"limit": 0},
                {"limit": 1000000},
                {"file_ids": []},
                {"file_ids": [0]},
                {"headers": [{}]},
                {"cookies": [{"kee": "x"}]},
                {"body_search": "x", "body_in_request": False, "body_in_response": False},
                {"time_start": 123, "time_end": 0},
                {"fields": "custom"},
            ):
                result = await client.call_tool("search_requests", kwargs)
                self.assertTrue(result.is_error, kwargs)
            self.assertTrue((await client.call_tool("get_stats", {"file_id": 0})).is_error)

    async def test_errors_are_actionable_without_echoing_arguments(self):
        async with asyncio.timeout(25), Client(self.params) as client:
            for tool, args, hint in [
                ("get_request_details", {"request_id": 1}, "Unknown request ID"),
                (
                    "get_request_details",
                    {"request_id": 1, "body_offset": 3, "body_format": "preview"},
                    "chunk",
                ),
                ("search_requests", {"limit": "private-value"}, "limit"),
                ("search_requests", {"private-value": 1}, "extra_forbidden"),
                ("search_requests", {"json_path": "$.private-value()"}, "public field path"),
                ("index_file", {"file_path": "private-value"}, "allowed import directory"),
                (
                    "index_file",
                    {"file_path": str(self.path), "relocate_from": 1, "force_reindex": True},
                    "either",
                ),
            ]:
                response = await client.call_tool(tool, args)
                self.assertTrue(response.is_error, tool)
                self.assertIn(hint, response.content[0].text)
                self.assertNotIn("private-value", response.content[0].text)

    async def test_configured_root_is_pinned_before_retargeting(self):
        alias = self.root / "alias"
        alias.symlink_to(self.path.parent, target_is_directory=True)
        other = self.root / "other"
        other.mkdir()
        (other / self.path.name).write_bytes(b"not a session")
        config = self.root / "roots.json"
        config.write_text(json.dumps({"import_roots": [str(alias)]}))
        self.params.args.extend(["--config", str(config)])
        async with asyncio.timeout(25), Client(self.params) as client:
            await client.list_tools()
            alias.unlink()
            alias.symlink_to(other, target_is_directory=True)
            result = await client.call_tool(
                "index_file", {"file_path": str(alias / self.path.name)}
            )
            self.assertFalse(result.is_error)
            direct = await client.call_tool("index_file", {"file_path": str(self.path)})
            self.assertEqual(direct.structured_content["reason"], "unchanged")
            hidden = await client.call_tool(
                "index_file", {"file_path": str(other / self.path.name)}
            )
            self.assertTrue(hidden.is_error)

    async def test_cancelled_worker_keeps_reader_until_finished(self):
        from contextlib import ExitStack

        import anyio
        from mcp import types

        from httpcatcher_parser.mcp.server import ServerOptions, ToolService

        gate = threading.Event()
        started = asyncio.Event()
        loop = asyncio.get_running_loop()
        with ExitStack() as stack:
            service = ToolService(self.root / "test.db", ServerOptions(), stack)

            def wait_for_release(*args):
                loop.call_soon_threadsafe(started.set)
                if not gate.wait(5):
                    raise TimeoutError("test worker timed out")
                return {"total_requests": 0}

            scope = anyio.CancelScope()

            async def invoke():
                with scope:
                    params = types.CallToolRequestParams(
                        name="get_stats", arguments={"compact": True}
                    )
                    await service.call_tool(None, params)

            with patch("httpcatcher_parser.mcp.server.execute", wait_for_release):
                async with asyncio.TaskGroup() as group:
                    group.create_task(invoke())
                    try:
                        await asyncio.wait_for(started.wait(), 3)
                        scope.cancel()
                        await asyncio.sleep(0)
                        self.assertEqual(service.readers.qsize(), 2)
                    finally:
                        gate.set()
                self.assertEqual(service.readers.qsize(), 3)

    async def test_wire_requires_modern_metadata_on_every_request(self):
        async with asyncio.timeout(20), stdio_client(self.params) as (reader, writer):

            async def rpc(number, method, params):
                request = JSONRPCRequest(jsonrpc="2.0", id=number, method=method, params=params)
                await writer.send(SessionMessage(request))
                reply = (await reader.receive()).message
                self.assertEqual(reply.id, number)
                return reply

            old = await rpc(1, "initialize", {"protocolVersion": "2025-11-25"})
            self.assertEqual(old.error.code, -32022)
            self.assertEqual(old.error.data["requested"], "2025-11-25")
            meta = {
                "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                "io.modelcontextprotocol/clientCapabilities": {},
            }
            discover = await rpc(2, "server/discover", {"_meta": meta})
            self.assertEqual(discover.result["supportedVersions"], ["2026-07-28"])
            self.assertEqual((await rpc(3, "tools/list", {})).error.code, -32602)
            meta["io.modelcontextprotocol/protocolVersion"] = "2025-11-25"
            self.assertEqual((await rpc(4, "tools/list", {"_meta": meta})).error.code, -32022)

    async def test_parallel_imports_and_paged_files(self):
        async with asyncio.timeout(30), Client(self.params) as client:
            results = await asyncio.gather(
                *(client.call_tool("index_file", {"file_path": str(self.path)}) for _ in range(3))
            )
            self.assertEqual(sum(r.structured_content["indexed"] for r in results), 1)
            other = self.path.with_name("another.session")
            other.write_bytes(EXAMPLE)
            duplicate = await client.call_tool("index_file", {"file_path": str(other)})
            self.assertEqual(duplicate.structured_content["reason"], "duplicate")
            other.write_bytes(EXAMPLE.replace(b"POST", b"HEAD"))
            await client.call_tool("index_file", {"file_path": str(other)})
            for offset, expected in enumerate([2, 1]):
                response = await client.call_tool(
                    "list_files", {"sort_by": "name", "limit": 1, "offset": offset}
                )
                entry = response.structured_content["files"][0]
                self.assertEqual(entry["id"], expected)
                self.assertEqual(entry["filename"], f"session-{expected}")
                self.assertNotIn("file_path", entry)
                self.assertEqual(
                    response.structured_content["next_offset"], 1 if offset == 0 else None
                )

    async def test_index_file_restricts_imports_before_reading(self):
        other = self.root / "sessions-other" / "outside.session"
        other.parent.mkdir()
        other.write_bytes(EXAMPLE)
        link = self.path.with_name("link.session")
        link.symlink_to(other)
        linked_dir = self.path.with_name("linked")
        linked_dir.symlink_to(other.parent, target_is_directory=True)
        traversal = self.path.parent / ".." / other.parent.name / other.name
        async with asyncio.timeout(20), Client(self.params) as client:
            for path in (other, traversal, link, linked_dir / other.name, Path("example.session")):
                result = await client.call_tool("index_file", {"file_path": str(path)})
                self.assertTrue(result.is_error, path)
                self.assertNotIn(str(other), result.content[0].text)
            self.assertEqual(
                (await client.call_tool("list_files", {})).structured_content["files"], []
            )

        config = self.root / "options.json"
        config.write_text(json.dumps({"import_roots": [str(other.parent)]}))
        self.params.args.extend(["--config", str(config)])
        async with asyncio.timeout(20), Client(self.params) as client:
            for path, denied in ((self.path, True), (other, False)):
                result = await client.call_tool("index_file", {"file_path": str(path)})
                self.assertEqual(result.is_error, denied)

        config.write_text(json.dumps({"import_roots": []}))
        async with asyncio.timeout(20), Client(self.params) as client:
            denial = await client.call_tool("index_file", {"file_path": str(other)})
            self.assertTrue(denial.is_error)
            stats = await client.call_tool("get_stats", {"compact": True})
            self.assertEqual(stats.structured_content["total_requests"], 1)

    async def test_auth_values_can_be_traced_in_both_directions(self):
        self.path.write_bytes(AUTH_FLOW)
        async with asyncio.timeout(20), Client(self.params) as client:
            result = await client.call_tool("index_file", {"file_path": str(self.path)})
            self.assertEqual(result.structured_content["requests_added"], 2)

            validators = {
                tool.name: Draft202012Validator(tool.output_schema)
                for tool in (await client.list_tools()).tools
            }

            async def call(tool, **params):
                result = await client.call_tool(tool, params)
                self.assertFalse(result.is_error, result.content)
                validators[tool].validate(result.structured_content)
                self.assertEqual(json.loads(result.content[0].text), result.structured_content)
                self.assertNotIn("secret-", result.model_dump_json())
                return result.structured_content

            first = await call("get_request_details", request_id=1, detail_level="full")
            second = await call("get_request_details", request_id=2, detail_level="full")
            cookie = first["response"]["cookies"][0]["value"]
            token = first["response"]["body"]["data"]
            self.assertNotEqual(cookie, token)
            graph = await call("trace_request", request_id=2, direction="both", max_depth=3)
            self.assertEqual(
                {e["secret_ref"] for e in graph["links"]},
                {value[8:-1] for value in (cookie, token)},
            )
            diff = await call("compare_requests", request_ids=[1, 2], ignore_volatile=True)
            self.assertIn("request.header.authorization", {c["field"] for c in diff["changes"]})
            self.assertEqual(len((await call("list_endpoints"))["endpoints"]), 2)
            events = (await call("get_timeline", request_id=2, before=1, after=0))["events"]
            self.assertEqual([x["offset_ms"] for x in events], [-20, 0])
            self.assertFalse((await call("get_body_schema", request_id=1))["fields"])
            page = await call(
                "search_requests",
                secret_ref=cookie,
                has_auth=True,
                has_response=True,
                connection_id=1,
                duration_min_ms=10,
                body_size_min=0,
                has_cookies=True,
            )
            self.assertEqual([row["id"] for row in page["results"]], [2])
            self.assertEqual((await call("search_requests", json_path="$.token"))["count"], 0)
            self.assertEqual(cookie, second["request"]["cookies"][0]["value"])
            self.assertEqual(first["response"]["headers"][0]["value"], "sid=" + cookie)
            self.assertEqual(second["request"]["headers"][0]["value"], "Bearer " + token)
            for ref in (cookie, token):
                events = await call("trace_secret", secret_ref=ref)
                self.assertEqual(
                    [x["direction"] for x in events["occurrences"]], ["response", "request"]
                )
                self.assertEqual([x["timestamp"] for x in events["occurrences"]], [1050, 1060])
                self.assertIsNone(events["next_offset"])
            for request, expected_id in ((False, 1), (True, 2)):
                page = await call(
                    "search_requests", cookies=[dict(key="sid", value=cookie, request=request)]
                )
                self.assertEqual(page["results"][0]["id"], expected_id)
            for filters in [
                {"cookies": [dict(value="secret-cookie")]},
                {"headers": [dict(value="secret-token")]},
                {"headers": [dict(value="secret-location", request=False)]},
                {"body_search": "secret-input"},
                {"body_search": "secret-token"},
                {"url": "secret-query"},
                {"path": "secret-path"},
                {"resp_content_type": "secret-type"},
            ]:
                page = await call("search_requests", fields="full", include_total=True, **filters)
                self.assertEqual(page["total"], 0)
                self.assertFalse(page["has_more"])
            self.assertEqual((await call("search_requests", fields="full"))["count"], 2)
            invalid = await client.call_tool("trace_secret", {"secret_ref": "secret-token"})
            self.assertTrue(invalid.is_error)
            self.assertNotIn("secret-token", invalid.model_dump_json())

    async def test_debug_logs_exclude_arguments_and_results(self):
        self.params.args[-1] = "debug"
        self.path.write_bytes(AUTH_FLOW)
        with open(self.root / "stderr.txt", "w+") as log:
            async with (
                asyncio.timeout(20),
                stdio_client(self.params, errlog=log) as (reader, writer),
            ):
                for number, (name, args) in enumerate(
                    (
                        ("index_file", {"file_path": str(self.path)}),
                        ("search_requests", {"url": "secret-query"}),
                        ("get_request_details", {"request_id": 1, "detail_level": "full"}),
                    ),
                    1,
                ):
                    meta = {
                        "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                        "io.modelcontextprotocol/clientCapabilities": {},
                    }
                    params = {"_meta": meta, "name": name, "arguments": args}
                    rpc = JSONRPCRequest(
                        jsonrpc="2.0", id=number, method="tools/call", params=params
                    )
                    await writer.send(SessionMessage(rpc))
                    reply = (await reader.receive()).message
                    self.assertFalse(reply.result.get("isError"), reply)
                self.assertIn("[secret:", reply.result["content"][0]["text"])
            log.seek(0)
            diagnostics = log.read()
        self.assertIn("Calling get_request_details", diagnostics)
        self.assertNotIn("secret-", diagnostics)
        self.assertNotIn(str(self.path), diagnostics)

    async def test_config_and_resource_limits(self):
        config = self.root / "limits.json"
        config.write_text(
            json.dumps({"calls_per_minute": 4, "max_file_size_mb": 1, "max_response_bytes": 4096})
        )
        self.params.args.extend(["--config", str(config)])
        async with asyncio.timeout(20), Client(self.params) as client:
            self.path.write_bytes(EXAMPLE + frame(7, b"x" * (1024**2)))
            args = {"file_path": str(self.path)}
            failed = await client.call_tool("index_file", args)
            self.assertTrue(failed.is_error)
            self.assertIn("limit", failed.content[0].text)
            self.path.write_bytes(
                PREFIX
                + frame(3, b"GET / HTTP/1.1\r\n\r\n")
                + frame(6, b"HTTP/1.1 200 OK\r\n" + b"X-Field: abc\r\n" * 120 + b"\r\n")
            )
            self.assertFalse((await client.call_tool("index_file", args)).is_error)
            failed = await client.call_tool(
                "get_request_details",
                {"request_id": 1, "detail_level": "response_only", "max_body_size": 8000},
            )
            self.assertTrue(failed.is_error)
            self.assertIn("too large", failed.content[0].text)
            self.assertFalse((await client.call_tool("get_stats", {})).is_error)
            limited = await client.call_tool("get_stats", {})
            self.assertTrue(limited.is_error)
            self.assertIn("rate limit", limited.content[0].text)


class ManagementTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.data = self.root / "index"
        self.run_cli("init")

    def run_cli(self, *args, status=0):
        result = subprocess.run(
            [
                sys.executable,
                "-B",
                "-m",
                "httpcatcher_parser.mcp.cli",
                "--data-dir",
                self.data,
                *args,
            ],
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(result.returncode, status, result.stdout + result.stderr)
        return result

    def test_private_modes_and_opt_in_export_only(self):
        source = self.root / "flow.session"
        source.write_bytes(AUTH_FLOW)
        source.chmod(0o644)
        self.run_cli("files", "add", source)
        sessions = self.data / "sessions"
        self.assertEqual(source.stat().st_mode & 0o777, 0o644)
        for folder in (self.data, sessions):
            self.assertEqual(folder.stat().st_mode & 0o777, 0o700)
        with open_database(self.data / "index.db"):
            for file in (sessions / source.name, *self.data.glob("index.db*")):
                self.assertEqual(file.stat().st_mode & 0o777, 0o600)
        for command in (("search",), ("details", "1"), ("details", "2")):
            redacted = self.run_cli(*command, "--format", "json", "--redact").stdout
            self.assertTrue(json.loads(redacted))
            self.assertNotIn("secret-", redacted)
            self.assertIn("secret-", self.run_cli(*command, "--format", "json").stdout)
        self.assertIn("[REDACTED]", self.run_cli("details", "2", "--redact").stdout)
        self.assertIn("secret-token", self.run_cli("details", "1", "--full-body").stdout)
        self.assertEqual((sessions / source.name).read_bytes(), AUTH_FLOW)

    def test_invalid_server_config_does_not_log_values(self):
        config = self.root / "invalid.json"
        config.write_text(json.dumps({"import_roots": ["secret-relative"]}))
        result = self.run_cli("server", "--config", config, status=1)
        self.assertIn("Invalid server configuration", result.stderr)
        self.assertNotIn("secret-relative", result.stderr)

    def test_move_failure_and_retry(self):
        path = self.root / "example.session"
        path.write_bytes(EXAMPLE[:-1])
        failed = self.run_cli("files", "add", path, "--move", status=1)
        self.assertIn("incomplete", failed.stderr)
        self.assertEqual(path.read_bytes(), EXAMPLE[:-1])
        self.assertFalse((self.data / "sessions" / path.name).exists())
        self.assertEqual(json.loads(self.run_cli("files", "list", "--format", "json").stdout), [])
        path.write_bytes(EXAMPLE)
        self.run_cli("files", "add", path, "--move")
        self.assertFalse(path.exists())
        self.assertEqual((self.data / "sessions" / path.name).read_bytes(), EXAMPLE)

    def test_move_leaves_new_delivery_untouched(self):
        source = self.root / "example.session"
        target = self.data / "sessions" / source.name
        source.write_bytes(EXAMPLE)
        index = Indexer.index_file

        def deliver(indexer, *args, **kwargs):
            result = index(indexer, *args, **kwargs)
            source.write_bytes(b"next delivery")
            return result

        with (
            open_database(self.data / "index.db") as db,
            patch.object(Indexer, "index_file", deliver),
        ):
            import_file(db, source, target, move=True)
        self.assertEqual(source.read_bytes(), b"next delivery")
        self.assertEqual(target.read_bytes(), EXAMPLE)

    def test_failed_move_does_not_overwrite_new_delivery(self):
        source = self.root / "example.session"
        target = self.data / "sessions" / source.name
        source.write_bytes(EXAMPLE)

        def deliver(*args, **kwargs):
            source.write_bytes(b"other")
            raise OSError("failed import")

        with (
            open_database(self.data / "index.db") as db,
            patch.object(Indexer, "index_file", deliver),
            self.assertRaisesRegex(OSError, "Recover"),
        ):
            import_file(db, source, target, move=True)
        self.assertFalse(target.exists())
        self.assertEqual(source.read_bytes(), b"other")
        (original,) = self.root.glob(".hc-move-*/source")
        self.assertEqual(original.read_bytes(), EXAMPLE)

    def test_rebuild_publishes_only_verified_index(self):
        source = self.data / "sessions" / "example.session"
        output = self.data / "fresh.db"
        source.write_bytes(EXAMPLE[:-1])
        self.run_cli("db", "rebuild", "--output", output, status=1)
        self.assertFalse(output.exists())
        source.write_bytes(EXAMPLE)
        self.run_cli("db", "rebuild", "--output", output)
        self.run_cli("db", "rebuild", "--output", output, status=1)
        with open_database(output) as db:
            self.assertEqual(QueryEngine(db).count_requests(SearchFilters()), 1)
        self.assertEqual(json.loads(self.run_cli("db", "status").stdout)["total_requests"], 0)

    def test_server_start_failure_keeps_stdout_clean(self):
        result = self.run_cli("server", "--db-path", self.root / "missing.db", status=1)
        self.assertEqual(result.stdout, "")
        self.assertIn("Database not found", result.stderr)

    def test_directory_import_reindex_and_search(self):
        for name, content in (("one", EXAMPLE), ("two", EXAMPLE.replace(b"POST", b"HEAD"))):
            (self.root / f"{name}.session").write_bytes(content)
        result = self.run_cli("files", "add-dir", self.root, "--pattern", "*.session")
        self.assertIn("Processing files", result.stderr)
        self.run_cli("files", "reindex", "--all")
        rows = json.loads(self.run_cli("search", "--format", "json").stdout)
        self.assertEqual({r["method"] for r in rows["results"]}, {"POST", "HEAD"})
        self.assertEqual(rows["total"], 2)

    def test_check_modified_link_and_retry(self):
        path = self.root / "example.session"
        path.write_bytes(EXAMPLE)
        self.run_cli("files", "add", path, "--link")
        path.write_bytes(EXAMPLE[:-1])
        self.run_cli("files", "check", "--fix", status=1)
        initial = json.loads(self.run_cli("search", "--format", "json").stdout)
        self.assertEqual(initial["results"][0]["method"], "POST")
        path.write_bytes(EXAMPLE.replace(b"POST", b"HEAD"))
        self.run_cli("files", "check", "--fix")
        updated = json.loads(self.run_cli("search", "--format", "json").stdout)
        self.assertEqual(updated["results"][0]["method"], "HEAD")

    def test_rebuild_reports_bad_file_and_supports_explicit_pattern(self):
        sessions = self.data / "sessions"
        (sessions / ".DS_Store").write_bytes(b"synthetic extra file")
        (sessions / "sample.session").write_bytes(EXAMPLE)
        output = self.data / "new.db"
        result = self.run_cli("db", "rebuild", "--output", output, status=1)
        self.assertIn(".DS_Store", result.stderr)
        self.assertFalse(output.exists())
        self.run_cli("db", "rebuild", "--output", output, "--pattern", "*.session")
        with open_database(output) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM requests").fetchone()[0], 1)

    def test_management_commands_keep_reference_scope_until_rebuild(self):
        source = self.root / "a.session"
        source.write_bytes(AUTH_FLOW)
        self.run_cli("files", "add", source)
        moved = (self.data / "sessions" / source.name).rename(self.data / "sessions" / "b.session")
        self.run_cli("files", "relocate", "1", moved)
        self.assertEqual(
            json.loads(self.run_cli("files", "info", "1").stdout)["file"]["filename"], moved.name
        )
        self.assertEqual(json.loads(self.run_cli("db", "stats").stdout)["total_files"], 1)
        self.assertNotIn("secret-", self.run_cli("keys", "header").stdout)
        self.assertNotIn("secret-", self.run_cli("stats", "--format", "json").stdout)
        self.run_cli("db", "vacuum")
        with open_database(self.data / "index.db") as db:
            key = db.execute("SELECT key FROM reference_key").fetchone()[0]
        self.run_cli("db", "reset", "--confirm")
        with open_database(self.data / "index.db") as db:
            for table in (
                "session_files",
                "requests",
                "header_keys",
                "cookie_keys",
                "json_fields",
                "json_paths",
                "secret_occurrences",
            ):
                self.assertEqual(db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 0)
            self.assertTrue(db.execute("SELECT key FROM reference_key").fetchone()[0] == key)
        self.assertTrue(moved.exists())
