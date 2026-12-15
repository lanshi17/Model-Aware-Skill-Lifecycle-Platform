"""SQLite facts, summaries, source hashes, batches, and quarantine audit rows."""

from __future__ import annotations

import sqlite3
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import TracebackType
from typing import Self, cast

from skill_lifecycle.analytics.errors import AnalyticsError
from skill_lifecycle.analytics.models import (
    Batch,
    Fact,
    GroupIssue,
    IngestCounts,
    QuarantineRow,
    SourceFile,
    SummaryRun,
)

SCHEMA_VERSION = 2

_VERSION_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS schema_version (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    version INTEGER NOT NULL,
    updated_at TEXT NOT NULL
)
"""

_MIGRATION_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS schema_migration (
    from_version INTEGER NOT NULL,
    to_version INTEGER NOT NULL,
    applied_at TEXT NOT NULL,
    PRIMARY KEY (from_version, to_version)
)
"""

_SCHEMA = f"""
{_VERSION_TABLE_SQL};
{_MIGRATION_TABLE_SQL};

CREATE TABLE IF NOT EXISTS ingest_batch (
    batch_id TEXT PRIMARY KEY NOT NULL,
    started_at TEXT NOT NULL,
    input_root TEXT NOT NULL,
    total_records INTEGER NOT NULL DEFAULT 0,
    accepted INTEGER NOT NULL DEFAULT 0,
    quarantined INTEGER NOT NULL DEFAULT 0,
    conflicts INTEGER NOT NULL DEFAULT 0,
    skipped INTEGER NOT NULL DEFAULT 0,
    summary_total INTEGER NOT NULL DEFAULT 0,
    summary_accepted INTEGER NOT NULL DEFAULT 0,
    summary_quarantined INTEGER NOT NULL DEFAULT 0,
    summary_conflicts INTEGER NOT NULL DEFAULT 0,
    summary_skipped INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS source_file (
    file_id INTEGER PRIMARY KEY AUTOINCREMENT,
    relative_path TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    kind TEXT NOT NULL,
    line_count INTEGER NOT NULL,
    record_count INTEGER NOT NULL,
    summary_run_count INTEGER NOT NULL DEFAULT 0,
    first_batch_id TEXT NOT NULL REFERENCES ingest_batch(batch_id),
    first_seen_at TEXT NOT NULL,
    UNIQUE(relative_path, content_hash)
);
CREATE INDEX IF NOT EXISTS idx_source_hash ON source_file(content_hash);

CREATE TABLE IF NOT EXISTS batch_file (
    batch_id TEXT NOT NULL REFERENCES ingest_batch(batch_id),
    file_id INTEGER NOT NULL REFERENCES source_file(file_id),
    status TEXT NOT NULL,
    total_records INTEGER NOT NULL,
    accepted INTEGER NOT NULL,
    quarantined INTEGER NOT NULL,
    conflicts INTEGER NOT NULL,
    skipped INTEGER NOT NULL,
    PRIMARY KEY(batch_id, file_id)
);

CREATE TABLE IF NOT EXISTS case_fact (
    fact_id INTEGER PRIMARY KEY AUTOINCREMENT,
    natural_key TEXT NOT NULL UNIQUE,
    task_set_id TEXT NOT NULL,
    evaluator_id TEXT NOT NULL,
    model_id TEXT NOT NULL,
    config TEXT NOT NULL,
    asset_version TEXT NOT NULL DEFAULT '',
    workflow_version TEXT NOT NULL DEFAULT '',
    case_id TEXT NOT NULL,
    success INTEGER NOT NULL CHECK(success IN (0, 1)),
    quality REAL NOT NULL,
    cost_usd REAL NOT NULL,
    latency_ms INTEGER NOT NULL,
    tool_calls INTEGER NOT NULL,
    human_interventions INTEGER NOT NULL,
    regression INTEGER NOT NULL CHECK(regression IN (0, 1)),
    safety_violation INTEGER NOT NULL CHECK(safety_violation IN (0, 1)),
    trace_ref TEXT,
    artifact_ref TEXT NOT NULL DEFAULT '',
    run_id TEXT NOT NULL DEFAULT '',
    comparison_id TEXT NOT NULL DEFAULT '',
    old_model_id TEXT,
    new_model_id TEXT,
    payload_hash TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    source_file_id INTEGER NOT NULL REFERENCES source_file(file_id),
    source_line INTEGER NOT NULL,
    first_batch_id TEXT NOT NULL REFERENCES ingest_batch(batch_id),
    ingested_at TEXT NOT NULL,
    UNIQUE(
        task_set_id, evaluator_id, model_id, config,
        asset_version, workflow_version, case_id
    )
);
CREATE INDEX IF NOT EXISTS idx_case_group
    ON case_fact(task_set_id, model_id, config);
CREATE INDEX IF NOT EXISTS idx_case_evaluator
    ON case_fact(task_set_id, evaluator_id);
CREATE INDEX IF NOT EXISTS idx_case_case_id
    ON case_fact(task_set_id, model_id, config, case_id);
CREATE INDEX IF NOT EXISTS idx_case_batch ON case_fact(first_batch_id);
CREATE INDEX IF NOT EXISTS idx_case_model_config
    ON case_fact(model_id, config);
CREATE INDEX IF NOT EXISTS idx_case_task_model_config
    ON case_fact(task_set_id, model_id, config, case_id);

CREATE TABLE IF NOT EXISTS summary_run (
    summary_run_id INTEGER PRIMARY KEY AUTOINCREMENT,
    natural_key TEXT NOT NULL UNIQUE,
    task_set_id TEXT NOT NULL,
    evaluator_id TEXT NOT NULL,
    model_id TEXT NOT NULL,
    config TEXT NOT NULL,
    asset_version TEXT NOT NULL DEFAULT '',
    workflow_version TEXT NOT NULL DEFAULT '',
    artifact_ref TEXT NOT NULL DEFAULT '',
    old_model_id TEXT,
    new_model_id TEXT,
    quality REAL,
    success_rate REAL,
    cost_usd REAL,
    latency_p50_ms INTEGER,
    latency_p95_ms INTEGER,
    tool_calls INTEGER,
    human_interventions INTEGER,
    regressions INTEGER,
    safety_violations INTEGER,
    valid INTEGER NOT NULL CHECK(valid IN (0, 1)),
    payload_hash TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    source_file_id INTEGER NOT NULL REFERENCES source_file(file_id),
    source_line INTEGER NOT NULL,
    first_batch_id TEXT NOT NULL REFERENCES ingest_batch(batch_id),
    ingested_at TEXT NOT NULL,
    UNIQUE(
        task_set_id, evaluator_id, model_id, config,
        asset_version, workflow_version
    )
);
CREATE INDEX IF NOT EXISTS idx_summary_group
    ON summary_run(task_set_id, model_id, config);
CREATE INDEX IF NOT EXISTS idx_summary_model_config
    ON summary_run(model_id, config);

CREATE TABLE IF NOT EXISTS quarantine_issue (
    issue_id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id TEXT NOT NULL REFERENCES ingest_batch(batch_id),
    category TEXT NOT NULL,
    reason_code TEXT NOT NULL,
    detail TEXT NOT NULL,
    source_path TEXT NOT NULL,
    line_number INTEGER NOT NULL,
    record_hash TEXT NOT NULL DEFAULT '',
    record_json TEXT,
    task_set_id TEXT,
    evaluator_id TEXT,
    model_id TEXT,
    config TEXT,
    case_id TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_quarantine_reason
    ON quarantine_issue(reason_code);
CREATE INDEX IF NOT EXISTS idx_quarantine_source
    ON quarantine_issue(source_path, line_number);
CREATE INDEX IF NOT EXISTS idx_quarantine_batch
    ON quarantine_issue(batch_id);

CREATE VIEW IF NOT EXISTS quarantine AS
    SELECT q.*, q.source_path AS source_file
    FROM quarantine_issue q;

CREATE VIEW IF NOT EXISTS case_records AS
    SELECT f.*, s.relative_path AS source_file,
           s.content_hash AS source_file_hash
    FROM case_fact f
    JOIN source_file s ON s.file_id = f.source_file_id;
"""

