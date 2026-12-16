"""Experiment stores for the Evolution Orchestrator."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from types import TracebackType
from typing import Self, cast

from skill_registry.evolution.models import EvolutionExperiment
from skill_registry.ports import ExperimentStore


class InMemoryExperimentStore(ExperimentStore):
    """Upsert-only experiment store for tests and single-process use."""

    def __init__(self) -> None:
        self._items: dict[str, EvolutionExperiment] = {}

    def save_experiment(self, experiment: EvolutionExperiment) -> None:
        self._items[experiment.experiment_id] = experiment

    def get_experiment(self, experiment_id: str) -> EvolutionExperiment | None:
        return self._items.get(experiment_id)

    def list_experiments(self) -> tuple[EvolutionExperiment, ...]:
        return tuple(self._items[key] for key in sorted(self._items))


class SqliteExperimentStore(ExperimentStore):
    """Durable SQLite experiment store keyed by experiment id."""

    def __init__(self, database: Path | str) -> None:
        self._connection = sqlite3.connect(str(database))
        with self._connection:
            self._connection.execute(
                "CREATE TABLE IF NOT EXISTS experiments ("
                "id TEXT PRIMARY KEY NOT NULL, payload TEXT NOT NULL)"
            )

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

    def save_experiment(self, experiment: EvolutionExperiment) -> None:
        with self._connection:
            self._connection.execute(
                "INSERT INTO experiments (id, payload) VALUES (?, ?) "
                "ON CONFLICT(id) DO UPDATE SET payload = excluded.payload",
                (experiment.experiment_id, experiment.model_dump_json()),
            )

    def get_experiment(self, experiment_id: str) -> EvolutionExperiment | None:
        row = self._connection.execute(
            "SELECT payload FROM experiments WHERE id = ?", (experiment_id,)
        ).fetchone()
        if row is None:
            return None
        return EvolutionExperiment.model_validate_json(cast(str, row[0]))

    def list_experiments(self) -> tuple[EvolutionExperiment, ...]:
        rows = self._connection.execute(
            "SELECT payload FROM experiments ORDER BY id"
        ).fetchall()
        return tuple(
            EvolutionExperiment.model_validate_json(cast(str, row[0]))
            for row in rows
        )
