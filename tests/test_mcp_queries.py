"""Exercise the MCP analysis tools against synthetic captures only."""

import json
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import SkipTest, TestCase

from tests.fixtures import PREFIX, connection, event, frame, metadata

if find_spec("mcp") is None:
    raise SkipTest("Install the mcp extra for analysis tests")

from pydantic import ValidationError

from httpcatcher_parser.mcp.database import open_database
from httpcatcher_parser.mcp.file_tracker import FileTracker
from httpcatcher_parser.mcp.indexer import Indexer
from httpcatcher_parser.mcp.tools import TOOLS, ServerOptions, execute


def exchange(
    i,
    when,
    path="/users/123",
    *,
    headers="",
    response_headers="",
    status=200,
    body=b"",
    reply=b"",
    delay=10,
):
    data = metadata(i) + frame(3, f"GET {path} HTTP/1.1\r\n{headers}\r\n".encode(), i)
    if when is not None:
        data += event(5, when, 10, i)
    if body:
        data += frame(4, body, i)
    if status is not None:
        data += frame(6, f"HTTP/1.1 {status} OK\r\n{response_headers}\r\n".encode(), i)
        if when is not None:
            data += event(8, when + delay, 10, i)
        if reply:
            data += frame(7, reply, i)
    return data + frame(9, identifier=i)


class AnalysisTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.db = self.enterContext(open_database(self.root / "index.db", create=True))
        self.indexer = Indexer(self.db)

    def capture(self, *items, name="one"):
        path = self.root / name
        path.write_bytes(PREFIX + connection() + b"".join(items))
        self.indexer.index_file(path)

    def call(self, tool, **params):
        inputs, outputs, _ = TOOLS[tool]
        result = execute(self.db, inputs.model_validate(params), ServerOptions())
        outputs.model_validate(result)
        self.assertNotIn("never-expose", json.dumps(result))
        return result

    def search(self, **params):
        page = self.call("search_requests", include_total=True, sort_desc=False, **params)
        self.assertEqual(page["total"], page["count"])
        return [r["id"] for r in page["results"]]

    def test_graph_follows_response_to_request_without_time_travel(self):
        self.capture(
            exchange(1, 100, response_headers="Set-Cookie: sid=never-expose-a\r\n"),
            exchange(
                2,
                120,
                headers="Cookie: sid=never-expose-a\r\n",
                reply=b'{"access_token":"never-expose-b"}',
            ),
            exchange(3, 140, headers="Authorization: Bearer never-expose-b\r\n"),
            exchange(4, 90, headers="Cookie: sid=never-expose-a\r\n"),
            exchange(5, None, headers="Cookie: sid=never-expose-a\r\n"),
        )
        self.capture(exchange(1, 180, headers="Cookie: sid=never-expose-a\r\n"), name="two")

        def edges(row, **opts):
            graph = self.call("trace_request", request_id=row, **opts)
            return [
                (e["source_request_id"], e["target_request_id"], e["depth"]) for e in graph["links"]
            ]

        self.assertEqual(edges(1, direction="downstream"), [(1, 2, 1), (2, 3, 2)])
        self.assertEqual(edges(3, direction="upstream"), [(2, 3, 1), (1, 2, 2)])
        self.assertEqual(edges(2), [(1, 2, 1), (2, 3, 1)])
        self.assertEqual(edges(1, max_depth=1), [(1, 2, 1)])
        self.assertEqual(edges(1, direction="upstream"), [])
        self.assertIn((1, 6, 1), edges(1, same_session=False))
        self.assertTrue(self.call("trace_request", request_id=1, limit=1)["truncated"])
        self.assertTrue(self.call("trace_request", request_id=5)["untimed_fields"])
        self.assertEqual(
            self.search(
                secret_ref=self.call("trace_request", request_id=2)["links"][0]["secret_ref"],
                file_ids=[1],
            ),
            [5, 4, 1, 2],
        )

    def test_timeline_ties_neighbors_and_session_scope(self):
        self.capture(
            exchange(1, 10), exchange(2, 30), exchange(3, 30), exchange(4, 80), exchange(5, None)
        )
        self.capture(exchange(1, 25), name="two")
        local = self.call("get_timeline", request_id=2, before=1, after=1)
        self.assertEqual([e["request_id"] for e in local["events"]], [1, 2, 3])
        self.assertEqual([e["offset_ms"] for e in local["events"]], [-20, 0, 0])
        self.assertTrue(local["has_more_after"])
        self.assertFalse(local["has_more_before"])
        all_files = self.call("get_timeline", request_id=2, before=1, after=0, same_session=False)
        self.assertEqual([e["request_id"] for e in all_files["events"]], [6, 2])
        self.assertTrue(all_files["has_more_before"])
        with self.assertRaises(ValueError):
            self.call("get_timeline", request_id=5)

    def test_endpoint_grouping_signals_and_rates(self):
        self.capture(
            exchange(
                1, 0, "/users/1?q=never-expose", headers="Authorization: Bearer never-expose\r\n"
            ),
            exchange(2, 100, "/users/2", headers="X-API-Key: never-expose\r\n", status=403),
            exchange(3, 200, "/users/3", headers="Cookie: theme=never-expose\r\n", status=None),
            exchange(4, 300, "/orders/15"),
            exchange(5, 400, "/products/15"),
            exchange(6, 500, "/login", status=None),
        )
        data = self.call("list_endpoints", host="EXAMPLE.test", method="get", limit=1)
        self.assertEqual(data["next_offset"], 1)
        summary = data["endpoints"][0]
        self.assertEqual(summary["endpoint"], "/users/{id}")
        self.assertEqual(summary["requests"], 3)
        self.assertEqual(summary["with_cookies"], 1)
        self.assertEqual(summary["with_auth"], 2)
        self.assertEqual(summary["auth_signals"], ["api_key", "bearer"])
        self.assertEqual(summary["unanswered"], 1)
        self.assertEqual(summary["error_rate"], 0.5)
        extras = self.call("list_endpoints", offset=1)["endpoints"]
        self.assertEqual(len(extras), 3)
        self.assertNotIn("products", json.dumps(extras))
        self.assertIsNone(next(r["error_rate"] for r in extras if r["endpoint"] == "/login"))
        self.assertFalse(self.call("list_endpoints", file_id=2)["endpoints"])

    def test_json_types_arrays_pagination_and_paths(self):
        self.capture(
            exchange(
                1,
                1,
                reply=b'{"items":[{"x":1,"a.b":true},{"x":"never-expose","age":null}],"ratio":0.5}',
            ),
            exchange(2, 10, body=b'{"items":[{"x":123}]}', reply=b'{"items":[]}'),
            exchange(3, 20, body=b'{"items":'),
        )
        result = self.call("get_body_schema", request_ids=[1, 2], direction="response")
        fields = {v["path"]: v for v in result["fields"]}
        self.assertEqual(fields["$.items[*].x"]["types"], ["integer", "string"])
        self.assertEqual(fields["$.items[*].x"]["occurrences"], 2)
        self.assertTrue(fields["$.items[*].x"]["protected"])
        self.assertTrue(fields["$.items[*].age"]["optional"])
        self.assertEqual(fields['$.items[*]["a.b"]']["types"], ["boolean"])
        self.assertEqual(fields["$.ratio"]["types"], ["number"])
        self.assertEqual(fields["$.items[*].age"]["types"], ["null"])
        self.assertFalse(fields["$.items"]["optional"])
        self.assertEqual(self.search(json_path="items[].x"), [1, 2])
        self.assertEqual(self.search(json_path="$.items[*].x", body_in_request=False), [1])
        self.assertEqual(self.search(json_path="$.items[*].x", body_in_response=False), [2])
        self.assertEqual(self.search(json_path='$.items[*]["a.b"]'), [1])
        page = self.call("get_body_schema", request_id=1, limit=2)
        self.assertEqual(page["next_offset"], 2)
        self.assertEqual(
            self.call("get_body_schema", request_id=3, direction="request")["bodies"][0]["state"],
            "unavailable",
        )
        self.capture(exchange(1, 1, reply=b'{"changed":true}'))
        self.assertEqual(self.search(json_path="items"), [])
        self.assertEqual(self.search(json_path="changed"), [4])
        FileTracker(self.db).remove_file(1)
        for table in ("json_fields", "request_analysis"):
            self.assertEqual(self.db.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0)

    def test_comparison_duplicate_fields_and_hidden_changes(self):
        self.capture(
            exchange(
                1,
                1,
                headers="Date: never-expose-old\r\nX-Item: one\r\nX-Item: two\r\nCookie: sid=never-expose-1\r\n",
                reply=b'{"value":1}',
            ),
            exchange(
                2,
                20,
                headers="date: never-expose-new\r\nx-item: one\r\nCookie: sid=never-expose-2\r\n",
                reply=b'{"value":true}',
                delay=90,
                status=401,
            ),
            exchange(3, 120, headers="Date: never-expose-old\r\n"),
        )
        result = self.call("compare_requests", request_ids=[1, 2, 3])
        diff = {r["field"]: r for r in result["changes"] if r["request_id"] == 2}
        self.assertNotIn("request.header.date", diff)
        self.assertEqual(diff["request.header.x-item#2"]["change"], "removed")
        self.assertEqual(diff["request.cookie.sid"]["change"], "changed")
        self.assertEqual(diff["response.schema.$.value"]["after"], "boolean")
        self.assertEqual(diff["status_code"]["after"], 401)
        self.assertEqual(diff["duration_ms"]["after"], 90)
        full = self.call("compare_requests", request_ids=[1, 2], ignore_volatile=False)
        date = next(c for c in full["changes"] if c["field"] == "request.header.date")
        self.assertEqual(date["before"], "[REDACTED]")
        self.assertEqual(date["after"], "[REDACTED]")
        page = self.call("compare_requests", request_ids=[1, 2, 3], limit=1, offset=1)
        self.assertEqual(page["changes"], result["changes"][1:2])
        self.assertEqual(page["next_offset"], 2)

    def test_combined_search_and_false_filters(self):
        self.capture(
            exchange(
                1,
                10,
                headers="Cookie: sid=never-expose\r\n",
                body=b'{"key":"never-expose"}',
                delay=50,
            ),
            exchange(2, 20, headers="Cookie: theme=never-expose\r\n", status=None),
            exchange(3, 30, reply=b'{"value":1}'),
        )
        ref = self.call("get_request_details", request_id=1, detail_level="full")["request"][
            "cookies"
        ][0]["value"]
        self.assertEqual(
            self.search(
                file_ids=[1],
                secret_ref=ref,
                connection_id=1,
                has_auth=True,
                has_response=True,
                has_cookies=True,
                duration_min_ms=50,
                body_size_min=15,
                json_path="$.key",
            ),
            [1],
        )
        self.assertEqual(self.search(has_auth=False, has_cookies=True, has_response=False), [2])
        self.assertEqual(self.search(has_cookies=False, has_response=True), [3])
        self.assertEqual(self.search(body_size_min=2, body_in_request=False), [3])
        self.assertFalse(self.search(connection_id=2))
        self.assertFalse(self.search(duration_min_ms=51))

    def test_invalid_queries(self):
        for name, params in [
            ("trace_request", dict(request_id=1, max_depth=6)),
            ("get_timeline", dict(request_id=1, before=-1)),
            ("list_endpoints", dict(limit=0)),
            ("compare_requests", dict(request_ids=[1, 1])),
            ("get_body_schema", dict(request_id=1, request_ids=[2])),
            ("search_requests", dict(secret_ref="never-expose")),
            ("search_requests", dict(json_path="$.x' OR 1=1")),
            ("search_requests", dict(json_path="$", body_in_request=False, body_in_response=False)),
        ]:
            with self.subTest(name=name), self.assertRaises(ValidationError):
                self.call(name, **params)

    def test_masked_paths_do_not_collapse_or_disclose_keys(self):
        data = (
            b'{"0":"token-value-aaaaaaaa","1":"token-value-bbbbbbbb","hidden key":1,"id":2,"a.b":3}'
        )
        self.capture(exchange(1, 10, reply=data), exchange(2, 20, reply=data))
        views = []
        for i in [1, 2]:
            result = self.call("get_request_details", request_id=i, detail_level="full")
            text = result["response"]["body"]["data"]
            self.assertNotIn("hidden key", text)
            self.assertNotIn("token-value", text)
            views.append(json.loads(text))
        self.assertEqual(len(views[0]), 5)
        self.assertEqual(views[0], views[1])
        fields = self.call("get_body_schema", request_id=1)["fields"]
        self.assertEqual(len(fields), 6)
        for f in fields:
            self.assertEqual(len(self.search(json_path=f["path"])), 2)
        self.assertEqual(len(self.search(json_path='$["id"]')), 2)
        self.assertEqual(len(self.search(json_path='$["a.b"]')), 2)
        self.assertFalse(self.search(json_path="$.a.b"))

    def test_duplicate_keys_cannot_hide_missing_members(self):
        self.capture(exchange(1, 1, reply=b'{"items":[{"x":1,"x":2},{}]}'))
        fields = self.call("get_body_schema", request_id=1)["fields"]
        key = next(f for f in fields if f["path"] == "$.items[*].x")
        self.assertTrue(key["optional"])
        self.assertEqual(key["occurrences"], 2)

    def test_empty_cookie_method_and_hidden_key_counts(self):
        headers = "Cookie: theme=\r\nX-" + "A" * 30 + ": 1\r\nX-" + "B" * 30 + ": 2\r\n"
        self.capture(exchange(1, 10, headers=headers), exchange(2, 20).replace(b"GET ", b"ACL "))
        self.assertEqual(self.search(has_cookies=True, method="get"), [1])
        self.assertEqual(self.search(method="acl"), [2])
        self.assertEqual(
            self.call("list_endpoints", method="GET")["endpoints"][0]["with_cookies"], 1
        )
        keys = self.call("get_available_keys", key_type="header")["keys"]
        self.assertEqual([k["usage_count"] for k in keys if k["name"] == "[REDACTED]"], [2])
        self.assertEqual(
            self.call("autocomplete_key", key_type="header", prefix="[")["names"], ["[REDACTED]"]
        )

    def test_utf8_location_matches_later_request(self):
        self.capture(
            exchange(1, 1, response_headers="Location: /users/Jürgen\r\n"),
            exchange(2, 50, path="/users/Jürgen"),
        )
        links = self.call("trace_request", request_id=1)["links"]
        self.assertEqual(
            [(x["source_request_id"], x["target_request_id"]) for x in links], [(1, 2)]
        )

    def test_literal_dotted_names_keep_sensitive_references(self):
        self.capture(exchange(1, 1, reply=b'{"auth.code":"1234","api-key":"short"}'))
        data = self.call("get_request_details", request_id=1, detail_level="full")
        body = json.loads(data["response"]["body"]["data"])
        for value in body.values():
            self.assertRegex(value, r"^\[secret:[a-f0-9]{32}\]$")
