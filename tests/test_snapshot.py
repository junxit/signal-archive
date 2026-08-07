"""Tests for the schema guard.

Signal migrates its database often, so these cover the two things standing between a new
migration and a silently mis-parsed archive: the reviewed-version gate, and the column
contract that checks whether the columns the extractor reads still exist.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from signal_archive import config, extract, snapshot

from conftest import KNOWN_SCHEMA, SnapshotBuilder


def build(workspace, **kwargs):
    """Build a snapshot and return its path."""
    path = workspace / "s.db"
    b = SnapshotBuilder(path, **kwargs)
    b.message("m1")
    b.close()
    return path


def test_verified_schema_passes(cfg, workspace):
    """The schema the code was reviewed against needs no flag."""
    info = snapshot.inspect(cfg, build(workspace))
    assert info.signal_schema == KNOWN_SCHEMA
    assert info.message_count == 1


def test_schema_below_minimum_is_rejected(cfg, workspace):
    """Below min_signal_schema there is no message_attachments table to read."""
    path = build(workspace, user_version=cfg.min_signal_schema - 1)
    with pytest.raises(snapshot.SchemaVersionError, match="predates message_attachments"):
        snapshot.inspect(cfg, path)


def test_minimum_schema_is_not_rejected(cfg, workspace):
    """The floor itself is allowed — the comparison is >=, not >."""
    path = build(workspace, user_version=cfg.min_signal_schema)
    assert snapshot.inspect(cfg, path).signal_schema == cfg.min_signal_schema


def test_newer_schema_aborts_by_default(cfg, workspace):
    """An unreviewed migration stops the run rather than risking a silent mis-parse."""
    path = build(workspace, user_version=KNOWN_SCHEMA + 10)
    with pytest.raises(snapshot.SchemaVersionError) as exc:
        snapshot.inspect(cfg, path)
    assert exc.value.schema == KNOWN_SCHEMA + 10
    # The message must tell the operator what to do next.
    assert "--allow-unknown-schema" in str(exc.value)
    assert f"known_signal_schema = {KNOWN_SCHEMA + 10}" in str(exc.value)


def test_newer_schema_proceeds_when_allowed(cfg, workspace):
    """--allow-unknown-schema is the reviewed-version override."""
    path = build(workspace, user_version=KNOWN_SCHEMA + 10)
    info = snapshot.inspect(cfg, path, allow_unknown_schema=True)
    assert info.signal_schema == KNOWN_SCHEMA + 10


def test_missing_required_column_aborts(cfg, workspace):
    """A column the extractor reads going missing is fatal."""
    path = build(workspace, drop_columns=("conversations.profileFullName",))
    with pytest.raises(snapshot.SchemaContractError) as exc:
        snapshot.inspect(cfg, path)
    assert exc.value.missing == ["conversations.profileFullName"]
    assert "extract.py" in str(exc.value)


def test_missing_required_column_is_not_bypassable(cfg, workspace):
    """--allow-unknown-schema must not wave through a genuine mis-parse.

    The flag says "I reviewed this migration", not "read the database regardless of
    whether the columns are there".
    """
    path = build(workspace, drop_columns=("conversations.profileFullName",))
    with pytest.raises(snapshot.SchemaContractError):
        snapshot.inspect(cfg, path, allow_unknown_schema=True)


def test_missing_attachment_filter_column_aborts(cfg, workspace):
    """A column used only in a WHERE clause is still part of the contract.

    _attachments() filters on messageId without reading it into Attachment. Left out of
    the contract, a rename would pass the check and then fail the query mid-merge with a
    raw OperationalError instead of aborting cleanly.
    """
    assert "messageId" in extract.ATTACHMENT_COLUMNS
    path = build(workspace, drop_columns=("message_attachments.messageId",))
    with pytest.raises(snapshot.SchemaContractError) as exc:
        snapshot.inspect(cfg, path)
    assert exc.value.missing == ["message_attachments.messageId"]


def test_missing_optional_message_column_is_tolerated(cfg, workspace):
    """messages is read defensively, so a non-load-bearing column may vanish.

    extract.messages() filters its column list against the live table and every consumer
    uses .get(), so this degrades to None rather than failing the run.
    """
    assert "storyId" in extract.MESSAGE_COLUMNS
    assert "storyId" not in extract.REQUIRED_MESSAGE_COLUMNS
    path = build(workspace, drop_columns=("messages.storyId",))
    assert snapshot.inspect(cfg, path).message_count == 1


def test_contract_passes_on_a_well_formed_snapshot(cfg, workspace):
    """The synthetic snapshot must satisfy the contract, or every other test is vacuous."""
    conn = snapshot.open_snapshot(build(workspace))
    try:
        assert snapshot.check_schema_contract(conn) == []
    finally:
        conn.close()


def test_contract_reports_a_dropped_table(cfg, workspace):
    """A table disappearing reports as table.* rather than one entry per column."""
    path = build(workspace)
    with sqlite3.connect(path) as writable:
        writable.execute("DROP TABLE message_attachments")

    with pytest.raises(snapshot.SchemaContractError) as exc:
        snapshot.inspect(cfg, path)
    assert exc.value.missing == ["message_attachments.*"]


def test_config_and_test_schema_agree():
    """The shipped config.toml and this suite must name the same reviewed schema.

    Both are bumped by hand when a migration is reviewed. Without this, the suite would
    keep passing against a version the shipped config does not actually allow.
    """
    repo_root = Path(__file__).resolve().parent.parent
    assert config.load(repo_root).known_signal_schema == KNOWN_SCHEMA


def test_sigtop_version_is_never_an_error_string():
    """sigtop has no version command; provenance must not record its usage error."""
    version = snapshot.sigtop_version()
    assert version
    assert "invalid command" not in version
    assert not version.startswith("sigtop:")
