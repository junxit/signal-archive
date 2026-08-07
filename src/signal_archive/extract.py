"""Reading conversations, messages, and attachments out of the decrypted snapshot."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

from . import keys
from .db import columns

# The columns this module reads out of Signal's snapshot. Signal migrates often, so these
# are declared once here and checked against the live snapshot by
# :func:`signal_archive.snapshot.check_schema_contract` before any of them are read.
ITEM_COLUMNS = ("id", "json")

CONVERSATION_COLUMNS = (
    "id", "json", "active_at", "type", "name", "profileName", "profileFullName",
    "e164", "serviceId", "groupId",
)

# messageId is filtered on rather than read into Attachment, but it is listed here so the
# contract covers it: without that, a rename would pass the check and then fail the query
# mid-merge with a raw OperationalError instead of aborting cleanly.
ATTACHMENT_COLUMNS = (
    "messageId", "editHistoryIndex", "attachmentType", "orderInMessage", "path",
    "localKey", "version", "size", "contentType", "fileName", "caption", "width",
    "height", "blurHash", "plaintextHash",
)

# Read best-effort: the query is filtered against the live columns and every consumer uses
# ``.get``, so a column Signal drops degrades to None rather than failing the run. Only
# REQUIRED_MESSAGE_COLUMNS are load-bearing enough that their absence would corrupt output.
MESSAGE_COLUMNS = (
    "id", "conversationId", "type", "body", "sent_at", "received_at",
    "received_at_ms", "serverTimestamp", "timestamp", "serverGuid", "source",
    "sourceServiceId", "sourceDevice", "readStatus", "seenStatus", "expireTimer",
    "expires_at", "expirationStartTimestamp", "hasAttachments", "isViewOnce",
    "storyId", "json",
)

REQUIRED_MESSAGE_COLUMNS = ("id", "conversationId", "type", "sent_at", "json")


@dataclass(frozen=True)
class Conversation:
    """A conversation as read from the snapshot."""

    conv_key: str
    signal_id: str
    kind: str
    title: str | None
    service_id: str | None
    e164: str | None
    group_id: str | None
    active_at: int | None
    src_json: str | None
    fingerprint: str


@dataclass(frozen=True)
class Attachment:
    """One ``message_attachments`` row."""

    edit_history_index: int
    attachment_type: str
    order_in_message: int
    path: str | None
    local_key: str | None
    version: int | None
    size: int | None
    content_type: str | None
    file_name: str | None
    caption: str | None
    width: int | None
    height: int | None
    blurhash: str | None
    plaintext_hash: str | None


@dataclass(frozen=True)
class Reaction:
    """A reaction, read from ``messages.json`` rather than Signal's `reactions` table."""

    reactor_key: str
    emoji: str
    sent_at: int | None


@dataclass
class Message:
    """A message as read from the snapshot, with derived identities."""

    msg_key: str
    signal_id: str
    conv_key: str
    author_key: str | None
    type: str | None
    sent_at: int | None
    received_at: int | None
    received_at_ms: int | None
    server_timestamp: int | None
    timestamp: int | None
    body: str | None
    body_hash: str
    server_guid: str | None
    source: str | None
    source_service_id: str | None
    source_device: int | None
    read_status: int | None
    seen_status: int | None
    expire_timer: int | None
    expires_at: int | None
    expiration_start_timestamp: int | None
    has_attachments: int
    is_view_once: int
    story_id: str | None
    quote_target_sent_at: int | None
    quote_author_key: str | None
    quote_text: str | None
    is_deleted_for_everyone: int
    is_erased: int
    edit_count: int
    src_json: str | None
    fingerprint: str
    reactions: list[Reaction] = field(default_factory=list)
    attachments: list[Attachment] = field(default_factory=list)
    edit_bodies: list[tuple[int, str | None, int | None]] = field(default_factory=list)
    previews: list[dict[str, Any]] = field(default_factory=list)


def our_aci(conn: sqlite3.Connection) -> str | None:
    """Read our own ACI from Signal's ``items`` table, used to normalize self-authorship."""
    row = conn.execute("SELECT json FROM items WHERE id = 'uuid_id'").fetchone()
    if row is None:
        return None
    try:
        value = json.loads(row["json"]).get("value", "")
    except (json.JSONDecodeError, AttributeError):
        return None
    # Stored as "<aci>.<deviceId>".
    return value.split(".", 1)[0] or None


def conversations(conn: sqlite3.Connection) -> dict[str, Conversation]:
    """Read all conversations, keyed by Signal's local conversation id.

    Args:
        conn: A read-only snapshot connection.

    Returns:
        A mapping of Signal conversation id to :class:`Conversation`.
    """
    out: dict[str, Conversation] = {}
    for row in conn.execute(f"SELECT {', '.join(CONVERSATION_COLUMNS)} FROM conversations"):
        kind = "group" if row["type"] == "group" else "direct"
        key = keys.conv_key(
            kind=row["type"],
            group_id=row["groupId"],
            service_id=row["serviceId"],
            e164=row["e164"],
            signal_id=row["id"],
        )
        title = row["name"] or row["profileFullName"] or row["profileName"] or row["e164"]
        out[row["id"]] = Conversation(
            conv_key=key,
            signal_id=row["id"],
            kind=kind,
            title=title,
            service_id=row["serviceId"],
            e164=row["e164"],
            group_id=row["groupId"],
            active_at=row["active_at"],
            src_json=row["json"],
            fingerprint=keys.content_fingerprint(row["json"], title),
        )
    return out


