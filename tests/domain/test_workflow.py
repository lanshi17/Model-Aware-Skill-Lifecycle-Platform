"""Workflow definitions form a validated dependency graph."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from skill_lifecycle.domain.workflow import WorkflowDefinition, WorkflowStep


def _workflow(*steps: WorkflowStep) -> WorkflowDefinition:
    return WorkflowDefinition(name="review-pipeline", steps=steps)


def test_valid_graph_accepts_dependencies() -> None:
    workflow = _workflow(
        WorkflowStep(step_id="fetch", prompt="Fetch sources."),
        WorkflowStep(step_id="grade", prompt="Grade evidence.", depends_on=("fetch",)),
    )
    assert [step.step_id for step in workflow.steps] == ["fetch", "grade"]


def test_unknown_dependency_is_rejected() -> None:
    with pytest.raises(ValidationError):
        _workflow(WorkflowStep(step_id="grade", prompt="Grade.", depends_on=("fetch",)))


def test_cycle_is_rejected() -> None:
    with pytest.raises(ValidationError):
        _workflow(
            WorkflowStep(step_id="first", prompt="First.", depends_on=("second",)),
            WorkflowStep(step_id="second", prompt="Second.", depends_on=("first",)),
        )


def test_duplicate_step_ids_are_rejected() -> None:
    with pytest.raises(ValidationError):
        _workflow(
            WorkflowStep(step_id="fetch", prompt="Fetch."),
            WorkflowStep(step_id="fetch", prompt="Fetch again."),
        )


def test_self_dependency_is_rejected() -> None:
    with pytest.raises(ValidationError):
        _workflow(WorkflowStep(step_id="fetch", prompt="Fetch.", depends_on=("fetch",)))


def test_blank_prompt_is_rejected() -> None:
    with pytest.raises(ValidationError):
        WorkflowStep(step_id="fetch", prompt="   ")
