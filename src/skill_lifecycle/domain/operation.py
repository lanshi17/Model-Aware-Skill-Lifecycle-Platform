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
    SPLIT = "split"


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
    source_skills: tuple[SkillName, ...] = Field(min_length=1)
    result_name: SkillName
    task_sets: tuple[str, ...] = Field(min_length=1)
    rollback_version: SemVer
    dependencies: tuple[SkillName, ...] = ()
    components_retained: bool
    reviewer: str | None = None

    def _validate_split_sources(self) -> None:
        if len(self.source_skills) != 1:
            raise ValueError("split provenance has exactly one source skill")
        if self.result_name == self.source_skills[0]:
            raise ValueError("a split result must differ from its source")

    def _validate_sources(self) -> None:
        if len(set(self.source_skills)) != len(self.source_skills):
            raise ValueError("source_skills must be unique")
        if self.operation is OperationKind.SPLIT:
            self._validate_split_sources()
            return
        if len(self.source_skills) < 2:
            raise ValueError("merges require at least two source skills")

    @model_validator(mode="after")
    def _rules(self) -> Self:
        if self.reviewer is not None and not self.reviewer.strip():
            raise ValueError("reviewer must not be blank")
        self._validate_sources()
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

    def _validate_result_name(self) -> None:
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

    def _validate_dependencies(self) -> None:
        if self.result_name in self.dependencies:
            raise ValueError("a merged skill cannot depend on itself")
        if len(set(self.dependencies)) != len(self.dependencies):
            raise ValueError("dependencies must be unique")

    @model_validator(mode="after")
    def _rules(self) -> Self:
        if self.operation is OperationKind.SPLIT:
            raise ValueError("splits use SplitPlan, not MergePlan")
        if len(set(self.sources)) != len(self.sources):
            raise ValueError("sources must be unique")
        self._validate_result_name()
        self._validate_dependencies()
        return self

    @property
    def retains_components(self) -> bool:
        return self.operation is OperationKind.COMPOSE

    def provenance(self, *, reviewer: str | None = None) -> Provenance:
        return Provenance(
            operation=self.operation,
            source_skills=self.sources,
            result_name=self.result_name,
            task_sets=self.task_sets,
            rollback_version=self.rollback_version,
            dependencies=self.dependencies,
            components_retained=self.retains_components,
            reviewer=reviewer,
        )


class SplitPlan(BaseModel):
    """A validated proposal to split one skill into several new skills."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    source: SkillName
    results: tuple[SkillName, ...] = Field(min_length=2)
    task_sets: tuple[str, ...] = Field(min_length=1)
    rollback_version: SemVer
    notes: str | None = None

    @field_validator("task_sets")
    @classmethod
    def _task_sets_valid(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        return _unique_non_blank(value, "task_sets")

    @model_validator(mode="after")
    def _rules(self) -> Self:
        if len(set(self.results)) != len(self.results):
            raise ValueError("results must be unique")
        if self.source in self.results:
            raise ValueError("a split result must differ from the source")
        return self

    def provenance_for(
        self, result_name: SkillName, *, reviewer: str | None = None
    ) -> Provenance:
        if result_name not in self.results:
            raise ValueError(f"{result_name!r} is not one of the split results")
        return Provenance(
            operation=OperationKind.SPLIT,
            source_skills=(self.source,),
            result_name=result_name,
            task_sets=self.task_sets,
            rollback_version=self.rollback_version,
            components_retained=False,
            reviewer=reviewer,
        )
