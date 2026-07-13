"""The merge engine: append-and-enrich upserts from a snapshot into the archive.

THE INVARIANT
-------------
No sync run may reduce the information content of any row. Signal's database is a
mutating, expiring window; the archive is a superset of every state ever observed.

    Signal does                          Archive does
    ---------------------------------    -----------------------------------------
    new message                          INSERT
    reaction / read-status arrives       UPDATE (enrich)
    message edited                       update body, RETAIN old body as a version
    reaction removed                     keep the row, is_current = 0
    delete-for-everyone (body -> NULL)   KEEP our body, flag it
    disappearing message expires         KEEP the row, present_in_signal = 0
    re-link (all new UUIDs)              merge on msg_key; no duplicates

WHY THE OBVIOUS PRIMITIVES ARE BOTH WRONG
-----------------------------------------
``INSERT OR IGNORE`` freezes each row at its first-seen state, so reactions, edits, and
read status would never update — the archive would be a snapshot of whenever it happened
to first see a message.

``INSERT OR REPLACE`` is worse, and in a way that is easy to miss: it is implemented as
DELETE + INSERT, so with ``ON DELETE CASCADE`` it silently destroys the message's
reactions, versions, and attachment rows. It also resets unnamed columns to their
defaults, and happily overwrites an archived body with the NULL that Signal leaves behind
after a delete-for-everyone.

The only correct primitive is ``INSERT ... ON CONFLICT DO UPDATE``, applied with
per-field-class rules. A test asserts that neither of the other two appears in ``src/``.

FIELD CLASSES
-------------
1. Immutable identity (``msg_key``, ``conv_key``, ``author_key``, ``sent_at``, ``type``):
   set on insert. A later disagreement is logged as ``identity_conflict``, never applied —
   it would mean our key derivation is broken, and we want to hear about it.
2. Monotonic enrichment (``read_status``, ``seen_status``, ``server_guid``, ...): the
   snapshot is strictly better-informed, so take its value.
3. Destructive-capable content (``body``): take the snapshot's value only when it is not a
   destruction. A body going non-NULL -> NULL is a delete-for-everyone; keep ours.
4. Archive bookkeeping (``present_in_signal``, ``first_seen_run``, ...): ours alone.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field

from . import keys
from .config import Config
from .extract import Conversation, Message


@dataclass
class Stats:
    """Counters for one sync run."""

    conversations_seen: int = 0
    messages_seen: int = 0
    messages_inserted: int = 0
    messages_updated: int = 0
    messages_vanished: int = 0
    edits_detected: int = 0
    deletions_detected: int = 0
    reactions_added: int = 0
    reactions_removed: int = 0
    media_new: int = 0
    media_bytes_new: int = 0
    long_messages_recovered: int = 0
    events: list[tuple[str, str, str | None, str]] = field(default_factory=list)

    def event(self, level: str, kind: str, msg_key: str | None, **detail) -> None:
        """Record a sync event for later persistence."""
        self.events.append((level, kind, msg_key, json.dumps(detail)))


def _log_events(conn: sqlite3.Connection, run_id: int, stats: Stats) -> None:
    conn.executemany(
        "INSERT INTO sync_events (run_id, level, kind, msg_key, detail) VALUES (?, ?, ?, ?, ?)",
        [(run_id, lvl, kind, mk, detail) for lvl, kind, mk, detail in stats.events],
    )


def merge_conversations(
    conn: sqlite3.Connection, convs: dict[str, Conversation], run_id: int, stats: Stats
) -> None:
    """Upsert conversations and record Signal's local ids as aliases.

    Many Signal conversation ids may map onto one stable ``conv_key`` across a re-link, so
    the alias table preserves that history rather than losing it.
    """
    for conv in convs.values():
        conn.execute(
            """
            INSERT INTO conversations (
                conv_key, kind, title, service_id, e164, group_id, active_at,
                src_json, content_fingerprint, present_in_signal,
                first_seen_run, last_changed_run
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
            ON CONFLICT(conv_key) DO UPDATE SET
                -- Enrichment: prefer a real title over nothing, never blank one out.
                title               = COALESCE(excluded.title, conversations.title),
                service_id          = COALESCE(excluded.service_id, conversations.service_id),
                e164                = COALESCE(excluded.e164, conversations.e164),
                group_id            = COALESCE(excluded.group_id, conversations.group_id),
                active_at           = COALESCE(excluded.active_at, conversations.active_at),
                src_json            = COALESCE(excluded.src_json, conversations.src_json),
                content_fingerprint = excluded.content_fingerprint,
                present_in_signal   = 1,
                vanished_run        = NULL,
                last_changed_run    = CASE
                    WHEN conversations.content_fingerprint IS NOT excluded.content_fingerprint
                    THEN excluded.last_changed_run
                    ELSE conversations.last_changed_run
                END
            """,
            (
                conv.conv_key, conv.kind, conv.title, conv.service_id, conv.e164,
                conv.group_id, conv.active_at, conv.src_json, conv.fingerprint,
                run_id, run_id,
            ),
        )
        conn.execute(
            "INSERT INTO conversation_aliases (signal_conversation_id, conv_key, first_seen_run) "
            "VALUES (?, ?, ?) ON CONFLICT(signal_conversation_id) DO NOTHING",
            (conv.signal_id, conv.conv_key, run_id),
        )
        stats.conversations_seen += 1


def _record_version(
    conn: sqlite3.Connection,
    msg_key: str,
    body: str | None,
    body_hash: str,
    sent_at: int | None,
    edit_index: int | None,
    origin: str,
    run_id: int,
) -> None:
    """Append a message body version. UNIQUE(msg_key, body_hash) makes this idempotent."""
    conn.execute(
        "INSERT INTO message_versions "
        "(msg_key, body, body_hash, version_sent_at, edit_history_index, origin, first_seen_run) "
        "VALUES (?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(msg_key, body_hash) DO NOTHING",
        (msg_key, body, body_hash, sent_at, edit_index, origin, run_id),
    )


def _merge_message(
    conn: sqlite3.Connection, msg: Message, existing: sqlite3.Row | None, run_id: int, stats: Stats
) -> None:
    """Insert or enrich one message according to the field-class rules."""
    if existing is None:
        conn.execute(
            """
            INSERT INTO messages (
                msg_key, signal_id, conv_key, author_key, type,
                sent_at, received_at, received_at_ms, server_timestamp, timestamp,
                body, body_hash, server_guid, source, source_service_id, source_device,
                read_status, seen_status, expire_timer, expires_at,
                expiration_start_timestamp, has_attachments, is_view_once, story_id,
                quote_target_sent_at, quote_author_key, quote_text,
                edit_count, is_edited, is_deleted_for_everyone, is_erased,
                present_in_signal, src_json, content_fingerprint,
                first_seen_run, last_changed_run
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                      ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?)
            """,
            (
                msg.msg_key, msg.signal_id, msg.conv_key, msg.author_key, msg.type,
                msg.sent_at, msg.received_at, msg.received_at_ms, msg.server_timestamp,
                msg.timestamp, msg.body, msg.body_hash, msg.server_guid, msg.source,
                msg.source_service_id, msg.source_device, msg.read_status, msg.seen_status,
                msg.expire_timer, msg.expires_at, msg.expiration_start_timestamp,
                msg.has_attachments, msg.is_view_once, msg.story_id,
                msg.quote_target_sent_at, msg.quote_author_key, msg.quote_text,
                msg.edit_count, int(msg.edit_count > 0), msg.is_deleted_for_everyone,
                msg.is_erased, msg.src_json, msg.fingerprint, run_id, run_id,
            ),
        )
        stats.messages_inserted += 1

        if msg.body is not None:
            _record_version(conn, msg.msg_key, msg.body, msg.body_hash, msg.sent_at,
                            None, "signal_current", run_id)
        for idx, body, ts in msg.edit_bodies:
            _record_version(conn, msg.msg_key, body, keys.body_hash(body), ts, idx,
                            "signal_edit_history", run_id)
        return

    # --- The message already exists. Enrich it; never reduce it. ---

    if existing["content_fingerprint"] == msg.fingerprint:
        # Nothing of substance changed. Skip entirely: no writes, no FTS churn.
        # A message can reappear after having vanished (e.g. it was only briefly absent).
        if not existing["present_in_signal"]:
            conn.execute(
                "UPDATE messages SET present_in_signal = 1, vanished_run = NULL, "
                "vanish_reason = NULL, last_changed_run = ? WHERE msg_key = ?",
                (run_id, msg.msg_key),
            )
        return

    # Class 1: immutable identity. A disagreement means our derivation is broken.
    for column, incoming in (("conv_key", msg.conv_key), ("author_key", msg.author_key),
                             ("sent_at", msg.sent_at), ("type", msg.type)):
        if existing[column] != incoming:
            stats.event("warn", "identity_conflict", msg.msg_key,
                        field=column, archived=existing[column], snapshot=incoming)

    # Class 3: destructive-capable content.
    archived_body = existing["body"]
    body_redacted = existing["body_redacted_in_signal"]
    new_body, new_hash = msg.body, msg.body_hash

    # An edit we detected ourselves, by seeing the body change. Tracked separately from
    # Signal's editHistory: the whole point of observing it is to not depend on Signal
    # having recorded it, so the flag must not depend on that either.
    observed_edit = False

    if msg.body is None and archived_body is not None:
        # Signal dropped the body (delete-for-everyone, or an erase). Keep ours.
        new_body, new_hash = archived_body, existing["body_hash"]
        body_redacted = 1
        stats.deletions_detected += 1
        stats.event("warn", "body_redacted", msg.msg_key,
                    kept_chars=len(archived_body))
    elif msg.body is not None and archived_body is not None and msg.body != archived_body:
        # An edit. Retain the superseded body — this works even if Signal never populated
        # editHistory, because we saw the old body ourselves.
        _record_version(conn, msg.msg_key, archived_body, existing["body_hash"],
                        existing["sent_at"], None, "archive_observed", run_id)
        observed_edit = True
        stats.edits_detected += 1
        stats.event("info", "edit_detected", msg.msg_key,
                    old_chars=len(archived_body), new_chars=len(msg.body))

    if msg.is_deleted_for_everyone and not existing["is_deleted_for_everyone"]:
        stats.event("warn", "deleted_for_everyone", msg.msg_key)

    conn.execute(
        """
        UPDATE messages SET
            -- Signal's local id can change across a re-link; track the latest.
            signal_id                  = ?,
            -- Class 3: never let a NULL body overwrite a body we already hold.
            body                       = ?,
            body_hash                  = ?,
            body_redacted_in_signal    = ?,
            -- Class 2: monotonic enrichment. The snapshot is better-informed.
            received_at                = COALESCE(?, received_at),
            received_at_ms             = COALESCE(?, received_at_ms),
            server_timestamp           = COALESCE(?, server_timestamp),
            timestamp                  = COALESCE(?, timestamp),
            server_guid                = COALESCE(?, server_guid),
            source                     = COALESCE(?, source),
            source_service_id          = COALESCE(?, source_service_id),
            source_device              = COALESCE(?, source_device),
            read_status                = ?,
            seen_status                = ?,
            expire_timer               = COALESCE(?, expire_timer),
            expires_at                 = COALESCE(?, expires_at),
            expiration_start_timestamp = COALESCE(?, expiration_start_timestamp),
            has_attachments            = ?,
            is_view_once               = ?,
            quote_target_sent_at       = COALESCE(?, quote_target_sent_at),
            quote_author_key           = COALESCE(?, quote_author_key),
            quote_text                 = COALESCE(?, quote_text),
            -- Flags are latching: once true, they stay true.
            is_deleted_for_everyone    = MAX(is_deleted_for_everyone, ?),
            is_erased                  = MAX(is_erased, ?),
            edit_count                 = MAX(edit_count, ?),
            is_edited                  = MAX(is_edited, ?),
            present_in_signal          = 1,
            vanished_run               = NULL,
            vanish_reason              = NULL,
            src_json                   = COALESCE(?, src_json),
            content_fingerprint        = ?,
            last_changed_run           = ?
        WHERE msg_key = ?
        """,
        (
            msg.signal_id, new_body, new_hash, body_redacted,
            msg.received_at, msg.received_at_ms, msg.server_timestamp, msg.timestamp,
            msg.server_guid, msg.source, msg.source_service_id, msg.source_device,
            msg.read_status, msg.seen_status, msg.expire_timer, msg.expires_at,
            msg.expiration_start_timestamp, msg.has_attachments, msg.is_view_once,
            msg.quote_target_sent_at, msg.quote_author_key, msg.quote_text,
            msg.is_deleted_for_everyone, msg.is_erased,
            msg.edit_count, int(msg.edit_count > 0 or observed_edit),
            msg.src_json, msg.fingerprint, run_id, msg.msg_key,
        ),
    )
    stats.messages_updated += 1

    # Retain the superseded raw JSON, gated on the fingerprint change so that
    # delivery-receipt churn does not store several copies per message for nothing.
    if existing["src_json"]:
        conn.execute(
            "INSERT INTO message_json_history "
            "(msg_key, content_fingerprint, src_json, superseded_run) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(msg_key, content_fingerprint) DO NOTHING",
            (msg.msg_key, existing["content_fingerprint"], existing["src_json"], run_id),
        )

    if new_body is not None:
        _record_version(conn, msg.msg_key, new_body, new_hash, msg.sent_at, None,
                        "signal_current", run_id)
    for idx, body, ts in msg.edit_bodies:
        _record_version(conn, msg.msg_key, body, keys.body_hash(body), ts, idx,
                        "signal_edit_history", run_id)


def _merge_reactions(
    conn: sqlite3.Connection, msg: Message, run_id: int, stats: Stats
) -> None:
    """Reconcile a message's reactions against the snapshot.

    Only ever called for messages *present in the snapshot*. Reconciling a message that
    has vanished from Signal would mark all its reactions removed, when in truth the whole
    message expired and its reactions went with it.
    """
    incoming = {(r.reactor_key, r.emoji): r for r in msg.reactions}

    for r in msg.reactions:
        cur = conn.execute(
            "SELECT is_current FROM reactions WHERE msg_key = ? AND reactor_key = ? AND emoji = ?",
            (msg.msg_key, r.reactor_key, r.emoji),
        ).fetchone()
        conn.execute(
            "INSERT INTO reactions "
            "(msg_key, reactor_key, emoji, reaction_sent_at, is_current, first_seen_run) "
            "VALUES (?, ?, ?, ?, 1, ?) "
            "ON CONFLICT(msg_key, reactor_key, emoji) DO UPDATE SET "
            "    is_current = 1, removed_run = NULL, "
            "    reaction_sent_at = COALESCE(excluded.reaction_sent_at, reactions.reaction_sent_at)",
            (msg.msg_key, r.reactor_key, r.emoji, r.sent_at, run_id),
        )
        if cur is None:
            stats.reactions_added += 1

    # A reaction we hold that the snapshot no longer shows was withdrawn. Keep the row as
    # history; just mark it no longer current. Changing 👍 to ❤️ therefore keeps both.
    for row in conn.execute(
        "SELECT reactor_key, emoji FROM reactions WHERE msg_key = ? AND is_current = 1",
        (msg.msg_key,),
    ).fetchall():
        if (row["reactor_key"], row["emoji"]) not in incoming:
            conn.execute(
                "UPDATE reactions SET is_current = 0, removed_run = ? "
                "WHERE msg_key = ? AND reactor_key = ? AND emoji = ?",
                (run_id, msg.msg_key, row["reactor_key"], row["emoji"]),
            )
            stats.reactions_removed += 1


def _merge_attachments(
    conn: sqlite3.Connection, msg: Message, results: dict, run_id: int, stats: Stats
) -> None:
    """Upsert a message's attachment rows, linking them to the media store."""
    for att in msg.attachments:
        key = (msg.msg_key, att.edit_history_index, att.attachment_type, att.order_in_message)
        result = results.get(key)
        if result is None:
            continue

        if result.status in ("missing_blob", "decrypt_failed"):
            stats.event("warn", result.status, msg.msg_key,
                        path=att.path, type=att.attachment_type, detail=result.detail)

        conn.execute(
            """
            INSERT INTO attachments (
                msg_key, edit_history_index, attachment_type, order_in_message,
                media_sha256, file_name, content_type, size_bytes, caption,
                width, height, blurhash, signal_path, signal_plaintext_hash,
                status, present_in_signal, first_seen_run
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)
            ON CONFLICT(msg_key, edit_history_index, attachment_type, order_in_message)
            DO UPDATE SET
                -- Enrichment only: once we have the bytes, a later snapshot that has
                -- dropped them (Signal prunes its cache) must not unlink them.
                media_sha256      = COALESCE(excluded.media_sha256, attachments.media_sha256),
                file_name         = COALESCE(excluded.file_name, attachments.file_name),
                content_type      = COALESCE(excluded.content_type, attachments.content_type),
                size_bytes        = COALESCE(excluded.size_bytes, attachments.size_bytes),
                caption           = COALESCE(excluded.caption, attachments.caption),
                status            = CASE
                    WHEN attachments.media_sha256 IS NOT NULL THEN attachments.status
                    ELSE excluded.status
                END,
                present_in_signal = 1,
                vanished_run      = NULL
            """,
            (
                msg.msg_key, att.edit_history_index, att.attachment_type,
                att.order_in_message, result.sha256, att.file_name, att.content_type,
                result.size_bytes or att.size, att.caption, att.width, att.height,
                att.blurhash, att.path, att.plaintext_hash, result.status, run_id,
            ),
        )

        if result.sha256 and att.plaintext_hash and result.sha256 != att.plaintext_hash:
            stats.event("warn", "hash_mismatch", msg.msg_key,
                        ours=result.sha256, signal=att.plaintext_hash)


def _vanish_pass(
    conn: sqlite3.Connection, seen: set[str], run_id: int, stats: Stats
) -> None:
    """Flag archived messages that are no longer present in Signal.

    The row and its body are kept. Only the flag changes — this is the whole point of the
    archive: it outlives Signal's expiry window.
    """
    conn.execute("CREATE TEMP TABLE IF NOT EXISTS _seen (msg_key TEXT PRIMARY KEY)")
    conn.execute("DELETE FROM _seen")
    conn.executemany("INSERT INTO _seen (msg_key) VALUES (?)", [(k,) for k in seen])

    rows = conn.execute(
        "SELECT msg_key, expire_timer FROM messages "
        "WHERE present_in_signal = 1 AND msg_key NOT IN (SELECT msg_key FROM _seen)"
    ).fetchall()

    for row in rows:
        # HEURISTIC: an expiry and a user-initiated "delete for me" are indistinguishable
        # from the data. Do not present this as fact in any view.
        reason = "expired" if (row["expire_timer"] or 0) > 0 else "unknown"
        conn.execute(
            "UPDATE messages SET present_in_signal = 0, vanished_run = ?, vanish_reason = ? "
            "WHERE msg_key = ?",
            (run_id, reason, row["msg_key"]),
        )
        stats.event("info", "vanished", row["msg_key"], reason=reason)

    stats.messages_vanished = len(rows)


def _resolve_quotes(conn: sqlite3.Connection) -> None:
    """Link quotes to the messages they quote, where the target is in the archive."""
    conn.execute(
        """
        UPDATE messages SET quote_target_msg_key = (
            SELECT t.msg_key FROM messages t
            WHERE t.conv_key = messages.conv_key
              AND t.sent_at  = messages.quote_target_sent_at
              AND (messages.quote_author_key IS NULL OR t.author_key = messages.quote_author_key)
            LIMIT 1
        )
        WHERE quote_target_sent_at IS NOT NULL AND quote_target_msg_key IS NULL
        """
    )


def run(
    conn: sqlite3.Connection,
    cfg: Config,
    convs: dict[str, Conversation],
    msgs: list[Message],
    media_results: dict,
    new_media: dict[str, dict],
    run_id: int,
) -> Stats:
    """Merge a snapshot into the archive inside the caller's transaction.

    Args:
        conn: An open archive connection, already inside a transaction.
        cfg: The archive configuration.
        convs: Conversations from the snapshot.
        msgs: Messages from the snapshot.
        media_results: Per-attachment storage outcomes from :func:`media.collect`.
        new_media: New media rows from :func:`media.collect`.
        run_id: The current ``sync_runs`` id.

    Returns:
        Counters describing what changed.
    """
    stats = Stats()

    merge_conversations(conn, convs, run_id, stats)

    for row in new_media.values():
        conn.execute(
            "INSERT INTO media (sha256, rel_path, size_bytes, content_type, ext, width, "
            "height, blurhash, signal_plaintext_hash, first_seen_run) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(sha256) DO NOTHING",
            (
                row["sha256"], row["rel_path"], row["size_bytes"], row["content_type"],
                row["ext"], row["width"], row["height"], row["blurhash"],
                row["signal_plaintext_hash"], run_id,
            ),
        )
        if row["is_new"]:
            stats.media_new += 1
            stats.media_bytes_new += row["size_bytes"]

    seen: set[str] = set()
    for msg in msgs:
        stats.messages_seen += 1
        seen.add(msg.msg_key)

        existing = conn.execute(
            "SELECT body, body_hash, sent_at, conv_key, author_key, type, src_json, "
            "       content_fingerprint, present_in_signal, is_deleted_for_everyone, "
            "       body_redacted_in_signal "
            "FROM messages WHERE msg_key = ?",
            (msg.msg_key,),
        ).fetchone()

        _merge_message(conn, msg, existing, run_id, stats)
        _merge_reactions(conn, msg, run_id, stats)
        _merge_attachments(conn, msg, media_results, run_id, stats)

        # A long-message attachment carries the full text of an overflowing message.
        # Signal normally hydrates it back into `body`, but if it ever does not, this
        # keeps the complete text.
        for att in msg.attachments:
            if att.attachment_type != "long-message":
                continue
            key = (msg.msg_key, att.edit_history_index, "long-message", att.order_in_message)
            result = media_results.get(key)
            if result and result.text and len(result.text) > len(msg.body or ""):
                conn.execute(
                    "UPDATE messages SET body = ?, body_hash = ? WHERE msg_key = ?",
                    (result.text, keys.body_hash(result.text), msg.msg_key),
                )
                _record_version(conn, msg.msg_key, result.text, keys.body_hash(result.text),
                                msg.sent_at, None, "long_message_attachment", run_id)
                stats.long_messages_recovered += 1
                stats.event("info", "long_message_recovered", msg.msg_key,
                            body_chars=len(msg.body or ""), full_chars=len(result.text))

    _vanish_pass(conn, seen, run_id, stats)
    _resolve_quotes(conn)
    _log_events(conn, run_id, stats)

    return stats
