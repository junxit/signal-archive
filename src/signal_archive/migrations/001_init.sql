-- Signal archive schema.
--
-- THE INVARIANT: this database is append-and-enrich only. No sync run may reduce the
-- information content of any row. Signal's database is a mutating, expiring window;
-- this archive is a superset of every state ever observed.
--
-- Consequently: never INSERT OR IGNORE (it freezes rows at first-seen state, so
-- reactions/edits/read-status would never update) and never INSERT OR REPLACE (it is
-- DELETE+INSERT, so ON DELETE CASCADE would silently destroy a message's reactions and
-- attachments, and it would overwrite an archived body with the NULL Signal leaves
-- behind after a delete-for-everyone). Only INSERT ... ON CONFLICT DO UPDATE.

CREATE TABLE sync_runs (
    id                     INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at             TEXT    NOT NULL,
    finished_at            TEXT,
    status                 TEXT    NOT NULL,  -- running|ok|failed|rolled_back|dry_run
    archive_schema_version INTEGER NOT NULL,
    signal_schema_version  INTEGER,
    sigtop_version         TEXT,
    snapshot_sha256        TEXT,
    snapshot_bytes         INTEGER,
    conversations_seen     INTEGER DEFAULT 0,
    messages_seen          INTEGER DEFAULT 0,
    messages_inserted      INTEGER DEFAULT 0,
    messages_updated       INTEGER DEFAULT 0,
    messages_vanished      INTEGER DEFAULT 0,
    edits_detected         INTEGER DEFAULT 0,
    deletions_detected     INTEGER DEFAULT 0,
    reactions_added        INTEGER DEFAULT 0,
    reactions_removed      INTEGER DEFAULT 0,
    media_new              INTEGER DEFAULT 0,
    media_bytes_new        INTEGER DEFAULT 0,
    long_messages_recovered INTEGER DEFAULT 0,
    error                  TEXT
);

CREATE TABLE sync_events (
    id      INTEGER PRIMARY KEY,
    run_id  INTEGER NOT NULL REFERENCES sync_runs(id),
    level   TEXT    NOT NULL,  -- info|warn|error
    kind    TEXT    NOT NULL,  -- edit_detected | deleted_for_everyone | body_redacted
                               -- | vanished | identity_conflict | hash_mismatch
                               -- | missing_blob | decrypt_failed | unknown_schema
                               -- | long_message_recovered | msg_key_collision
    msg_key TEXT,
    detail  TEXT               -- JSON
);
CREATE INDEX sync_events_run ON sync_events(run_id, kind);

CREATE TABLE conversations (
    conv_key            TEXT    PRIMARY KEY,
    kind                TEXT    NOT NULL,  -- direct|group
    title               TEXT,
    service_id          TEXT,
    e164                TEXT,
    group_id            TEXT,
    is_me               INTEGER NOT NULL DEFAULT 0,
    active_at           INTEGER,
    src_json            TEXT,
    content_fingerprint TEXT,
    present_in_signal   INTEGER NOT NULL DEFAULT 1,
    vanished_run        INTEGER REFERENCES sync_runs(id),
    first_seen_run      INTEGER NOT NULL REFERENCES sync_runs(id),
    last_changed_run    INTEGER NOT NULL REFERENCES sync_runs(id)
);
CREATE INDEX conversations_active ON conversations(active_at DESC);

-- Signal's conversation ids are client-local and regenerate on re-link.
-- Many Signal ids may map onto one stable conv_key.
CREATE TABLE conversation_aliases (
    signal_conversation_id TEXT PRIMARY KEY,
    conv_key               TEXT NOT NULL REFERENCES conversations(conv_key),
    first_seen_run         INTEGER NOT NULL
);

