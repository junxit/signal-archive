# Signal Archive

A local, deduplicated, searchable archive of Signal Desktop messages.

Signal Desktop's database is a **mutating, expiring window**: messages get edited, reactions
get withdrawn, senders delete things for everyone, and disappearing messages vanish outright.
This archive is a **superset of every state ever observed** — run it periodically and it
accumulates history that Signal itself no longer has.

```
messages       <count>       span   <first-message> → today
conversations  <count>       media  <count> files (<size>, deduplicated)
```

## Quick start

```bash
# Quit Signal Desktop first (the sync refuses to run otherwise — see below).
uv run signal-archive sync          # pull, dedupe, merge
uv run signal-archive stats         # what the archive holds

# Browse and query: SQL box, facets, full-text search
uvx --with datasette datasette serve archive.db -m datasette.yaml --static media:media --open

# Or render a portable static copy
uv run signal-archive html && open out/html/index.html
```

## How it works

```mermaid
flowchart LR
    S[("Signal Desktop<br/>db.sqlite<br/><i>SQLCipher</i>")]
    B[("attachments.noindex<br/><i>AES-256-CBC blobs</i>")]
    T["sigtop<br/><i>export-database</i>"]
    N[("work/snapshot.db<br/><i>decrypted, deleted after run</i>")]
    C["crypto.py<br/><i>decrypt + verify HMAC</i>"]
    M["merge.py<br/><b>append-and-enrich</b>"]
    A[("archive.db<br/><i>canonical</i>")]
    D[("media/&lt;sha256&gt;<br/><i>content-addressed</i>")]
    V["Datasette · static HTML"]

    S -->|keychain| T --> N --> M --> A --> V
    B --> C --> D --> V
    C --> M
```

**sigtop is used only as a decryptor.** Its own exporters are not used: its JSON output
drops the message id, timestamps, and body, and its attachment exporter skips every type
except plain attachments (that would lose every sticker, link preview, and quote thumbnail
— most attachment rows in practice). We read Signal's real schema instead.

## The invariant

> **No sync run may reduce the information content of any row.**

| Signal does | The archive does |
|---|---|
| new message | insert |
| reaction or read-status arrives later | update (enrich) |
| message edited | update body, **retain the old one** in `message_versions` |
| reaction withdrawn | keep the row, `is_current = 0` |
| delete-for-everyone (body → NULL) | **keep our body**, flag `body_redacted_in_signal` |
| disappearing message expires | **keep the row**, `present_in_signal = 0` |
| re-link (all new UUIDs) | merge on `msg_key`; no duplicates |

### Why deduplication does not use `messages.id`

Signal's `messages.id` is a **client-local UUID**. Unlinking and re-linking Signal Desktop
regenerates every one of them, so deduplicating on it would silently duplicate the entire
archive. Signal's own duplicate-detection index keys on `(source, sourceDevice, sent_at)` —
author plus send time — and so does this:

```
msg_key = sha256(conv_key ‖ author_key ‖ sent_at)
```

Verified against a live database: **no collisions.**

### Why not `INSERT OR IGNORE` / `INSERT OR REPLACE`

`INSERT OR IGNORE` freezes each row at its first-seen state — reactions, edits, and read
status would never update. `INSERT OR REPLACE` is worse: it is DELETE+INSERT, so with
`ON DELETE CASCADE` it silently destroys a message's reactions, versions, and attachments,
and it would overwrite an archived body with the NULL that Signal leaves after a
delete-for-everyone. Only `INSERT … ON CONFLICT DO UPDATE` is used, and a test asserts the
other two appear nowhere in `src/`.

### Full scan, every run

There is no `sent_at` watermark, deliberately. Mutations (reactions, edits, deletions) do
not move `sent_at`; `sent_at` is the *sender's* clock and can arrive below a previous
watermark; and detecting vanished messages needs the full id set anyway. Instead, a
`content_fingerprint` (the message JSON minus delivery-receipt churn) makes unchanged rows
free — a steady-state sync writes nothing and takes ~8s.

## Commands

| Command | Purpose |
|---|---|
| `sync` | Pull, dedupe, merge. `--dry-run` reports without writing. |
| `stats` | Counts, span, and what is retained beyond Signal. |
| `doctor` | FTS integrity, dangling media, orphans, crashed runs. |
| `html` | Render static HTML into `out/html`. |
| `gc --apply` | Delete media no message references. |
| `purge --confirm` | The **only** command that deletes messages. Never runs during `sync`. |

## Safety

- **Signal must be quit.** A running Signal can delete an attachment blob between the
  snapshot and our read of it, and can leave the snapshot's tables mutually inconsistent.
  Override with `--allow-running-signal` if you accept that.
