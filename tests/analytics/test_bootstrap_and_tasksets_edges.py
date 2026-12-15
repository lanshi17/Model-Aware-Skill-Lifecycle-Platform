"""Edge cases for bootstrap validation and task-set loading."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from skill_lifecycle.analytics.bootstrap import (
    bootstrap_paired_differences,
    linear_percentile,
)
from skill_lifecycle.analytics.errors import AnalyticsError
from skill_lifecycle.execution.tasksets import TaskSetError, load_task_set


def test_bootstrap_validation_and_singleton_edges() -> None:
    with pytest.raises(AnalyticsError, match="positive integer"):
        bootstrap_paired_differences(
            quality=[0.1],
            success=[0.2],
            cost_per_case=[0.3],
            samples=0,
            seed=1,
            key="x",
        )
    with pytest.raises(AnalyticsError, match="equal lengths"):
        bootstrap_paired_differences(
            quality=[0.1, 0.2],
            success=[0.2],
            cost_per_case=[0.3, 0.4],
            samples=10,
            seed=1,
            key="x",
        )
    assert (
        bootstrap_paired_differences(
            quality=[0.1],
            success=[0.2],
            cost_per_case=[0.3],
            samples=10,
            seed=1,
            key="x",
        )
        is None
    )
    assert linear_percentile([0.42], 0.5) == 0.42


def _write_evaluator(directory: Path, payload: object) -> None:
    (directory / "evaluator.json").write_text(json.dumps(payload), encoding="utf-8")


def test_load_task_set_reports_missing_and_invalid_layouts(tmp_path: Path) -> None:
    with pytest.raises(TaskSetError, match="does not exist"):
        load_task_set(tmp_path / "missing")

    no_evaluator = tmp_path / "no-evaluator"
    no_evaluator.mkdir()
    with pytest.raises(TaskSetError, match="has no evaluator"):
        load_task_set(no_evaluator)

    invalid_evaluator = tmp_path / "invalid-evaluator"
    invalid_evaluator.mkdir()
    (invalid_evaluator / "evaluator.json").write_text("{", encoding="utf-8")
    with pytest.raises(TaskSetError, match="cannot read"):
        load_task_set(invalid_evaluator)

    non_object_evaluator = tmp_path / "non-object-evaluator"
    non_object_evaluator.mkdir()
    _write_evaluator(non_object_evaluator, [])
    with pytest.raises(TaskSetError, match="must contain an object"):
        load_task_set(non_object_evaluator)

    blank_evaluator = tmp_path / "blank-evaluator"
    blank_evaluator.mkdir()
    _write_evaluator(blank_evaluator, {"evaluator_id": " "})
    with pytest.raises(TaskSetError, match="non-blank evaluator_id"):
        load_task_set(blank_evaluator)

    both = tmp_path / "both-cases"
    both.mkdir()
    _write_evaluator(both, {"evaluator_id": "ev"})
    (both / "cases.json").write_text("[]", encoding="utf-8")
    (both / "cases.jsonl").write_text("", encoding="utf-8")
    with pytest.raises(TaskSetError, match="both cases.json"):
        load_task_set(both)

    none = tmp_path / "no-cases"
    none.mkdir()
    _write_evaluator(none, {"evaluator_id": "ev"})
    with pytest.raises(TaskSetError, match="needs cases.json"):
        load_task_set(none)


def test_load_task_set_reports_invalid_case_payloads(tmp_path: Path) -> None:
    bad_json = tmp_path / "bad-json"
    bad_json.mkdir()
    _write_evaluator(bad_json, {"evaluator_id": "ev"})
    (bad_json / "cases.json").write_text("{", encoding="utf-8")
    with pytest.raises(TaskSetError, match="cannot read"):
        load_task_set(bad_json)

    wrong_shape = tmp_path / "wrong-shape"
    wrong_shape.mkdir()
    _write_evaluator(wrong_shape, {"evaluator_id": "ev"})
    (wrong_shape / "cases.json").write_text('{"cases": 1}', encoding="utf-8")
    with pytest.raises(TaskSetError, match="must be a list"):
        load_task_set(wrong_shape)

    non_object = tmp_path / "non-object-case"
    non_object.mkdir()
    _write_evaluator(non_object, {"evaluator_id": "ev"})
    (non_object / "cases.json").write_text("[1]", encoding="utf-8")
    with pytest.raises(TaskSetError, match="must contain an object per case"):
        load_task_set(non_object)

    invalid_case = tmp_path / "invalid-case"
    invalid_case.mkdir()
    _write_evaluator(invalid_case, {"evaluator_id": "ev"})
    (invalid_case / "cases.json").write_text('[{"id": ""}]', encoding="utf-8")
    with pytest.raises(TaskSetError, match="is invalid"):
        load_task_set(invalid_case)

    bad_jsonl = tmp_path / "bad-jsonl"
    bad_jsonl.mkdir()
    _write_evaluator(bad_jsonl, {"evaluator_id": "ev"})
    (bad_jsonl / "cases.jsonl").write_text("not json\n", encoding="utf-8")
    with pytest.raises(TaskSetError, match="is not JSON"):
        load_task_set(bad_jsonl)
