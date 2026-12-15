"""Quarantine filtering and CI fail-on-new-quarantine behavior."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from skill_lifecycle.cli import main


def _record(case_id: str, **overrides: object) -> dict[str, object]:
    record: dict[str, object] = {
        "task_set_id": "ts1",
        "evaluator_id": "ev1",
        "model_id": "m1",
        "config": "new-model+core-adapter",
        "asset_version": "1.0.0",
        "workflow_version": None,
        "case_id": case_id,
        "success": True,
        "quality": 0.8,
        "cost_usd": 0.1,
        "latency_ms": 10,
        "tool_calls": 1,
        "human_interventions": 0,
        "regression": False,
        "safety_violation": False,
        "trace_ref": "trace-1",
    }
    record.update(overrides)
    return record


def _write_dirty_input(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    rows = [
        _record("bad-cost", cost_usd=-1.0),
        _record("bad-quality", quality=1.5),
    ]
    (root / "dirty.jsonl").write_text(
        "".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8"
    )


def test_quarantine_list_filters_by_reason_and_source(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    input_dir = tmp_path / "input"
    _write_dirty_input(input_dir)
    database = tmp_path / "quarantine.db"
    assert main(["ingest", str(input_dir), "--database", str(database)]) == 0
    capsys.readouterr()

    exit_code = main(
        [
            "quarantine",
            "list",
            str(database),
            "--reason-code",
            "NEGATIVE_COST",
            "--source-file",
            "dirty.jsonl",
            "--json",
        ]
    )
    assert exit_code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["matching_rows"] == 1
    assert payload["samples"][0]["reason_code"] == "NEGATIVE_COST"
    assert payload["samples"][0]["line_number"] == 1

    assert (
        main(
            [
                "quarantine",
                "list",
                str(database),
                "--reason-code",
                "DOES_NOT_EXIST",
                "--json",
            ]
        )
        == 0
    )
    empty = json.loads(capsys.readouterr().out)
    assert empty["matching_rows"] == 0

    missing = tmp_path / "missing.db"
    assert (
        main(["quarantine", "list", str(missing), "--json"]) == 1
    )


def test_fail_on_new_quarantine_is_nonzero_only_for_new_records(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    input_dir = tmp_path / "input"
    _write_dirty_input(input_dir)
    database = tmp_path / "gate.db"

    first = main(
        [
            "ingest",
            str(input_dir),
            "--database",
            str(database),
            "--fail-on-new-quarantine",
        ]
    )
    assert first == 2
    assert "new quarantine/conflict records" in capsys.readouterr().err

    second = main(
        [
            "ingest",
            str(input_dir),
            "--database",
            str(database),
            "--fail-on-new-quarantine",
        ]
    )
    assert second == 0
    assert "quality gate" not in capsys.readouterr().err
