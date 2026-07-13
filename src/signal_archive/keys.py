"""Derivation of stable identities and change fingerprints.

Signal's ``messages.id`` is a *client-local* UUID, not a protocol identity: unlinking and
re-linking Signal Desktop regenerates every one of them. Deduplicating on it would
silently duplicate the entire archive after a re-link.

Signal's own duplicate-detection index (``messages_duplicate_check``) keys on
``(source, sourceDevice, sent_at)``, so protocol identity is *author plus send time*.
That is what the archive keys on. Verified against a live database: no collisions.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

# Fields Signal rewrites on every delivery or read receipt. They carry no content, so
# including them in the fingerprint would make it flap constantly and defeat both the
# skip-unchanged optimization and JSON-history gating.
VOLATILE_JSON_KEYS = frozenset(
    {
        "sendStateByConversationId",
        "readStatus",
        "seenStatus",
        "unidentifiedDeliveryReceived",
        "expirationStartTimestamp",
        "expires_at",
        "schemaVersion",
    }
)


def _sha256(*parts: str) -> str:
    h = hashlib.sha256()
    for part in parts:
        h.update(part.encode("utf-8"))
        h.update(b"\x1f")  # unit separator: unambiguous field boundary
    return h.hexdigest()


def conv_key(
    *,
    kind: str,
    group_id: str | None,
    service_id: str | None,
    e164: str | None,
    signal_id: str,
) -> str:
    """Derive a conversation identity that survives a Signal re-link.

    Args:
        kind: Signal's conversation type, ``"group"`` or ``"private"``.
        group_id: The group identifier, for groups.
        service_id: The contact's ACI, for direct conversations.
        e164: The contact's phone number, as a fallback.
        signal_id: Signal's local conversation UUID, as a last-resort fallback.

    Returns:
        A stable conversation key, e.g. ``"group:abc="`` or ``"aci:0193..."``.
    """
    if kind == "group" and group_id:
        return f"group:{group_id}"
    if service_id:
        return f"aci:{service_id}"
    if e164:
        return f"e164:{e164}"
    # No protocol identity available (e.g. a placeholder conversation). Fall back to
    # Signal's local id and accept that a re-link would fork it.
    return f"convid:{signal_id}"


def author_key(
    *,
    msg_type: str | None,
    source_service_id: str | None,
    source: str | None,
    our_aci: str | None,
) -> str | None:
    """Derive the identity of a message's author.

    Args:
        msg_type: Signal's message type, e.g. ``"incoming"`` or ``"outgoing"``.
        source_service_id: The author's ACI.
        source: The author's phone number, as a fallback.
        our_aci: Our own ACI, used to normalize self-authored messages.

    Returns:
        ``"self"`` for our own messages, ``"aci:<uuid>"`` or ``"e164:<number>"`` for
        others, or ``None`` for system messages with no author.
    """
    if our_aci and source_service_id and source_service_id == our_aci:
        return "self"
    if msg_type == "outgoing":
        return "self"
    if source_service_id:
        return f"aci:{source_service_id}"
    if source:
        return f"e164:{source}"
    return None


def msg_key(*, conv: str, author: str | None, sent_at: int | None) -> str:
    """Derive a message identity that survives a Signal re-link.

    This is the archive's deduplication key. It mirrors Signal's own notion of message
    identity — the author and the send time within a conversation — rather than Signal's
    local row UUID, which is not stable.

    Args:
        conv: The conversation key from :func:`conv_key`.
        author: The author key from :func:`author_key`.
        sent_at: Signal's ``sent_at`` in epoch milliseconds.

    Returns:
        A hex sha256 digest.
    """
    return _sha256(conv, author or "", str(sent_at or 0))


def body_hash(body: str | None) -> str:
    """Hash a message body so edits can be detected and versions deduplicated."""
    return hashlib.sha256((body or "").encode("utf-8")).hexdigest()


def content_fingerprint(src_json: str | None, body: str | None) -> str:
    """Fingerprint a message's *content*, ignoring delivery-receipt churn.

    Signal rewrites ``messages.json`` on every delivery and read receipt, so hashing it
    naively would report a change on nearly every row of every sync. Stripping the
    volatile keys yields a value that moves only when something we care about moved.

    This single value does four jobs:

    1. **Skip-unchanged** — an identical fingerprint means zero writes for that row, so a
       steady-state sync is nearly free despite doing a full scan.
    2. **Edit detection** — independent of whether Signal populated ``editHistory``.
    3. **Deletion detection** — a body going non-NULL to NULL.
    4. **JSON-history gating** — without it, receipt churn would store several JSON copies
       per message for no benefit.

    Args:
        src_json: The raw ``messages.json`` column.
        body: The message body.

    Returns:
        A hex sha256 digest.
    """
    stable: Any = {}
    if src_json:
        try:
            parsed = json.loads(src_json)
            if isinstance(parsed, dict):
                stable = {k: v for k, v in parsed.items() if k not in VOLATILE_JSON_KEYS}
            else:
                stable = parsed
        except json.JSONDecodeError:
            stable = {"__unparseable__": src_json}

    canonical = json.dumps(stable, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return _sha256(canonical, body or "")
