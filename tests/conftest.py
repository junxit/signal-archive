"""Builders for synthetic Signal snapshots.

The acceptance tests drive the merge engine with sequences of hand-built snapshots, so
each scenario (an edit, a withdrawn reaction, a delete-for-everyone, a re-link) can be
expressed exactly rather than waited for.
"""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from signal_archive import config  # noqa: E402

OUR_ACI = "11111111-1111-1111-1111-111111111111"
THEIR_ACI = "22222222-2222-2222-2222-222222222222"

# The single source for the `workspace` fixture's known_signal_schema below, so the default
# snapshot sits exactly on the verified version and neither schema gate fires. Kept in step
# with config.toml by test_snapshot.test_config_and_test_schema_agree.
KNOWN_SCHEMA = 1770


class SnapshotBuilder:
    """Builds a synthetic decrypted Signal snapshot.

    Args:
        path: Where to write the snapshot.
        user_version: Signal's ``PRAGMA user_version``, for exercising the schema gates.
        drop_columns: ``table.column`` names to omit, for exercising the column contract.
    """

    def __init__(
        self,
        path: Path,
        *,
        user_version: int = KNOWN_SCHEMA,
        drop_columns: tuple[str, ...] = (),
    ) -> None:
        # Each builder produces a fresh snapshot representing Signal's state *now*, so
        # rebuilding over an existing path replaces it rather than accumulating.
        path.unlink(missing_ok=True)
        self.path = path
        self.dropped = drop_columns
        self.conn = sqlite3.connect(path)
        self.conn.executescript(
            """
            CREATE TABLE items (id TEXT PRIMARY KEY, json TEXT);
            CREATE TABLE conversations (
                id TEXT PRIMARY KEY, json TEXT, active_at INTEGER, type TEXT,
                members TEXT, name TEXT, profileName TEXT, profileFamilyName TEXT,
                profileFullName TEXT, e164 TEXT, serviceId TEXT, groupId TEXT
            );
            CREATE TABLE messages (
                id TEXT PRIMARY KEY, conversationId TEXT, type TEXT, body TEXT,
                sent_at INTEGER, received_at INTEGER, received_at_ms INTEGER,
                serverTimestamp INTEGER, timestamp INTEGER, serverGuid TEXT,
                source TEXT, sourceServiceId TEXT, sourceDevice INTEGER,
                readStatus INTEGER, seenStatus INTEGER, expireTimer INTEGER,
                expires_at INTEGER, expirationStartTimestamp INTEGER,
                hasAttachments INTEGER, isViewOnce INTEGER, storyId TEXT, json TEXT
            );
            CREATE TABLE message_attachments (
                messageId TEXT, editHistoryIndex INTEGER, attachmentType TEXT,
                orderInMessage INTEGER, conversationId TEXT, sentAt INTEGER,
                size INTEGER, contentType TEXT, path TEXT, plaintextHash TEXT,
                localKey TEXT, caption TEXT, fileName TEXT, blurHash TEXT,
                height INTEGER, width INTEGER, version INTEGER, pending INTEGER,
                PRIMARY KEY (messageId, editHistoryIndex, attachmentType, orderInMessage)
            );
            """
        )
        for spec in drop_columns:
            table, column = spec.split(".", 1)
            try:
                self.conn.execute(f"ALTER TABLE {table} DROP COLUMN {column}")
            except sqlite3.OperationalError:
                # SQLite refuses to drop a PRIMARY KEY or indexed column, and several
                # contract columns are in message_attachments' PK. Signal would need a
                # table rebuild to drop one too, so mirror that.
                self._rebuild_without(table, column)
        self.conn.execute(f"PRAGMA user_version = {int(user_version)}")
        self.conn.execute(
            "INSERT INTO items (id, json) VALUES ('uuid_id', ?)",
            (json.dumps({"id": "uuid_id", "value": f"{OUR_ACI}.1"}),),
        )
        self.conversation("conv-1", service_id=THEIR_ACI, name="Alice")

    def _rebuild_without(self, table: str, column: str) -> None:
        """Recreate a table without one column, for columns SQLite refuses to drop.

        The replacement carries the surviving columns and their declared types but no
        PRIMARY KEY, which is what makes dropping a key member possible at all. Only the
        column contract reads these tables, and it reads ``PRAGMA table_info``.

        Args:
            table: The table to rebuild.
            column: The column to leave out.

        Raises:
            ValueError: If the column is not present, which would otherwise rebuild an
                identical table and let a typo'd test pass vacuously.
        """
        info = self.conn.execute(f"PRAGMA table_info({table})").fetchall()
        surviving = [(row[1], row[2]) for row in info if row[1] != column]
        if len(surviving) == len(info):
            raise ValueError(f"{table} has no column {column} to drop")

        names = ", ".join(name for name, _ in surviving)
        declarations = ", ".join(f"{name} {decl}" for name, decl in surviving)
        self.conn.executescript(
            f"CREATE TABLE {table}__new ({declarations});"
            f"INSERT INTO {table}__new ({names}) SELECT {names} FROM {table};"
            f"DROP TABLE {table};"
            f"ALTER TABLE {table}__new RENAME TO {table};"
        )

    def conversation(
        self,
        conv_id: str,
        *,
        service_id: str | None = None,
        name: str | None = None,
        group_id: str | None = None,
    ) -> None:
        """Add a conversation."""
        kind = "group" if group_id else "private"
        self.conn.execute(
            "INSERT OR REPLACE INTO conversations "
            "(id, json, active_at, type, name, profileName, e164, serviceId, groupId) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                conv_id,
                json.dumps({"id": conv_id, "type": kind, "serviceId": service_id}),
                1_700_000_000_000,
                kind,
                name,
                name,
                None,
                service_id,
                group_id,
            ),
        )

    def message(
        self,
        msg_id: str,
        *,
        body: str | None = "hello",
        sent_at: int = 1_700_000_000_000,
        conv: str = "conv-1",
        outgoing: bool = False,
        reactions: list[dict] | None = None,
        edit_history: list[dict] | None = None,
        deleted_for_everyone: bool = False,
        expire_timer: int = 0,
        read_status: int = 0,
        extra_json: dict | None = None,
    ) -> None:
        """Add a message."""
        blob: dict = {"id": msg_id}
        if reactions:
            blob["reactions"] = reactions
        if edit_history:
            blob["editHistory"] = edit_history
        if deleted_for_everyone:
            blob["deletedForEveryone"] = True
        if extra_json:
            blob.update(extra_json)

        self.conn.execute(
            "INSERT OR REPLACE INTO messages "
            "(id, conversationId, type, body, sent_at, received_at, received_at_ms, "
            " sourceServiceId, readStatus, expireTimer, hasAttachments, json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)",
            (
                msg_id,
                conv,
                "outgoing" if outgoing else "incoming",
                body,
                sent_at,
                sent_at,
                sent_at,
                OUR_ACI if outgoing else THEIR_ACI,
                read_status,
                expire_timer,
                json.dumps(blob),
            ),
        )

    def attachment(
        self,
        msg_id: str,
        *,
        path: str | None = None,
        att_type: str = "attachment",
        order: int = 0,
        content_type: str = "image/jpeg",
        size: int | None = None,
        local_key: str | None = None,
        plaintext_hash: str | None = None,
    ) -> None:
        """Add an attachment row."""
        self.conn.execute(
            "INSERT OR REPLACE INTO message_attachments "
            "(messageId, editHistoryIndex, attachmentType, orderInMessage, path, "
            " localKey, size, contentType, version, plaintextHash, fileName) "
            "VALUES (?, -1, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                msg_id, att_type, order, path, local_key, size, content_type,
                2 if local_key else None, plaintext_hash, "photo.jpg",
            ),
        )

    def close(self) -> None:
        """Commit and close."""
        self.conn.commit()
        self.conn.close()


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    """A workspace with a config.toml, pointed at a fake Signal directory."""
    signal_dir = tmp_path / "signal"
    (signal_dir / "attachments.noindex").mkdir(parents=True)
    (tmp_path / "config.toml").write_text(
        f"""
[paths]
signal_dir = "{signal_dir}"
archive_db = "archive.db"
media_dir = "media"
work_dir = "work"
backup_dir = "backups"
html_out = "out/html"

[sync]
archive_disappearing = true
sanity_drop_pct = 20
known_signal_schema = {KNOWN_SCHEMA}
min_signal_schema = 1360
delete_snapshot = false
"""
    )
    return tmp_path


@pytest.fixture
def cfg(workspace: Path) -> config.Config:
    """The loaded configuration for the temporary workspace."""
    return config.load(workspace)
