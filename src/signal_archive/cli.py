"""Command-line interface for the Signal archive."""

from __future__ import annotations

import fcntl
import json
import sqlite3
import sys
from pathlib import Path
from typing import Annotated

import typer

from . import ARCHIVE_SCHEMA_VERSION, config, db, extract, media, merge, snapshot

app = typer.Typer(
    add_completion=False,
    help="Local, deduplicated, searchable archive of Signal Desktop messages.",
)


def _die(message: str) -> None:
    typer.secho(f"error: {message}", fg=typer.colors.RED, err=True)
    raise typer.Exit(1)


def _record_aborted_run(conn: sqlite3.Connection, exc: snapshot.SnapshotError) -> None:
    """Record a run that aborted before the merge, so the failure leaves a trace.

    The main ``sync_runs`` insert happens after the snapshot is validated, so without this
    a schema or sanity abort would be invisible in the run history.
    """
    now = db.utcnow()
    conn.execute(
        "INSERT INTO sync_runs (started_at, finished_at, status, archive_schema_version, "
        "signal_schema_version, error) VALUES (?, ?, 'failed', ?, ?, ?)",
        (now, now, ARCHIVE_SCHEMA_VERSION, exc.schema, str(exc)),
    )


def _lock(cfg: config.Config):
    """Take an exclusive lock so two syncs cannot run at once."""
    cfg.work_dir.mkdir(parents=True, exist_ok=True)
    handle = (cfg.work_dir / ".sync.lock").open("w")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        _die("another sync is already running")
    return handle


@app.command()
def sync(
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Report what would change, then roll back.")] = False,
    force: Annotated[bool, typer.Option("--force", help="Proceed despite the sanity gate.")] = False,
    allow_running_signal: Annotated[bool, typer.Option(help="Sync while Signal Desktop is running.")] = False,
    allow_unknown_schema: Annotated[bool, typer.Option(help="Proceed on a newer Signal schema.")] = False,
    keep_snapshot: Annotated[bool, typer.Option(help="Keep the decrypted snapshot after the run.")] = False,
) -> None:
    """Pull from Signal, deduplicate, and merge new and changed messages into the archive."""
    cfg = config.load()

    if snapshot.signal_is_running() and not allow_running_signal:
        _die(
            "Signal Desktop is running.\n\n"
            "  A concurrent Signal can delete an attachment blob between the snapshot and\n"
            "  our read of it, and can leave the snapshot's tables mutually inconsistent.\n"
            "  Quit Signal and re-run, or pass --allow-running-signal to accept the risk."
        )

    handle = _lock(cfg)
    try:
        conn = db.connect(cfg.archive_db)
        db.migrate(conn, cfg.backup_dir)

        typer.echo("decrypting Signal database...")
        path = snapshot.export(cfg)

        def abort(exc: snapshot.SnapshotError) -> None:
            """Record the failure, drop the plaintext snapshot, and exit cleanly."""
            _record_aborted_run(conn, exc)
            if cfg.delete_snapshot and not keep_snapshot:
                # Nothing is lost: a re-run re-decrypts from Signal.
                path.unlink(missing_ok=True)
            _die(str(exc))

        try:
            info = snapshot.inspect(cfg, path, allow_unknown_schema=allow_unknown_schema)
        except snapshot.SnapshotError as exc:
            abort(exc)
        typer.echo(
            f"  snapshot: {info.message_count:,} messages, "
            f"{info.size_bytes / 1e6:.0f} MB, Signal schema {info.signal_schema}"
        )

        if not force:
            try:
                snapshot.sanity_gate(conn, info, cfg)
            except snapshot.SanityGateError as exc:
                abort(exc)

        cur = conn.execute(
            "INSERT INTO sync_runs (started_at, status, archive_schema_version, "
            "signal_schema_version, sigtop_version, snapshot_sha256, snapshot_bytes) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                db.utcnow(), "dry_run" if dry_run else "running", ARCHIVE_SCHEMA_VERSION,
                info.signal_schema, info.sigtop_version, info.sha256, info.size_bytes,
            ),
        )
        run_id = cur.lastrowid  # committed up front, so a failed run is still recorded

        try:
            snap = db.open_snapshot(path)
            convs = extract.conversations(snap)
            aci = extract.our_aci(snap)
            msgs = list(extract.messages(snap, convs, aci))
            snap.close()

            typer.echo(f"decrypting attachments ({sum(len(m.attachments) for m in msgs):,} rows)...")
            known = media.load_known(conn)
            results, new_media = ({}, {}) if dry_run else media.collect(cfg, msgs, known)

            typer.echo("merging...")
            with db.transaction(conn, dry_run=dry_run):
                stats = merge.run(conn, cfg, convs, msgs, results, new_media, run_id)
                conn.execute(
                    "UPDATE sync_runs SET finished_at = ?, status = ?, conversations_seen = ?, "
                    "messages_seen = ?, messages_inserted = ?, messages_updated = ?, "
                    "messages_vanished = ?, edits_detected = ?, deletions_detected = ?, "
                    "reactions_added = ?, reactions_removed = ?, media_new = ?, "
                    "media_bytes_new = ?, long_messages_recovered = ? WHERE id = ?",
                    (
                        db.utcnow(), "dry_run" if dry_run else "ok",
                        stats.conversations_seen, stats.messages_seen,
                        stats.messages_inserted, stats.messages_updated,
                        stats.messages_vanished, stats.edits_detected,
                        stats.deletions_detected, stats.reactions_added,
                        stats.reactions_removed, stats.media_new, stats.media_bytes_new,
                        stats.long_messages_recovered, run_id,
                    ),
                )
        except BaseException as exc:
            conn.execute(
                "UPDATE sync_runs SET finished_at = ?, status = ?, error = ? WHERE id = ?",
                (db.utcnow(), "failed", str(exc), run_id),
            )
            raise

        if not dry_run:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            conn.execute("ANALYZE")

        typer.secho(
            f"\n{'would merge' if dry_run else 'merged'}: "
            f"{stats.messages_inserted:,} new, {stats.messages_updated:,} updated, "
            f"{stats.messages_vanished:,} vanished from Signal",
            fg=typer.colors.GREEN,
        )
        if stats.edits_detected or stats.deletions_detected:
            typer.echo(
                f"  {stats.edits_detected:,} edits retained, "
                f"{stats.deletions_detected:,} deleted-for-everyone bodies preserved"
            )
        if stats.media_new:
            typer.echo(f"  {stats.media_new:,} new media files ({stats.media_bytes_new / 1e6:.0f} MB)")

        if cfg.delete_snapshot and not keep_snapshot and not dry_run:
            path.unlink(missing_ok=True)  # a full plaintext copy of every message

        conn.close()
    finally:
        handle.close()


