"""SQLite connections, schema checks and explicit transaction boundaries."""

import sqlite3
import sys
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path

from .schema import APPLICATION_ID, SCHEMA, SCHEMA_VERSION


@contextmanager
def transaction(db: sqlite3.Connection, *, write: bool = False) -> Iterator[None]:
    """Use one snapshot, acquiring the writer lock before checking for changes."""
    db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
    try:
        yield
        db.commit()
    except BaseException:
        db.rollback()
        raise


def _check_schema(db: sqlite3.Connection, create: bool) -> None:
    version = db.execute("PRAGMA user_version").fetchone()[0]
    app = db.execute("PRAGMA application_id").fetchone()[0]
    if (app, version) == (APPLICATION_ID, SCHEMA_VERSION):
        return
    if not create or app or version or db.execute("SELECT 1 FROM sqlite_schema").fetchone():
        raise ValueError(
            f"Incompatible index (schema {version}, expected {SCHEMA_VERSION}). "
            "Use 'hc-mcp db rebuild' with the original session files."
        )
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript(
        f"BEGIN IMMEDIATE;\n{SCHEMA}\nPRAGMA application_id={APPLICATION_ID};"
        f"PRAGMA user_version={SCHEMA_VERSION}; COMMIT;"
    )
    db.execute("PRAGMA optimize")


@contextmanager
def open_database(
    path: Path, *, create: bool = False, readonly: bool = False, pooled: bool = False
) -> Iterator[sqlite3.Connection]:
    """Open one connection on the calling thread. Only explicit setup can create a file."""
    if create and not readonly:
        # Create with private permissions before SQLite opens the file or creates a WAL.
        try:
            path.touch(mode=0o600, exist_ok=False)
        except FileExistsError:
            pass
    mode = "ro" if readonly else "rw"
    if not path.is_file():
        raise FileNotFoundError(f"Database not found: {path}. Run 'hc-mcp init' first.")
    uri = f"{path.absolute().as_uri()}?mode={mode}"
    with closing(
        sqlite3.connect(
            uri, uri=True, timeout=30, isolation_level=None, check_same_thread=not pooled
        )
    ) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA temp_store=MEMORY")
        db.execute("PRAGMA cache_size=-32768")
        # Header lookups can span many pages. Map more of the index for 64-bit
        # readers without growing the private page cache per connection.
        mapped_bytes = 1024**3 if readonly and sys.maxsize > 2**32 else 512 * 1024**2
        db.execute(f"PRAGMA mmap_size={mapped_bytes}")
        if readonly:
            db.execute("PRAGMA query_only=ON")
        else:
            db.execute("PRAGMA synchronous=NORMAL")
        _check_schema(db, create)
        yield db


def database_stats(db: sqlite3.Connection) -> dict[str, int]:
    return {
        label: db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
        for label, table in (
            ("total_requests", "requests"),
            ("total_files", "session_files"),
            ("total_header_keys", "header_keys"),
            ("total_cookie_keys", "cookie_keys"),
        )
    }
