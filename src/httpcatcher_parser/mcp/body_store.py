"""Store small or decoded bodies in SQLite and address large raw bodies by frame."""

import hashlib
import os
import sqlite3
import stat
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

EXTERNAL_THRESHOLD = 4 * 1024**2
PREVIEW_BYTES = 500


def fingerprint(info: os.stat_result) -> tuple[int, ...]:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


@dataclass(slots=True)
class Body:
    size: int
    chunks: Iterator[bytes]
    stored_encoding: str | None = None
    ranges: list[tuple[int, int]] | None = None

    @property
    def blob_size(self) -> int:
        return self.size if self.ranges is None else 0

    def write(self, db: sqlite3.Connection, row_id: int, side: str, inspect_limit: int) -> bytes:
        """Return at most inspect_limit bytes for projection, always enough for a preview."""
        if not self.size:
            return b""
        if self.ranges is not None:
            rows = []
            offset = 0
            for start, count in self.ranges:
                if count:
                    rows.append((row_id, side, offset, start, count))
                    offset += count
            if offset != self.size:
                raise ValueError("Invalid body ranges")
            db.executemany("INSERT INTO body_ranges VALUES (?,?,?,?,?)", rows)
            return _preview(self.chunks)

        limit = self.size if self.size <= inspect_limit else PREVIEW_BYTES
        sample = bytearray()
        with db.blobopen("request_bodies", f"{side}_body_blob", row_id) as blob:
            for chunk in self.chunks:
                if len(sample) < limit:
                    sample.extend(chunk[: limit - len(sample)])
                blob.write(chunk)
            if blob.tell() != self.size:
                raise OSError("Incomplete body")
        return bytes(sample)


def _preview(chunks: Iterator[bytes]) -> bytes:
    data = bytearray()
    for chunk in chunks:
        data.extend(chunk[: PREVIEW_BYTES - len(data)])
        if len(data) == PREVIEW_BYTES:
            break
    return bytes(data)


def _check_source(source: BinaryIO, path: Path, expected: str, digest: str) -> tuple[int, ...]:
    info = os.fstat(source.fileno())
    if not stat.S_ISREG(info.st_mode):
        raise OSError("Expected a regular session file")
    stamp = fingerprint(info)
    # A byte-for-byte restore may have a different inode or timestamps.
    if repr(stamp) != expected and hashlib.file_digest(source, "sha256").hexdigest() != digest:
        raise OSError("Session changed. Reindex before reading this body.")
    if stamp != fingerprint(path.stat()):
        raise OSError("Session replaced while opening a body")
    return stamp


def read_body(
    db: sqlite3.Connection, row_id: int, side: str, size: int, offset: int, limit: int | None
) -> bytes:
    """Read one logical slice from its BLOB or a verified, possibly interleaved file."""
    count = size - offset if limit is None else min(limit, size - offset)
    if count <= 0:
        return b""
    with db.blobopen("request_bodies", f"{side}_body_blob", row_id, readonly=True) as blob:
        if len(blob):
            if len(blob) != size:
                raise OSError("Inconsistent body size")
            blob.seek(offset)
            return blob.read(count)

    path, digest, stamp = db.execute(
        """SELECT f.file_path,f.file_hash,f.source_stamp FROM requests r
           JOIN session_files f ON r.file_id=f.id WHERE r.id=?""",
        (row_id,),
    ).fetchone()
    path = Path(path)
    ranges = db.execute(
        """SELECT body_offset,file_offset,length FROM body_ranges
           WHERE request_id=? AND side=? AND body_offset>=(
               SELECT max(body_offset) FROM body_ranges
               WHERE request_id=? AND side=? AND body_offset<=?
           ) AND body_offset<? ORDER BY body_offset""",
        (row_id, side, row_id, side, offset, offset + count),
    )
    out = bytearray()
    with open(
        path, "rb", opener=lambda name, flags: os.open(name, flags | getattr(os, "O_NONBLOCK", 0))
    ) as source:
        before = _check_source(source, path, stamp, digest)
        for start, address, length in ranges:
            skip = offset + len(out) - start
            if not 0 <= skip < length or (out and skip):
                raise OSError("Invalid body range")
            source.seek(address + skip)
            n = min(count - len(out), length - skip)
            data = source.read(n)
            if len(data) != n:
                raise OSError("Session truncated while reading a body")
            out.extend(data)
        if (
            len(out) != count
            or before != fingerprint(os.fstat(source.fileno()))
            or before != fingerprint(path.stat())
        ):
            raise OSError("Incomplete ranges or session changed during read")
    if repr(before) != stamp and not db.execute("PRAGMA query_only").fetchone()[0]:
        # A local read has verified the entire restored file and rechecked
        # its identity. Refresh only that version, never a concurrent reindex.
        try:
            db.execute(
                """UPDATE session_files SET source_stamp=?,last_modified=?
                   WHERE file_path=? AND file_hash=? AND source_stamp=?""",
                (repr(before), before[3] // 1_000_000_000, str(path), digest, stamp),
            )
        except sqlite3.OperationalError as error:
            if error.sqlite_errorcode & 255 not in {
                sqlite3.SQLITE_BUSY,
                sqlite3.SQLITE_LOCKED,
                sqlite3.SQLITE_READONLY,
            }:
                raise
    return bytes(out)
