"""Task set loading from evaluations directories."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from skill_lifecycle.execution.tasksets import TaskSetError, load_task_set


def _write_cases(directory: Path, payload: object) -> None:
    (directory / "cases.json").write_text(json.dumps(payload), encoding="utf-8")


def test_loads_cases_json_with_evaluator_file(tmp_path: Path) -> None:
    task_set = tmp_path / "medical-qa-v3"
    task_set.mkdir()
    (task_set / "evaluator.json").write_text(
        '{"evaluator_id": "grader-v1"}', encoding="utf-8"
    )
    _write_cases(
        task_set,
        {
            "cases": [
                {"id": "c1", "prompt": "Summarize the trial."},
                {
                    "id": "c2",
                    "prompt": "Grade the evidence.",
                    "metadata": {"source": "pubmed"},
                },
            ]
        },
    )

    loaded = load_task_set(task_set)

    assert loaded.task_set_id == "medical-qa-v3"
    assert loaded.evaluator_id == "grader-v1"
    assert [case.id for case in loaded.cases] == ["c1", "c2"]
    assert loaded.cases[1].metadata == {"source": "pubmed"}


def test_loads_plain_list_and_explicit_evaluator(tmp_path: Path) -> None:
    task_set = tmp_path / "grading-qa-v2"
    task_set.mkdir()
    _write_cases(task_set, [{"id": "g1", "prompt": "Rate the study."}])

    loaded = load_task_set(task_set, evaluator_id="grader-v2")

    assert loaded.evaluator_id == "grader-v2"
    assert loaded.cases[0].id == "g1"


def test_loads_jsonl_cases(tmp_path: Path) -> None:
    task_set = tmp_path / "qa"
    task_set.mkdir()
    (task_set / "evaluator.json").write_text(
        '{"evaluator_id": "grader"}', encoding="utf-8"
    )
    (task_set / "cases.jsonl").write_text(
        '{"id": "a", "prompt": "First."}\n\n{"id": "b", "prompt": "Second."}\n',
        encoding="utf-8",
    )

    loaded = load_task_set(task_set)

    assert [case.id for case in loaded.cases] == ["a", "b"]


def test_missing_cases_file_is_reported(tmp_path: Path) -> None:
    task_set = tmp_path / "qa"
    task_set.mkdir()
    with pytest.raises(TaskSetError, match="cases.json"):
        load_task_set(task_set, evaluator_id="grader")


def test_ambiguous_case_files_are_rejected(tmp_path: Path) -> None:
    task_set = tmp_path / "qa"
    task_set.mkdir()
    _write_cases(task_set, [{"id": "a", "prompt": "First."}])
    (task_set / "cases.jsonl").write_text(
        '{"id": "b", "prompt": "Second."}\n', encoding="utf-8"
    )

    with pytest.raises(TaskSetError, match="both cases.json and cases.jsonl"):
        load_task_set(task_set, evaluator_id="grader")


def test_missing_evaluator_is_reported(tmp_path: Path) -> None:
    task_set = tmp_path / "qa"
    task_set.mkdir()
    _write_cases(task_set, [{"id": "a", "prompt": "First."}])

    with pytest.raises(TaskSetError, match="no evaluator"):
        load_task_set(task_set)


def test_duplicate_case_ids_are_rejected(tmp_path: Path) -> None:
    task_set = tmp_path / "qa"
    task_set.mkdir()
    _write_cases(
        task_set,
        [
            {"id": "a", "prompt": "First."},
            {"id": "a", "prompt": "Again."},
        ],
    )

    with pytest.raises(TaskSetError, match="unique"):
        load_task_set(task_set, evaluator_id="grader")


def test_invalid_case_entry_is_reported(tmp_path: Path) -> None:
    task_set = tmp_path / "qa"
    task_set.mkdir()
    _write_cases(task_set, [{"id": "a"}])

    with pytest.raises(TaskSetError, match="invalid"):
        load_task_set(task_set, evaluator_id="grader")


def test_missing_directory_is_reported(tmp_path: Path) -> None:
    with pytest.raises(TaskSetError, match="does not exist"):
        load_task_set(tmp_path / "missing", evaluator_id="grader")
