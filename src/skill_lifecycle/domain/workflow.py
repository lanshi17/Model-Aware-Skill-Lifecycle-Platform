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
    steps: tuple[WorkflowStep, ...] = Field(min_length=1)
    applicability: Applicability = Field(default_factory=Applicability)

    @model_validator(mode="after")
    def _graph_rules(self) -> Self:
        step_ids = [step.step_id for step in self.steps]
        if len(set(step_ids)) != len(step_ids):
            raise ValueError("step ids must be unique")
        known = set(step_ids)
        for step in self.steps:
            for dependency in step.depends_on:
                if dependency == step.step_id:
                    raise ValueError(f"step {step.step_id!r} cannot depend on itself")
                if dependency not in known:
                    raise ValueError(
                        f"step {step.step_id!r} depends on unknown step {dependency!r}"
                    )
        self._assert_acyclic()
        return self

    def _assert_acyclic(self) -> None:
        indegree = {step.step_id: 0 for step in self.steps}
        dependents: dict[str, list[str]] = {step.step_id: [] for step in self.steps}
        for step in self.steps:
            for dependency in step.depends_on:
                indegree[step.step_id] += 1
                dependents[dependency].append(step.step_id)

        ready = [step_id for step_id, degree in indegree.items() if degree == 0]
        visited = 0
        while ready:
            current = ready.pop()
            visited += 1
            for dependent in dependents[current]:
                indegree[dependent] -= 1
                if indegree[dependent] == 0:
                    ready.append(dependent)
        if visited != len(indegree):
            raise ValueError("workflow steps must form an acyclic graph")