# Version 1 is the initial analytics schema that predates schema_version.
# Version 2 adds migration history and cross-model lookup indexes.
_MIGRATIONS: dict[int, tuple[str, ...]] = {
    1: (
        _MIGRATION_TABLE_SQL,
        "CREATE INDEX IF NOT EXISTS idx_case_model_config "
        "ON case_fact(model_id, config)",
        "CREATE INDEX IF NOT EXISTS idx_case_task_model_config "
        "ON case_fact(task_set_id, model_id, config, case_id)",
        "CREATE INDEX IF NOT EXISTS idx_summary_model_config "
        "ON summary_run(model_id, config)",
    )
}

_LEGACY_ANALYTICS_TABLES = (
    "ingest_batch",
    "source_file",
    "case_fact",
    "summary_run",
    "quarantine_issue",
)

_MIGRATION_DESCRIPTIONS: dict[int, tuple[str, ...]] = {
    1: (
        "create table schema_migration",
        "create index idx_case_model_config",
        "create index idx_case_task_model_config",
        "create index idx_summary_model_config",
        "set schema_version to 2",
    )
}


def _read_schema_metadata(
    connection: sqlite3.Connection,
) -> tuple[int | None, set[str]]:
    tables = {
        row[0]
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        )
    }
    version: int | None = None
    if "schema_version" in tables:
        row = connection.execute(
            "SELECT version FROM schema_version WHERE id = 1"
        ).fetchone()
        if row is not None:
            version = int(row[0])
    return version, tables


