"""Archive database connections, migrations, and transactions."""

from __future__ import annotations

import shutil
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from . import ARCHIVE_SCHEMA_VERSION

MIGRATIONS = Path(__file__).parent / "migrations"


def utcnow() -> str:
    """Return the current UTC time as an ISO-8601 string."""
    return datetime.now(timezone.utc).isoformat()


def connect(path: Path, *, readonly: bool = False) -> sqlite3.Connection:
    """Open a connection to the archive database.

    Args:
        path: Path to the database file.
        readonly: Open in read-only mode.

    Returns:
        A configured connection with foreign keys enforced.
    """
    if readonly:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    else:
        conn = sqlite3.connect(path, isolation_level=None)  # explicit transactions
        conn.execute("PRAGMA journal_mode = WAL")

    # Python's sqlite3 leaves foreign keys OFF by default, which would silently no-op
    # every ON DELETE CASCADE in the schema. Must be set on every connection.
    conn.execute("PRAGMA foreign_keys = ON")
    conn.row_factory = sqlite3.Row
    return conn


def open_snapshot(path: Path) -> sqlite3.Connection:
    """Open the decrypted Signal snapshot read-only.

    Note:
        Never ``SELECT`` from the snapshot's ``messages_fts`` table or run
        ``integrity_check`` on it: Signal's FTS index uses a custom ``signal_tokenizer``
        registered in-process by the Electron app, which plain sqlite3 cannot load.

    Args:
        path: Path to the decrypted snapshot.

    Returns:
        A read-only connection.
    """
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def columns(conn: sqlite3.Connection, table: str) -> set[str]:
    """Return the column names of ``table``.

    Signal adds and drops columns between versions, so every read of the snapshot
    introspects rather than hardcoding a column list.
    """
    return {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}


def migrate(conn: sqlite3.Connection, backup_dir: Path) -> int:
    """Bring the archive schema up to date, backing up first if it already has data.

    Args:
        conn: An open archive connection.
        backup_dir: Directory to write a pre-migration backup into.

    Returns:
        The schema version after migrating.
    """
    current = conn.execute("PRAGMA user_version").fetchone()[0]
    if current >= ARCHIVE_SCHEMA_VERSION:
        return current

    if current > 0:
        backup_dir.mkdir(parents=True, exist_ok=True)
        stamp = utcnow().replace(":", "-")
        conn.execute("VACUUM INTO ?", (str(backup_dir / f"archive-{stamp}.db"),))

    for version in range(current + 1, ARCHIVE_SCHEMA_VERSION + 1):
        sql = (MIGRATIONS / f"{version:03d}_init.sql").read_text()
        conn.executescript(f"BEGIN;\n{sql}\nPRAGMA user_version = {version};\nCOMMIT;")

    return ARCHIVE_SCHEMA_VERSION


@contextmanager
def transaction(conn: sqlite3.Connection, *, dry_run: bool = False) -> Iterator[None]:
    """Run a block inside one ``BEGIN IMMEDIATE`` transaction.

    Any exception rolls the whole merge back to the last-good state, so a partial failure
    can never leave a half-merged archive.

    Args:
        conn: An open archive connection.
        dry_run: Roll back on success instead of committing.
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    if dry_run:
        conn.execute("ROLLBACK")
    else:
        conn.execute("COMMIT")


def vacuum_into(conn: sqlite3.Connection, dest: Path) -> None:
    """Write a consistent copy of the database to ``dest``."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        dest.unlink()
    conn.execute("VACUUM INTO ?", (str(dest),))


def disk_free_bytes(path: Path) -> int:
    """Return free space on the volume containing ``path``."""
    return shutil.disk_usage(path).free
