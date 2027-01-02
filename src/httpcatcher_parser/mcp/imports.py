"""Filesystem operations that accompany a session import."""

import os
import shutil
import sqlite3
import stat
import tempfile
from collections.abc import Iterator
from contextlib import AbstractContextManager, ExitStack, contextmanager, nullcontext
from pathlib import Path

from ..privacy import private_opener
from .body_store import fingerprint
from .database import open_database, transaction
from .file_tracker import FileTracker, compute_file_hash
from .indexer import Indexer


@contextmanager
def _claim(source: Path, *, allow_link: bool = False) -> Iterator[Path]:
    """Only unlink the entry claimed before the operation. Roll back without overwriting."""
    info = source.lstat()
    if not stat.S_ISREG(info.st_mode) and not (allow_link and stat.S_ISLNK(info.st_mode)):
        raise ValueError("Expected a regular file")
    original = fingerprint(info)
    folder = Path(tempfile.mkdtemp(prefix=".hc-move-", dir=source.parent))
    held = folder / "source"
    try:
        source.rename(held)
    except BaseException:
        folder.rmdir()
        raise
    try:
        # Renaming may change ctime.
        if original[:-1] != fingerprint(held.lstat())[:-1]:
            raise OSError("Source changed before move")
        yield held
    except BaseException:
        try:
            # Restore without ever overwriting a concurrently delivered file.
            os.link(held, source, follow_symlinks=False)
        except OSError as error:
            raise OSError(f"Cannot restore source. Recover the original from {held}") from error
        held.unlink()
        folder.rmdir()
        raise
    else:
        held.unlink()
        folder.rmdir()


def remove_managed_file(db: sqlite3.Connection, identifier: str) -> int:
    """Claim the indexed version under the writer lock. Unlink it only after commit."""
    tracker = FileTracker(db)
    with ExitStack() as claimed:
        with transaction(db, write=True):
            file = tracker.require_file(identifier)
            path = Path(file["file_path"])
            row = db.execute(
                "SELECT source_stamp FROM session_files WHERE id=?", (file["id"],)
            ).fetchone()
            original = path.lstat()
            if repr(fingerprint(path.stat())) != row[0]:
                raise OSError("Session has changed. Check and reindex it before deleting.")
            held = claimed.enter_context(_claim(path, allow_link=True))
            if fingerprint(held.lstat())[:-1] != fingerprint(original)[:-1]:
                raise OSError("Session replaced before deletion")
            before = fingerprint(held.lstat())
            # Timestamp resolution alone cannot distinguish same-size writes.
            # For a managed symlink only the link itself is removed.
            if not held.is_symlink() and compute_file_hash(held) != file["file_hash"]:
                raise OSError("Session contents have changed. Reindex before deleting.")
            count = tracker.delete_rows(file["id"])
            if fingerprint(held.lstat()) != before:
                raise OSError("Session changed during deletion")
        return count


def import_file(
    db: sqlite3.Connection,
    source: Path,
    dest: Path,
    *,
    move: bool = False,
    link: bool = False,
    writer: AbstractContextManager | None = None,
) -> dict:
    if move and link:
        raise ValueError("Choose either move or link")
    if not source.is_file():
        raise ValueError("Expected a regular session file")
    if source.absolute() == dest.absolute():
        return Indexer(db, writer=writer).index_file(dest, reject_duplicate=True)
    with _claim(source) if move else nullcontext(source) as incoming:
        created = None
        copied = None
        try:
            source_info = incoming.stat()
            before = fingerprint(source_info)
            if link:
                dest.symlink_to(incoming.resolve(strict=True))
                created = dest.lstat()
            else:
                with incoming.open("rb") as src, open(dest, "xb", opener=private_opener) as out:
                    created = os.fstat(out.fileno())
                    shutil.copyfileobj(src, out)
                    out.flush()
                    if os.utime in os.supports_fd:
                        os.utime(
                            out.fileno(), ns=(source_info.st_atime_ns, source_info.st_mtime_ns)
                        )
                    if move:
                        os.fsync(out.fileno())
            if fingerprint(incoming.stat()) != before or not os.path.samestat(
                created, dest.lstat()
            ):
                raise OSError("Source or destination changed while copying")
            copied = fingerprint(dest.lstat())

            def check_copy() -> None:
                if fingerprint(incoming.stat()) != before or fingerprint(dest.lstat()) != copied:
                    raise OSError("Source or destination changed during indexing.")

            result = Indexer(db, writer=writer).index_file(
                dest, reject_duplicate=True, before_commit=check_copy
            )
        except BaseException:
            if created is not None:
                try:
                    current = dest.lstat()
                    if os.path.samestat(created, current) and (
                        copied is None or copied == fingerprint(current)
                    ):
                        # A new delivery between lstat and rename must be restored.
                        with _claim(dest, allow_link=True) as held:
                            if fingerprint(held.lstat())[:-1] != fingerprint(current)[:-1]:
                                raise OSError("Destination replaced during cleanup")
                except FileNotFoundError:
                    pass
            raise
        if move:
            try:
                check_copy()
            except OSError as error:
                raise OSError(
                    f"Index committed for file ID {result['file_id']}, but move incomplete. "
                    "Keeping the source. Inspect both files and run 'files check' before retrying."
                ) from error
        return result


def rebuild(sessions: Path, output: Path, *, pattern: str = "*") -> int:
    """Build and check a separate index before publishing it at an unused path."""
    paths = sorted(p for p in sessions.iterdir() if p.match(pattern) and not p.is_dir())
    if not paths:
        raise ValueError("No session files found")
    if output.exists() or output.is_symlink() or sessions.resolve() in output.resolve().parents:
        raise ValueError("Choose an unused output path outside the sessions directory")
    with tempfile.TemporaryDirectory(dir=output.parent) as temp:
        path = Path(temp) / "index.db"
        with open_database(path, create=True) as db:
            indexer = Indexer(db)
            for session in paths:
                try:
                    indexer.index_file(session, reject_duplicate=True)
                except (ValueError, OSError, sqlite3.Error) as error:
                    raise ValueError(f"Cannot rebuild from {session.name!r}: {error}") from error
            db.execute("PRAGMA optimize=0x10002")
            if (
                db.execute("PRAGMA foreign_key_check").fetchone()
                or db.execute("PRAGMA integrity_check").fetchone()[0] != "ok"
            ):
                raise ValueError("Index verification failed")
            if db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]:
                raise OSError("Could not checkpoint the new index")
        os.link(path, output)
    return len(paths)
