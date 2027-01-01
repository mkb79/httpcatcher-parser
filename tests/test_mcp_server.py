"""Integration tests for the optional SQLite index, CLI and MCP stdio server."""

import asyncio
import base64
import gzip
import json
import os
import sqlite3
import subprocess
import sys
import zlib
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase, SkipTest, TestCase
from unittest.mock import patch

from httpcatcher_parser import DecodeError
from tests.fixtures import EXAMPLE, PREFIX, connection, event, frame, metadata

if any(find_spec(name) is None for name in ("mcp", "aiosqlite", "tqdm")):
    raise SkipTest("Install the mcp extra to run the MCP integration tests")

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from httpcatcher_parser.mcp.database import Database
from httpcatcher_parser.mcp.detail_fetcher import DetailFetcher, DetailLevel
from httpcatcher_parser.mcp.file_tracker import FileTracker
from httpcatcher_parser.mcp.indexer import Indexer
from httpcatcher_parser.mcp.query_engine import (
    CookieFilter,
    HeaderFilter,
    QueryEngine,
    SearchFilters,
    TimeRange,
)


class IndexTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.path = root / "example.session"
        self.path.write_bytes(EXAMPLE)
        self.db = await self.enterAsyncContext(Database(root / "index.db"))
        await self.db.initialize()
        self.indexer = Indexer(self.db)
        self.query = QueryEngine(self.db)
        self.details = DetailFetcher(self.db)
        self.tracker = FileTracker(self.db)

    async def test_example(self):
        result = await self.indexer.index_file(self.path)
        self.assertEqual(result["requests_added"], 1)
        self.assertEqual((await self.indexer.index_file(self.path))["reason"], "unchanged")
        (row,) = await self.query.search_requests(SearchFilters(body_search="OK"))
        self.assertEqual(row["file_id"], result["file_id"])
        self.assertEqual(row["url"], "https://example.test/")
        self.assertEqual(row["req_timestamp"], 1040)
        self.assertEqual(row["resp_timestamp"], 1060)
        self.assertEqual(row["duration_ms"], 20)
        data = await self.details.get_request_details(row["id"])
        self.assertEqual(data["original_request_id"], 1)
        self.assertEqual(data["connection_id"], 1)
        self.assertEqual(data["port"], 443)
        self.assertEqual(data["request"]["body"], b"Hi")
        self.assertEqual(data["response"]["body"], b"OK")
        metadata_only = await self.details.get_request_details(row["id"], DetailLevel.METADATA)
        self.assertEqual(metadata_only["req_body_size"], 2)
        self.assertNotIn("request", metadata_only)

    async def test_reindex_preserves_file_id_sequence(self):
        first = await self.indexer.index_file(self.path)
        file_id = first["file_id"]
        conn = await self.db.connect()

        for force in (True, False):
            with self.subTest(force=force):
                if not force:
                    self.path.write_bytes(EXAMPLE.replace(b"POST", b"HEAD"))
                result = await self.indexer.index_file(self.path, force_reindex=force)
                self.assertTrue(result["indexed"])
                self.assertEqual(result["file_id"], file_id)
                cursor = await conn.execute(
                    "SELECT seq FROM sqlite_sequence WHERE name='session_files'"
                )
                self.assertEqual((await cursor.fetchone())[0], file_id)

        self.assertEqual((await self.indexer.index_file(self.path))["reason"], "unchanged")
        other = self.path.with_name("another.session")
        other.write_bytes(EXAMPLE)
        self.assertEqual((await self.indexer.index_file(other))["file_id"], file_id + 1)

    async def test_reordered_frames_interim_response_and_duplicate_headers(self):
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
        await self.indexer.index_file(self.path)
        filters = SearchFilters(
            headers=[HeaderFilter(key="x-item")],
            cookies=[CookieFilter(key="b", value="2"), CookieFilter(key="c", request=False)],
        )
        self.assertEqual(await self.query.count_requests(filters), 1)
        (row,) = await self.query.search_requests(filters)
        self.assertEqual(row["url"], "http://[2001:db8::1]:8080/a?q=1")
        self.assertEqual(row["path"], "/a?q=1")
        self.assertEqual(row["status_code"], 201)
        self.assertEqual(row["duration_ms"], 8)
        self.assertEqual(row["resp_timestamp"], 8)
        data = await self.details.get_request_details(row["id"])
        self.assertEqual(data["request"]["body"], b"start-end")
        self.assertEqual([h["value"] for h in data["request"]["headers"][:2]], ["a", "b"])
        self.assertTrue(data["response"]["cookies"][0]["http_only"])
        (second,) = await self.query.search_requests(SearchFilters(method="GET"))
        self.assertEqual(second["url"], "ws://[2001:db8::1]:8080/socket")
        self.assertIsNone(second["status_code"])
        self.assertIsNone(second["duration_ms"])
        self.assertEqual(
            await self.query.count_requests(SearchFilters(time_range=TimeRange(end=0))), 1
        )

    async def test_sparse_ids_missing_setup_and_absolute_target(self):
        self.path.write_bytes(
            PREFIX
            + frame(2, bytes.fromhex("01010000000000"), 0)
            + frame(3, b"GET /raw HTTP/1.1\r\nHost: test.invalid:81\r\n\r\n", 0)
            + frame(3, b"GET https://example.test:9443/a?b=c HTTP/1.1\r\n\r\n", 42)
            + event(5, 2**64 - 1, 1, 42)
            + frame(6, b"HTTP/1.1 404 Missing\r\n\r\n", 99)
        )
        await self.indexer.index_file(self.path)
        rows = await self.query.search_requests(SearchFilters())
        self.assertEqual(len(rows), 3)
        data = {row["url"]: await self.details.get_request_details(row["id"]) for row in rows}
        self.assertEqual(data["/raw"]["connection_id"], 0)
        self.assertEqual(data["/raw"]["original_request_id"], 0)
        self.assertEqual(data["/raw"]["port"], 81)
        self.assertEqual(data[None]["status_code"], 404)
        absolute = data["https://example.test:9443/a?b=c"]
        self.assertEqual(absolute["path"], "/a?b=c")
        self.assertEqual(absolute["port"], 9443)
        self.assertIsNone(absolute["req_timestamp"])

    async def test_layered_bodies_before_headers_and_size_limit(self):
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
                await self.indexer.index_file(self.path, force_reindex=True)
                (row,) = await self.query.search_requests(SearchFilters())
                data = await self.details.get_request_details(row["id"])
                for side in ("request", "response"):
                    self.assertEqual(data[side]["body"], expected)
                    self.assertEqual(data[side]["body_size"], len(expected))
                    self.assertEqual(
                        data[side]["body_preview"], expected[:500].decode("utf-8", "replace")
                    )

    async def test_strict_failure_preserves_previous_index(self):
        result = await self.indexer.index_file(self.path)
        initial = await self.tracker.list_files()
        self.path.write_bytes(EXAMPLE + b"\x00")
        with self.assertRaises(DecodeError) as raised:
            await self.indexer.index_file(self.path)
        self.assertEqual(raised.exception.offset, len(EXAMPLE))
        self.assertEqual(await self.tracker.list_files(), initial)
        self.assertEqual(await self.query.count_requests(SearchFilters(method="POST")), 1)
        self.path.write_bytes(PREFIX)
        self.assertEqual((await self.indexer.index_file(self.path))["file_id"], result["file_id"])
        self.assertEqual(await self.query.count_requests(SearchFilters()), 0)
        self.assertEqual(await self.query.get_available_keys(), [])

    async def test_sql_failure_rolls_back_replacement(self):
        await self.indexer.index_file(self.path)
        initial = await self.tracker.list_files()
        conn = await self.db.connect()
        await conn.execute("""
            CREATE TRIGGER reject_insert BEFORE INSERT ON request_headers BEGIN
                SELECT RAISE(ABORT, 'test failure');
            END
        """)
        self.path.write_bytes(EXAMPLE.replace(b"POST", b"HEAD"))
        with self.assertRaisesRegex(sqlite3.IntegrityError, "test failure"):
            await self.indexer.index_file(self.path)
        self.assertEqual(await self.tracker.list_files(), initial)
        self.assertEqual(await self.query.count_requests(SearchFilters(method="POST")), 1)
        self.assertFalse(conn.in_transaction)

    async def test_filename_lookup_is_literal_and_unambiguous(self):
        first = self.path.with_name("a_b.session")
        second = self.path.parent / "other" / first.name
        second.parent.mkdir()
        for path in (first, second):
            path.write_bytes(EXAMPLE)
            await self.indexer.index_file(path)
        self.assertIsNone(await self.tracker.resolve_file_id("%.session"))
        with self.assertRaisesRegex(ValueError, "Ambiguous"):
            await self.tracker.require_file(first.name)
        with self.assertRaises(FileNotFoundError):
            await self.tracker.require_file("missing.session")
        self.assertEqual((await self.tracker.require_file(str(first)))["file_path"], str(first))

    async def test_parallel_imports_share_keys_and_isolate_failures(self):
        paths = [self.path.with_name(f"sample-{n}.session") for n in range(5)]
        for n, path in enumerate(paths):
            path.write_bytes(EXAMPLE + frame(9, identifier=n + 2))
        paths[-1].write_bytes(EXAMPLE[:-1])
        results = await asyncio.gather(
            *(Indexer(self.db).index_file(path) for path in paths), return_exceptions=True
        )
        self.assertIsInstance(results[-1], DecodeError)
        self.assertEqual(len(await self.tracker.list_files()), 4)
        self.assertEqual(await self.query.count_requests(SearchFilters()), 8)
        self.assertEqual(
            await self.query.get_available_keys(),
            [
                {"name": "Content-Length", "usage_count": 8},
                {"name": "Host", "usage_count": 4},
            ],
        )
        await self.tracker.remove_file(results[0]["file_id"])
        self.assertEqual(await self.query.count_requests(SearchFilters()), 6)

    async def test_mcp_stdio_roundtrip(self):
        params = StdioServerParameters(
            command=sys.executable,
            args=[
                "-B",
                "-m",
                "httpcatcher_parser.mcp.cli",
                "--data-dir",
                str(self.path.parent),
                "server",
                "--log-level",
                "warning",
            ],
            env={"PYTHONPATH": os.environ.get("PYTHONPATH", "")},
        )
        async with (
            asyncio.timeout(30),
            stdio_client(params) as (read, write),
            ClientSession(read, write) as client,
        ):
            await client.initialize()
            tools = await client.list_tools()
            self.assertEqual(len(tools.tools), 7)

            async def call(name, **kwargs):
                response = await client.call_tool(name, kwargs)
                self.assertFalse(response.isError, response.content)
                return json.loads(response.content[0].text)

            result = await call("index_file", file_path=str(self.path))
            self.assertEqual(result["requests_added"], 1)
            files = await call("list_files")
            self.assertEqual(files[0]["request_count"], 1)
            search = await call(
                "search_requests", file_ids=[files[0]["id"]], body_search="OK", fields="extended"
            )
            self.assertEqual(search["total"], 1)
            row = search["results"][0]
            self.assertEqual(row["duration_ms"], 20)
            data = await call("get_request_details", request_id=row["id"], detail_level="full")
            self.assertEqual(base64.b64decode(data["response"]["body"]["data"]), b"OK")
            for limit in (0, 1, 2):
                result = await call(
                    "get_request_details",
                    request_id=row["id"],
                    detail_level="response_only",
                    max_body_size=limit,
                )
                side = result["response"]
                if limit == 0:
                    self.assertNotIn("body", side)
                    self.assertEqual(side["body_preview"], "OK")
                else:
                    self.assertNotIn("body_preview", side)
                    self.assertEqual(base64.b64decode(side["body"]["data"]), b"OK"[:limit])
                    self.assertEqual(side["body"]["_truncated"], limit < 2)
            self.assertEqual((await call("get_stats"))["total_requests"], 1)
            self.assertEqual(len(await call("get_available_keys", key_type="header")), 2)
            self.assertEqual(
                await call("autocomplete_key", key_type="header", prefix="ho"), ["Host"]
            )
            self.path.write_bytes(b"bad")
            error = await client.call_tool("index_file", {"file_path": str(self.path)})
            self.assertTrue(error.isError)
            self.assertIn("0x0", error.content[0].text)
            self.assertEqual((await call("get_stats"))["total_requests"], 1)


class ManagementTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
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
