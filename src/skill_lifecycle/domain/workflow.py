"""Workflow assets: an ordered, acyclic graph of prompt steps."""

from __future__ import annotations

from typing import Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from skill_lifecycle.domain.skill import Applicability
from skill_lifecycle.domain.types import SkillName, StepId


class WorkflowStep(BaseModel):
    """One prompt step referencing skills and prerequisite steps."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    step_id: StepId
    prompt: str = Field(min_length=1)
    skills: tuple[SkillName, ...] = ()
    depends_on: tuple[StepId, ...] = ()

    @field_validator("prompt")
    @classmethod
    def _prompt_not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("prompt must not be blank")
        return value

    @field_validator("skills", "depends_on")
    @classmethod
    def _unique_entries(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if len(set(value)) != len(value):
            raise ValueError("entries must be unique")
        return value


class WorkflowDefinition(BaseModel):
    """A versioned workflow; its steps must form a valid DAG."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: SkillName
    description: str = Field(default="", max_length=1024)
    steps: tuple[WorkflowStep, ...] = Field(min_length=1)
    applicability: Applicability = Field(default_factory=Applicability)

    @field_validator("description")
    @classmethod
    def _description_not_blank(cls, value: str) -> str:
        if value and not value.strip():
            raise ValueError("description must not be blank when provided")
        return value

    @model_validator(mode="after")
    def _graph_rules(self) -> Self:
        step_ids = [step.step_id for step in self.steps]
        known = _validate_step_ids(step_ids)
        _validate_step_dependencies(self.steps, known)
        self._assert_acyclic()
        return self

    def _assert_acyclic(self) -> None:
        indegree, dependents = _dependency_graph(self.steps)
        if _topological_visit_count(indegree, dependents) != len(indegree):
            raise ValueError("workflow steps must form an acyclic graph")


def _validate_step_ids(step_ids: list[StepId]) -> set[StepId]:
    if len(set(step_ids)) != len(step_ids):
        raise ValueError("step ids must be unique")
    return set(step_ids)


def _validate_step_dependency(
    step: WorkflowStep,
    dependency: StepId,
    known: set[StepId],
) -> None:
    if dependency == step.step_id:
        raise ValueError(f"step {step.step_id!r} cannot depend on itself")
    if dependency not in known:
        raise ValueError(
            f"step {step.step_id!r} depends on unknown step {dependency!r}"
        )


def _validate_step_dependencies(
    steps: tuple[WorkflowStep, ...],
    known: set[StepId],
) -> None:
    for step in steps:
        for dependency in step.depends_on:
            _validate_step_dependency(step, dependency, known)


def _dependency_graph(
    steps: tuple[WorkflowStep, ...],
) -> tuple[dict[str, int], dict[str, list[str]]]:
    indegree = {step.step_id: 0 for step in steps}
    dependents: dict[str, list[str]] = {step.step_id: [] for step in steps}
    for step in steps:
        for dependency in step.depends_on:
            indegree[step.step_id] += 1
            dependents[dependency].append(step.step_id)
    return indegree, dependents


def _topological_visit_count(
    indegree: dict[str, int], dependents: dict[str, list[str]]
) -> int:
    ready = [step_id for step_id, degree in indegree.items() if degree == 0]
    visited = 0
    while ready:
        current = ready.pop()
        visited += 1
        for dependent in dependents[current]:
            indegree[dependent] -= 1
            if indegree[dependent] == 0:
                ready.append(dependent)
    return visited
