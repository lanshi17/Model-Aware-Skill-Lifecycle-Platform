"""Two-process ingestion serialization and safe retry."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from skill_lifecycle.analytics.ingest import ingest_directory
from skill_lifecycle.analytics.store import AnalysisStore
from skill_lifecycle.demo.synthetic import generate_dataset


def _cli_path() -> Path:
    candidate = Path(sys.executable).parent / "skill-lifecycle"
    assert candidate.exists(), f"missing console script at {candidate}"
    return candidate


def _ingest_process(input_dir: Path, database: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            str(_cli_path()),
            "ingest",
            str(input_dir),
            "--database",
            str(database),
            "--json",
        ],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


def test_two_processes_ingest_same_directory_without_duplicates(
    tmp_path: Path,
) -> None:
    input_dir = tmp_path / "input"
    generate_dataset(input_dir, seed=7, cases_per_task_set=3)
    database = tmp_path / "concurrent.db"

    processes = [
        subprocess.Popen(
            [
                str(_cli_path()),
                "ingest",
                str(input_dir),
                "--database",
                str(database),
                "--json",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for _ in range(2)
    ]
    results = [process.communicate(timeout=120) for process in processes]
    return_codes = [process.returncode for process in processes]
    assert return_codes == [0, 0], results

    payloads = [json.loads(stdout) for stdout, _stderr in results]
    accepted = sum(item["case_records"]["accepted"] for item in payloads)
    skipped = sum(item["case_records"]["skipped"] for item in payloads)
    assert accepted == 108
    assert skipped == 108

    connection = sqlite3.connect(database)
    try:
        fact_count = connection.execute("SELECT COUNT(*) FROM case_fact").fetchone()[0]
        distinct_keys = connection.execute(
            "SELECT COUNT(DISTINCT natural_key) FROM case_fact"
        ).fetchone()[0]
        batch_count = connection.execute(
            "SELECT COUNT(*) FROM ingest_batch"
        ).fetchone()[0]
    finally:
        connection.close()
    assert fact_count == distinct_keys == 108
    assert batch_count == 2

    retry = _ingest_process(input_dir, database)
    assert retry.returncode == 0, retry.stderr
    retry_payload = json.loads(retry.stdout)
    assert retry_payload["case_records"]["accepted"] == 0
    assert retry_payload["summary_runs"]["accepted"] == 0


def test_failed_batch_rolls_back_partial_facts_and_can_be_retried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    input_dir = tmp_path / "input"
    generate_dataset(input_dir, seed=11, cases_per_task_set=3)
    database = tmp_path / "rollback.db"
    store = AnalysisStore(database)
    original_insert = store.insert_fact
    calls = 0

    def failing_insert(*args: Any, **kwargs: Any) -> int:
        nonlocal calls
        calls += 1
        if calls == 5:
            raise sqlite3.OperationalError("injected insert failure")
        return original_insert(*args, **kwargs)

    monkeypatch.setattr(store, "insert_fact", failing_insert)
    with pytest.raises(sqlite3.OperationalError, match="injected"):
        ingest_directory(input_dir, store)
    store.close()

    connection = sqlite3.connect(database)
    try:
        for table in ("ingest_batch", "source_file", "case_fact", "summary_run"):
            count = connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            assert count == 0, table
    finally:
        connection.close()

    retry_store = AnalysisStore(database)
    try:
        result = ingest_directory(input_dir, retry_store)
    finally:
        retry_store.close()
    assert result.case_records.accepted == 108
    assert result.case_records.conflicts == 0

    connection = sqlite3.connect(database)
    try:
        assert connection.execute("SELECT COUNT(*) FROM case_fact").fetchone()[0] == 108
        assert connection.execute(
            "SELECT COUNT(*) FROM ingest_batch"
        ).fetchone()[0] == 1
    finally:
        connection.close()
