"""Producing and validating the decrypted Signal snapshot."""

from __future__ import annotations

import hashlib
import shutil
import sqlite3
import subprocess
from dataclasses import dataclass
from pathlib import Path

from . import extract
from .config import Config
from .db import columns, open_snapshot


class SnapshotError(RuntimeError):
    """Raised when a snapshot cannot be produced or fails validation.

    Attributes:
        schema: Signal's ``user_version``, when it was read before the failure. ``None``
            for failures that happen before or independently of the schema read.
    """

    schema: int | None = None


class SanityGateError(SnapshotError):
    """Raised when the snapshot looks implausibly small versus the previous run."""


class SchemaVersionError(SnapshotError):
    """Raised when Signal's schema version falls outside the verified range."""

    def __init__(self, message: str, *, schema: int) -> None:
        super().__init__(message)
        self.schema = schema


class SchemaContractError(SnapshotError):
    """Raised when the snapshot lacks a column this code reads.

    Never bypassable by ``--allow-unknown-schema``: a missing column produces exactly the
    silent mis-parse the schema guard exists to prevent.

    Attributes:
        schema: Signal's ``user_version``.
        missing: The absent ``table.column`` names.
    """

    def __init__(self, message: str, *, schema: int, missing: list[str]) -> None:
        super().__init__(message)
        self.schema = schema
        self.missing = missing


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
    """Return an identifier for the installed sigtop, for the run's provenance record.

    sigtop has no version command — ``-v``, ``version``, and ``help`` all exit non-zero —
    so this records the Homebrew version when sigtop was installed that way, and otherwise
    a hash of the binary. Never returns an error string: a wrong value in
    ``sync_runs.sigtop_version`` is worse than an honest ``unknown``.

    Raises:
        SnapshotError: If sigtop is not installed.
    """
    path = shutil.which("sigtop")
    if path is None:
        raise SnapshotError(
            "sigtop is not installed. Install it with:\n"
            "    brew install --HEAD tbvdm/tap/sigtop"
        )

    try:
        brew = subprocess.run(
            ["brew", "list", "--versions", "sigtop"], capture_output=True, text=True
        )
    except OSError:
        brew = None
    if brew is not None and brew.returncode == 0:
        # "sigtop HEAD-12f3a3c" -> "HEAD-12f3a3c"
        parts = brew.stdout.split()
        if len(parts) >= 2:
            return parts[1]

    try:
        return f"sha256:{hashlib.sha256(Path(path).read_bytes()).hexdigest()[:12]}"
    except OSError:
        return "unknown"


def check_schema_contract(conn: sqlite3.Connection) -> list[str]:
    """Return the columns this code reads that the snapshot does not have.

    Signal's ``user_version`` records that *a* migration ran, not whether it broke
    anything. This checks what actually matters: whether every column the extractor reads
    is still present. It is the real guard; the version number is only a record of which
    schemas have been reviewed by a human.

    Args:
        conn: A read-only snapshot connection.

    Returns:
        Missing names as ``table.column``, or ``table.*`` when the table itself is gone.
        Empty when the snapshot satisfies the contract.
    """
    required = {
        "items": extract.ITEM_COLUMNS,
        "conversations": extract.CONVERSATION_COLUMNS,
        "messages": extract.REQUIRED_MESSAGE_COLUMNS,
        "message_attachments": extract.ATTACHMENT_COLUMNS,
    }
    missing: list[str] = []
    for table, wanted in required.items():
        have = columns(conn, table)
        if not have:
            missing.append(f"{table}.*")
            continue
        missing.extend(f"{table}.{col}" for col in wanted if col not in have)
    return missing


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
        SchemaVersionError: If the schema is too old, or newer than verified and not
            allowed.
        SchemaContractError: If a column this code reads is absent. Not bypassable.
    """
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)

    conn = open_snapshot(path)
    try:
        schema = conn.execute("PRAGMA user_version").fetchone()[0]

        if schema < cfg.min_signal_schema:
            raise SchemaVersionError(
                f"Signal schema {schema} predates message_attachments "
                f"(need >= {cfg.min_signal_schema}). This code cannot read it.",
                schema=schema,
            )

        # Checked on every run, not only unknown versions: a column can also go missing
        # on a schema this code has already reviewed.
        missing = check_schema_contract(conn)
        if missing:
            listed = "".join(f"    {name}\n" for name in missing)
            raise SchemaContractError(
                f"Signal schema {schema} is missing {len(missing)} column(s) this code "
                f"reads:\n\n{listed}\n"
                f"Reading this snapshot would silently mis-parse the archive, so the run "
                f"is aborted. Update the column lists in src/signal_archive/extract.py to "
                f"match Signal's current schema.",
                schema=schema,
                missing=missing,
            )

        if schema > cfg.known_signal_schema and not allow_unknown_schema:
            raise SchemaVersionError(
                f"Signal schema {schema} is newer than the version this code was verified "
                f"against ({cfg.known_signal_schema}).\n\n"
                f"  Every column this code reads is still present, so this is likely "
                f"safe.\n"
                f"  A column check cannot see structure inside messages.json, though, so "
                f"the run stops for a human.\n\n"
                f"  Re-run with --allow-unknown-schema --dry-run to check the merge, then "
                f"set\n"
                f"  known_signal_schema = {schema} in config.toml. See 'Updating for a "
                f"new Signal schema' in README.md.",
                schema=schema,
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
