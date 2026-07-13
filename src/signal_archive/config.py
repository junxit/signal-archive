"""Configuration loading and read-only path guarantees."""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from pathlib import Path


class SignalDirWriteError(RuntimeError):
    """Raised on any attempt to open a path under Signal's directory for writing."""


@dataclass(frozen=True)
class Config:
    """Resolved archive configuration.

    Attributes:
        root: The workspace root that all relative paths resolve against.
        signal_dir: Signal Desktop's data directory. Strictly read-only.
        archive_db: Path to the canonical archive database.
        media_dir: Root of the content-addressed media store.
        work_dir: Scratch directory holding the decrypted snapshot.
        backup_dir: Pre-migration archive backups.
        html_out: Output directory for the static HTML renderer.
        archive_disappearing: Retain disappearing messages after Signal expires them.
        sanity_drop_pct: Abort if the message count drops more than this vs the last run.
        known_signal_schema: Signal schema version this code was written against.
        min_signal_schema: Minimum Signal schema version (message_attachments needs 1360).
        delete_snapshot: Delete the decrypted snapshot after a successful run.
    """

    root: Path
    signal_dir: Path
    archive_db: Path
    media_dir: Path
    work_dir: Path
    backup_dir: Path
    html_out: Path
    archive_disappearing: bool
    sanity_drop_pct: int
    known_signal_schema: int
    min_signal_schema: int
    delete_snapshot: bool

    @property
    def signal_db(self) -> Path:
        """Path to Signal's encrypted SQLCipher database."""
        return self.signal_dir / "sql" / "db.sqlite"

    @property
    def attachments_dir(self) -> Path:
        """Path to Signal's encrypted attachment blob store."""
        return self.signal_dir / "attachments.noindex"

    @property
    def snapshot_db(self) -> Path:
        """Path to the decrypted working snapshot of Signal's database."""
        return self.work_dir / "snapshot.db"

    def assert_readonly(self, path: Path) -> None:
        """Refuse to treat a path under Signal's directory as writable.

        The archive must never modify Signal's own data. This makes that guarantee
        checkable rather than merely intended.

        Args:
            path: The path about to be opened for writing.

        Raises:
            SignalDirWriteError: If ``path`` lies under the Signal directory.
        """
        signal = self.signal_dir.resolve()
        if path.resolve().is_relative_to(signal):
            raise SignalDirWriteError(
                f"refusing to open a writable handle under Signal's directory: {path}"
            )


def load(root: Path | None = None) -> Config:
    """Load ``config.toml`` from the workspace root.

    Args:
        root: Workspace root. Defaults to the current working directory.

    Returns:
        The resolved configuration, with all paths made absolute.
    """
    root = (root or Path.cwd()).resolve()
    data = tomllib.loads((root / "config.toml").read_text())
    paths, sync = data["paths"], data["sync"]

    def resolve(key: str) -> Path:
        return (root / Path(paths[key]).expanduser()).resolve()

    return Config(
        root=root,
        signal_dir=Path(paths["signal_dir"]).expanduser().resolve(),
        archive_db=resolve("archive_db"),
        media_dir=resolve("media_dir"),
        work_dir=resolve("work_dir"),
        backup_dir=resolve("backup_dir"),
        html_out=resolve("html_out"),
        archive_disappearing=sync["archive_disappearing"],
        sanity_drop_pct=sync["sanity_drop_pct"],
        known_signal_schema=sync["known_signal_schema"],
        min_signal_schema=sync["min_signal_schema"],
        delete_snapshot=sync["delete_snapshot"],
    )
