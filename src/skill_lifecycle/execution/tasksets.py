"""Load task sets stored next to a skill's evaluations directory."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from skill_lifecycle.domain.errors import LifecycleError
from skill_lifecycle.execution.models import TaskCase, TaskSet


class TaskSetError(LifecycleError):
    """A task set directory does not follow the expected layout."""


def load_task_set(
    directory: Path | str, *, evaluator_id: str | None = None
) -> TaskSet:
    """Read ``cases.json`` or ``cases.jsonl`` plus an optional evaluator.json."""
    path = Path(directory)
    if not path.is_dir():
        raise TaskSetError(f"task set directory {path} does not exist")

    resolved_evaluator = evaluator_id or _evaluator_from_file(path)
    if resolved_evaluator is None:
        raise TaskSetError(
            f"task set {path.name!r} has no evaluator; add evaluator.json "
            'with {"evaluator_id": ...} or pass one explicitly'
        )

    cases = _read_cases(path)
    try:
        return TaskSet(
            task_set_id=path.name,
            evaluator_id=resolved_evaluator,
            cases=tuple(cases),
        )
    except ValidationError as exc:
        raise TaskSetError(f"task set {path} is invalid: {exc}") from exc


def _read_evaluator_json(evaluator_file: Path) -> Any:
    try:
        return json.loads(evaluator_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise TaskSetError(f"cannot read {evaluator_file}: {exc}") from exc


def _evaluator_from_file(path: Path) -> str | None:
    evaluator_file = path / "evaluator.json"
    if not evaluator_file.exists():
        return None
    payload = _read_evaluator_json(evaluator_file)
    if not isinstance(payload, dict):
        raise TaskSetError(f"{evaluator_file} must contain an object")
    evaluator = payload.get("evaluator_id")
    if not isinstance(evaluator, str) or not evaluator.strip():
        raise TaskSetError(f"{evaluator_file} needs a non-blank evaluator_id")
    return evaluator


def _read_cases(directory: Path) -> list[TaskCase]:
    json_path = directory / "cases.json"
    jsonl_path = directory / "cases.jsonl"
    if json_path.exists() and jsonl_path.exists():
        raise TaskSetError(
            f"task set {directory} has both cases.json and cases.jsonl"
        )
    if json_path.exists():
        return _cases_from_json(json_path)
    if jsonl_path.exists():
        return _cases_from_jsonl(jsonl_path)
    raise TaskSetError(
        f"task set {directory} needs cases.json or cases.jsonl"
    )


def _cases_from_json(path: Path) -> list[TaskCase]:
    try:
        payload: Any = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise TaskSetError(f"cannot read {path}: {exc}") from exc
    entries = payload.get("cases") if isinstance(payload, dict) else payload
    if not isinstance(entries, list):
        raise TaskSetError(f'{path} must be a list or contain a "cases" list')
    return [_case(entry, path) for entry in entries]


def _cases_from_jsonl(path: Path) -> list[TaskCase]:
    cases: list[TaskCase] = []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise TaskSetError(f"cannot read {path}: {exc}") from exc
    for number, line in enumerate(lines, start=1):
        if not line.strip():
            continue
        try:
            entry: Any = json.loads(line)
        except json.JSONDecodeError as exc:
            raise TaskSetError(f"{path}:{number} is not JSON: {exc}") from exc
        cases.append(_case(entry, path, number))
    return cases


def _case(entry: Any, path: Path, line: int | None = None) -> TaskCase:
    location = f"{path}:{line}" if line is not None else str(path)
    if not isinstance(entry, dict):
        raise TaskSetError(f"{location} must contain an object per case")
    try:
        return TaskCase.model_validate(entry)
    except ValidationError as exc:
        raise TaskSetError(f"{location} is invalid: {exc}") from exc
