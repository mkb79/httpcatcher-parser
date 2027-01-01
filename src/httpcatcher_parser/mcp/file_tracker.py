"""Async file tracking and change detection for session files."""

from __future__ import annotations

import asyncio
import hashlib
import time
from pathlib import Path

from .database import Database


async def compute_file_hash(file_path: Path) -> str:
    """Compute a change fingerprint without blocking the event loop."""

    def digest() -> str:
        with file_path.open("rb") as source:
            return hashlib.file_digest(source, "sha256").hexdigest()

    return await asyncio.to_thread(digest)


class FileTracker:
    """Track session files in database (async version)."""

    def __init__(self, db: Database):
        """Initialize file tracker.

        Args:
            db: Database instance
        """
        self.db = db

    async def indexed_id(self, file_path: Path, file_hash: str) -> int | None:
        """Find the exact path and content already in the index."""
        conn = await self.db.connect()
        cursor = await conn.execute(
            "SELECT id FROM session_files WHERE file_path = ? AND file_hash = ?",
            (str(file_path), file_hash),
        )
        row = await cursor.fetchone()
        return row[0] if row else None

    async def record_file(self, file_path: Path, file_hash: str) -> int:
        """Record metadata inside the caller's indexing transaction."""
        stat = file_path.stat()
        conn = await self.db.connect()
        metadata = {
            "path": str(file_path),
            "hash": file_hash,
            "size": stat.st_size,
            "modified": int(stat.st_mtime),
            "indexed": int(time.time()),
        }
        # An UPSERT advances SQLite's AUTOINCREMENT sequence even on conflict.
        # The caller holds a write transaction across both statements.
        async with conn.execute(
            """
            UPDATE session_files
            SET file_hash = :hash, file_size = :size, last_modified = :modified,
                indexed_at = :indexed, status = 'active'
            WHERE file_path = :path
            RETURNING id
            """,
            metadata,
        ) as cursor:
            row = await cursor.fetchone()
            if row is not None:
                return row[0]

        cursor = await conn.execute(
            """
            INSERT INTO session_files
                (file_path, file_hash, file_size, last_modified, indexed_at, status)
            VALUES (:path, :hash, :size, :modified, :indexed, 'active')
            """,
            metadata,
        )
        if cursor.lastrowid is None:
            raise RuntimeError("SQLite did not return a file ID")
        return cursor.lastrowid

    async def find_duplicate_by_hash(self, file_hash: str) -> dict | None:
        """Check if a file with the same hash already exists.

        Args:
            file_hash: SHA256 hash of file

        Returns:
            File info dict if duplicate found, None otherwise
        """
        conn = await self.db.connect()
        cursor = await conn.execute(
            """
            SELECT id, file_path, file_size, indexed_at
            FROM session_files
            WHERE file_hash = ?
            """,
            (file_hash,),
        )
        row = await cursor.fetchone()

        if row:
            return {
                "id": row[0],
                "file_path": row[1],
                "file_size": row[2],
                "indexed_at": row[3],
                "file_hash": file_hash,
            }
        return None

    async def remove_file(self, file_id: int) -> int:
        """Remove file from tracking (cascade deletes all requests).

        Args:
            file_id: File ID from database

        Returns:
            Number of requests deleted
        """
        conn = await self.db.connect()

        # Count requests before deleting
        cursor = await conn.execute("SELECT COUNT(*) FROM requests WHERE file_id = ?", (file_id,))
        row = await cursor.fetchone()
        assert row is not None  # COUNT(*) always yields a row.
        request_count = row[0]

        # Delete file (cascade will handle requests)
        await conn.execute("DELETE FROM session_files WHERE id = ?", (file_id,))
        await conn.commit()

        return request_count

    async def get_file_info(self, file_id: int) -> dict | None:
        """Get file information.

        Args:
            file_id: File ID from database

        Returns:
            Dict with file information or None if not found
        """
        conn = await self.db.connect()
        cursor = await conn.execute(
            """
            SELECT
                sf.id, sf.file_path, sf.file_hash, sf.file_size,
                sf.last_modified, sf.indexed_at, sf.status,
                COUNT(r.id) as request_count
            FROM session_files sf
            LEFT JOIN requests r ON r.file_id = sf.id
            WHERE sf.id = ?
            GROUP BY sf.id
            """,
            (file_id,),
        )
        row = await cursor.fetchone()

        if not row:
            return None

        return {
            "id": row[0],
            "file_path": row[1],
            "filename": Path(row[1]).name,
            "file_hash": row[2],
            "file_size": row[3],
            "last_modified": row[4],
            "indexed_at": row[5],
            "status": row[6],
            "request_count": row[7],
        }

    async def list_files(self) -> list[dict]:
        """List all tracked files.

        Returns:
            List of file information dicts
        """
        conn = await self.db.connect()
        cursor = await conn.execute(
            """
            SELECT
                sf.id, sf.file_path, sf.file_hash, sf.file_size,
                sf.last_modified, sf.indexed_at, sf.status,
                COUNT(r.id) as request_count
            FROM session_files sf
            LEFT JOIN requests r ON r.file_id = sf.id
            WHERE sf.status = 'active'
            GROUP BY sf.id
            ORDER BY sf.indexed_at DESC
            """
        )

        files = []
        async for row in cursor:
            files.append(
                {
                    "id": row[0],
                    "file_path": row[1],
                    "filename": Path(row[1]).name,
                    "file_hash": row[2],
                    "file_size": row[3],
                    "last_modified": row[4],
                    "indexed_at": row[5],
                    "status": row[6],
                    "request_count": row[7],
                }
            )

        return files

    async def resolve_file_id(self, identifier: str | int) -> int | None:
        """Resolve file identifier to file ID.

        Args:
            identifier: File ID (int) or filename (str)

        Returns:
            File ID or None if not found
        """
        conn = await self.db.connect()

        # Try as integer ID first
        try:
            file_id = int(identifier)
            cursor = await conn.execute("SELECT id FROM session_files WHERE id = ?", (file_id,))
            row = await cursor.fetchone()
            return row[0] if row else None
        except ValueError:
            pass

        # Treat file names literally, including SQLite wildcards such as "_" and "%".
        path = Path(str(identifier))
        cursor = await conn.execute("SELECT id, file_path FROM session_files")
        matches = []
        async for row in cursor:
            candidate = Path(row[1])
            if candidate == path.absolute() or candidate == path:
                return row[0]
            if path.name == identifier and candidate.name == identifier:
                matches.append(row[0])
        if len(matches) > 1:
            raise ValueError(f"Ambiguous filename {identifier!r}. Use a file ID.")
        return matches[0] if matches else None

    async def require_file(self, identifier: str | int) -> dict:
        """Resolve a file and fail if it disappeared from the index."""
        file_id = await self.resolve_file_id(identifier)
        if file_id is not None:
            info = await self.get_file_info(file_id)
            if info is not None:
                return info
        raise FileNotFoundError(f"File not found in index: {identifier}")

    def scan_directory(
        self,
        directory: Path,
        pattern: str = "????_??_??__??_??_??*",
        recursive: bool = True,
    ) -> list[Path]:
        """Scan directory for HTTP Catcher session files.

        HTTP Catcher session files follow the naming pattern:
        YYYY_MM_DD__HH_MM_SS

        After copying to sessions directory, they may have .session extension.

        Args:
            directory: Directory to scan
            pattern: Glob pattern (default: ????_??_??__??_??_??*)
            recursive: If True, scan recursively

        Returns:
            List of file paths matching pattern

        Note:
            This method is synchronous as pathlib's glob operations are already
            efficient and non-blocking for directory scanning.
        """
        if recursive:
            return list(directory.rglob(pattern))
        else:
            return list(directory.glob(pattern))

    async def check_consistency(self) -> dict[str, list]:
        """Check consistency between database and filesystem.

        Returns:
            Dict with 'orphaned', 'untracked', 'modified' file lists
        """
        issues: dict[str, list] = {"orphaned": [], "untracked": [], "modified": []}

        conn = await self.db.connect()

        # Check orphaned (in DB but file missing)
        cursor = await conn.execute(
            "SELECT id, file_path FROM session_files WHERE status = 'active'"
        )
        rows = await cursor.fetchall()
        for row in rows:
            file_id, file_path = row[0], row[1]
            if not Path(file_path).exists():
                file_info = await self.get_file_info(file_id)
                if file_info:
                    issues["orphaned"].append(file_info)

        # Check modified (hash mismatch)
        cursor = await conn.execute(
            "SELECT id, file_path, file_hash FROM session_files WHERE status = 'active'"
        )
        rows = await cursor.fetchall()
        for row in rows:
            file_id, file_path, db_hash = row[0], row[1], row[2]
            path = Path(file_path)
            if path.exists():
                current_hash = await compute_file_hash(path)
                if current_hash != db_hash:
                    issues["modified"].append(
                        {
                            "id": file_id,
                            "filename": path.name,
                            "file_path": file_path,
                            "db_hash": db_hash,
                            "file_hash": current_hash,
                        }
                    )

        return issues

    async def find_untracked_files(
        self, base_paths: list[Path], pattern: str = "????_??_??__??_??_??*"
    ) -> list[Path]:
        """Find files in base_paths that are not in database.

        Args:
            base_paths: Directories to scan
            pattern: Glob pattern (default: ????_??_??__??_??_??*)

        Returns:
            List of untracked file paths
        """
        conn = await self.db.connect()

        # Get all tracked file paths
        cursor = await conn.execute("SELECT file_path FROM session_files WHERE status = 'active'")
        tracked = {row[0] async for row in cursor}

        # Scan directories
        untracked = []
        for base_path in base_paths:
            if not base_path.exists():
                continue
            for file_path in self.scan_directory(base_path, pattern, recursive=True):
                if str(file_path) not in tracked:
                    untracked.append(file_path)

        return untracked