def _reactor_key(from_id: str, convs: dict[str, Conversation]) -> str:
    """Resolve a reaction's ``fromId`` (a conversation id) to a stable author key."""
    conv = convs.get(from_id)
    if conv and conv.service_id:
        return f"aci:{conv.service_id}"
    if conv and conv.e164:
        return f"e164:{conv.e164}"
    return f"convid:{from_id}"


def _attachments(conn: sqlite3.Connection, message_id: str) -> list[Attachment]:
    rows = conn.execute(
        f"SELECT {', '.join(ATTACHMENT_COLUMNS)} "
        "FROM message_attachments WHERE messageId = ? "
        "ORDER BY editHistoryIndex, attachmentType, orderInMessage",
        (message_id,),
    )
    return [
        Attachment(
            edit_history_index=r["editHistoryIndex"],
            attachment_type=r["attachmentType"],
            order_in_message=r["orderInMessage"],
            path=r["path"],
            local_key=r["localKey"],
            version=r["version"],
            size=r["size"],
            content_type=r["contentType"],
            file_name=r["fileName"],
            caption=r["caption"],
            width=r["width"],
            height=r["height"],
            blurhash=r["blurHash"],
            plaintext_hash=r["plaintextHash"],
        )
        for r in rows
    ]


def messages(
    conn: sqlite3.Connection, convs: dict[str, Conversation], aci: str | None
) -> Iterator[Message]:
    """Stream every message in the snapshot with derived identities attached.

    The snapshot is always scanned in full. A ``sent_at`` watermark would be unsafe:
    reactions, edits, read-status changes, and deletions all mutate old rows without
    moving ``sent_at``; ``sent_at`` is the *sender's* clock and can legitimately arrive
    below a previous watermark; and detecting messages that vanished from Signal requires
    the full id set anyway.

    Args:
        conn: A read-only snapshot connection.
        convs: The conversation map from :func:`conversations`.
        aci: Our own ACI, from :func:`our_aci`.

    Yields:
        Each message, with reactions, attachments, edits, and previews resolved.
    """
    have = columns(conn, "messages")
    select = [c for c in MESSAGE_COLUMNS if c in have]

    for row in conn.execute(f"SELECT {', '.join(select)} FROM messages"):
        r = dict(row)
        conv = convs.get(r.get("conversationId") or "")
        if conv is None:
            continue  # message in an unknown conversation; skip rather than invent one

        raw = r.get("json")
        try:
            blob: dict[str, Any] = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            blob = {}

        author = keys.author_key(
            msg_type=r.get("type"),
            source_service_id=r.get("sourceServiceId"),
            source=r.get("source"),
            our_aci=aci,
        )
        body = r.get("body")

        quote = blob.get("quote") or {}
        quote_author = None
        if quote:
            qa = quote.get("authorAci") or quote.get("authorUuid")
            quote_author = f"aci:{qa}" if qa else None
            if aci and qa == aci:
                quote_author = "self"

        edits: list[tuple[int, str | None, int | None]] = []
        for i, entry in enumerate(blob.get("editHistory") or []):
            if isinstance(entry, dict):
                edits.append((i, entry.get("body"), entry.get("timestamp")))

        reactions = [
            Reaction(
                reactor_key=_reactor_key(x["fromId"], convs),
                emoji=x["emoji"],
                sent_at=x.get("timestamp"),
            )
            for x in (blob.get("reactions") or [])
            if isinstance(x, dict) and x.get("emoji") and x.get("fromId")
        ]

        yield Message(
            msg_key=keys.msg_key(conv=conv.conv_key, author=author, sent_at=r.get("sent_at")),
            signal_id=r["id"],
            conv_key=conv.conv_key,
            author_key=author,
            type=r.get("type"),
            sent_at=r.get("sent_at"),
            received_at=r.get("received_at"),
            received_at_ms=r.get("received_at_ms"),
            server_timestamp=r.get("serverTimestamp"),
            timestamp=r.get("timestamp"),
            body=body,
            body_hash=keys.body_hash(body),
            server_guid=r.get("serverGuid"),
            source=r.get("source"),
            source_service_id=r.get("sourceServiceId"),
            source_device=r.get("sourceDevice"),
            read_status=r.get("readStatus"),
            seen_status=r.get("seenStatus"),
            expire_timer=r.get("expireTimer"),
            expires_at=r.get("expires_at"),
            expiration_start_timestamp=r.get("expirationStartTimestamp"),
            has_attachments=int(bool(r.get("hasAttachments"))),
            is_view_once=int(bool(r.get("isViewOnce"))),
            story_id=r.get("storyId"),
            quote_target_sent_at=quote.get("id"),
            quote_author_key=quote_author,
            quote_text=quote.get("text"),
            is_deleted_for_everyone=int(bool(blob.get("deletedForEveryone"))),
            is_erased=int(bool(blob.get("isErased"))),
            edit_count=len(edits),
            src_json=raw,
            fingerprint=keys.content_fingerprint(raw, body),
            reactions=reactions,
            attachments=_attachments(conn, r["id"]),
            edit_bodies=edits,
            previews=[p for p in (blob.get("preview") or []) if isinstance(p, dict)],
        )