def _has_legacy_tables(tables: set[str]) -> bool:
    return any(table in tables for table in _LEGACY_ANALYTICS_TABLES)


def _inspect_schema(path: Path) -> tuple[int | None, bool, bool]:
    try:
        connection = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
        try:
            version, tables = _read_schema_metadata(connection)
        finally:
            connection.close()
    except sqlite3.Error as exc:
        raise AnalyticsError(f"cannot inspect database {path}: {exc}") from exc
    legacy = _has_legacy_tables(tables)
    return version, legacy, bool(tables)


def _migration_version_label(
    version: int | None, *, legacy: bool, has_tables: bool
) -> tuple[int, str]:
    if version is not None:
        return version, f"v{version}"
    if legacy:
        return 1, "legacy-v1-without-version-table"
    if has_tables:
        return 0, "metadata-only-or-unrelated-schema"
    return 0, "empty"


def _schema_migration_changes(current_version: int) -> list[str]:
    if current_version >= SCHEMA_VERSION:
        return []
    if current_version == 1:
        return list(_MIGRATION_DESCRIPTIONS[1])
    return [
        "create all v2 analysis tables, indexes, and views",
        "leave existing metadata tables and payloads unchanged",
        "set schema_version to 2",
    ]


def _existing_migration_plan(
    path: Path,
    *,
    version: int | None,
    legacy: bool,
    has_tables: bool,
) -> dict[str, object]:
    current_version, current_label = _migration_version_label(
        version, legacy=legacy, has_tables=has_tables
    )
    if current_version > SCHEMA_VERSION:
        raise AnalyticsError(
            f"analysis schema version {current_version} is newer than "
            f"supported version {SCHEMA_VERSION}"
        )
    changes = _schema_migration_changes(current_version)
    return {
        "database": str(path),
        "exists": True,
        "current_version": current_version,
        "current_label": current_label,
        "target_version": SCHEMA_VERSION,
        "backup_required": has_tables and current_version < SCHEMA_VERSION,
        "changes": changes,
    }


def plan_migration(database: Path | str) -> dict[str, object]:
    """Inspect a database without creating tables or changing its version."""
    target = str(database)
    if target == ":memory:":
        return {
            "database": target,
            "exists": True,
            "current_version": 0,
            "current_label": "empty",
            "target_version": SCHEMA_VERSION,
            "backup_required": False,
            "changes": ["create new in-memory v2 analysis schema"],
        }
    path = Path(target).expanduser()
    if not path.exists():
        return {
            "database": str(path),
            "exists": False,
            "current_version": 0,
            "current_label": "missing",
            "target_version": SCHEMA_VERSION,
            "backup_required": False,
            "changes": ["create new v2 analysis database and schema"],
        }
    version, legacy, has_tables = _inspect_schema(path)
    return _existing_migration_plan(
        path,
        version=version,
        legacy=legacy,
        has_tables=has_tables,
    )


