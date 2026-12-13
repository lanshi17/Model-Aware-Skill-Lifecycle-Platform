"""Merge and split operations with their provenance record."""

from __future__ import annotations

from enum import StrEnum
from typing import Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from skill_lifecycle.domain.types import SemVer, SkillName


class OperationKind(StrEnum):
    """Distinct asset operations; only compose keeps the component skills."""

    DEDUPLICATE = "deduplicate"
    CONSOLIDATE = "consolidate"
    COMPOSE = "compose"


def _unique_non_blank(values: tuple[str, ...], label: str) -> tuple[str, ...]:
    if any(not value.strip() for value in values):
        raise ValueError(f"{label} must not contain blank entries")
    if len(set(values)) != len(values):
        raise ValueError(f"{label} must be unique")
    return values


class Provenance(BaseModel):
    """Everything needed to audit and roll back a merged asset."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    operation: OperationKind
    source_skills: tuple[SkillName, ...] = Field(min_length=2)
    result_name: SkillName
    task_sets: tuple[str, ...] = Field(min_length=1)
    rollback_version: SemVer
    dependencies: tuple[SkillName, ...] = ()
    components_retained: bool

    @model_validator(mode="after")
    def _rules(self) -> Self:
        if len(set(self.source_skills)) != len(self.source_skills):
            raise ValueError("source_skills must be unique")
        if len(set(self.task_sets)) != len(self.task_sets):
            raise ValueError("task_sets must be unique")
        if self.components_retained != (self.operation is OperationKind.COMPOSE):
            raise ValueError("only compose retains the component skills")
        return self


class MergePlan(BaseModel):
    """A validated proposal for deduplicating, consolidating, or composing."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    operation: OperationKind
    sources: tuple[SkillName, ...] = Field(min_length=2)
    result_name: SkillName
    task_sets: tuple[str, ...] = Field(min_length=1)
    rollback_version: SemVer
    dependencies: tuple[SkillName, ...] = ()
    notes: str | None = None

    @field_validator("task_sets")
    @classmethod
    def _task_sets_valid(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        return _unique_non_blank(value, "task_sets")

    @model_validator(mode="after")
    def _rules(self) -> Self:
        if len(set(self.sources)) != len(self.sources):
            raise ValueError("sources must be unique")
        result_is_source = self.result_name in self.sources
        if self.operation is OperationKind.DEDUPLICATE and not result_is_source:
            raise ValueError(
                "deduplicate keeps one source, so result_name must be a source"
            )
        if self.operation is not OperationKind.DEDUPLICATE and result_is_source:
            raise ValueError(
                f"{self.operation.value} creates a new skill, "
                "so result_name must differ from every source"
            )
        if self.result_name in self.dependencies:
            raise ValueError("a merged skill cannot depend on itself")
        if len(set(self.dependencies)) != len(self.dependencies):
            raise ValueError("dependencies must be unique")
        return self

    @property
    def retains_components(self) -> bool:
        return self.operation is OperationKind.COMPOSE

    def provenance(self) -> Provenance:
        return Provenance(
            operation=self.operation,
            source_skills=self.sources,
            result_name=self.result_name,
            task_sets=self.task_sets,
            rollback_version=self.rollback_version,
            dependencies=self.dependencies,
            components_retained=self.retains_components,
        )
