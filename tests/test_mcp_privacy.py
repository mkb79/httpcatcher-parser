"""Cross-check raw storage and the restricted MCP view with synthetic captures."""

import gzip
import json
import os
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import SkipTest, TestCase

from tests.fixtures import PREFIX, event, frame

if find_spec("mcp") is None:
    raise SkipTest("Install the mcp extra for projection tests")

from httpcatcher_parser.mcp.body_store import EXTERNAL_THRESHOLD
from httpcatcher_parser.mcp.database import open_database
from httpcatcher_parser.mcp.detail_fetcher import DetailFetcher
from httpcatcher_parser.mcp.file_tracker import FileTracker
from httpcatcher_parser.mcp.indexer import Indexer
from httpcatcher_parser.mcp.query_engine import SearchFilters
from httpcatcher_parser.mcp.tools import Details, ServerOptions, Trace, execute


class StorageTests(TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.path = root / "sample.session"
        self.db = self.enterContext(open_database(root / "test.db", create=True))
        self.raw = DetailFetcher(self.db)
        self.indexer = Indexer(self.db)

    def index(self, data):
        self.path.write_bytes(PREFIX + data)
        return self.indexer.index_file(self.path)

    def details(self, row=1, **kw):
        return execute(self.db, Details(request_id=row, detail_level="full", **kw), ServerOptions())

    def test_interleaved_ranges_threshold_and_page_boundaries(self):
        size = EXTERNAL_THRESHOLD
        req = b"b" * (size - 1)
        resp = b"a" * 23 + b"z" * (size - 23)
        self.index(
            frame(3, b"POST / HTTP/1.1\r\n\r\n")
            + frame(7, resp[:23])
            + frame(4, req)
            + frame(7)
            + frame(7, resp[23:])
        )
        self.assertEqual(
            tuple(
                self.db.execute(
                    "SELECT length(req_body_blob),length(resp_body_blob) FROM request_bodies"
                ).fetchone()
            ),
            (size - 1, 0),
        )
        self.assertEqual(self.db.execute("SELECT count(*) FROM body_ranges").fetchone()[0], 2)
        for offset in (0, 21, 23, 2000, size - 6):
            row = self.raw.get_request_details(1, body_offset=offset, body_limit=50)
            self.assertEqual(row["request"]["body"], req[offset : offset + 50])
            self.assertEqual(row["response"]["body"], resp[offset : offset + 50])
            self.assertEqual(row["response"]["body_preview"], resp[:500].decode())
        self.assertEqual(self.raw.get_request_details(1)["response"]["body"], resp)
        self.assertEqual(self.details()["response"]["body"]["data"], "[REDACTED]")
        self.assertNotIn("body", self.details(body_offset=80)["response"])
        self.index(frame(3, b"GET / HTTP/1.1\r\n\r\n"))
        self.assertEqual(self.db.execute("SELECT count(*) FROM body_ranges").fetchone()[0], 0)

    def test_changed_source_with_same_length_and_mtime_is_refused(self):
        data = frame(3, b"POST / HTTP/1.1\r\n\r\n") + frame(4, b"c" * EXTERNAL_THRESHOLD)
        self.index(data)
        before = self.path.stat()
        with self.path.open("r+b") as f:
            f.seek(-1, os.SEEK_END)
            f.write(b"x")
        os.utime(self.path, ns=(before.st_atime_ns, before.st_mtime_ns))
        with self.assertRaisesRegex(OSError, "changed"):
            self.raw.get_request_details(1, body_limit=2)
        self.path.unlink()
        with self.assertRaises(FileNotFoundError):
            self.raw.get_request_details(1, body_limit=2)
        self.assertEqual(self.details()["request"]["body"]["data"], "[REDACTED]")
        self.path.write_bytes(PREFIX + data)
        self.assertEqual(self.raw.get_request_details(1, body_limit=2)["request"]["body"], b"cc")

    def test_encoded_bodies_remain_in_sqlite(self):
        payload = b"d" * EXTERNAL_THRESHOLD
        self.index(
            frame(3, b"PUT / HTTP/1.1\r\nContent-Encoding: gzip\r\n\r\n")
            + frame(4, gzip.compress(payload))
            + frame(6, b"HTTP/1.1 200 OK\r\nContent-Encoding: unknown\r\n\r\n")
            + frame(7, payload)
        )
        self.path.unlink()
        self.assertEqual(self.db.execute("SELECT count(*) FROM body_ranges").fetchone()[0], 0)
        data = self.raw.get_request_details(1)
        for side in ("request", "response"):
            self.assertEqual(data[side]["body"], payload)
            self.assertEqual(self.details()[side]["body"]["data"], "[REDACTED]")

    def test_json_form_cookie_url_trace_and_lifecycle(self):
        token = "prefix-test-value-1234567890987654321"
        source = json.dumps(
            {"payload": [{"access_token": token, "password": "A" * 44, "pin": 9213}], "echo": token}
        )
        wire = (
            frame(3, b"GET /login HTTP/1.1\r\n\r\n")
            + frame(
                6,
                b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Encoding: gzip\r\n\r\n",
            )
            + frame(7, gzip.compress(source.encode()))
            + event(8, 3, 100)
            + frame(
                3,
                (
                    f"POST /login?access_token={token} HTTP/1.1\r\nContent-Type: application/x-www-form-urlencoded\r\n"
                    f"Authorization: Bearer {token}\r\nCookie: sid={token}\r\n\r\n"
                ).encode(),
                2,
            )
            + frame(4, ("token=" + token.replace("-", "%2D")).encode(), 2)
            + event(5, 9, 10, 2)
        )
        self.index(wire)
        data = self.details()
        view = data["response"]["body"]["data"]
        parsed = json.loads(view)["payload"][0]
        ref = parsed["access_token"]
        self.assertRegex(ref, r"^\[secret:[0-9a-f]{32}\]$")
        self.assertNotIn(token, json.dumps([data, self.details(2)]))
        self.assertNotIn('"pin":9213', view)
        self.assertRegex(parsed["pin"], r"^\[secret:")
        self.assertEqual(self.raw.get_request_details(1)["response"]["body"].decode(), source)
        self.assertEqual(self.details(body_format="preview")["response"]["body_preview"], view)
        chunks = []
        while True:
            result = self.details(body_offset=len("".join(chunks)), max_body_size=7)
            part = result["response"]["body"]
            chunks.append(part["data"])
            if part["next_offset"] is None:
                break
        self.assertEqual("".join(chunks), view)
        other = self.details(2)
        self.assertIn(ref, other["url"])
        self.assertEqual(other["request"]["body"]["data"], "token=" + ref)
        self.assertEqual(other["request"]["cookies"][0]["value"], ref)

        def trace(alias, chars=0, **kw):
            return execute(
                self.db, Trace(secret_ref=alias, **kw), ServerOptions(secret_prefix_chars=chars)
            )

        page = trace(ref, limit=1)
        self.assertEqual(page["next_offset"], 1)
        self.assertNotIn("prefix", page["occurrences"][0])
        self.assertEqual(page["occurrences"][0]["field"], "body.payload[0].access_token")
        rest = trace(page["secret_ref"], 4, offset=1)
        self.assertIsNone(rest["next_offset"])
        self.assertTrue(any(x.get("prefix") == "pref" for x in rest["occurrences"]))
        for key in ("password", "pin"):
            self.assertNotIn("prefix", trace(parsed[key], 4)["occurrences"][0])
        self.assertFalse(trace(ref, file_id=2)["occurrences"])
        self.assertEqual(len(trace(ref)["occurrences"]), 6)
        self.indexer.index_file(self.path, force_reindex=True)
        self.assertEqual(self.details(3)["response"]["body"]["data"], view)
        self.assertEqual(len(trace(ref)["occurrences"]), 6)
        self.assertEqual(trace(ref)["occurrences"][0]["request_id"], 3)
        FileTracker(self.db).remove_file(1)
        self.assertFalse(trace(ref)["occurrences"])

    def test_unknown_formats_and_malformed_input_fail_closed(self):
        for i, (mime, data) in enumerate(
            [
                ("application/json", b'{"token":"private-value"'),
                ("application/octet-stream", b"\x00private-value"),
                ("multipart/form-data", b"private-value"),
                ("text/html", b"<html>private-value</html>"),
                ("text/plain", b"private-value" * 100000),
                ("application/json", b"[" * 50 + b'"private-value"' + b"]" * 50),
            ],
            1,
        ):
            self.index(
                frame(
                    3,
                    f"POST /login?private-value HTTP/1.1\r\nContent-Type: {mime}\r\n\r\n".encode(),
                )
                + frame(4, data)
            )
            self.assertEqual(self.details(i)["request"]["body"]["data"], "[REDACTED]")
            self.assertNotIn("private-value", json.dumps(self.details(i, body_format="preview")))
            result = execute(
                self.db,
                SearchFilters(body_search="private-value", include_total=True),
                ServerOptions(),
            )
            self.assertEqual(result["total"], 0)

    def test_reference_scope_and_failed_replacement(self):
        message = frame(3, b"GET / HTTP/1.1\r\nAuthorization: Bearer synthetic-value\r\n\r\n")
        self.index(message + event(5, 500, 40))
        second = self.path.with_name("second.session")
        second.write_bytes(PREFIX + message + event(5, 100, 40))
        self.indexer.index_file(second)

        def marker(db):
            return execute(db, Details(request_id=1, detail_level="headers_only"), ServerOptions())[
                "request"
            ]["headers"][0]["value"].split()[1]

        ref = marker(self.db)
        with open_database(self.path.with_name("another.db"), create=True) as db:
            Indexer(db).index_file(self.path)
            self.assertNotEqual(ref, marker(db))
        with self.assertRaises(ValueError):
            self.index(message + b"\x00")
        trace = execute(self.db, Trace(secret_ref=ref), ServerOptions())
        self.assertEqual([o["file_id"] for o in trace["occurrences"]], [2, 1])
        scoped = execute(self.db, Trace(secret_ref=ref, file_id=1), ServerOptions())
        self.assertEqual([o["file_id"] for o in scoped["occurrences"]], [1])

    def test_no_guessing_from_metadata_or_value_filters(self):
        self.index(
            frame(
                3,
                b"GET /private-value?q=private-value HTTP/1.1\r\n"
                b"X-API-Key: private-value\r\n"
                b"Cookie: sid=private-value\r\n\r\n",
            )
            + frame(
                6, b"HTTP/1.1 200 OK\r\nSet-Cookie: sid=private-value; Path=/private-value\r\n\r\n"
            )
        )
        row = self.details()
        self.assertNotIn("private-value", json.dumps(row))
        ref = row["request"]["headers"][0]["value"]
        self.assertIn(ref, row["url"])
        self.assertEqual(row["response"]["cookies"][0]["value"], ref)
        self.assertNotIn("path", row["response"]["cookies"][0])
        for key in ("url", "path"):
            for value, total in (("private", 0), (ref, 1)):
                page = execute(
                    self.db,
                    SearchFilters(
                        **{key: value},
                        include_total=True,
                        fields="custom",
                        custom_fields=["url", "path"],
                    ),
                    ServerOptions(),
                )
                self.assertEqual(page["total"], total)
                self.assertNotIn("private-value", json.dumps(page))
