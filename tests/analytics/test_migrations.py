"""Schema versioning, v1->v2 migration, and rollback behavior."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

import skill_lifecycle.analytics.store as store_module
from skill_lifecycle.analytics.errors import AnalyticsError
from skill_lifecycle.analytics.store import (
    SCHEMA_VERSION,
    AnalysisStore,
    plan_migration,
)
from skill_lifecycle.cli import main
from skill_lifecycle.domain.model import ModelProfile
from skill_lifecycle.storage.sqlite import SqliteMetadataRegistry


def _create_minimal_v1(path: Path, *, with_version_table: bool) -> None:
    connection = sqlite3.connect(path)
    try:
        connection.executescript(
            """
            CREATE TABLE case_fact (
                fact_id INTEGER PRIMARY KEY,
                task_set_id TEXT NOT NULL DEFAULT '',
                model_id TEXT NOT NULL,
                config TEXT NOT NULL,
                case_id TEXT NOT NULL
            );
            CREATE TABLE summary_run (
                summary_run_id INTEGER PRIMARY KEY,
                model_id TEXT NOT NULL,
                config TEXT NOT NULL
            );
            INSERT INTO case_fact (fact_id, model_id, config, case_id)
                VALUES (1, 'm1', 'new-model+core-adapter', 'c1');
            INSERT INTO summary_run (summary_run_id, model_id, config)
                VALUES (1, 'm1', 'new-model+core-adapter');
            """
        )
        if with_version_table:
            connection.execute(
                "CREATE TABLE schema_version ("
                "id INTEGER PRIMARY KEY CHECK (id = 1), "
                "version INTEGER NOT NULL, updated_at TEXT NOT NULL)"
            )
            connection.execute(
                "INSERT INTO schema_version (id, version, updated_at) "
                "VALUES (1, 1, '2026-01-01T00:00:00Z')"
            )
        connection.commit()
    finally:
        connection.close()


def test_metadata_only_registry_database_is_preserved_and_extended(
    tmp_path: Path,
) -> None:
    database = tmp_path / "registry.db"
    profile = ModelProfile(
        model_id="m1",
        provider="test",
        display_name="Model One",
        context_window=1_000,
        max_output_tokens=100,
    )
    registry = SqliteMetadataRegistry(database)
    registry.save_model_profile(profile)
    registry.close()

    before = sqlite3.connect(database)
    try:
        original_payload = before.execute(
            "SELECT payload FROM model_profiles WHERE id = 'm1'"
        ).fetchone()[0]
    finally:
        before.close()

    store = AnalysisStore(database)
    try:
        assert store.schema_version == SCHEMA_VERSION == 2
    finally:
        store.close()
    reopened_registry = SqliteMetadataRegistry(database)
    try:
        assert reopened_registry.get_model_profile("m1") == profile
    finally:
        reopened_registry.close()

    after = sqlite3.connect(database)
    try:
        assert (
            after.execute(
                "SELECT payload FROM model_profiles WHERE id = 'm1'"
            ).fetchone()[0]
            == original_payload
        )
        tables = {
            row[0]
            for row in after.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        assert {
            "skills",
            "workflows",
            "model_profiles",
            "case_fact",
            "summary_run",
            "quarantine_issue",
            "schema_version",
            "schema_migration",
        } <= tables
        assert after.execute(
            "SELECT version FROM schema_version WHERE id = 1"
        ).fetchone()[0] == 2
    finally:
        after.close()
    backups = list(tmp_path.glob("*.bak"))
    assert len(backups) == 1
    backup_connection = sqlite3.connect(backups[0])
    try:
        assert backup_connection.execute(
            "SELECT payload FROM model_profiles WHERE id = 'm1'"
        ).fetchone()[0] == original_payload
    finally:
        backup_connection.close()


def test_legacy_v1_analytics_database_migrates_without_losing_rows(
    tmp_path: Path,
) -> None:
    database = tmp_path / "v1.db"
    _create_minimal_v1(database, with_version_table=False)

    store = AnalysisStore(database)
    try:
        assert store.schema_version == 2
    finally:
        store.close()

    connection = sqlite3.connect(database)
    try:
        assert connection.execute(
            "SELECT model_id, config, case_id FROM case_fact WHERE fact_id = 1"
        ).fetchone() == ("m1", "new-model+core-adapter", "c1")
        assert connection.execute(
            "SELECT from_version, to_version FROM schema_migration "
            "WHERE from_version = 1 AND to_version = 2"
        ).fetchone() == (1, 2)
        indexes = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index'"
            )
        }
        assert "idx_case_model_config" in indexes
        assert "idx_summary_model_config" in indexes
    finally:
        connection.close()


def test_failed_migration_rolls_back_and_can_be_retried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "migration-failure.db"
    _create_minimal_v1(database, with_version_table=True)
    original = store_module._MIGRATIONS[1]
    monkeypatch.setitem(
        store_module._MIGRATIONS,
        1,
        (
            *original,
            "CREATE TABLE migration_marker (id INTEGER)",
            "THIS IS NOT VALID SQL",
        ),
    )

    with pytest.raises(AnalyticsError, match="rolled back"):
        AnalysisStore(database)

    connection = sqlite3.connect(database)
    try:
        assert connection.execute(
            "SELECT version FROM schema_version WHERE id = 1"
        ).fetchone()[0] == 1
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        assert "schema_migration" not in tables
        assert "migration_marker" not in tables
        indexes = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index'"
            )
        }
        assert "idx_case_model_config" not in indexes
        assert connection.execute(
            "SELECT case_id FROM case_fact WHERE fact_id = 1"
        ).fetchone()[0] == "c1"
    finally:
        connection.close()

    backups = list(tmp_path.glob("*.bak"))
    assert len(backups) == 1
    backup_connection = sqlite3.connect(backups[0])
    try:
        assert backup_connection.execute(
            "SELECT case_id FROM case_fact WHERE fact_id = 1"
        ).fetchone()[0] == "c1"
    finally:
        backup_connection.close()

    monkeypatch.setitem(store_module._MIGRATIONS, 1, original)
    retry = AnalysisStore(database)
    try:
        assert retry.schema_version == 2
    finally:
        retry.close()


def test_migrate_dry_run_only_prints_changes_and_real_migration_backs_up(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    database = tmp_path / "dry-run-v1.db"
    _create_minimal_v1(database, with_version_table=False)

    plan = plan_migration(database)
    assert plan["current_version"] == 1
    assert plan["target_version"] == 2
    assert plan["changes"]

    exit_code = main(
        ["migrate", "--database", str(database), "--dry-run", "--json"]
    )
    assert exit_code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["current_version"] == 1
    assert payload["target_version"] == 2

    connection = sqlite3.connect(database)
    try:
        assert "schema_migration" not in {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        assert connection.execute(
            "SELECT COUNT(*) FROM case_fact"
        ).fetchone()[0] == 1
    finally:
        connection.close()

    assert main(["migrate", "--database", str(database)]) == 0
    backups = list(tmp_path.glob("*.bak"))
    assert len(backups) == 1
    store = AnalysisStore(database)
    try:
        assert store.schema_version == 2
    finally:
        store.close()
    assert backups[0].exists()


def test_corrupt_database_fails_cleanly_without_rewriting_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    database = tmp_path / "corrupt.db"
    original = b"this is definitely not a sqlite database"
    database.write_bytes(original)

    with pytest.raises(AnalyticsError, match="cannot inspect"):
        plan_migration(database)
    with pytest.raises(AnalyticsError, match="rolled back"):
        AnalysisStore(database)

    assert database.read_bytes() == original
    assert main(["migrate", "--database", str(database), "--dry-run"]) == 1
    assert "error:" in capsys.readouterr().err