CREATE TABLE messages (
    -- Integer PK (not msg_key) because FTS5 external-content needs a stable integer
    -- rowid. AUTOINCREMENT guarantees rowids are never reused; reuse would silently
    -- mis-attribute an FTS entry to a different message.
    msg_rowid  INTEGER PRIMARY KEY AUTOINCREMENT,

    -- Protocol identity: sha256(conv_key | author_key | sent_at). Survives a re-link.
    msg_key    TEXT NOT NULL UNIQUE,
    -- Signal's local UUID. Regenerated on re-link, so NOT authoritative.
    signal_id  TEXT UNIQUE,

    conv_key   TEXT NOT NULL REFERENCES conversations(conv_key),
    author_key TEXT,
    type       TEXT,

    sent_at                    INTEGER,
    received_at                INTEGER,  -- monotonic local counter, NOT a timestamp
    received_at_ms             INTEGER,  -- this is the timestamp
    server_timestamp           INTEGER,
    timestamp                  INTEGER,

    body       TEXT,
    body_hash  TEXT,

    server_guid       TEXT,
    source            TEXT,
    source_service_id TEXT,
    source_device     INTEGER,

    read_status                INTEGER,
    seen_status                INTEGER,
    expire_timer               INTEGER,
    expires_at                 INTEGER,
    expiration_start_timestamp INTEGER,

    has_attachments INTEGER NOT NULL DEFAULT 0,
    is_view_once    INTEGER NOT NULL DEFAULT 0,
    story_id        TEXT,

    -- A message has at most one quote, so denormalize rather than a separate table.
    -- quote_target_msg_key is deliberately un-constrained: the quoted message may have
    -- expired, may predate the archive, or may never arrive. An FK would spuriously fail.
    quote_target_sent_at INTEGER,
    quote_author_key     TEXT,
    quote_text           TEXT,
    quote_target_msg_key TEXT,

    edit_count INTEGER NOT NULL DEFAULT 0,
    is_edited  INTEGER NOT NULL DEFAULT 0,

    is_deleted_for_everyone  INTEGER NOT NULL DEFAULT 0,
    deleted_for_everyone_run INTEGER REFERENCES sync_runs(id),
    is_erased                INTEGER NOT NULL DEFAULT 0,
    -- Signal dropped the body but we kept ours.
    body_redacted_in_signal  INTEGER NOT NULL DEFAULT 0,

    present_in_signal INTEGER NOT NULL DEFAULT 1,
    vanished_run      INTEGER REFERENCES sync_runs(id),
    vanish_reason     TEXT,  -- expired|unknown  (HEURISTIC: a user-initiated
                             -- "delete for me" is indistinguishable from an expiry)

    src_json            TEXT,
    content_fingerprint TEXT NOT NULL,
    first_seen_run      INTEGER NOT NULL REFERENCES sync_runs(id),
    last_changed_run    INTEGER NOT NULL REFERENCES sync_runs(id)
);
CREATE INDEX messages_conv_time    ON messages(conv_key, sent_at);
CREATE INDEX messages_sent_at      ON messages(sent_at);
CREATE INDEX messages_author       ON messages(author_key);
CREATE INDEX messages_quote_target ON messages(quote_target_msg_key);
CREATE INDEX messages_vanished     ON messages(vanished_run) WHERE present_in_signal = 0;

-- Every body we have EVER seen, including versions Signal itself no longer records.
-- UNIQUE(msg_key, body_hash) makes re-sync idempotent AND lossless.
CREATE TABLE message_versions (
    id                 INTEGER PRIMARY KEY,
    msg_key            TEXT NOT NULL REFERENCES messages(msg_key) ON DELETE CASCADE,
    body               TEXT,
    body_hash          TEXT NOT NULL,
    version_sent_at    INTEGER,
    edit_history_index INTEGER,  -- Signal's index; NULL if we synthesised it
    origin             TEXT NOT NULL,  -- signal_current | signal_edit_history
                                       -- | archive_observed | long_message_attachment
    first_seen_run     INTEGER NOT NULL,
    UNIQUE (msg_key, body_hash)
);
CREATE INDEX message_versions_msg ON message_versions(msg_key);

-- Source of truth is messages.json -> $.reactions, NOT Signal's `reactions` table
-- (which is unread-badge tracking, and holds only a fraction of the real reactions).
-- PK includes emoji, so a 👍 -> ❤️ change keeps both rows rather than overwriting history.
CREATE TABLE reactions (
    msg_key          TEXT NOT NULL REFERENCES messages(msg_key) ON DELETE CASCADE,
    reactor_key      TEXT NOT NULL,
    emoji            TEXT NOT NULL,
    reaction_sent_at INTEGER,
    is_current       INTEGER NOT NULL DEFAULT 1,
    first_seen_run   INTEGER NOT NULL,
    removed_run      INTEGER REFERENCES sync_runs(id),
    PRIMARY KEY (msg_key, reactor_key, emoji)
);
CREATE INDEX reactions_msg ON reactions(msg_key);

