"""Streaming decoder for HTTP Catcher's length-prefixed binary frames."""

from collections.abc import Iterator
from dataclasses import dataclass, field
from enum import IntEnum
from struct import Struct
from typing import BinaryIO

PREFIX = b"\x01\x00"
_HEADER = Struct(">II")
_DESTINATION = Struct(">QQHH")
_ADDRESS_LENGTH = Struct(">H")
_SETUP = Struct(">QQQ")
_METADATA = Struct(">BBBI")
_TRANSFER = Struct(">QI")
_CLOSE = Struct(">Q")


class FrameType(IntEnum):
    DESTINATION = 0x00
    CONNECTION_SETUP = 0x01
    REQUEST_METADATA = 0x02
    REQUEST_HEADERS = 0x03
    REQUEST_BODY = 0x04
    SEND = 0x05
    RESPONSE_HEADERS = 0x06
    RESPONSE_BODY = 0x07
    RECEIVE = 0x08
    COMPLETED = 0x09
    CLOSED = 0x0A


class DecodeError(ValueError):
    """Invalid file prefix or frame, with its starting byte offset."""

    def __init__(self, offset: int, reason: str) -> None:
        self.offset = offset
        super().__init__(f"at 0x{offset:X}: {reason}")


class TruncatedFrame(DecodeError):
    """The file ended partway through a frame."""


class UnsupportedFrameType(DecodeError):
    """The frame uses an unknown type code."""


@dataclass(frozen=True, slots=True)
class Destination:
    dns_start_ms: int
    dns_end_ms: int
    port: int
    host: bytes
    address: bytes


@dataclass(frozen=True, slots=True)
class ConnectionSetup:
    connect_start_ms: int
    tls_start_ms: int
    connect_end_ms: int


@dataclass(frozen=True, slots=True)
class RequestMetadata:
    http_major: int
    http_minor: int
    category: int
    rewritten: bool
    connection_id: int


@dataclass(frozen=True, slots=True)
class TransferEvent:
    event_ms: int
    byte_count: int


@dataclass(frozen=True, slots=True)
class ConnectionClosed:
    closed_ms: int


Payload = (
    Destination
    | ConnectionSetup
    | RequestMetadata
    | TransferEvent
    | ConnectionClosed
    | bytes
    | None
)


@dataclass(frozen=True, slots=True)
class Frame:
    """One physical record. HTTP data is bytes and completion has no payload."""

    offset: int
    type: FrameType
    id: int
    length: int
    payload: Payload = field(repr=False)

    @property
    def end(self) -> int:
        """Exclusive end offset, including the frame header."""
        return self.offset + _HEADER.size + self.length


def _destination(data: bytes, offset: int) -> Destination:
    minimum = _DESTINATION.size + _ADDRESS_LENGTH.size
    if len(data) < minimum:
        raise DecodeError(offset, f"destination needs at least {minimum} bytes")
    start, end, port, host_length = _DESTINATION.unpack_from(data)
    host_end = _DESTINATION.size + host_length
    address_start = host_end + _ADDRESS_LENGTH.size
    if address_start > len(data):
        raise DecodeError(offset, "host length leaves no room for address length")
    (address_length,) = _ADDRESS_LENGTH.unpack_from(data, host_end)
    if address_start + address_length != len(data):
        raise DecodeError(offset, "address length does not match destination payload")
    return Destination(start, end, port, data[_DESTINATION.size : host_end], data[address_start:])


_FIXED_LENGTHS = {
    FrameType.CONNECTION_SETUP: _SETUP.size,
    FrameType.REQUEST_METADATA: _METADATA.size,
    FrameType.SEND: _TRANSFER.size,
    FrameType.RECEIVE: _TRANSFER.size,
    FrameType.COMPLETED: 0,
    FrameType.CLOSED: _CLOSE.size,
}


def _decode_payload(kind: FrameType, data: bytes, offset: int) -> Payload:
    expected = _FIXED_LENGTHS.get(kind)
    if expected is not None and len(data) != expected:
        raise DecodeError(offset, f"{kind.name} expects {expected} bytes, got {len(data)}")

    match kind:
        case FrameType.DESTINATION:
            return _destination(data, offset)
        case FrameType.CONNECTION_SETUP:
            return ConnectionSetup(*_SETUP.unpack(data))
        case FrameType.REQUEST_METADATA:
            major, minor, flags, connection_id = _METADATA.unpack(data)
            return RequestMetadata(major, minor, flags & 0x7F, bool(flags & 0x80), connection_id)
        case FrameType.SEND | FrameType.RECEIVE:
            return TransferEvent(*_TRANSFER.unpack(data))
        case FrameType.COMPLETED:
            return None
        case FrameType.CLOSED:
            return ConnectionClosed(*_CLOSE.unpack(data))
        case _:
            return data


def iter_frames(source: BinaryIO) -> Iterator[Frame]:
    """Decode a buffered binary stream from the file prefix through EOF.

    The caller owns the stream. Each frame is independent of the next one.
    A DecodeError stops iteration without invalidating earlier frames.
    """
    if source.read(len(PREFIX)) != PREFIX:
        raise DecodeError(0, "expected file prefix 01 00")

    offset = len(PREFIX)
    while header := source.read(_HEADER.size):
        if len(header) != _HEADER.size:
            raise TruncatedFrame(
                offset, f"incomplete header ({len(header)} of {_HEADER.size} bytes)"
            )
        word, identifier = _HEADER.unpack(header)
        length = word >> 8
        data = source.read(length)
        if len(data) != length:
            raise TruncatedFrame(offset, f"incomplete payload ({len(data)} of {length} bytes)")
        try:
            kind = FrameType(word & 0xFF)
        except ValueError:
            raise UnsupportedFrameType(offset, f"unsupported type 0x{word & 0xFF:02x}") from None

        frame = Frame(offset, kind, identifier, length, _decode_payload(kind, data, offset))
        yield frame
        offset = frame.end
