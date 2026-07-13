"""Acceptance tests for the merge engine.

The merge is the product; everything else is plumbing. Each test drives a sequence of
synthetic snapshots and asserts the archive is a superset of every state ever observed.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from signal_archive import config, db, extract, media, merge

from conftest import SnapshotBuilder


def sync(cfg: config.Config, snap_path: Path, *, run_media: bool = False) -> merge.Stats:
    """Run one full merge of a snapshot into the archive."""
    conn = db.connect(cfg.archive_db)
    db.migrate(conn, cfg.backup_dir)

    cur = conn.execute(
        "INSERT INTO sync_runs (started_at, status, archive_schema_version) VALUES (?, 'running', 1)",
        (db.utcnow(),),
    )
    run_id = cur.lastrowid

    snap = db.open_snapshot(snap_path)
    convs = extract.conversations(snap)
    aci = extract.our_aci(snap)
    msgs = list(extract.messages(snap, convs, aci))
    snap.close()

    known = media.load_known(conn)
    results, new_media = media.collect(cfg, msgs, known) if run_media else ({}, {})

    with db.transaction(conn):
        stats = merge.run(conn, cfg, convs, msgs, results, new_media, run_id)
        conn.execute(
            "UPDATE sync_runs SET status = 'ok', finished_at = ?, messages_seen = ? WHERE id = ?",
            (db.utcnow(), stats.messages_seen, run_id),
        )
    conn.close()
    return stats


def archive(cfg: config.Config) -> sqlite3.Connection:
    """Open the archive for assertions."""
    return db.connect(cfg.archive_db, readonly=True)


def test_resync_identical_snapshot_writes_nothing(cfg, workspace):
    """An unchanged message must cost zero writes — no row churn, no FTS churn."""
    snap = workspace / "s.db"
    b = SnapshotBuilder(snap)
    b.message("m1", body="hello")
    b.close()

    first = sync(cfg, snap)
    assert first.messages_inserted == 1

    second = sync(cfg, snap)
    assert second.messages_inserted == 0
    assert second.messages_updated == 0, "identical snapshot must not rewrite rows"

    with archive(cfg) as conn:
        assert conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 1


def test_edit_retains_the_superseded_body(cfg, workspace):
    """An edit updates the body but must never lose the old one."""
    snap = workspace / "s.db"
    b = SnapshotBuilder(snap)
    b.message("m1", body="original text")
    b.close()
    sync(cfg, snap)

    b = SnapshotBuilder(snap)  # same sent_at + author => same msg_key
    b.message("m1", body="edited text",
              edit_history=[{"body": "original text", "timestamp": 1_700_000_000_000}])
    b.close()
    stats = sync(cfg, snap)

    assert stats.edits_detected == 1
    with archive(cfg) as conn:
        assert conn.execute("SELECT body FROM messages").fetchone()[0] == "edited text"
        bodies = {r[0] for r in conn.execute("SELECT body FROM message_versions")}
        assert bodies == {"original text", "edited text"}


def test_edit_without_edit_history_still_retains_old_body(cfg, workspace):
    """The archive must not depend on Signal populating editHistory.

    This is the belt-and-braces case: we saw the old body ourselves, so we keep it even
    when Signal offers no record that an edit ever happened.
    """
    snap = workspace / "s.db"
    b = SnapshotBuilder(snap)
    b.message("m1", body="version one")
    b.close()
    sync(cfg, snap)

    b = SnapshotBuilder(snap)
    b.message("m1", body="version two")  # no edit_history at all
    b.close()
    stats = sync(cfg, snap)

    assert stats.edits_detected == 1
    with archive(cfg) as conn:
        bodies = {r[0] for r in conn.execute("SELECT body FROM message_versions")}
        assert bodies == {"version one", "version two"}, (
            "old body lost when Signal did not record the edit"
        )
        assert conn.execute("SELECT body FROM messages").fetchone()[0] == "version two"
        assert conn.execute("SELECT is_edited FROM messages").fetchone()[0] == 1


def test_delete_for_everyone_preserves_our_body(cfg, workspace):
    """Signal wipes the body to NULL. The archive keeps what it already saw."""
    snap = workspace / "s.db"
    b = SnapshotBuilder(snap)
    b.message("m1", body="something regrettable")
    b.close()
    sync(cfg, snap)

    b = SnapshotBuilder(snap)
    b.message("m1", body=None, deleted_for_everyone=True)
    b.close()
    stats = sync(cfg, snap)

    assert stats.deletions_detected == 1
    with archive(cfg) as conn:
        row = conn.execute(
            "SELECT body, is_deleted_for_everyone, body_redacted_in_signal FROM messages"
        ).fetchone()
        assert row["body"] == "something regrettable", "a NULL body must never overwrite ours"
        assert row["is_deleted_for_everyone"] == 1
        assert row["body_redacted_in_signal"] == 1


def test_reaction_change_keeps_both(cfg, workspace):
    """Changing 👍 to ❤️ keeps both rows; the withdrawn one is merely not current."""
    snap = workspace / "s.db"
    b = SnapshotBuilder(snap)
    b.message("m1", reactions=[{"emoji": "👍", "fromId": "conv-1", "timestamp": 1}])
    b.close()
    sync(cfg, snap)

    b = SnapshotBuilder(snap)
    b.message("m1", reactions=[{"emoji": "❤️", "fromId": "conv-1", "timestamp": 2}])
    b.close()
    sync(cfg, snap)

    with archive(cfg) as conn:
        rows = {r["emoji"]: r["is_current"] for r in conn.execute("SELECT emoji, is_current FROM reactions")}
        assert rows == {"👍": 0, "❤️": 1}


def test_reaction_removal_does_not_delete_the_row(cfg, workspace):
    """A withdrawn reaction is history, not an absence."""
    snap = workspace / "s.db"
    b = SnapshotBuilder(snap)
    b.message("m1", reactions=[{"emoji": "👍", "fromId": "conv-1", "timestamp": 1}])
    b.close()
    sync(cfg, snap)

    b = SnapshotBuilder(snap)
    b.message("m1", reactions=[])
    b.close()
    stats = sync(cfg, snap)

    assert stats.reactions_removed == 1
    with archive(cfg) as conn:
        row = conn.execute("SELECT emoji, is_current, removed_run FROM reactions").fetchone()
        assert row["emoji"] == "👍"
        assert row["is_current"] == 0
        assert row["removed_run"] is not None


def test_vanished_message_is_kept_with_its_body(cfg, workspace):
    """A disappearing message that expires out of Signal survives in the archive."""
    snap = workspace / "s.db"
    b = SnapshotBuilder(snap)
    b.message("m1", body="ephemeral", expire_timer=3600)
    b.message("m2", body="permanent", sent_at=1_700_000_001_000)
    b.close()
    sync(cfg, snap)

    b = SnapshotBuilder(snap)
    b.message("m2", body="permanent", sent_at=1_700_000_001_000)  # m1 has expired away
    b.close()
    stats = sync(cfg, snap)

    assert stats.messages_vanished == 1
    with archive(cfg) as conn:
        row = conn.execute(
            "SELECT body, present_in_signal, vanish_reason FROM messages WHERE body = 'ephemeral'"
        ).fetchone()
        assert row is not None, "the expired message was lost"
        assert row["present_in_signal"] == 0
        assert row["vanish_reason"] == "expired"


def test_vanished_message_keeps_its_reactions(cfg, workspace):
    """Reactions on a vanished message were not withdrawn — the message went with them."""
    snap = workspace / "s.db"
    b = SnapshotBuilder(snap)
    b.message("m1", body="x", expire_timer=60,
              reactions=[{"emoji": "👍", "fromId": "conv-1", "timestamp": 1}])
    b.close()
    sync(cfg, snap)

    b = SnapshotBuilder(snap)  # m1 gone entirely
    b.close()
    sync(cfg, snap)

    with archive(cfg) as conn:
        row = conn.execute("SELECT is_current FROM reactions").fetchone()
        assert row["is_current"] == 1, "a vanished message must not have its reactions reconciled away"


def test_vanished_message_can_reappear(cfg, workspace):
    """Absence is not proof of deletion; a returning message flips back to present."""
    snap = workspace / "s.db"
    b = SnapshotBuilder(snap)
    b.message("m1", body="x")
    b.close()
    sync(cfg, snap)

    b = SnapshotBuilder(snap)
    b.close()
    sync(cfg, snap)

    b = SnapshotBuilder(snap)
    b.message("m1", body="x")
    b.close()
    sync(cfg, snap)

    with archive(cfg) as conn:
        row = conn.execute("SELECT present_in_signal, vanished_run FROM messages").fetchone()
        assert row["present_in_signal"] == 1
        assert row["vanished_run"] is None


def test_relink_merges_rather_than_duplicating(cfg, workspace):
    """A re-link regenerates every Signal id. The archive must not double.

    This is the case that makes deduplicating on Signal's `messages.id` unsafe, and it is
    the reason the archive keys on protocol identity instead.
    """
    snap = workspace / "s.db"
    b = SnapshotBuilder(snap)
    b.message("old-id-1", body="hello", sent_at=1_700_000_000_000)
    b.message("old-id-2", body="goodbye", sent_at=1_700_000_002_000)
    b.close()
    sync(cfg, snap)

    # After a re-link: same conversation and messages, entirely new local UUIDs.
    b = SnapshotBuilder(snap)
    b.conversation("conv-999", service_id="22222222-2222-2222-2222-222222222222", name="Alice")
    b.message("brand-new-id-1", body="hello", sent_at=1_700_000_000_000, conv="conv-999")
    b.message("brand-new-id-2", body="goodbye", sent_at=1_700_000_002_000, conv="conv-999")
    b.close()
    stats = sync(cfg, snap)

    assert stats.messages_inserted == 0, "a re-link duplicated the archive"
    with archive(cfg) as conn:
        assert conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 2
        # Both Signal conversation ids now alias the same stable conversation.
        n = conn.execute("SELECT COUNT(*) FROM conversation_aliases").fetchone()[0]
        assert n == 2


def test_sanity_gate_aborts_on_a_collapsed_snapshot(cfg, workspace):
    """A snapshot that lost most of its messages must not be merged."""
    from signal_archive import snapshot as snap_mod

    snap = workspace / "s.db"
    b = SnapshotBuilder(snap)
    for i in range(100):
        b.message(f"m{i}", body=f"msg {i}", sent_at=1_700_000_000_000 + i * 1000)
    b.close()
    sync(cfg, snap)

    b = SnapshotBuilder(snap)
    b.message("m0", body="msg 0")
    b.close()

    conn = db.connect(cfg.archive_db)
    info = snap_mod.inspect(cfg, snap)
    with pytest.raises(snap_mod.SanityGateError, match="re-linked"):
        snap_mod.sanity_gate(conn, info, cfg)
    conn.close()

    with archive(cfg) as conn:
        assert conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 100


def test_shared_blob_is_stored_once(cfg, workspace):
    """One blob backing two messages yields one media row and two attachment rows."""
    from signal_archive.crypto import sha256_hex

    payload = b"\xff\xd8\xff\xe0 pretend jpeg bytes"
    blob = cfg.attachments_dir / "ab" / "sharedblob"
    blob.parent.mkdir(parents=True, exist_ok=True)
    blob.write_bytes(payload)  # version=None => stored plaintext

    snap = workspace / "s.db"
    b = SnapshotBuilder(snap)
    b.message("m1", body="look", sent_at=1_700_000_000_000)
    b.message("m2", body="again", sent_at=1_700_000_005_000)
    b.attachment("m1", path="ab/sharedblob", size=len(payload),
                 plaintext_hash=sha256_hex(payload))
    b.attachment("m2", path="ab/sharedblob", size=len(payload),
                 plaintext_hash=sha256_hex(payload))
    b.close()
    sync(cfg, snap, run_media=True)

    with archive(cfg) as conn:
        assert conn.execute("SELECT COUNT(*) FROM media").fetchone()[0] == 1
        assert conn.execute(
            "SELECT COUNT(*) FROM attachments WHERE media_sha256 IS NOT NULL"
        ).fetchone()[0] == 2
        rel = conn.execute("SELECT rel_path FROM media").fetchone()[0]
        assert (cfg.media_dir / rel).read_bytes() == payload


def test_failed_merge_rolls_back_completely(cfg, workspace):
    """An exception mid-merge must leave the archive exactly as it was."""
    snap = workspace / "s.db"
    b = SnapshotBuilder(snap)
    b.message("m1", body="first")
    b.close()
    sync(cfg, snap)

    conn = db.connect(cfg.archive_db)
    before = conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]

    with pytest.raises(RuntimeError, match="boom"):
        with db.transaction(conn):
            conn.execute("UPDATE messages SET body = 'corrupted by a failed run'")
            conn.execute("DELETE FROM reactions")
            raise RuntimeError("boom")

    assert conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == before
    assert conn.execute("SELECT body FROM messages").fetchone()[0] == "first", (
        "a failed merge left partial writes behind"
    )
    conn.close()


def test_fts_finds_messages(cfg, workspace):
    """Full-text search must be populated and stay consistent through an edit."""
    snap = workspace / "s.db"
    b = SnapshotBuilder(snap)
    b.message("m1", body="the quick brown fox")
    b.close()
    sync(cfg, snap)

    with archive(cfg) as conn:
        hits = conn.execute(
            "SELECT COUNT(*) FROM messages_fts WHERE messages_fts MATCH 'brown'"
        ).fetchone()[0]
        assert hits == 1

    b = SnapshotBuilder(snap)
    b.message("m1", body="a lazy dog")
    b.close()
    sync(cfg, snap)

    with archive(cfg) as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM messages_fts WHERE messages_fts MATCH 'brown'"
        ).fetchone()[0] == 0, "FTS still matches the superseded body"
        assert conn.execute(
            "SELECT COUNT(*) FROM messages_fts WHERE messages_fts MATCH 'lazy'"
        ).fetchone()[0] == 1

    # integrity-check writes to the index, so it needs a writable connection.
    conn = db.connect(cfg.archive_db)
    conn.execute("INSERT INTO messages_fts(messages_fts) VALUES('integrity-check')")
    conn.close()


def test_source_contains_no_destructive_upserts():
    """`INSERT OR REPLACE` is DELETE+INSERT: it would cascade-delete a message's children.

    `INSERT OR IGNORE` on messages would freeze rows at first-seen state. Neither may
    appear in the merge path.
    """
    src = Path(__file__).parent.parent / "src"
    offenders = []
    for path in src.rglob("*.py"):
        # Match the SQL form only. The modules discuss these statements in prose to
        # explain why they are forbidden, and that must not trip the guard.
        text = " ".join(path.read_text().upper().split())
        for bad in ("INSERT OR REPLACE INTO", "INSERT OR IGNORE INTO"):
            if bad in text:
                offenders.append(f"{path.name}: {bad}")
    assert not offenders, f"destructive upsert in the merge path: {offenders}"