- **Read-only against Signal.** `config.assert_readonly()` refuses to construct a writable
  handle to anything under Signal's directory.
- **Sanity gate.** If the snapshot's message count drops >20% versus the last successful
  run (a re-link, a reset), the sync aborts untouched rather than flagging your whole
  archive as vanished. Override with `--force`.
- **Crash safety.** Media is written *before* the transaction commits, so a crash can only
  leave an orphan file (reclaimed by `gc`) — never a database row pointing at a file that
  does not exist. The merge runs in one `BEGIN IMMEDIATE` transaction.
- **Schema guard.** Signal migrates often, so two checks stand between a new migration and
  a mis-parsed archive. The *column contract* verifies that every column `extract.py` reads
  still exists, and aborts unconditionally if one does not — `--allow-unknown-schema` cannot
  wave it through. The *version gate* additionally stops on any schema newer than
  `known_signal_schema`, because a column check cannot see structure inside `messages.json`.
  See [Updating for a new Signal schema](#updating-for-a-new-signal-schema).

## Privacy

**`archive.db` and `media/` are plaintext.** This removes the encryption Signal deliberately
applies. They are gitignored, and full-disk encryption (FileVault on macOS) is the only
thing protecting them at rest.

- `work/snapshot.db` is a fully decrypted copy of every message. It is deleted after each
  successful run (`delete_snapshot = true`).
- **`archive_disappearing = true`** means the archive retains messages the *sender* expected
  to vanish — and it is asymmetric: it captures theirs, not only yours. Set it to `false`
  and use `purge --confirm` to remove expired messages. Deletion never happens during
  `sync`, so the everyday path is monotone and any bug in it is recoverable.
- ⚠️ **Check that no cloud-sync or backup agent covers this directory.** Dropbox, Google
  Drive, OneDrive, iCloud Drive, and whole-machine backup tools routinely include a home
  directory by default. Confirm the exclusion in the agent's own settings — keeping the
  workspace outside a synced folder is not proof on its own, since backup agents pick
  paths independently. Otherwise your entire message history ships off-site in plaintext.
- ⚠️ **If you change any path in `config.toml`, update `.gitignore` to match.** The ignore
  rules name the default directories; repointing `media_dir`, `work_dir`, or `archive_db`
  without updating them can put plaintext messages into a commit.

## Requirements

- `brew install --HEAD tbvdm/tap/sigtop` (verified against Signal Desktop 8.37, schema 1890)
- Python ≥3.13, `uv`

## Updating for a new Signal schema

Signal ships migrations regularly, so `sync` will eventually stop with *"Signal schema N is
newer than the version this code was verified against"*. That is the guard working. To
clear it:

1. **Check the contract passed.** The abort message says so explicitly. If it reports
   missing columns instead, that is a `SchemaContractError` — Signal renamed or dropped
   something, and the column lists at the top of `src/signal_archive/extract.py` need
   updating before anything else.
2. **Read the migration.** Signal's migrations live in
   [`ts/sql/migrations/`](https://github.com/signalapp/Signal-Desktop/tree/main/ts/sql/migrations),
   named `<version>-<description>.ts`. Look for writes to `messages`, `conversations`,
   `items`, or `message_attachments`, and for changes to the JSON blob in `messages.json` —
   the blob is where the column contract is blind.
3. **Dry-run it.** `uv run signal-archive sync --allow-unknown-schema --dry-run`. Check the
   reported counts are plausible: a large jump in *updated* conversations or messages means
   the migration rewrote rows, which is worth understanding before it lands in the archive.
4. **Bump.** Set `known_signal_schema = N` in `config.toml` and `KNOWN_SCHEMA` in
   `tests/conftest.py` — `test_config_and_test_schema_agree` fails until the two match. Note
   the Signal Desktop version above, and add a changelog entry.

## License

Source-available — all rights reserved. See [LICENSE](LICENSE). Copyright © 2026 junxit.

## Tests

```bash
uv run pytest
```

The suite in `tests/test_merge.py` is the specification: an edit retains both bodies (even
when Signal never recorded the edit), a withdrawn reaction is kept as history, a
delete-for-everyone preserves our body, a vanished message keeps its row *and* its
reactions, a re-link merges rather than duplicating, a collapsed snapshot aborts, a failed
merge rolls back completely.

CI ([`.github/workflows/ci.yml`](.github/workflows/ci.yml)) runs the same suite on every push
to `main` and every pull request, Dependabot's included. It installs strictly from
`uv.lock`, and builds sigtop from a pinned commit, since `snapshot.inspect()` records which
sigtop produced a snapshot and the schema-gate tests run through it. The pin matches the
local Homebrew build (`brew list --versions sigtop`); when you upgrade sigtop, bump it too.
