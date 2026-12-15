"""Workflow bundle layout and serialization."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from skill_lifecycle.domain.workflow import WorkflowDefinition, WorkflowStep
from skill_lifecycle.spec.workflow import (
    WorkflowBundleError,
    load_workflow_path,
    parse_workflow_bundle,
    workflow_files,
)


def _definition(
    name: str = "review-pipeline",
    description: str = "Grade evidence.",
    prompt: str = "Grade evidence.",
) -> WorkflowDefinition:
    return WorkflowDefinition(
        name=name,
        description=description,
        steps=(WorkflowStep(step_id="grade", prompt=prompt),),
    )


def test_workflow_files_round_trip() -> None:
    definition = _definition()

    files = workflow_files(definition)

    assert set(files) == {"workflows/review-pipeline/workflow.json"}
    parsed = parse_workflow_bundle(files)
    assert parsed == definition


def test_load_workflow_path_accepts_file_and_directory(tmp_path: Path) -> None:
    workflow = tmp_path / "workflow.json"
    workflow.write_text(_definition().model_dump_json(), encoding="utf-8")

    from_file = load_workflow_path(workflow)
    from_dir = load_workflow_path(tmp_path)

    assert from_file == from_dir
    assert parse_workflow_bundle(from_file).description == "Grade evidence."


def test_load_workflow_path_reports_missing_file(tmp_path: Path) -> None:
    with pytest.raises(WorkflowBundleError, match="does not exist"):
        load_workflow_path(tmp_path / "missing.json")


def test_name_must_match_directory() -> None:
    files = workflow_files(_definition())
    path = next(iter(files))
    payload = json.loads(files[path])
    payload["name"] = "other-pipeline"
    files[path] = json.dumps(payload)

    with pytest.raises(WorkflowBundleError, match="must match directory"):
        parse_workflow_bundle(files)


def test_multiple_workflow_roots_are_rejected() -> None:
    files = workflow_files(_definition())
    other = workflow_files(_definition(name="second-pipeline"))
    files.update(other)

    with pytest.raises(WorkflowBundleError, match="exactly one workflow"):
        parse_workflow_bundle(files)


def test_non_workflow_path_is_rejected() -> None:
    with pytest.raises(WorkflowBundleError, match="outside"):
        parse_workflow_bundle({"skills/medical-literature/SKILL.md": "body"})


def test_missing_workflow_json_is_rejected() -> None:
    with pytest.raises(WorkflowBundleError, match="expected workflows"):
        parse_workflow_bundle({"workflows/review-pipeline/README.md": "docs"})


def test_invalid_json_and_schema_are_rejected() -> None:
    path = "workflows/review-pipeline/workflow.json"
    with pytest.raises(WorkflowBundleError, match="not valid JSON"):
        parse_workflow_bundle({path: "{"})
    with pytest.raises(WorkflowBundleError, match="invalid"):
        parse_workflow_bundle({path: '{"name": "review-pipeline"}'})
    with pytest.raises(WorkflowBundleError, match="not valid UTF-8"):
        parse_workflow_bundle({path: b"\xff"})
