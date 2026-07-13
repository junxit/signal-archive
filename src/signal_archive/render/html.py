"""Static HTML renderer.

Pages link into the shared content-addressed media store with relative paths, so the HTML
duplicates no media bytes. Copy or zip the whole workspace and every link still resolves.
"""

from __future__ import annotations

import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape

from ..config import Config

TEMPLATES = Path(__file__).parent / "templates"


def _slug(text: str, fallback: str) -> str:
    """Make a filesystem-safe filename from a conversation title."""
    cleaned = re.sub(r"[^\w\s-]", "", text or "", flags=re.UNICODE).strip()
    cleaned = re.sub(r"[\s]+", "-", cleaned)
    return (cleaned[:60] or fallback).lower()


def _env() -> Environment:
    env = Environment(
        loader=FileSystemLoader(TEMPLATES),
        autoescape=select_autoescape(["html"]),
    )
    env.filters["ts"] = lambda ms: (
        datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M")
        if ms
        else ""
    )
    env.filters["day"] = lambda ms: (
        datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%A, %d %B %Y")
        if ms
        else ""
    )
    return env


def render(
    conn: sqlite3.Connection, cfg: Config, dest: Path, *, match: str | None = None
) -> int:
    """Render conversations to static HTML.

    Args:
        conn: A read-only archive connection.
        cfg: The archive configuration.
        dest: Output directory.
        match: If given, only render conversations whose title contains this.

    Returns:
        The number of conversations rendered.
    """
    env = _env()
    dest.mkdir(parents=True, exist_ok=True)

    sql = (
        "SELECT c.conv_key, c.title, c.kind, COUNT(m.msg_key) AS n, "
        "       MAX(m.sent_at) AS last_at "
        "FROM conversations c JOIN messages m ON m.conv_key = c.conv_key "
        "GROUP BY c.conv_key HAVING n > 0 ORDER BY last_at DESC"
    )
    convs = [dict(r) for r in conn.execute(sql)]
    if match:
        needle = match.lower()
        convs = [c for c in convs if needle in (c["title"] or "").lower()]

    # media/ lives beside the html/ directory, so pages reach it by walking up one level.
    media_prefix = Path("..") / cfg.media_dir.relative_to(cfg.root)

    seen: set[str] = set()
    for conv in convs:
        base = _slug(conv["title"] or "", conv["conv_key"][:12])
        name = base
        i = 2
        while name in seen:
            name, i = f"{base}-{i}", i + 1
        seen.add(name)
        conv["file"] = f"{name}.html"

        rows = conn.execute(
            """
            SELECT m.msg_key, m.body, m.sent_at, m.author_key, m.type, m.is_edited,
                   m.is_deleted_for_everyone, m.body_redacted_in_signal,
                   m.present_in_signal, m.vanish_reason, m.quote_text, m.quote_author_key,
                   COALESCE(a.title, m.author_key) AS author_name
            FROM messages m
            LEFT JOIN conversations a ON a.conv_key = m.author_key
            WHERE m.conv_key = ? ORDER BY m.sent_at
            """,
            (conv["conv_key"],),
        ).fetchall()

        messages = []
        for row in rows:
            msg = dict(row)
            msg["media"] = [
                dict(x)
                for x in conn.execute(
                    "SELECT md.rel_path, md.content_type, a.file_name, a.attachment_type "
                    "FROM attachments a JOIN media md ON md.sha256 = a.media_sha256 "
                    "WHERE a.msg_key = ? AND a.attachment_type IN ('attachment','sticker') "
                    "ORDER BY a.order_in_message",
                    (row["msg_key"],),
                )
            ]
            msg["reactions"] = [
                dict(x)
                for x in conn.execute(
                    "SELECT emoji, COUNT(*) AS n FROM reactions "
                    "WHERE msg_key = ? AND is_current = 1 GROUP BY emoji",
                    (row["msg_key"],),
                )
            ]
            msg["versions"] = [
                dict(x)
                for x in conn.execute(
                    "SELECT body, origin FROM message_versions WHERE msg_key = ? "
                    "AND body_hash != (SELECT body_hash FROM messages WHERE msg_key = ?) "
                    "ORDER BY id",
                    (row["msg_key"], row["msg_key"]),
                )
            ]
            messages.append(msg)

        (dest / conv["file"]).write_text(
            env.get_template("conversation.html").render(
                conv=conv, messages=messages, media_prefix=str(media_prefix)
            )
        )

    (dest / "index.html").write_text(
        env.get_template("index.html").render(
            convs=convs, generated=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        )
    )
    return len(convs)