-- One row per unique blob, content-addressed on the sha256 of the PLAINTEXT bytes
-- (Signal's on-disk path is a random blob id, and its files are encrypted at rest).
CREATE TABLE media (
    sha256                TEXT PRIMARY KEY,
    rel_path              TEXT NOT NULL,  -- 'ab/abcd....jpg'
    size_bytes            INTEGER NOT NULL,
    content_type          TEXT,
    ext                   TEXT,
    width                 INTEGER,
    height                INTEGER,
    blurhash              TEXT,
    signal_plaintext_hash TEXT,  -- verbatim, for cross-check
    first_seen_run        INTEGER NOT NULL
);

-- One row per message_attachments row; mirrors Signal's natural key.
-- Covers ALL attachment types, including 'long-message' (the overflow body for long
-- texts) and 'sticker'/'preview'/'quote'/'contact', which sigtop's exporter skips.
CREATE TABLE attachments (
    id                    INTEGER PRIMARY KEY,
    msg_key               TEXT NOT NULL REFERENCES messages(msg_key) ON DELETE CASCADE,
    edit_history_index    INTEGER NOT NULL,  -- -1 = root message
    attachment_type       TEXT NOT NULL,     -- attachment|preview|quote|contact|sticker|long-message
    order_in_message      INTEGER NOT NULL,
    media_sha256          TEXT REFERENCES media(sha256),  -- NULL if never downloaded
    file_name             TEXT,
    content_type          TEXT,
    size_bytes            INTEGER,
    caption               TEXT,
    width                 INTEGER,
    height                INTEGER,
    blurhash              TEXT,
    signal_path           TEXT,  -- blob id, audit trail
    signal_plaintext_hash TEXT,
    status                TEXT NOT NULL,  -- stored|not_downloaded|missing_blob|decrypt_failed
    present_in_signal     INTEGER NOT NULL DEFAULT 1,
    vanished_run          INTEGER REFERENCES sync_runs(id),
    first_seen_run        INTEGER NOT NULL,
    UNIQUE (msg_key, edit_history_index, attachment_type, order_in_message)
);
CREATE INDEX attachments_media ON attachments(media_sha256);
CREATE INDEX attachments_msg   ON attachments(msg_key);

CREATE TABLE message_previews (
    msg_key            TEXT NOT NULL REFERENCES messages(msg_key) ON DELETE CASCADE,
    ord                INTEGER NOT NULL,
    url                TEXT,
    title              TEXT,
    description        TEXT,
    preview_date       INTEGER,
    image_media_sha256 TEXT REFERENCES media(sha256),
    PRIMARY KEY (msg_key, ord)
);

-- Superseded raw JSON, gated on a content_fingerprint change. Without that gate,
-- delivery/read-receipt churn would store several JSON copies per message for nothing.
CREATE TABLE message_json_history (
    msg_key             TEXT NOT NULL REFERENCES messages(msg_key) ON DELETE CASCADE,
    content_fingerprint TEXT NOT NULL,
    src_json            TEXT NOT NULL,
    superseded_run      INTEGER NOT NULL REFERENCES sync_runs(id),
    PRIMARY KEY (msg_key, content_fingerprint)
);

-- Full-text search over current message bodies. External-content, following the
-- sqlite-utils convention so Datasette auto-detects it and offers a search box.
CREATE VIRTUAL TABLE messages_fts USING fts5(
    body,
    content = 'messages',
    content_rowid = 'msg_rowid',
    tokenize = "unicode61 remove_diacritics 2"
);

-- External-content FTS5 does NOT self-sync. The 'delete' command must be passed the
-- exact previously-indexed body or the index corrupts silently, so all body writes must
-- go through these triggers.
CREATE TRIGGER messages_ai AFTER INSERT ON messages BEGIN
    INSERT INTO messages_fts(rowid, body) VALUES (new.msg_rowid, new.body);
END;

CREATE TRIGGER messages_ad AFTER DELETE ON messages BEGIN
    INSERT INTO messages_fts(messages_fts, rowid, body) VALUES ('delete', old.msg_rowid, old.body);
END;

-- UPDATE OF body (not a bare UPDATE) plus the WHEN guard, so read-receipt churn does not
-- rewrite the index. `IS NOT` rather than `!=` so NULLs compare correctly.
CREATE TRIGGER messages_au AFTER UPDATE OF body ON messages
WHEN old.body IS NOT new.body BEGIN
    INSERT INTO messages_fts(messages_fts, rowid, body) VALUES ('delete', old.msg_rowid, old.body);
    INSERT INTO messages_fts(rowid, body) VALUES (new.msg_rowid, new.body);
END;
