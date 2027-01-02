"""Reconstruct connections and HTTP exchanges from a sequence of frames."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO
from urllib.parse import quote_from_bytes

from .content import BLOCK_SIZE
from .frames import (
    ConnectionClosed,
    ConnectionSetup,
    Destination,
    Frame,
    FrameType,
    RequestMetadata,
    TransferEvent,
    iter_frames,
)


def _elapsed(start: int | None, end: int | None) -> int | None:
    if start is None or end is None or end < start:
        return None
    return end - start


def decode_target(value: str) -> str:
    # Header parsing uses Latin-1 as a reversible mapping of the wire bytes.
    raw = value.encode("latin-1")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return quote_from_bytes(raw, safe=":/?#[]@!$&'()*+,;=%")


def _status_code(line: str) -> int | None:
    version, _, rest = line.partition(" ")
    code = rest.partition(" ")[0]
    if version.startswith("HTTP/") and len(code) == 3 and code.isascii() and code.isdigit():
        return int(code)
    return None


@dataclass(slots=True)
class Connection:
    id: int
    destination: Destination | None = None
    setup: ConnectionSetup | None = None
    closed_ms: int | None = None
    first_request_id: int | None = None

    def timings(self) -> dict[str, int | None]:
        dns = connect = ssl = None
        dest = self.destination
        if dest and dest.dns_start_ms and dest.dns_end_ms:
            dns = _elapsed(dest.dns_start_ms, dest.dns_end_ms)
        if setup := self.setup:
            connect = _elapsed(setup.connect_start_ms, setup.connect_end_ms)
            if setup.tls_start_ms and setup.tls_start_ms >= setup.connect_start_ms:
                ssl = _elapsed(setup.tls_start_ms, setup.connect_end_ms)
        return {"dns": dns, "connect": connect, "ssl": ssl}

    def origin(self, category: int) -> str | None:
        """Resolve the destination for an origin-form request target."""
        if self.destination is None or self.setup is None or not self.destination.host:
            return None
        match category:
            case 0:
                scheme = "http"
            case 1:
                scheme = "ws"
            case _:
                return None

        tls = self.setup.tls_start_ms != 0
        if tls:
            scheme += "s"
        host = self.destination.host.decode("utf-8", errors="replace")
        if any(c in host for c in "/\\?#@"):
            return None
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        port = self.destination.port
        if port != (443 if tls else 80):
            host += f":{port}"
        return f"{scheme}://{host}"


@dataclass(slots=True)
class BodyIndex:
    """Locate stored bodies in a seekable session without keeping them in memory."""

    source: BinaryIO
    ranges: dict[tuple[int, FrameType], list[tuple[int, int]]] = field(default_factory=dict)

    def add(self, frame: Frame) -> None:
        if frame.type in (FrameType.REQUEST_BODY, FrameType.RESPONSE_BODY):
            key = (frame.id, frame.type)
            self.ranges.setdefault(key, []).append((frame.end - frame.length, frame.length))

    def chunks(self, identifier: int, kind: FrameType) -> Iterator[bytes]:
        for offset, length in self.ranges.get((identifier, kind), []):
            self.source.seek(offset)
            while length:
                block = self.source.read(min(length, BLOCK_SIZE))
                if not block:
                    raise OSError("Session was truncated while reading a body")
                yield block
                length -= len(block)


@dataclass(slots=True)
class Message:
    """One HTTP direction, with independent storage and transfer accounting."""

    start_line: str = ""
    headers: list[tuple[str, str]] = field(default_factory=list, repr=False)
    header_size: int = 0
    total_header_size: int = 0
    body_size: int = 0
    chunks: list[bytes] = field(default_factory=list, repr=False)
    transferred_bytes: int = 0
    first_ms: int | None = None
    last_ms: int | None = None
    first_final_ms: int | None = None

    def set_headers(self, data: bytes, *, response: bool = False) -> None:
        """Count every header byte and expose only the final message headers."""
        self.total_header_size += len(data)
        if response and self.header_size:
            return
        offset = 0
        while offset < len(data):
            marker = data.find(b"\r\n\r\n", offset)
            end = len(data) if marker < 0 else marker + 4
            start, *lines = data[offset:end].decode("latin-1").split("\r\n")
            status = _status_code(start) if response else None
            if status is not None and 100 <= status < 200 and status != 101:
                offset = end
                continue
            self.start_line = start
            self.header_size = end - offset
            self.headers.clear()
            for line in lines:
                key, separator, value = line.partition(":")
                if separator:
                    self.headers.append((key.strip(), value.strip()))
            return

    def header(self, name: str) -> str | None:
        name = name.lower()
        return next((v for k, v in self.headers if k.lower() == name), None)

    @property
    def content_encoding(self) -> str:
        return ", ".join(v for k, v in self.headers if k.lower() == "content-encoding")

    def record(self, event: TransferEvent) -> None:
        if self.first_ms is None:
            self.first_ms = event.event_ms
        if self.header_size and self.first_final_ms is None:
            self.first_final_ms = event.event_ms
        self.last_ms = event.event_ms
        self.transferred_bytes += event.byte_count


@dataclass(slots=True)
class Exchange:
    id: int
    metadata: RequestMetadata | None = None
    connection: Connection | None = None
    request: Message = field(default_factory=Message)
    response: Message = field(default_factory=Message)
    completed: bool = False

    @property
    def method(self) -> str:
        return self.request.start_line.partition(" ")[0]

    @property
    def target(self) -> str:
        return decode_target(self.request.start_line.partition(" ")[2].partition(" ")[0])

    @property
    def url(self) -> str:
        target = self.target
        if self.connection and self.metadata and target.startswith("/"):
            origin = self.connection.origin(self.metadata.category)
            if origin:
                return origin + target
        return target

    @property
    def status(self) -> int | None:
        return _status_code(self.response.start_line)

    @property
    def response_ms(self) -> int | None:
        """First receive event for the final response, excluding interim responses."""
        if self.response.total_header_size > self.response.header_size:
            return self.response.first_final_ms
        return self.response.first_ms

    def transfer_timings(self, *, http_only: bool = False) -> dict[str, int | None]:
        """Measure either the complete event stream or the HTTP exchange alone."""
        sent = self.request.last_ms
        first = self.response.first_ms
        last = self.response.last_ms
        if http_only:
            first = self.response_ms
            if self.status == 101 or (self.method == "CONNECT" and 200 <= (self.status or 0) < 300):
                sent = self.request.first_ms
                last = first
        return {
            "send": _elapsed(self.request.first_ms, sent),
            "wait": _elapsed(sent, first),
            "receive": _elapsed(first, last),
        }

    def timings(self) -> dict[str, int | None]:
        """Measure all events, assigning setup to the first metadata frame."""
        result = self.transfer_timings()
        if self.connection and self.connection.first_request_id == self.id:
            result.update(self.connection.timings())
        else:
            result.update(dns=None, connect=None, ssl=None)
        return result


BodyFilter = Callable[[FrameType, Message], bool]


@dataclass(slots=True)
class Session:
    """Keep all bodies, skip them, or select chunks by frame type and message."""

    keep_bodies: bool | BodyFilter = True
    connections: dict[int, Connection] = field(default_factory=dict, init=False)
    exchanges: dict[int, Exchange] = field(default_factory=dict, init=False)

    def _connection(self, identifier: int) -> Connection:
        if identifier not in self.connections:
            self.connections[identifier] = Connection(identifier)
        return self.connections[identifier]

    def add(self, frame: Frame) -> None:
        """Route one decoded frame by its ID and scope, independent of adjacency."""
        payload = frame.payload
        match payload:
            case Destination():
                self._connection(frame.id).destination = payload
                return
            case ConnectionSetup():
                self._connection(frame.id).setup = payload
                return
            case ConnectionClosed():
                self._connection(frame.id).closed_ms = payload.closed_ms
                return

        if frame.id not in self.exchanges:
            self.exchanges[frame.id] = Exchange(frame.id)
        exchange = self.exchanges[frame.id]
        match payload:
            case RequestMetadata():
                connection = self._connection(payload.connection_id)
                if connection.first_request_id is None:
                    connection.first_request_id = frame.id
                exchange.metadata = payload
                exchange.connection = connection
            case TransferEvent():
                message = exchange.request if frame.type is FrameType.SEND else exchange.response
                message.record(payload)
            case bytes():
                match frame.type:
                    case FrameType.REQUEST_HEADERS:
                        exchange.request.set_headers(payload)
                    case FrameType.RESPONSE_HEADERS:
                        exchange.response.set_headers(payload, response=True)
                    case FrameType.REQUEST_BODY | FrameType.RESPONSE_BODY:
                        message = (
                            exchange.request
                            if frame.type is FrameType.REQUEST_BODY
                            else exchange.response
                        )
                        message.body_size += len(payload)
                        keep = self.keep_bodies
                        if callable(keep):
                            keep = keep(frame.type, message)
                        if keep:
                            message.chunks.append(payload)
            case None:
                exchange.completed = True


def read_session(path: str | Path, *, keep_bodies: bool | BodyFilter = True) -> Session:
    """Read a complete file. For incremental processing, feed iter_frames to Session.add."""
    session = Session(keep_bodies=keep_bodies)
    with Path(path).open("rb") as source:
        for frame in iter_frames(source):
            session.add(frame)
    return session