@app.command()
def stats() -> None:
    """Show what the archive currently holds."""
    cfg = config.load()
    if not cfg.archive_db.exists():
        _die("no archive yet — run `sync` first")
    conn = db.connect(cfg.archive_db, readonly=True)
    q = lambda sql: conn.execute(sql).fetchone()[0]

    typer.secho("archive", bold=True)
    typer.echo(f"  messages       {q('SELECT COUNT(*) FROM messages'):,}")
    typer.echo(f"  conversations  {q('SELECT COUNT(*) FROM conversations'):,}")
    lo, hi = conn.execute(
        "SELECT date(MIN(sent_at)/1000,'unixepoch'), date(MAX(sent_at)/1000,'unixepoch') "
        "FROM messages WHERE sent_at > 0"
    ).fetchone()
    typer.echo(f"  span           {lo} to {hi}")

    typer.secho("\nretained beyond Signal", bold=True)
    typer.echo(f"  vanished from Signal   {q('SELECT COUNT(*) FROM messages WHERE present_in_signal = 0'):,}")
    typer.echo(f"  bodies Signal deleted  {q('SELECT COUNT(*) FROM messages WHERE body_redacted_in_signal = 1'):,}")
    typer.echo(f"  edited (all versions)  {q('SELECT COUNT(*) FROM messages WHERE is_edited = 1'):,}")
    typer.echo(f"  superseded bodies      {q('SELECT COUNT(*) FROM message_versions'):,}")

    typer.secho("\nmedia", bold=True)
    n, size = conn.execute("SELECT COUNT(*), COALESCE(SUM(size_bytes), 0) FROM media").fetchone()
    typer.echo(f"  files          {n:,} ({size / 1e6:.0f} MB, deduplicated)")
    typer.echo(f"  references     {q('SELECT COUNT(*) FROM attachments WHERE media_sha256 IS NOT NULL'):,}")
    typer.echo(f"  reactions      {q('SELECT COUNT(*) FROM reactions WHERE is_current = 1'):,} current")

    row = conn.execute(
        "SELECT id, started_at, status, messages_inserted, messages_updated "
        "FROM sync_runs ORDER BY id DESC LIMIT 1"
    ).fetchone()
    if row:
        typer.secho("\nlast run", bold=True)
        typer.echo(
            f"  #{row['id']} {row['started_at'][:19]} [{row['status']}] "
            f"+{row['messages_inserted']:,} new, {row['messages_updated']:,} updated"
        )
    conn.close()


