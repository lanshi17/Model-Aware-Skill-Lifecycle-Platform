"""Skill content: a shared core plus model-specific adapters."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from skill_lifecycle.domain.types import AdapterKey, SkillName


def _require_text(value: str, label: str) -> str:
    if not value.strip():
        raise ValueError(f"{label} must not be blank")
    return value


class Applicability(BaseModel):
    """Where a skill or workflow is meant to apply."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    task_types: frozenset[str] = Field(default_factory=frozenset)
    domains: frozenset[str] = Field(default_factory=frozenset)
    notes: str | None = None

    @field_validator("task_types", "domains")
    @classmethod
    def _no_blank_entries(cls, value: frozenset[str]) -> frozenset[str]:
        if any(not entry.strip() for entry in value):
            raise ValueError("applicability entries must not be blank")
        return value


class SkillCore(BaseModel):
    """Model-agnostic rules shared by every resolved variant of a skill."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    instructions: str = Field(min_length=1)
    references: tuple[str, ...] = ()
    scripts: tuple[str, ...] = ()
    applicability: Applicability = Field(default_factory=Applicability)

    @field_validator("instructions")
    @classmethod
    def _instructions_not_blank(cls, value: str) -> str:
        return _require_text(value, "instructions")

    @field_validator("references", "scripts")
    @classmethod
    def _unique_non_blank(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if len(set(value)) != len(value):
            raise ValueError("entries must be unique")
        if any(not entry.strip() for entry in value):
            raise ValueError("entries must not be blank")
        return value


class ModelAdapter(BaseModel):
    """Model-specific overlay applied on top of the skill core."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    adapter_key: AdapterKey
    targets: tuple[str, ...] = ()
    instructions: str = Field(min_length=1)

    @field_validator("instructions")
    @classmethod
    def _instructions_not_blank(cls, value: str) -> str:
        return _require_text(value, "adapter instructions")

    @field_validator("targets")
    @classmethod
    def _unique_targets(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if len(set(value)) != len(value):
            raise ValueError("targets must be unique")
        return value


class SkillDefinition(BaseModel):
    """One skill directory: core content, adapters, and declared dependencies."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: SkillName
    core: SkillCore
    adapters: Mapping[AdapterKey, ModelAdapter] = Field(default_factory=dict)
    dependencies: tuple[SkillName, ...] = ()

    @field_validator("adapters")
    @classmethod
    def _adapter_keys_match(
        cls, value: Mapping[AdapterKey, ModelAdapter]
    ) -> Mapping[AdapterKey, ModelAdapter]:
        for key, adapter in value.items():
            if key != adapter.adapter_key:
                raise ValueError(
                    f"adapter mapping key {key!r} does not match "
                    f"adapter_key {adapter.adapter_key!r}"
                )
        return dict(value)

    @model_validator(mode="after")
    def _dependency_rules(self) -> Self:
        if self.name in self.dependencies:
            raise ValueError("a skill cannot depend on itself")
        if len(set(self.dependencies)) != len(self.dependencies):
            raise ValueError("dependencies must be unique")
        return self
