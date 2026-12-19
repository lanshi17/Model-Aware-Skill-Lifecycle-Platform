"""SQLite metadata registry storing records as validated JSON payloads."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from types import TracebackType
from typing import Self, cast

from skill_registry.domain.model import ModelProfile
from skill_registry.domain.types import SkillName
from skill_registry.ports import MetadataRegistry
from skill_registry.storage.records import PromptRecord, SkillRecord, WorkflowRecord

_TABLES = frozenset({"model_profiles", "skills", "workflows", "prompts"})


class SqliteMetadataRegistry(MetadataRegistry):
    """Durable registry with one JSON row per model profile, skill, or workflow."""

    def __init__(self, database: Path | str) -> None:
        self._connection = sqlite3.connect(str(database))
        self._create_schema()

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

    def save_model_profile(self, profile: ModelProfile) -> None:
        self._upsert("model_profiles", profile.model_id, profile.model_dump_json())

    def get_model_profile(self, model_id: str) -> ModelProfile | None:
        payload = self._payload("model_profiles", model_id)
        return None if payload is None else ModelProfile.model_validate_json(payload)

    def list_model_profiles(self) -> tuple[ModelProfile, ...]:
        return tuple(
            ModelProfile.model_validate_json(payload)
            for payload in self._payloads("model_profiles")
        )

    def delete_model_profile(self, model_id: str) -> bool:
        return self._delete("model_profiles", model_id)

    def save_skill(self, record: SkillRecord) -> None:
        self._upsert("skills", record.name, record.model_dump_json())

    def get_skill(self, name: SkillName) -> SkillRecord | None:
        payload = self._payload("skills", name)
        return None if payload is None else SkillRecord.model_validate_json(payload)

    def list_skills(self) -> tuple[SkillRecord, ...]:
        return tuple(
            SkillRecord.model_validate_json(payload)
            for payload in self._payloads("skills")
        )

    def delete_skill(self, name: SkillName) -> bool:
        return self._delete("skills", name)

    def save_workflow(self, record: WorkflowRecord) -> None:
        self._upsert("workflows", record.name, record.model_dump_json())

    def get_workflow(self, name: SkillName) -> WorkflowRecord | None:
        payload = self._payload("workflows", name)
        return None if payload is None else WorkflowRecord.model_validate_json(payload)

    def list_workflows(self) -> tuple[WorkflowRecord, ...]:
        return tuple(
            WorkflowRecord.model_validate_json(payload)
            for payload in self._payloads("workflows")
        )

    def delete_workflow(self, name: SkillName) -> bool:
        return self._delete("workflows", name)

    def save_prompt(self, record: PromptRecord) -> None:
        self._upsert("prompts", record.name, record.model_dump_json())

    def get_prompt(self, name: SkillName) -> PromptRecord | None:
        payload = self._payload("prompts", name)
        return None if payload is None else PromptRecord.model_validate_json(payload)

    def list_prompts(self) -> tuple[PromptRecord, ...]:
        return tuple(
            PromptRecord.model_validate_json(payload)
            for payload in self._payloads("prompts")
        )

    def delete_prompt(self, name: SkillName) -> bool:
        return self._delete("prompts", name)

    def _create_schema(self) -> None:
        with self._connection:
            self._connection.execute(
                "CREATE TABLE IF NOT EXISTS model_profiles ("
                "id TEXT PRIMARY KEY NOT NULL, payload TEXT NOT NULL)"
            )
            self._connection.execute(
                "CREATE TABLE IF NOT EXISTS skills ("
                "id TEXT PRIMARY KEY NOT NULL, payload TEXT NOT NULL)"
            )
            self._connection.execute(
                "CREATE TABLE IF NOT EXISTS workflows ("
                "id TEXT PRIMARY KEY NOT NULL, payload TEXT NOT NULL)"
            )
            self._connection.execute(
                "CREATE TABLE IF NOT EXISTS prompts ("
                "id TEXT PRIMARY KEY NOT NULL, payload TEXT NOT NULL)"
            )

    def _upsert(self, table: str, record_id: str, payload: str) -> None:
        self._check_table(table)
        with self._connection:
            self._connection.execute(
                f"INSERT INTO {table} (id, payload) VALUES (?, ?) "
                "ON CONFLICT(id) DO UPDATE SET payload = excluded.payload",
                (record_id, payload),
            )

    def _payload(self, table: str, record_id: str) -> str | None:
        self._check_table(table)
        row = self._connection.execute(
            f"SELECT payload FROM {table} WHERE id = ?", (record_id,)
        ).fetchone()
        return None if row is None else cast(str, row[0])

    def _payloads(self, table: str) -> tuple[str, ...]:
        self._check_table(table)
        rows = self._connection.execute(
            f"SELECT payload FROM {table} ORDER BY id"
        ).fetchall()
        return tuple(cast(str, row[0]) for row in rows)

    def _delete(self, table: str, record_id: str) -> bool:
        self._check_table(table)
        with self._connection:
            cursor = self._connection.execute(
                f"DELETE FROM {table} WHERE id = ?", (record_id,)
            )
        return cursor.rowcount > 0

    def _check_table(self, table: str) -> None:
        if table not in _TABLES:
            raise ValueError(f"unknown registry table {table!r}")