@app.command()
def doctor() -> None:
    """Check the archive for corruption and inconsistency."""
    cfg = config.load()
    problems = 0

    # FTS5's integrity-check writes to the index, so it needs a writable connection.
    # Running it on a read-only one reports a phantom corruption.
    check = db.connect(cfg.archive_db)
    try:
        check.execute("INSERT INTO messages_fts(messages_fts) VALUES('integrity-check')")
        typer.echo("  FTS index                 ok")
    except sqlite3.DatabaseError as exc:
        typer.secho(f"  FTS index                 CORRUPT: {exc}", fg=typer.colors.RED)
        problems += 1
    finally:
        check.close()

    conn = db.connect(cfg.archive_db, readonly=True)

    dangling = conn.execute(
        "SELECT COUNT(*) FROM attachments a LEFT JOIN media m ON m.sha256 = a.media_sha256 "
        "WHERE a.media_sha256 IS NOT NULL AND m.sha256 IS NULL"
    ).fetchone()[0]
    typer.echo(f"  dangling media refs       {dangling}")
    problems += dangling

    missing = [
        r["rel_path"]
        for r in conn.execute("SELECT rel_path FROM media")
        if not (cfg.media_dir / r["rel_path"]).exists()
    ]
    typer.echo(f"  media rows w/o file       {len(missing)}")
    problems += len(missing)

    orphans = media.unreferenced(conn, cfg)
    typer.echo(f"  orphan files (gc-able)    {len(orphans)}")

    stale = conn.execute("SELECT COUNT(*) FROM sync_runs WHERE status = 'running'").fetchone()[0]
    typer.echo(f"  crashed runs              {stale}")

    for kind, n in conn.execute(
        "SELECT kind, COUNT(*) FROM sync_events WHERE level IN ('warn','error') GROUP BY 1"
    ):
        typer.echo(f"  event: {kind:<18} {n}")

    conn.close()
    if problems:
        typer.secho(f"\n{problems} problem(s) found", fg=typer.colors.RED)
        raise typer.Exit(1)
    typer.secho("\nhealthy", fg=typer.colors.GREEN)


@app.command()
def gc(apply: Annotated[bool, typer.Option("--apply", help="Actually delete.")] = False) -> None:
    """Remove media files that no message references."""
    cfg = config.load()
    conn = db.connect(cfg.archive_db, readonly=True)
    orphans = media.unreferenced(conn, cfg)
    conn.close()

    total = sum(p.stat().st_size for p in orphans)
    typer.echo(f"{len(orphans)} unreferenced file(s), {total / 1e6:.1f} MB")
    if not apply:
        typer.echo("dry run — pass --apply to delete")
        return
    for path in orphans:
        path.unlink()
    typer.secho(f"deleted {len(orphans)} file(s)", fg=typer.colors.GREEN)


@app.command()
def html(
    out: Annotated[Path | None, typer.Option(help="Output directory.")] = None,
    conversation: Annotated[str | None, typer.Option(help="Render only conversations matching this.")] = None,
) -> None:
    """Render the archive to browsable static HTML."""
    from .render import html as renderer

    cfg = config.load()
    dest = out or cfg.html_out
    conn = db.connect(cfg.archive_db, readonly=True)
    n = renderer.render(conn, cfg, dest, match=conversation)
    conn.close()
    typer.secho(f"rendered {n} conversation(s) to {dest}", fg=typer.colors.GREEN)
    typer.echo(f"open {dest / 'index.html'}")


@app.command()
def purge(
    confirm: Annotated[bool, typer.Option("--confirm", help="Required. This deletes data.")] = False,
) -> None:
    """Permanently delete expired disappearing messages from the archive.

    Deletion lives only here, never in `sync`, so the everyday path is monotone and any
    bug in it is recoverable. This command is the one place the archive can lose data.
    """
    cfg = config.load()
    if cfg.archive_disappearing:
        _die(
            "config.toml has archive_disappearing = true, so there is nothing to purge.\n"
            "  Set it to false first if you want expired messages removed."
        )
    if not confirm:
        _die("purge permanently deletes messages. Re-run with --confirm.")

    conn = db.connect(cfg.archive_db)
    with db.transaction(conn):
        n = conn.execute(
            "DELETE FROM messages WHERE present_in_signal = 0 AND vanish_reason = 'expired'"
        ).rowcount
    typer.secho(f"purged {n:,} expired message(s)", fg=typer.colors.YELLOW)
    typer.echo("run `gc --apply` to reclaim their media")
    conn.close()


if __name__ == "__main__":
    app()
