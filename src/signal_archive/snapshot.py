"""Producing and validating the decrypted Signal snapshot."""

from __future__ import annotations

import hashlib
import shutil
import sqlite3
import subprocess
from dataclasses import dataclass
from pathlib import Path

from .config import Config
from .db import open_snapshot


class SnapshotError(RuntimeError):
    """Raised when a snapshot cannot be produced or fails validation."""


class SanityGateError(SnapshotError):
    """Raised when the snapshot looks implausibly small versus the previous run."""


@dataclass(frozen=True)
class SnapshotInfo:
    """Metadata about a decrypted snapshot.

    Attributes:
        path: Path to the decrypted database.
        sha256: Hex digest of the snapshot file.
        size_bytes: Size of the snapshot file.
        signal_schema: Signal's ``PRAGMA user_version``.
        sigtop_version: The sigtop version that produced it.
        message_count: Number of rows in ``messages``.
    """

    path: Path
    sha256: str
    size_bytes: int
    signal_schema: int
    sigtop_version: str
    message_count: int


def signal_is_running() -> bool:
    """Return whether Signal Desktop is currently running.

    A concurrent Signal can delete an attachment blob between the snapshot read and our
    blob read, and can leave the snapshot's tables mutually inconsistent.
    """
    return subprocess.run(["pgrep", "-x", "Signal"], capture_output=True).returncode == 0


def sigtop_version() -> str:
    """Return the installed sigtop version string."""
    if shutil.which("sigtop") is None:
        raise SnapshotError(
            "sigtop is not installed. Install it with:\n"
            "    brew install --HEAD tbvdm/tap/sigtop"
        )
    proc = subprocess.run(["sigtop", "-v"], capture_output=True, text=True)
    return (proc.stdout or proc.stderr).strip() or "unknown"


def export(cfg: Config) -> Path:
    """Decrypt Signal's database into the working directory.

    sigtop is used *only* as a decryptor. Its own message and attachment exporters are
    not used: its JSON output drops the message id, body, and timestamps, and its
    attachment exporter skips every type except plain attachments.

    Args:
        cfg: The archive configuration.

    Returns:
        Path to the decrypted snapshot.

    Raises:
        SnapshotError: If sigtop is missing or fails.
    """
    cfg.work_dir.mkdir(parents=True, exist_ok=True)
    cfg.work_dir.chmod(0o700)  # a full plaintext copy of every message lives here

    dest = cfg.snapshot_db
    cfg.assert_readonly(dest)
    if dest.exists():
        dest.unlink()

    # sigtop takes its global options *after* the subcommand.
    proc = subprocess.run(
        ["sigtop", "export-database", "-d", str(cfg.signal_dir), str(dest)],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0 or not dest.exists():
        raise SnapshotError(f"sigtop export-database failed: {proc.stderr.strip()}")

    return dest


def inspect(cfg: Config, path: Path, *, allow_unknown_schema: bool = False) -> SnapshotInfo:
    """Validate a snapshot and collect its metadata.

    Args:
        cfg: The archive configuration.
        path: Path to the decrypted snapshot.
        allow_unknown_schema: Proceed even if Signal's schema is newer than the version
            this code was written against.

    Returns:
        Metadata about the snapshot.

    Raises:
        SnapshotError: If the schema is too old, or newer than known and not allowed.
    """
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)

    conn = open_snapshot(path)
    try:
        schema = conn.execute("PRAGMA user_version").fetchone()[0]

        if schema < cfg.min_signal_schema:
            raise SnapshotError(
                f"Signal schema {schema} predates message_attachments "
                f"(need >= {cfg.min_signal_schema}). This code cannot read it."
            )
        if schema > cfg.known_signal_schema and not allow_unknown_schema:
            raise SnapshotError(
                f"Signal schema {schema} is newer than the version this code was written "
                f"against ({cfg.known_signal_schema}). Signal migrates often, and a loud "
                f"failure beats a silent mis-parse. Re-run with --allow-unknown-schema "
                f"once you have checked that the schema is still compatible."
            )

        count = conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
    finally:
        conn.close()

    return SnapshotInfo(
        path=path,
        sha256=digest.hexdigest(),
        size_bytes=path.stat().st_size,
        signal_schema=schema,
        sigtop_version=sigtop_version(),
        message_count=count,
    )


def sanity_gate(archive: sqlite3.Connection, info: SnapshotInfo, cfg: Config) -> None:
    """Abort if the snapshot's message count collapsed versus the last successful run.

    This is the guard against a Signal re-link or database reset silently flagging the
    entire archive as vanished.

    Args:
        archive: An open archive connection.
        info: Metadata about the current snapshot.
        cfg: The archive configuration.

    Raises:
        SanityGateError: If the message count dropped by more than the configured
            percentage.
    """
    row = archive.execute(
        "SELECT messages_seen FROM sync_runs WHERE status = 'ok' "
        "ORDER BY id DESC LIMIT 1"
    ).fetchone()
    if row is None or not row["messages_seen"]:
        return  # first run: nothing to compare against

    previous = row["messages_seen"]
    threshold = previous * (100 - cfg.sanity_drop_pct) / 100
    if info.message_count < threshold:
        raise SanityGateError(
            f"snapshot has {info.message_count:,} messages but the last successful run "
            f"saw {previous:,} — a drop of "
            f"{100 * (previous - info.message_count) / previous:.0f}%, over the "
            f"{cfg.sanity_drop_pct}% limit.\n\n"
            f"This usually means Signal Desktop was re-linked or its database was reset. "
            f"The archive has NOT been touched. Re-run with --force if this drop is "
            f"expected; the merge keys on protocol identity, so a re-link will merge "
            f"rather than duplicate."
        )
