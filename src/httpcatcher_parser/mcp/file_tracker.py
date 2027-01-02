"""Track indexed sessions by path and fingerprint."""

import hashlib
import os
import sqlite3
import time
from pathlib import Path

from .body_store import fingerprint
from .database import transaction
from .errors import ToolError


def compute_file_hash(path: Path) -> str:
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


class FileTracker:
    def __init__(self, db: sqlite3.Connection):
        self.db = db

    def relocate(
        self, file_id: int, path: Path, digest: str, roots: tuple[Path, ...] | None
    ) -> None:
        """Relink a missing source only on an explicit, unambiguous digest match."""
        matches = self.db.execute(
            "SELECT id, file_path FROM session_files WHERE file_hash=? LIMIT 2", (digest,)
        ).fetchall()
        if len(matches) != 1 or matches[0]["id"] != file_id:
            raise ToolError("Relocation requires exactly one matching file with the specified ID.")
        old = Path(matches[0]["file_path"])
        if roots is not None and (
            ".." in old.parts or not any(root in old.parents for root in roots)
        ):
            raise ToolError("Original file is outside the configured import directories.")
        try:
            old.lstat()
        except FileNotFoundError:
            pass
        else:
            raise ToolError("Original file still exists. Keep the existing ID for a duplicate.")
        if self.db.execute(
            "SELECT 1 FROM session_files WHERE file_path=?", (str(path),)
        ).fetchone():
            raise ToolError("Destination is already indexed.")
        info = path.stat()
        self.db.execute(
            "UPDATE session_files SET file_path=?,last_modified=?,source_stamp=? WHERE id=?",
            (str(path), int(info.st_mtime), repr(fingerprint(info)), file_id),
        )

    def refresh_stamp(self, file_id: int, info: os.stat_result) -> None:
        self.db.execute(
            "UPDATE session_files SET last_modified=?,source_stamp=? WHERE id=? AND source_stamp<>?",
            (int(info.st_mtime), repr(fingerprint(info)), file_id, repr(fingerprint(info))),
        )

    def record_file(self, path: Path, digest: str) -> int:
        """Caller holds BEGIN IMMEDIATE. Even a conflicting UPSERT would advance the ID."""
        stat = path.stat()
        values = (
            digest,
            stat.st_size,
            int(stat.st_mtime),
            int(time.time()),
            repr(fingerprint(stat)),
            str(path),
        )
        row = self.db.execute(
            """UPDATE session_files SET file_hash=?, file_size=?, last_modified=?, indexed_at=?, source_stamp=?
               WHERE file_path=? RETURNING id""",
            values,
        ).fetchone()
        if row:
            return row[0]
        cursor = self.db.execute(
            """INSERT INTO session_files(file_hash,file_size,last_modified,indexed_at,source_stamp,file_path)
               VALUES (?,?,?,?,?,?)""",
            values,
        )
        assert cursor.lastrowid is not None
        return cursor.lastrowid

    def remove_file(self, file_id: int) -> int:
        with transaction(self.db, write=True):
            return self.delete_rows(file_id)

    def delete_rows(self, file_id: int) -> int:
        """Caller holds BEGIN IMMEDIATE until any filesystem checks have succeeded."""
        count = self.db.execute(
            "SELECT COUNT(*) FROM requests WHERE file_id=?", (file_id,)
        ).fetchone()[0]
        self.db.execute("DELETE FROM session_files WHERE id=?", (file_id,))
        return count

    def list_files(
        self, *, sort_by: str = "date", file_id: int | None = None, limit: int = -1, offset: int = 0
    ) -> list[dict]:
        order = {
            "date": "indexed_at DESC",
            "size": "file_size DESC",
            "requests": "request_count DESC",
            "name": "basename(file_path)",
        }[sort_by]
        if sort_by == "name":
            self.db.create_function("basename", 1, lambda path: Path(path).name, deterministic=True)
        where = "WHERE f.id=:id" if file_id is not None else ""
        rows = self.db.execute(
            f"""SELECT f.id,f.file_path,f.file_hash,f.file_size,f.indexed_at,f.last_modified, (SELECT count(*) FROM requests WHERE file_id=f.id) AS request_count
                FROM session_files f {where} ORDER BY {order}, f.id LIMIT :limit OFFSET :offset""",
            {"id": file_id, "limit": limit, "offset": offset},
        )
        return [dict(row, filename=Path(row["file_path"]).name) for row in rows]

    def resolve_file_id(self, identifier: str | int) -> int | None:
        try:
            number = int(identifier)
        except ValueError:
            path = Path(identifier)
            matches = []
            for row in self.db.execute("SELECT id,file_path FROM session_files"):
                candidate = Path(row["file_path"])
                if candidate == path.absolute():
                    return row["id"]
                if candidate.name == identifier:
                    matches.append(row["id"])
            if len(matches) > 1:
                raise ValueError(f"Ambiguous filename {identifier!r}. Use a file ID.") from None
            return matches[0] if matches else None
        row = self.db.execute("SELECT id FROM session_files WHERE id=?", (number,)).fetchone()
        return row[0] if row else None

    def require_file(self, identifier: str | int) -> dict:
        number = self.resolve_file_id(identifier)
        if number is not None and (files := self.list_files(file_id=number)):
            return files[0]
        raise FileNotFoundError(f"File not found in index: {identifier}")
