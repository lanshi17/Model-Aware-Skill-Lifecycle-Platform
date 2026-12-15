"""Data contracts exchanged with external skill and workflow optimizers."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from skill_lifecycle.domain.model import ModelProfile
from skill_lifecycle.domain.revision import AssetKind
from skill_lifecycle.domain.types import SemVer, SkillName
from skill_lifecycle.execution.models import TaskSet
from skill_lifecycle.usage import SkillUsageStats


def _check_text_files(value: Mapping[str, str], label: str) -> None:
    for path in value:
        if not path.strip():
            raise ValueError(f"{label} paths must not be blank")


class OptimizerRequest(BaseModel):
    """One optimization request sent to an external optimizer adapter."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    asset_kind: AssetKind
    asset_name: SkillName
    base_version: SemVer
    base_files: Mapping[str, str] = Field(min_length=1)
    target_model: ModelProfile | None = None
    task_set: TaskSet | None = None
    usage: SkillUsageStats | None = None
    feedback: Mapping[str, Any] = Field(default_factory=dict)
    metadata: Mapping[str, str] = Field(default_factory=dict)

    @field_validator("base_files")
    @classmethod
    def _valid_files(cls, value: Mapping[str, str]) -> Mapping[str, str]:
        _check_text_files(value, "base_files")
        return value

    @field_validator("feedback")
    @classmethod
    def _feedback_is_json(cls, value: Mapping[str, Any]) -> Mapping[str, Any]:
        try:
            json.dumps(value, sort_keys=True, allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"feedback must be JSON-serializable: {exc}") from exc
        return value


class OptimizationProposal(BaseModel):
    """A complete replacement bundle proposed by an optimizer; never published."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    asset_kind: AssetKind
    asset_name: SkillName
    base_version: SemVer
    proposed_version: SemVer | None = None
    files: Mapping[str, str] = Field(min_length=1)
    rationale: str = Field(min_length=1)
    optimizer_id: str = Field(min_length=1)
    metadata: Mapping[str, str] = Field(default_factory=dict)

    @field_validator("files")
    @classmethod
    def _valid_files(cls, value: Mapping[str, str]) -> Mapping[str, str]:
        _check_text_files(value, "files")
        return value

    @field_validator("rationale", "optimizer_id")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("value must not be blank")
        return value
