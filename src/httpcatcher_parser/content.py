"""Bounded streaming HTTP content decoding for the HAR exporter."""

import zlib
from collections.abc import Iterable, Iterator
from itertools import chain

BLOCK_SIZE = 64 * 1024
DEFAULT_MAX_DECODED_BYTES = 64 * 1024 * 1024
_MAX_LAYERS = 16


class ContentError(ValueError):
    """The encoded representation must be retained."""


def _limited(chunks: Iterable[bytes], limit: int) -> Iterator[bytes]:
    remaining = limit
    for block in chunks:
        remaining -= len(block)
        if remaining < 0:
            raise ContentError("Decoded size limit exceeded")
        if block:
            yield block


def _inflate(chunks: Iterable[bytes], *, gzip: bool) -> Iterator[bytes]:
    source = iter(chunks)
    if gzip:
        window = zlib.MAX_WBITS + 16
    else:
        # Some servers send raw DEFLATE without the two-byte zlib header.
        prefix = b""
        while len(prefix) < 2:
            block = next(source, None)
            if block is None:
                raise ContentError("Incomplete deflate stream")
            prefix += block
        wrapped = prefix[0] & 15 == 8 and int.from_bytes(prefix[:2]) % 31 == 0
        window = zlib.MAX_WBITS if wrapped else -zlib.MAX_WBITS
        source = chain((prefix,), source)

    decoder = zlib.decompressobj(window)
    for block in source:
        while True:
            if decoder.eof:
                if not gzip:
                    raise ContentError("Trailing deflate data")
                # A gzip stream can contain multiple members and zero padding.
                block = block.lstrip(b"\0")
                if not block:
                    break
                decoder = zlib.decompressobj(window)
            out = decoder.decompress(block, BLOCK_SIZE)
            if out:
                yield out
            block = decoder.unused_data if decoder.eof else decoder.unconsumed_tail
            # Raw DEFLATE can consume the last input byte before emitting all output.
            if not block and (decoder.eof or len(out) < BLOCK_SIZE):
                break
    if not decoder.eof:
        raise ContentError("Incomplete compressed stream")


def _brotli(chunks: Iterable[bytes]) -> Iterator[bytes]:
    import brotli

    decoder = brotli.Decompressor()
    try:
        for block in chunks:
            out = decoder.process(block, BLOCK_SIZE)
            while True:
                if out:
                    yield out
                if decoder.is_finished() or (
                    len(out) < BLOCK_SIZE and decoder.can_accept_more_data()
                ):
                    break
                out = decoder.process(b"", BLOCK_SIZE)
        if not decoder.is_finished():
            raise ContentError("Incomplete Brotli stream")
    except brotli.error as exc:
        raise ContentError("Invalid Brotli stream") from exc


def decode_content(
    chunks: Iterable[bytes], encoding: str, *, limit: int, include_payload: bool
) -> tuple[int, bytes | None]:
    """Decode in reverse coding order, bounding each layer even when only counting."""
    codings = encoding.lower().split(",")
    if len(codings) > _MAX_LAYERS:
        raise ContentError("Too many content codings")
    for coding in reversed(codings):
        match coding.strip():
            case "identity":
                pass
            case "gzip" | "x-gzip":
                chunks = _inflate(chunks, gzip=True)
            case "deflate":
                chunks = _inflate(chunks, gzip=False)
            case "br":
                chunks = _brotli(chunks)
            case _:
                raise ContentError("Unsupported content coding")
        chunks = _limited(chunks, limit)

    size = 0
    data = bytearray() if include_payload else None
    try:
        for block in chunks:
            size += len(block)
            if data is not None:
                data.extend(block)
    except (zlib.error, ImportError) as exc:
        raise ContentError("Cannot decode content") from exc
    return size, bytes(data) if data is not None else None
