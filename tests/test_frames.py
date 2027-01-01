from io import BytesIO
from unittest import TestCase

from httpcatcher_parser import DecodeError, FrameType, Session, iter_frames
from httpcatcher_parser.frames import (
    ConnectionClosed,
    ConnectionSetup,
    Destination,
    RequestMetadata,
    TransferEvent,
    TruncatedFrame,
    UnsupportedFrameType,
)
from tests.fixtures import EXAMPLE, PREFIX, connection, event, frame, metadata


class DecoderTests(TestCase):
    def test_reference_file(self):
        frames = list(iter_frames(BytesIO(EXAMPLE)))
        self.assertEqual(
            [f.offset for f in frames],
            [2, 53, 85, 100, 166, 186, 196, 216, 262, 282, 292, 312, 320],
        )
        self.assertEqual(frames[-1].end, 336)
        self.assertEqual({f.type for f in frames}, set(FrameType))
        self.assertEqual(
            frames[0].payload, Destination(1000, 1005, 443, b"example.test", b"192.0.2.1")
        )
        self.assertEqual(frames[1].payload, ConnectionSetup(1005, 1015, 1035))
        self.assertEqual(frames[2].payload, RequestMetadata(1, 1, 0, False, 1))
        self.assertEqual(frames[4].payload, TransferEvent(1040, 58))
        self.assertEqual(frames[5].payload, b"Hi")
        self.assertEqual(frames[9].payload, b"OK")
        self.assertIsNone(frames[-2].payload)
        self.assertEqual(frames[-1].payload, ConnectionClosed(1100))

    def test_http_bytes_are_opaque(self):
        data = bytes(65536) + frame(9) + b"\r\n\r\n" + PREFIX + frame(10, bytes(8))
        for kind in (3, 4, 6, 7):
            with self.subTest(kind=kind):
                raw = PREFIX + frame(kind, data, 0xFFFFFFFF) + frame(kind)
                first, second = iter_frames(BytesIO(raw))
                self.assertEqual(first.id, 0xFFFFFFFF)
                self.assertEqual(first.payload, data)
                self.assertEqual(first.end, second.offset)
                self.assertEqual(second.payload, b"")
                self.assertEqual(second.end, len(raw))

    def test_full_width_values_and_raw_host(self):
        raw = PREFIX + connection(b"\xff") + event(5, 2**64 - 1, 2**32 - 1)
        destination, _, send = iter_frames(BytesIO(raw))
        self.assertEqual(destination.payload.host, b"\xff")
        self.assertEqual(send.payload, TransferEvent(2**64 - 1, 2**32 - 1))

    def test_prefix_and_clean_eof(self):
        self.assertEqual(list(iter_frames(BytesIO(PREFIX))), [])
        for raw in (b"", PREFIX[:1], b"\x00\x01", b"\x01\x01" + frame(9)):
            with self.subTest(raw=raw), self.assertRaises(DecodeError) as caught:
                list(iter_frames(BytesIO(raw)))
            self.assertEqual(caught.exception.offset, 0)

    def test_truncation_at_each_byte_preserves_previous_frame(self):
        tail = frame(5, bytes(12))
        for cut in range(1, len(tail)):
            frames = iter_frames(BytesIO(PREFIX + frame(9) + tail[:cut]))
            self.assertIs(next(frames).type, FrameType.COMPLETED)
            with self.subTest(cut=cut), self.assertRaises(TruncatedFrame) as caught:
                next(frames)
            self.assertEqual(caught.exception.offset, 10)

    def test_unknown_type_stops_decoding(self):
        with self.assertRaises(UnsupportedFrameType) as caught:
            list(iter_frames(BytesIO(PREFIX + frame(255) + frame(9))))
        self.assertEqual(caught.exception.offset, 2)

    def test_fixed_lengths(self):
        for kind, size in ((1, 24), (2, 7), (5, 12), (8, 12), (9, 0), (10, 8)):
            for length in {size + 1, size - 1} - {-1}:
                with self.subTest(kind=kind, length=length), self.assertRaises(DecodeError):
                    list(iter_frames(BytesIO(PREFIX + frame(kind, bytes(length)))))

    def test_destination_checks_both_nested_lengths(self):
        for data in (bytes(21), bytes(18) + b"\0\1\0\0", bytes(21) + b"\1", bytes(23)):
            with self.subTest(data=data), self.assertRaises(DecodeError):
                list(iter_frames(BytesIO(PREFIX + frame(0, data) + frame(9))))


class SessionTests(TestCase):
    def test_interleaving_and_connection_reuse(self):
        raw = (
            PREFIX
            + connection()
            + metadata()
            + metadata(7, 0x81)
            + frame(3, b"GET /chat HTTP/1.1\r\n\r\n", 7)
            + frame(4, b"a")
            + frame(7, b"x", 7)
            + frame(4, b"b")
            + event(8, 2000, 700, 7)
            + frame(9)
            + frame(10, (3000).to_bytes(8))
        )
        session = Session()
        for item in iter_frames(BytesIO(raw)):
            session.add(item)
        first, second = session.exchanges.values()
        self.assertIs(first.connection, second.connection)
        self.assertEqual(first.connection.closed_ms, 3000)
        self.assertTrue(first.completed)
        self.assertFalse(second.completed)
        self.assertEqual(first.request.chunks, [b"a", b"b"])
        self.assertEqual(second.metadata, RequestMetadata(1, 1, 1, True, 1))
        self.assertEqual(second.url, "wss://example.test/chat")
        self.assertEqual(second.response.body_size, 1)
        self.assertEqual(second.response.transferred_bytes, 700)
        self.assertIsNone(first.timings()["dns"])
        self.assertEqual(first.timings()["connect"], 30)
        self.assertIsNone(second.timings()["connect"])

    def test_metadata_only_and_missing_events(self):
        session = Session(keep_bodies=False)
        for item in iter_frames(BytesIO(PREFIX + frame(4, b"data") + event(8, 123, 234))):
            session.add(item)
        exchange = session.exchanges[1]
        self.assertEqual(exchange.request.body_size, 4)
        self.assertEqual(exchange.request.chunks, [])
        self.assertEqual(exchange.response.transferred_bytes, 234)
        self.assertIsNone(exchange.connection)
        self.assertIsNone(exchange.timings()["wait"])

    def test_body_selection_does_not_change_byte_counts(self):
        session = Session(keep_bodies=lambda kind, message: kind is FrameType.RESPONSE_BODY)
        for item in iter_frames(BytesIO(EXAMPLE)):
            session.add(item)
        exchange = session.exchanges[1]
        self.assertEqual(exchange.request.chunks, [])
        self.assertEqual(exchange.request.body_size, 2)
        self.assertEqual(exchange.response.chunks, [b"OK"])
        self.assertEqual(exchange.response.body_size, 2)

    def test_connect_metrics_cover_all_tunnel_events(self):
        raw = (
            PREFIX
            + connection()
            + metadata()
            + frame(3, b"CONNECT example.test:443 HTTP/1.1\r\n\r\n")
            + event(5, 1040, 37)
            + frame(6, b"HTTP/1.1 200 OK\r\n\r\n")
            + event(8, 1060, 19)
            + event(5, 1100, 42)
            + event(8, 1200, 100)
        )
        session = Session()
        for item in iter_frames(BytesIO(raw)):
            session.add(item)
        exchange = session.exchanges[1]
        self.assertEqual(exchange.transfer_timings(), {"send": 60, "wait": None, "receive": 140})
        self.assertEqual(exchange.timings()["send"], 60)
