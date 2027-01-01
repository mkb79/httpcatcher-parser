import base64
import gzip
import json
import zlib
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from httpcatcher_parser.hc_har import har_from_session
from tests.fixtures import EXAMPLE, PREFIX, connection, event, frame, metadata


def request(line: bytes = b"GET /", headers: bytes = b"", *, flags: int = 0) -> bytes:
    data = line + b" HTTP/1.1\r\n" + headers + b"\r\n"
    return metadata(flags=flags) + frame(3, data) + event(5, 1040, len(data))


def response(headers: bytes, body: bytes, status: bytes = b"200 OK") -> bytes:
    data = b"HTTP/1.1 " + status + b"\r\n" + headers + b"\r\n"
    return (
        frame(6, data)
        + event(8, 1060, len(data))
        + frame(7, body[:2])
        + frame(7, body[2:])
        + event(8, 1063, len(body))
    )


class HarTests(TestCase):
    def export(
        self, raw: bytes, *, payload: bool = True, decompress: bool = True, **options
    ) -> dict:
        with TemporaryDirectory() as directory:
            path = Path(directory) / "example.session"
            path.write_bytes(raw)
            har = har_from_session(
                path, include_payload=payload, decompress_response=decompress, **options
            )
        return json.loads(json.dumps(har, allow_nan=False))["log"]

    def test_reference_file_and_timing_sum(self):
        log = self.export(EXAMPLE)
        self.assertEqual(log["version"], "1.2")
        self.assertTrue({"name", "version"} <= log["creator"].keys())
        (entry,) = log["entries"]
        self.assertEqual(entry["startedDateTime"], "1970-01-01T00:00:01.005+00:00")
        self.assertEqual(entry["_firstSendMs"], 1040)
        self.assertEqual(entry["time"], 58)
        start = datetime.fromisoformat(entry["startedDateTime"])
        self.assertEqual(round(start.timestamp() * 1000) + entry["time"], 1063)
        self.assertEqual(
            entry["timings"],
            {"dns": 5, "connect": 30, "ssl": 20, "send": 2, "wait": 18, "receive": 3},
        )
        self.assertEqual(entry["cache"], {})
        self.assertEqual(entry["serverIPAddress"], "192.0.2.1")
        self.assertEqual(entry["connection"], "1")
        req, res = entry["request"], entry["response"]
        self.assertEqual(req["url"], "https://example.test/")
        self.assertEqual(req["method"], "POST")
        self.assertEqual(req["httpVersion"], "HTTP/1.1")
        self.assertEqual((req["headersSize"], req["bodySize"]), (58, 2))
        self.assertEqual(req["postData"]["text"], "Hi")
        self.assertEqual((res["status"], res["statusText"]), (200, "OK"))
        self.assertEqual((res["headersSize"], res["bodySize"]), (38, 2))
        self.assertEqual(res["content"], {"mimeType": "", "size": 2, "text": "OK"})

    def test_form_parameters_cookies_and_redirect(self):
        raw = (
            PREFIX
            + connection()
            + request(
                b"POST /form?a=1&a=#fragment",
                b"Content-Type: application/x-www-form-urlencoded\r\nCookie: a=1; b=2=\r\n",
            )
            + frame(4, b"q=one+two&q=")
            + response(
                b"Location: /next\r\nSet-Cookie: x=1; SameSite=Lax; Secure; HttpOnly\r\n"
                b"Set-Cookie: y=2; Expires=Wed, 21 Oct 2015 07:28:00 GMT\r\n",
                b"",
                b"302 Found",
            )
        )
        (entry,) = self.export(raw)["entries"]
        req, res = entry["request"], entry["response"]
        self.assertEqual(req["url"], "https://example.test/form?a=1&a=")
        self.assertEqual([x["value"] for x in req["queryString"]], ["1", ""])
        self.assertEqual([x["value"] for x in req["cookies"]], ["1", "2="])
        self.assertNotIn("text", req["postData"])
        self.assertEqual([x["value"] for x in req["postData"]["params"]], ["one two", ""])
        self.assertEqual(res["redirectURL"], "/next")
        self.assertEqual(len(res["headers"]), 3)
        self.assertEqual(
            res["cookies"][0],
            {
                "name": "x",
                "value": "1",
                "_sameSite": "Lax",
                "secure": True,
                "httpOnly": True,
            },
        )
        self.assertEqual(res["cookies"][1]["expires"], "2015-10-21T07:28:00+00:00")

    def test_compression_without_including_payload(self):
        text = "Grüße " * 50
        data = text.encode("latin-1")
        body = zlib.compress(gzip.compress(data, mtime=0))
        raw = (
            PREFIX
            + connection()
            + request()
            + response(
                b"Content-Encoding: gzip, deflate\r\nContent-Type: text/plain; charset=iso-8859-1\r\n",
                body,
            )
        )
        for payload in (False, True):
            with self.subTest(payload=payload):
                res = self.export(raw, payload=payload)["entries"][0]["response"]
                content = res["content"]
                self.assertEqual(res["bodySize"], len(body))
                self.assertEqual(content["size"], len(data))
                self.assertEqual(content["compression"], len(data) - len(body))
                self.assertEqual(content.get("text"), text if payload else None)
                self.assertNotIn("encoding", content)

    def test_binary_upload_and_response(self):
        body = b"\xff\x01\x00"
        raw = (
            PREFIX
            + connection()
            + request(b"POST /")
            + frame(4, body)
            + response(b"Content-Type: image/png\r\n", body)
        )
        (entry,) = self.export(raw)["entries"]
        post = entry["request"]["postData"]
        self.assertNotIn("encoding", post)
        self.assertEqual(post["_encoding"], "base64")
        self.assertEqual(base64.b64decode(post["text"]), body)
        content = entry["response"]["content"]
        self.assertEqual(content["encoding"], "base64")
        self.assertEqual(base64.b64decode(content["text"]), body)

    def test_multiple_content_encoding_headers_are_applied_in_reverse(self):
        body = b"testing repeated headers" * 100
        encoded = zlib.compress(gzip.compress(body, mtime=0))
        raw = (
            PREFIX
            + connection()
            + request()
            + response(b"Content-Encoding: gzip\r\nContent-Encoding: deflate\r\n", encoded)
        )
        (entry,) = self.export(raw)["entries"]
        self.assertEqual(entry["response"]["content"]["text"], body.decode())

    def test_trailer_does_not_overwrite_final_headers_or_inflate_body(self):
        trailer = b"Checksum: ok\r\n\r\n"
        raw = (
            PREFIX
            + connection()
            + request()
            + response(b"Content-Type: text/plain\r\n", b"Hi")
            + frame(6, trailer)
            + event(8, 1065, len(trailer))
        )
        res = self.export(raw)["entries"][0]["response"]
        self.assertEqual(res["status"], 200)
        self.assertEqual(res["bodySize"], 2)
        self.assertEqual(res["content"]["mimeType"], "text/plain")
        self.assertEqual(res["_additionalHeaderBytes"], len(trailer))

    def test_encoded_bytes_never_pass_as_decoded_content(self):
        for decompress, data in [(True, b"invalid"), (False, gzip.compress(b"data", mtime=0))]:
            raw = PREFIX + connection() + request() + response(b"Content-Encoding: gzip\r\n", data)
            content = self.export(raw, decompress=decompress)["entries"][0]["response"]["content"]
            self.assertNotIn("compression", content)
            self.assertNotIn("text", content)
            self.assertEqual(base64.b64decode(content["_encodedBodyBase64"]), data)

    def test_authority_and_path_connect_exclude_tunnel_bytes(self):
        for target, url in [
            ("example.test:443", "https://example.test:443"),
            ("/tunnel", "https://example.test/tunnel"),
        ]:
            with self.subTest(target=target):
                raw = (
                    PREFIX
                    + connection()
                    + request(f"CONNECT {target}".encode())
                    + response(b"", b"")
                    + event(5, 1100, 1000)
                    + event(8, 1200, 3000)
                )
                (entry,) = self.export(raw)["entries"]
                req, res = entry["request"], entry["response"]
                self.assertEqual(req["_requestTarget"], target)
                self.assertEqual(req["url"], url)
                self.assertEqual((req["bodySize"], res["bodySize"]), (0, 0))
                self.assertGreater(res["_transferredBytes"], 3000)
                self.assertEqual(entry["timings"]["wait"], 20)
                self.assertEqual(entry["timings"]["receive"], 0)

    def test_url_forms_and_schemes(self):
        for line, flags, expected in [
            (b"GET /a%20b", 0, "http://[2001:db8::1]:8080/a%20b"),
            (b"GET /", 0x81, "ws://[2001:db8::1]:8080/"),
            (b"OPTIONS *", 0, "http://[2001:db8::1]:8080"),
            (b"GET https://other.test/x#abc", 0, "https://other.test/x"),
        ]:
            with self.subTest(line=line):
                raw = PREFIX + connection(b"2001:db8::1", 8080, 0) + request(line, flags=flags)
                (entry,) = self.export(raw)["entries"]
                self.assertEqual(entry["request"]["url"], expected)
                self.assertEqual(entry["timings"]["ssl"], -1)

    def test_no_response_and_connection_reuse(self):
        raw = (
            PREFIX
            + connection()
            + request()
            + metadata(2)
            + frame(3, b"GET /new HTTP/1.1\r\n\r\n", 2)
            + event(5, 1090, 21, 2)
        )
        first, second = self.export(raw)["entries"]
        self.assertEqual(first["response"]["status"], 0)
        self.assertEqual(first["response"]["headersSize"], -1)
        self.assertEqual(first["response"]["bodySize"], -1)
        self.assertEqual(first["_unavailableTimings"], ["wait", "receive"])
        self.assertEqual(
            second["timings"],
            {
                "dns": -1,
                "connect": -1,
                "ssl": -1,
                "send": 0,
                "wait": 0,
                "receive": 0,
            },
        )
        self.assertEqual(second["time"], 0)

    def test_unrepresentable_exchanges_are_reported(self):
        raw = (
            PREFIX
            + request()
            + event(5, 0, 0, 2)
            + frame(3, b"GET https://example.test/ HTTP/1.1\r\n\r\n", 3)
        )
        log = self.export(raw)
        self.assertEqual(log["entries"], [])
        self.assertEqual([x["requestId"] for x in log["_omitted"]], [1, 2, 3])

    def test_missing_stored_body_does_not_erase_transfer_counts(self):
        raw = PREFIX + connection() + request() + response(b"", b"") + event(8, 1070, 2048)
        res = self.export(raw)["entries"][0]["response"]
        self.assertEqual(res["_storedBodyBytes"], 0)
        self.assertEqual(res["bodySize"], 2048)
        self.assertEqual(res["content"], {"mimeType": "", "size": 2048})

    def test_invalid_port_or_timestamp_cannot_produce_a_broken_entry(self):
        for raw in (
            PREFIX + request(b"GET https://example.test:65536/"),
            PREFIX
            + frame(3, b"GET https://example.test/ HTTP/1.1\r\n\r\n")
            + event(5, 2**64 - 1, 1),
        ):
            log = self.export(raw)
            self.assertEqual(log["entries"], [])
            self.assertEqual(log["_omitted"][0]["requestId"], 1)

    def test_reverse_event_timestamps_and_entry_order(self):
        raw = (
            PREFIX
            + connection()
            + request()
            + event(8, 1039, 0)
            + metadata(2)
            + frame(3, b"GET /early HTTP/1.1\r\n\r\n", 2)
            + event(5, 1038, 23, 2)
        )
        early, late = self.export(raw)["entries"]
        self.assertEqual(early["_requestId"], 2)
        self.assertEqual(early["timings"]["connect"], 30)
        self.assertEqual(late["timings"]["connect"], -1)
        self.assertEqual(late["timings"]["wait"], 0)
        self.assertEqual(late["_unavailableTimings"], ["wait"])

    def test_bodyless_responses(self):
        for method, status in [(b"HEAD /", b"200 OK"), (b"GET /", b"304 Not Modified")]:
            raw = (
                PREFIX
                + connection()
                + request(method)
                + response(b"Content-Length: 99\r\n", b"", status)
            )
            res = self.export(raw)["entries"][0]["response"]
            self.assertEqual(res["bodySize"], 0)
            self.assertEqual(res["content"]["size"], 0)

    def test_interim_headers_do_not_count_as_body_bytes(self):
        interim = b"HTTP/1.1 100 Continue\r\n\r\nHTTP/1.1 103 Early Hints\r\nLink: /early\r\n\r\n"
        final = b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n"
        for combined in (True, False):
            for payload in (True, False):
                with self.subTest(combined=combined, payload=payload):
                    raw = PREFIX + connection() + request(b"POST /")
                    if combined:
                        raw += frame(6, interim + final) + event(8, 1060, len(interim + final))
                    else:
                        raw += frame(6, interim) + event(8, 1045, len(interim))
                        raw += frame(4, b"Hi") + event(5, 1050, 2)
                        raw += frame(6, final) + event(8, 1060, len(final))
                    raw += frame(7, b"OK") + event(8, 1063, 2)
                    (entry,) = self.export(raw, payload=payload)["entries"]
                    res = entry["response"]
                    self.assertEqual(res["status"], 200)
                    self.assertEqual(res["headers"], [{"name": "Content-Length", "value": "2"}])
                    self.assertEqual(res["headersSize"], len(final))
                    self.assertEqual(res["_additionalHeaderBytes"], len(interim))
                    self.assertEqual(res["_transferredBytes"], len(final) + len(interim) + 2)
                    self.assertEqual(res["bodySize"], 2)
                    self.assertEqual(res["content"]["size"], 2)
                    self.assertEqual(entry["timings"]["wait"], 20 if combined else 10)
                    self.assertEqual(entry["timings"]["receive"], 3)

    def test_incomplete_exchange_with_only_interim_headers(self):
        interim = b"HTTP/1.1 100 Continue\r\n\r\n"
        raw = (
            PREFIX
            + connection()
            + request(b"POST /")
            + frame(6, interim)
            + event(8, 1050, len(interim))
        )
        (entry,) = self.export(raw)["entries"]
        self.assertEqual(entry["response"]["status"], 0)
        self.assertEqual(entry["response"]["bodySize"], -1)
        self.assertEqual(entry["_unavailableTimings"], ["wait", "receive"])

    def test_first_exportable_request_receives_setup_once(self):
        raw = EXAMPLE[:85] + metadata()
        for identifier in (2, 3):
            block = b"GET / HTTP/1.1\r\n\r\n"
            raw += metadata(identifier) + frame(3, block, identifier)
            raw += event(5, 1040 + identifier, len(block), identifier)
        log = self.export(raw)
        self.assertEqual(log["_omitted"][0]["requestId"], 1)
        first, reused = log["entries"]
        self.assertEqual(first["time"], 35)
        self.assertEqual(first["timings"]["ssl"], 20)
        self.assertEqual(reused["time"], 0)
        self.assertEqual(reused["timings"]["connect"], -1)

    def test_missing_head_response_has_unknown_sizes(self):
        raw = PREFIX + connection() + request(b"HEAD /")
        res = self.export(raw)["entries"][0]["response"]
        self.assertEqual((res["status"], res["headersSize"], res["bodySize"]), (0, -1, -1))

    def test_rejected_connect_has_an_http_body_and_receive_interval(self):
        raw = (
            PREFIX
            + connection()
            + request(b"CONNECT example.test:443")
            + response(b"", b"denied", b"407 Proxy Authentication Required")
        )
        (entry,) = self.export(raw)["entries"]
        self.assertEqual(entry["timings"]["receive"], 3)
        self.assertEqual(entry["response"]["content"]["text"], "denied")

    def test_switching_protocols_stops_http_timings(self):
        raw = (
            PREFIX
            + connection()
            + request(b"GET /chat", flags=1)
            + response(b"Upgrade: websocket\r\n", b"", b"101 Switching Protocols")
            + event(5, 1100, 42)
            + event(8, 1200, 100)
        )
        (entry,) = self.export(raw)["entries"]
        self.assertEqual(entry["response"]["status"], 101)
        self.assertEqual(entry["request"]["bodySize"], 0)
        self.assertEqual(entry["response"]["bodySize"], 0)
        self.assertEqual(entry["timings"]["send"], 0)
        self.assertEqual(entry["timings"]["wait"], 20)
        self.assertEqual(entry["timings"]["receive"], 0)

    def test_request_target_preserves_utf8_and_percent_escapes(self):
        for target in ("/café?q=ü", "/caf%C3%A9?q=%C3%BC"):
            raw = PREFIX + connection() + request(f"GET {target}".encode())
            req = self.export(raw)["entries"][0]["request"]
            self.assertEqual(req["url"], "https://example.test/caf%C3%A9?q=%C3%BC")
            self.assertEqual(req["queryString"], [{"name": "q", "value": "ü"}])
        raw = PREFIX + request("GET https://bücher.test:8443/über".encode())
        req = self.export(raw)["entries"][0]["request"]
        self.assertEqual(req["url"], "https://xn--bcher-kva.test:8443/%C3%BCber")
        raw = PREFIX + connection() + request(b"GET /bad\xff%")
        self.assertEqual(
            self.export(raw)["entries"][0]["request"]["url"], "https://example.test/bad%FF%25"
        )

    def test_nonprinting_unicode_is_text_in_json(self):
        text = '{"value":"\u00a0\ufeff\u200d\u2028"}'
        raw = (
            PREFIX
            + connection()
            + request(b"POST /", b"Content-Type: application/json\r\n")
            + frame(4, text.encode())
            + response(b"Content-Type: application/json\r\n", text.encode())
        )
        (entry,) = self.export(raw)["entries"]
        post = entry["request"]["postData"]
        self.assertEqual(post["text"], text)
        self.assertNotIn("_encoding", post)
        self.assertEqual(entry["response"]["content"]["text"], text)

    def test_gzip_body_before_headers_and_interleaving(self):
        data = b"abcdefghij" * 50
        encoded = gzip.compress(data, mtime=0)
        headers = b"HTTP/1.1 200 OK\r\nContent-Encoding: x-gzip\r\n\r\n"
        raw = (
            PREFIX
            + connection()
            + request()
            + frame(7, encoded[:3])
            + metadata(2)
            + frame(3, b"GET /other HTTP/1.1\r\n\r\n", 2)
            + event(5, 1041, 23, 2)
            + frame(7, b"other", 2)
            + frame(6, headers)
            + frame(7, encoded[3:])
            + event(8, 1060, len(headers) + len(encoded))
        )
        for payload in (False, True):
            first, second = self.export(raw, payload=payload)["entries"]
            res = first["response"]
            self.assertEqual(res["content"]["size"], len(data))
            self.assertEqual(res["bodySize"], len(encoded))
            self.assertEqual(res["content"].get("text"), data.decode() if payload else None)
            self.assertEqual(second["response"]["bodySize"], 5)

    def test_decoding_limit_keeps_only_original_encoded_bytes(self):
        data = gzip.compress(b"a" * 10000, mtime=0)
        raw = PREFIX + connection() + request() + response(b"Content-Encoding: gzip\r\n", data)
        for payload in (False, True):
            (entry,) = self.export(raw, payload=payload, max_decoded_bytes=9999)["entries"]
            content = entry["response"]["content"]
            self.assertIn("limit", content["comment"])
            self.assertNotIn("compression", content)
            self.assertNotIn("text", content)
            self.assertEqual(content["size"], len(data))
            self.assertEqual("_encodedBodyBase64" in content, payload)
            if payload:
                self.assertEqual(base64.b64decode(content["_encodedBodyBase64"]), data)