class AnalysisStore:
    """SQLite analysis database; separate from, but usable alongside, the registry."""

    def __init__(self, database: Path | str) -> None:
        target = str(database)
        self._database_path: Path | None = None
        if target != ":memory:":
            path = Path(target).expanduser()
            path.resolve().parent.mkdir(parents=True, exist_ok=True)
            target = str(path)
            self._database_path = path
        self.last_backup_path: Path | None = None
        self._connection = sqlite3.connect(
            target, isolation_level=None, timeout=60.0
        )
        self._connection.row_factory = sqlite3.Row
        self._connection.execute("PRAGMA foreign_keys = ON")
        self._connection.execute("PRAGMA busy_timeout = 60000")
        self._initialize_schema()

    @property
    def schema_version(self) -> int:
        row = self._connection.execute(
            "SELECT version FROM schema_version WHERE id = 1"
        ).fetchone()
        if row is None:  # pragma: no cover - initialized by constructor
            raise AnalyticsError("analysis schema version is missing")
        return int(row["version"])

    def close(self) -> None:
        self._connection.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()

    @contextmanager
    def transaction(self) -> Iterator[None]:
        self._connection.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self._connection.rollback()
            raise
        else:
            self._connection.commit()

    def _bootstrap_schema(self, now: str) -> int:
        if self._has_legacy_analytics_tables():
            self.last_backup_path = self._backup_before_migration()
            self._connection.execute(_VERSION_TABLE_SQL)
            self._connection.execute(
                "INSERT INTO schema_version (id, version, updated_at) "
                "VALUES (1, 1, ?)",
                (now,),
            )
            return 1
        self.last_backup_path = self._backup_before_migration()
        self._execute_schema()
        self._set_schema_version(SCHEMA_VERSION, now)
        self._record_migration(0, SCHEMA_VERSION, now)
        return SCHEMA_VERSION

    def _apply_migrations(self, version: int, now: str) -> None:
        while version < SCHEMA_VERSION:
            statements = _MIGRATIONS.get(version)
            if statements is None:  # pragma: no cover - defensive
                raise AnalyticsError(
                    f"no migration from analysis schema version {version}"
                )
            for statement in statements:
                self._connection.execute(statement)
            next_version = version + 1
            self._record_migration(version, next_version, now)
            self._set_schema_version(next_version, now)
            version = next_version

    def _initialize_schema_transaction(self, now: str) -> None:
        with self.transaction():
            version = self._read_schema_version()
            if version is None:
                version = self._bootstrap_schema(now)
            self._migrate_schema(version, now)

    def _migrate_schema(self, version: int, now: str) -> None:
        if version > SCHEMA_VERSION:
            raise AnalyticsError(
                f"analysis schema version {version} is newer than "
                f"supported version {SCHEMA_VERSION}"
            )
        if version < SCHEMA_VERSION and self.last_backup_path is None:
            self.last_backup_path = self._backup_before_migration()
        self._apply_migrations(version, now)

    def _initialize_schema(self) -> None:
        now = datetime.now(UTC).isoformat()
        try:
            self._initialize_schema_transaction(now)
        except AnalyticsError:
            self._connection.close()
            raise
        except sqlite3.Error as exc:
            self._connection.close()
            raise AnalyticsError(
                "analysis schema initialization/migration failed and was "
                f"rolled back: {exc}"
            ) from exc

    def _execute_schema(self) -> None:
        for statement in _SCHEMA.split(";"):
            if statement.strip():
                self._connection.execute(statement)

    def _read_schema_version(self) -> int | None:
        if not self._has_table("schema_version"):
            return None
        row = self._connection.execute(
            "SELECT version FROM schema_version WHERE id = 1"
        ).fetchone()
        return None if row is None else int(row["version"])

    def _set_schema_version(self, version: int, now: str) -> None:
        self._connection.execute(f"PRAGMA user_version = {int(version)}")
        self._connection.execute(
            "INSERT INTO schema_version (id, version, updated_at) VALUES (1, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET version = excluded.version, "
            "updated_at = excluded.updated_at",
            (version, now),
        )

    def _record_migration(self, from_version: int, to_version: int, now: str) -> None:
        self._connection.execute(
            "INSERT OR IGNORE INTO schema_migration "
            "(from_version, to_version, applied_at) VALUES (?, ?, ?)",
            (from_version, to_version, now),
        )

    def _backup_source(self) -> Path | None:
        path = self._database_path
        if path is None or not path.exists() or not self._has_any_tables():
            return None
        return path

    def _unique_backup_path(self, path: Path) -> Path:
        backup = path.with_name(path.name + ".pre-v2.bak")
        if not backup.exists():
            return backup
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        suffix = uuid.uuid4().hex[:6]
        return path.with_name(f"{path.name}.pre-v2-{stamp}-{suffix}.bak")

    def _copy_sqlite_database(self, path: Path, backup: Path) -> None:
        source: sqlite3.Connection | None = None
        destination: sqlite3.Connection | None = None
        try:
            source = sqlite3.connect(path, timeout=60.0)
            destination = sqlite3.connect(backup)
            source.backup(destination)
        except BaseException:
            if backup.exists():
                backup.unlink(missing_ok=True)
            raise
        finally:
            if destination is not None:
                destination.close()
            if source is not None:
                source.close()

    def _backup_before_migration(self) -> Path | None:
        path = self._backup_source()
        if path is None:
            return None
        backup = self._unique_backup_path(path)
        self._copy_sqlite_database(path, backup)
        return backup

    def _has_any_tables(self) -> bool:
        row = self._connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' LIMIT 1"
        ).fetchone()
        return row is not None

    def _has_legacy_analytics_tables(self) -> bool:
        return any(
            self._has_table(table) for table in _LEGACY_ANALYTICS_TABLES
        )

    def _has_table(self, name: str) -> bool:
        row = self._connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
            (name,),
        ).fetchone()
        return row is not None

    def start_batch(self, *, batch_id: str, started_at: str, input_root: str) -> None:
        self._connection.execute(
            "INSERT INTO ingest_batch (batch_id, started_at, input_root) VALUES (?, ?, ?)",
            (batch_id, started_at, input_root),
        )

    def finish_batch(
        self,
        batch_id: str,
        *,
        cases: IngestCounts,
        summaries: IngestCounts,
    ) -> None:
        self._connection.execute(
            "UPDATE ingest_batch SET total_records = ?, accepted = ?, "
            "quarantined = ?, conflicts = ?, skipped = ?, summary_total = ?, "
            "summary_accepted = ?, summary_quarantined = ?, summary_conflicts = ?, "
            "summary_skipped = ? WHERE batch_id = ?",
            (
                cases.total,
                cases.accepted,
                cases.quarantined,
                cases.conflicts,
                cases.skipped,
                summaries.total,
                summaries.accepted,
                summaries.quarantined,
                summaries.conflicts,
                summaries.skipped,
                batch_id,
            ),
        )

    def find_source_file(self, relative_path: str, content_hash: str) -> SourceFile | None:
        row = self._connection.execute(
            "SELECT * FROM source_file WHERE relative_path = ? AND content_hash = ?",
            (relative_path, content_hash),
        ).fetchone()
        return None if row is None else _source_file_from_row(row)

    def insert_source_file(
        self,
        *,
        relative_path: str,
        content_hash: str,
        kind: str,
        line_count: int,
        record_count: int,
        summary_run_count: int,
        batch_id: str,
        seen_at: str,
    ) -> int:
        cursor = self._connection.execute(
            "INSERT INTO source_file (relative_path, content_hash, kind, line_count, "
            "record_count, summary_run_count, first_batch_id, first_seen_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                relative_path,
                content_hash,
                kind,
                line_count,
                record_count,
                summary_run_count,
                batch_id,
                seen_at,
            ),
        )
        return cast(int, cursor.lastrowid)

    def record_batch_file(
        self,
        *,
        batch_id: str,
        file_id: int,
        status: str,
        counts: IngestCounts,
    ) -> None:
        self._connection.execute(
            "INSERT OR REPLACE INTO batch_file (batch_id, file_id, status, "
            "total_records, accepted, quarantined, conflicts, skipped) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                batch_id,
                file_id,
                status,
                counts.total,
                counts.accepted,
                counts.quarantined,
                counts.conflicts,
                counts.skipped,
            ),
        )

    def fact_by_key(self, natural_key: str) -> Fact | None:
        row = self._connection.execute(
            "SELECT f.*, s.relative_path AS source_path, s.content_hash AS source_hash "
            "FROM case_fact f JOIN source_file s ON s.file_id = f.source_file_id "
            "WHERE f.natural_key = ?",
            (natural_key,),
        ).fetchone()
        return None if row is None else _fact_from_row(row)

    def all_facts(self) -> tuple[Fact, ...]:
        rows = self._connection.execute(
            "SELECT f.*, s.relative_path AS source_path, s.content_hash AS source_hash "
            "FROM case_fact f JOIN source_file s ON s.file_id = f.source_file_id "
            "ORDER BY f.fact_id"
        ).fetchall()
        return tuple(_fact_from_row(row) for row in rows)

    def insert_fact(
        self,
        *,
        natural_key: str,
        values: dict[str, object],
        payload_hash: str,
        payload_json: str,
        source_file_id: int,
        source_line: int,
        batch_id: str,
        ingested_at: str,
    ) -> int:
        columns = (
            "natural_key",
            "task_set_id",
            "evaluator_id",
            "model_id",
            "config",
            "asset_version",
            "workflow_version",
            "case_id",
            "success",
            "quality",
            "cost_usd",
            "latency_ms",
            "tool_calls",
            "human_interventions",
            "regression",
            "safety_violation",
            "trace_ref",
            "artifact_ref",
            "run_id",
            "comparison_id",
            "old_model_id",
            "new_model_id",
            "payload_hash",
            "payload_json",
            "source_file_id",
            "source_line",
            "first_batch_id",
            "ingested_at",
        )
        parameters: list[object] = [natural_key]
        parameters.extend(values[column] for column in columns[1:22])
        parameters.extend(
            (
                payload_hash,
                payload_json,
                source_file_id,
                source_line,
                batch_id,
                ingested_at,
            )
        )
        placeholders = ", ".join("?" for _ in columns)
        cursor = self._connection.execute(
            f"INSERT INTO case_fact ({', '.join(columns)}) VALUES ({placeholders})",
            parameters,
        )
        return cast(int, cursor.lastrowid)

    def summary_by_key(self, natural_key: str) -> SummaryRun | None:
        row = self._connection.execute(
            "SELECT r.*, s.relative_path AS source_path, s.content_hash AS source_hash "
            "FROM summary_run r JOIN source_file s ON s.file_id = r.source_file_id "
            "WHERE r.natural_key = ?",
            (natural_key,),
        ).fetchone()
        return None if row is None else _summary_from_row(row)

    def all_summaries(self) -> tuple[SummaryRun, ...]:
        rows = self._connection.execute(
            "SELECT r.*, s.relative_path AS source_path, s.content_hash AS source_hash "
            "FROM summary_run r JOIN source_file s ON s.file_id = r.source_file_id "
            "ORDER BY r.summary_run_id"
        ).fetchall()
        return tuple(_summary_from_row(row) for row in rows)

    def insert_summary(
        self,
        *,
        natural_key: str,
        values: dict[str, object],
        valid: bool,
        payload_hash: str,
        payload_json: str,
        source_file_id: int,
        source_line: int,
        batch_id: str,
        ingested_at: str,
    ) -> int:
        columns = (
            "natural_key",
            "task_set_id",
            "evaluator_id",
            "model_id",
            "config",
            "asset_version",
            "workflow_version",
            "artifact_ref",
            "old_model_id",
            "new_model_id",
            "quality",
            "success_rate",
            "cost_usd",
            "latency_p50_ms",
            "latency_p95_ms",
            "tool_calls",
            "human_interventions",
            "regressions",
            "safety_violations",
            "valid",
            "payload_hash",
            "payload_json",
            "source_file_id",
            "source_line",
            "first_batch_id",
            "ingested_at",
        )
        parameters: list[object] = [natural_key]
        parameters.extend(values[column] for column in columns[1:19])
        parameters.extend(
            (
                int(valid),
                payload_hash,
                payload_json,
                source_file_id,
                source_line,
                batch_id,
                ingested_at,
            )
        )
        placeholders = ", ".join("?" for _ in columns)
        cursor = self._connection.execute(
            f"INSERT INTO summary_run ({', '.join(columns)}) VALUES ({placeholders})",
            parameters,
        )
        return cast(int, cursor.lastrowid)

    def add_quarantine(
        self,
        *,
        batch_id: str,
        category: str,
        reason_code: str,
        detail: str,
        source_path: str,
        line_number: int,
        record_hash: str = "",
        record_json: str | None = None,
        task_set_id: str | None = None,
        evaluator_id: str | None = None,
        model_id: str | None = None,
        config: str | None = None,
        case_id: str | None = None,
        created_at: str,
    ) -> None:
        self._connection.execute(
            "INSERT INTO quarantine_issue (batch_id, category, reason_code, detail, "
            "source_path, line_number, record_hash, record_json, task_set_id, "
            "evaluator_id, model_id, config, case_id, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                batch_id,
                category,
                reason_code,
                detail,
                source_path,
                line_number,
                record_hash,
                record_json,
                task_set_id,
                evaluator_id,
                model_id,
                config,
                case_id,
                created_at,
            ),
        )

    def replace_group_issues(
        self,
        issues: list[GroupIssue],
        *,
        batch_id: str,
        created_at: str,
    ) -> None:
        self._connection.execute(
            "DELETE FROM quarantine_issue WHERE category = 'group_issue'"
        )
        for issue in issues:
            self.add_quarantine(
                batch_id=batch_id,
                category="group_issue",
                reason_code=issue.reason_code,
                detail=issue.detail,
                source_path=issue.source_path,
                line_number=issue.line_number,
                task_set_id=issue.task_set_id,
                evaluator_id=issue.evaluator_id,
                model_id=issue.model_id,
                config=issue.config,
                created_at=created_at,
            )

    def all_quarantine(self) -> tuple[QuarantineRow, ...]:
        rows = self._connection.execute(
            "SELECT * FROM quarantine_issue ORDER BY issue_id"
        ).fetchall()
        return tuple(
            QuarantineRow(
                issue_id=int(row["issue_id"]),
                batch_id=cast(str, row["batch_id"]),
                category=cast(str, row["category"]),
                reason_code=cast(str, row["reason_code"]),
                detail=cast(str, row["detail"]),
                source_path=cast(str, row["source_path"]),
                line_number=int(row["line_number"]),
                record_hash=cast(str, row["record_hash"]),
                record_json=cast(str | None, row["record_json"]),
                task_set_id=cast(str | None, row["task_set_id"]),
                evaluator_id=cast(str | None, row["evaluator_id"]),
                model_id=cast(str | None, row["model_id"]),
                config=cast(str | None, row["config"]),
                case_id=cast(str | None, row["case_id"]),
                created_at=cast(str, row["created_at"]),
            )
            for row in rows
        )

    @staticmethod
    def _reason_code_filter(
        reason_codes: tuple[str, ...] | None,
    ) -> set[str]:
        if reason_codes is None:
            return set()
        return set(reason_codes)

    @staticmethod
    def _filter_quarantine_rows(
        rows: tuple[QuarantineRow, ...],
        *,
        codes: set[str],
        source_file: str | None,
    ) -> list[QuarantineRow]:
        return [
            row
            for row in rows
            if (not codes or row.reason_code in codes)
            and (source_file is None or source_file in row.source_path)
        ]

    def query_quarantine(
        self,
        *,
        reason_codes: tuple[str, ...] | None = None,
        source_file: str | None = None,
    ) -> tuple[QuarantineRow, ...]:
        rows = self.all_quarantine()
        codes = self._reason_code_filter(reason_codes)
        filtered = self._filter_quarantine_rows(
            rows, codes=codes, source_file=source_file
        )
        return tuple(
            sorted(
                filtered,
                key=lambda row: (
                    row.source_path,
                    row.line_number,
                    row.category,
                    row.reason_code,
                    row.issue_id,
                ),
            )
        )

    def source_files(self) -> tuple[SourceFile, ...]:
        rows = self._connection.execute(
            "SELECT * FROM source_file ORDER BY relative_path, content_hash"
        ).fetchall()
        return tuple(_source_file_from_row(row) for row in rows)

    def batches(self) -> tuple[Batch, ...]:
        rows = self._connection.execute(
            "SELECT * FROM ingest_batch ORDER BY started_at, batch_id"
        ).fetchall()
        return tuple(
            Batch(
                batch_id=cast(str, row["batch_id"]),
                started_at=cast(str, row["started_at"]),
                input_root=cast(str, row["input_root"]),
                total_records=int(row["total_records"]),
                accepted=int(row["accepted"]),
                quarantined=int(row["quarantined"]),
                conflicts=int(row["conflicts"]),
                skipped=int(row["skipped"]),
                summary_total=int(row["summary_total"]),
                summary_accepted=int(row["summary_accepted"]),
                summary_quarantined=int(row["summary_quarantined"]),
                summary_conflicts=int(row["summary_conflicts"]),
                summary_skipped=int(row["summary_skipped"]),
            )
            for row in rows
        )


