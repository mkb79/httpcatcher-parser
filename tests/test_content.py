import gzip
import zlib
from importlib.util import find_spec
from unittest import TestCase, skipUnless

from httpcatcher_parser.content import BLOCK_SIZE, ContentError, decode_content


class ContentTests(TestCase):
    def assert_decoding(self, encoding: str, encoded: bytes, decoded: bytes):
        # Split the prefix, compressed stream and checksum across boundaries.
        chunks = [encoded[:1], encoded[1:3], encoded[3:-1], encoded[-1:]]
        for include in (True, False):
            with self.subTest(encoding=encoding, include=include):
                result = decode_content(
                    chunks, encoding, limit=len(decoded), include_payload=include
                )
                self.assertEqual(result, (len(decoded), decoded if include else None))
                with self.assertRaisesRegex(ContentError, "limit"):
                    decode_content(
                        chunks, encoding, limit=len(decoded) - 1, include_payload=include
                    )
                with self.assertRaises(ContentError):
                    decode_content(
                        chunks[:-1], encoding, limit=len(decoded), include_payload=include
                    )

    def test_deflate_and_gzip(self):
        data = b"stream" * BLOCK_SIZE
        for window in (15, -15):
            self.assert_decoding("deflate", zlib.compress(data, wbits=window), data)
        for coding in ("gzip", "x-gzip"):
            self.assert_decoding(coding, gzip.compress(data, mtime=0), data)

    def test_concatenated_gzip_members_share_the_limit(self):
        first, second = b"a" * BLOCK_SIZE, b"b" * BLOCK_SIZE
        combined = gzip.compress(first, mtime=0) + b"\0" + gzip.compress(second, mtime=0)
        self.assert_decoding("gzip", combined, first + second)

    def test_raw_deflate_can_buffer_output_after_consuming_all_input(self):
        data = b"a" * (BLOCK_SIZE + 1)
        encoded = zlib.compress(data, wbits=-15)
        result = decode_content([encoded], "deflate", limit=len(data), include_payload=True)
        self.assertEqual(result, (len(data), data))

    @skipUnless(find_spec("brotli"), "Install the project's Brotli dependency")
    def test_brotli_drains_all_output(self):
        import brotli

        data = b"content" * BLOCK_SIZE
        self.assert_decoding("br", brotli.compress(data), data)

    def test_intermediate_layer_is_limited_even_when_final_output_is_small(self):
        encoded = zlib.compress(gzip.compress(b"tiny", mtime=0))
        with self.assertRaisesRegex(ContentError, "limit"):
            decode_content([encoded], "gzip, deflate", limit=8, include_payload=False)

    def test_rejects_excessive_nesting_or_unknown_codings(self):
        for encoding in ("unrecognized", "gzip," * 40 + "br"):
            with self.subTest(encoding=encoding), self.assertRaises(ContentError):
                decode_content([b"body"], encoding, limit=128, include_payload=False)
