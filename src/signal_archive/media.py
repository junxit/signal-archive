"""The content-addressed media store.

Signal's attachment blobs are encrypted and named by a random blob id, and the same blob
may back several messages. The archive decrypts each one, addresses it by the sha256 of
its *plaintext*, and stores it exactly once.

Media is written **before** the database transaction commits. File writes cannot
participate in a SQL transaction, so this ordering means a crash can only ever leave an
orphan file (harmless, and reclaimed by ``gc``). The reverse ordering would leave database
rows pointing at files that do not exist, which is a corrupt archive.
"""

from __future__ import annotations

import mimetypes
import os
import sqlite3
import tempfile
from dataclasses import dataclass
from pathlib import Path

from .config import Config
from .crypto import DecryptError, read_attachment, sha256_hex
from .extract import Attachment, Message


@dataclass
class MediaResult:
    """The outcome of storing one attachment's bytes.

    Attributes:
        sha256: Content address of the plaintext, or ``None`` if nothing was stored.
        status: ``stored``, ``not_downloaded``, ``missing_blob``, or ``decrypt_failed``.
        size_bytes: Plaintext size, when stored.
        is_new: Whether this run wrote the blob for the first time.
        text: Decoded text, for ``long-message`` attachments.
        detail: Human-readable failure reason, when not stored.
    """

    sha256: str | None = None
    status: str = "not_downloaded"
    size_bytes: int = 0
    is_new: bool = False
    text: str | None = None
    detail: str | None = None


# Signal's own MIME types, which the stdlib does not know about.
SIGNAL_TYPES = {"text/x-signal-plain": ".txt"}


def _extension(content_type: str | None, file_name: str | None) -> str:
    """Choose a file extension for a stored blob."""
    mime = content_type.split(";")[0].strip().lower() if content_type else None

    if mime in SIGNAL_TYPES:
        return SIGNAL_TYPES[mime]
    if file_name and "." in file_name:
        ext = Path(file_name).suffix.lower()
        if 1 < len(ext) <= 10:
            return ext
    if mime:
        guessed = mimetypes.guess_extension(mime)
        if guessed:
            return guessed
    return ".bin"


def rel_path(sha: str, ext: str) -> str:
    """Return the store-relative path for a blob, e.g. ``ab/abcd....jpg``."""
    return f"{sha[:2]}/{sha}{ext}"


def _write_atomic(dest: Path, data: bytes) -> None:
    """Write ``data`` to ``dest`` atomically, so a crash cannot leave a partial file."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=dest.parent, suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, dest)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def store(cfg: Config, att: Attachment, known: set[str]) -> MediaResult:
    """Decrypt one attachment and place it in the content-addressed store.

    Failures never abort the sync: a missing or corrupt blob is recorded on the
    attachment row and the run continues.

    Args:
        cfg: The archive configuration.
        att: The attachment row to store.
        known: Content addresses already present in the store, updated in place.

    Returns:
        The outcome, including the content address when stored.
    """
    if not att.path:
        # Signal never downloaded this attachment. There are no bytes to fetch.
        return MediaResult(status="not_downloaded", detail="no blob path in Signal's database")

    blob = cfg.attachments_dir / att.path
    if not blob.exists():
        return MediaResult(status="missing_blob", detail=f"blob absent: {att.path}")

    try:
        plaintext = read_attachment(blob, att.local_key, att.size, att.version)
    except (DecryptError, OSError) as exc:
        return MediaResult(status="decrypt_failed", detail=str(exc))

    sha = sha256_hex(plaintext)
    ext = _extension(att.content_type, att.file_name)
    dest = cfg.media_dir / rel_path(sha, ext)

    text = None
    if att.attachment_type == "long-message":
        text = plaintext.decode("utf-8", errors="replace")

    is_new = False
    if sha not in known and not dest.exists():
        cfg.assert_readonly(dest)
        _write_atomic(dest, plaintext)
        is_new = True
    known.add(sha)

    return MediaResult(
        sha256=sha,
        status="stored",
        size_bytes=len(plaintext),
        is_new=is_new,
        text=text,
    )


def load_known(conn: sqlite3.Connection) -> set[str]:
    """Return every content address already recorded in the archive."""
    return {r[0] for r in conn.execute("SELECT sha256 FROM media")}


def collect(
    cfg: Config, msgs: list[Message], known: set[str]
) -> tuple[dict[tuple[str, int, str, int], MediaResult], dict[str, dict]]:
    """Decrypt and store every attachment across a batch of messages.

    Args:
        cfg: The archive configuration.
        msgs: The messages to process.
        known: Content addresses already in the store, updated in place.

    Returns:
        A tuple of (attachment results keyed by Signal's natural attachment key, new
        media rows keyed by content address).
    """
    cfg.media_dir.mkdir(parents=True, exist_ok=True)
    results: dict[tuple[str, int, str, int], MediaResult] = {}
    new_media: dict[str, dict] = {}

    for msg in msgs:
        for att in msg.attachments:
            key = (
                msg.msg_key,
                att.edit_history_index,
                att.attachment_type,
                att.order_in_message,
            )
            result = store(cfg, att, known)
            results[key] = result

            if result.sha256 and result.sha256 not in new_media:
                new_media[result.sha256] = {
                    "sha256": result.sha256,
                    "rel_path": rel_path(
                        result.sha256, _extension(att.content_type, att.file_name)
                    ),
                    "size_bytes": result.size_bytes,
                    "content_type": att.content_type,
                    "ext": _extension(att.content_type, att.file_name),
                    "width": att.width,
                    "height": att.height,
                    "blurhash": att.blurhash,
                    "signal_plaintext_hash": att.plaintext_hash,
                    "is_new": result.is_new,
                }

    return results, new_media


def unreferenced(conn: sqlite3.Connection, cfg: Config) -> list[Path]:
    """Return media files on disk that no archive row references."""
    referenced = {
        r[0]
        for r in conn.execute(
            "SELECT rel_path FROM media WHERE sha256 IN "
            "(SELECT media_sha256 FROM attachments WHERE media_sha256 IS NOT NULL "
            " UNION SELECT image_media_sha256 FROM message_previews "
            " WHERE image_media_sha256 IS NOT NULL)"
        )
    }
    orphans = []
    for path in cfg.media_dir.rglob("*"):
        if path.is_file() and str(path.relative_to(cfg.media_dir)) not in referenced:
            orphans.append(path)
    return orphans
