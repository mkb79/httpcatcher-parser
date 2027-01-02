import json
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from tests.fixtures import AUTH_FLOW, EXAMPLE


class CliTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)
        self.path = self.directory / "example.session"
        self.path.write_bytes(EXAMPLE)

    def invoke(self, name: str, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                sys.executable,
                "-B",
                "-m",
                f"httpcatcher_parser.{name}",
                self.path,
                "--outdir",
                self.directory,
                *args,
            ],
            text=True,
            capture_output=True,
        )

    def test_incomplete_frame_keeps_only_complete_metrics(self):
        self.path.write_bytes(EXAMPLE[:-1])
        result = self.invoke("hc_parser", "--report-gaps")
        self.assertEqual(result.returncode, 1)
        self.assertIn("0x140", result.stderr)
        self.assertIn("320/335", result.stdout)
        self.assertIn("15 bytes", (self.directory / "example.gaps.txt").read_text())
        metrics = json.loads((self.directory / "example.metrics.json").read_bytes())
        self.assertTrue(metrics["exchanges"][0]["completed"])
        self.assertIsNone(metrics["connections"][0]["closed_ms"])
        self.assertEqual(self.invoke("hc_har").returncode, 1)
        self.assertFalse((self.directory / "example.har").exists())

    def test_utf8_export_and_payload_opt_in(self):
        for args in [(), ("--include-payload",)]:
            result = self.invoke("hc_har", "--outfile", "custom.har", *args)
            self.assertEqual(result.returncode, 0, result.stderr)
            har = json.loads((self.directory / "custom.har").read_text(encoding="utf-8"))
            (entry,) = har["log"]["entries"]
            self.assertEqual("postData" in entry["request"], bool(args))
            self.assertEqual("text" in entry["response"]["content"], bool(args))

    def test_redaction_is_opt_in_and_does_not_change_the_capture(self):
        self.path.write_bytes(AUTH_FLOW)
        path = self.directory / "example.har"
        self.assertEqual(self.invoke("hc_har", "--redact", "--include-payload").returncode, 2)
        self.assertFalse(path.exists())
        self.assertEqual(self.invoke("hc_har", "--redact").returncode, 0)
        self.assertNotIn("secret-", path.read_text())
        log = json.loads(path.read_bytes())["log"]
        first, second = log["entries"]
        self.assertTrue(log["_redacted"])
        self.assertEqual(first["response"]["cookies"], [{"name": "sid", "value": "[REDACTED]"}])
        self.assertEqual(second["request"]["url"], "https://example.test/")
        self.assertEqual(second["request"]["queryString"], [])
        self.assertNotIn("postData", first["request"])
        self.assertNotIn("text", first["response"]["content"])
        self.assertEqual(self.invoke("hc_parser", "--redact", "--report-gaps").returncode, 0)
        for output in self.directory.iterdir():
            if output != self.path:
                self.assertNotIn("secret-", output.read_text())
                self.assertEqual(output.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.invoke("hc_har", "--include-payload").returncode, 0)
        self.assertIn("secret-cookie", path.read_text())
        self.assertIn("secret-token", path.read_text())
        self.assertEqual(self.path.read_bytes(), AUTH_FLOW)

    def test_neither_command_can_overwrite_its_input(self):
        self.path = self.path.rename(self.directory / "example.txt")
        self.assertNotEqual(self.invoke("hc_parser").returncode, 0)
        self.assertNotEqual(self.invoke("hc_har", "--outfile", self.path.name).returncode, 0)
        self.assertEqual(self.path.read_bytes(), EXAMPLE)

    def test_partial_export_opt_in_marks_the_error_and_keeps_complete_frames(self):
        for tail in (EXAMPLE[:-1], EXAMPLE[:320] + bytes.fromhex("000000ff 00000001")):
            with self.subTest(length=len(tail)):
                self.path.write_bytes(tail)
                result = self.invoke("hc_har", "--allow-partial", "--include-payload")
                self.assertEqual(result.returncode, 1)
                self.assertIn("0x140", result.stderr)
                log = json.loads((self.directory / "example.har").read_bytes())["log"]
                self.assertEqual(log["_decodeError"]["offset"], 320)
                (entry,) = log["entries"]
                self.assertTrue(entry["_completed"])
                self.assertEqual(entry["response"]["content"]["text"], "OK")

    def test_invalid_prefix_does_not_create_partial_har(self):
        self.path.write_bytes(b"bad")
        self.assertEqual(self.invoke("hc_har", "--allow-partial").returncode, 1)
        self.assertFalse((self.directory / "example.har").exists())

    def test_unknown_type_stops_before_later_frames(self):
        self.path.write_bytes(EXAMPLE[:320] + bytes.fromhex("000000ff 00000001") + EXAMPLE[320:])
        result = self.invoke("hc_parser", "--report-gaps")
        self.assertEqual(result.returncode, 1)
        self.assertIn("unsupported type", result.stderr)
        metrics = json.loads((self.directory / "example.metrics.json").read_bytes())
        self.assertTrue(metrics["exchanges"][0]["completed"])
        self.assertIsNone(metrics["connections"][0]["closed_ms"])
        self.assertEqual(self.invoke("hc_har").returncode, 1)
        self.assertFalse((self.directory / "example.har").exists())

    def test_missing_input_or_directory(self):
        for path in (self.directory / "missing.session", self.directory):
            self.path = path
            for command in ("hc_har", "hc_parser"):
                with self.subTest(path=path, command=command):
                    result = self.invoke(command)
                    self.assertEqual(result.returncode, 1)
                    self.assertNotIn("Traceback", result.stderr)

    def test_invalid_decoding_limit(self):
        self.assertEqual(self.invoke("hc_har", "--max-decoded-bytes", "0").returncode, 2)
        self.assertFalse((self.directory / "example.har").exists())