def _source_file_from_row(row: sqlite3.Row) -> SourceFile:
    return SourceFile(
        file_id=int(row["file_id"]),
        relative_path=cast(str, row["relative_path"]),
        content_hash=cast(str, row["content_hash"]),
        kind=cast(str, row["kind"]),
        line_count=int(row["line_count"]),
        record_count=int(row["record_count"]),
        summary_run_count=int(row["summary_run_count"]),
        first_batch_id=cast(str, row["first_batch_id"]),
        first_seen_at=cast(str, row["first_seen_at"]),
    )


def _fact_from_row(row: sqlite3.Row) -> Fact:
    return Fact(
        fact_id=int(row["fact_id"]),
        natural_key=cast(str, row["natural_key"]),
        task_set_id=cast(str, row["task_set_id"]),
        evaluator_id=cast(str, row["evaluator_id"]),
        model_id=cast(str, row["model_id"]),
        config=cast(str, row["config"]),
        asset_version=cast(str, row["asset_version"]),
        workflow_version=cast(str, row["workflow_version"]),
        case_id=cast(str, row["case_id"]),
        success=bool(row["success"]),
        quality=float(row["quality"]),
        cost_usd=float(row["cost_usd"]),
        latency_ms=int(row["latency_ms"]),
        tool_calls=int(row["tool_calls"]),
        human_interventions=int(row["human_interventions"]),
        regression=bool(row["regression"]),
        safety_violation=bool(row["safety_violation"]),
        trace_ref=cast(str | None, row["trace_ref"]),
        artifact_ref=cast(str, row["artifact_ref"]),
        run_id=cast(str, row["run_id"]),
        comparison_id=cast(str, row["comparison_id"]),
        old_model_id=cast(str | None, row["old_model_id"]),
        new_model_id=cast(str | None, row["new_model_id"]),
        payload_hash=cast(str, row["payload_hash"]),
        payload_json=cast(str, row["payload_json"]),
        source_file_id=int(row["source_file_id"]),
        source_path=cast(str, row["source_path"]),
        source_line=int(row["source_line"]),
        source_hash=cast(str, row["source_hash"]),
        first_batch_id=cast(str, row["first_batch_id"]),
    )


def _summary_from_row(row: sqlite3.Row) -> SummaryRun:
    return SummaryRun(
        summary_run_id=int(row["summary_run_id"]),
        natural_key=cast(str, row["natural_key"]),
        task_set_id=cast(str, row["task_set_id"]),
        evaluator_id=cast(str, row["evaluator_id"]),
        model_id=cast(str, row["model_id"]),
        config=cast(str, row["config"]),
        asset_version=cast(str, row["asset_version"]),
        workflow_version=cast(str, row["workflow_version"]),
        artifact_ref=cast(str, row["artifact_ref"]),
        old_model_id=cast(str | None, row["old_model_id"]),
        new_model_id=cast(str | None, row["new_model_id"]),
        quality=cast(float | None, row["quality"]),
        success_rate=cast(float | None, row["success_rate"]),
        cost_usd=cast(float | None, row["cost_usd"]),
        latency_p50_ms=cast(int | None, row["latency_p50_ms"]),
        latency_p95_ms=cast(int | None, row["latency_p95_ms"]),
        tool_calls=cast(int | None, row["tool_calls"]),
        human_interventions=cast(int | None, row["human_interventions"]),
        regressions=cast(int | None, row["regressions"]),
        safety_violations=cast(int | None, row["safety_violations"]),
        valid=bool(row["valid"]),
        payload_hash=cast(str, row["payload_hash"]),
        payload_json=cast(str, row["payload_json"]),
        source_file_id=int(row["source_file_id"]),
        source_path=cast(str, row["source_path"]),
        source_line=int(row["source_line"]),
        source_hash=cast(str, row["source_hash"]),
        first_batch_id=cast(str, row["first_batch_id"]),
    )
