"""Persistent experiment records managed by the Evolution Orchestrator."""

from __future__ import annotations

import json
from collections.abc import Mapping
from enum import StrEnum
from typing import Any, Self

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

from skill_registry.agentopt.models import AgentOptComponent
from skill_registry.domain.revision import AssetKind
from skill_registry.domain.types import SemVer, SkillName


class ExperimentStatus(StrEnum):
    """Lifecycle status of one Evolution Orchestrator experiment."""

    PENDING = "pending"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    APPROVED = "approved"
    REJECTED = "rejected"


class EvolutionExperiment(BaseModel):
    """One experiment that invokes an AgentOpt component and tracks its outcome."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    experiment_id: str = Field(min_length=1)
    component: AgentOptComponent
    status: ExperimentStatus
    asset_kind: AssetKind | None = None
    asset_name: SkillName | None = None
    base_version: SemVer | None = None
    candidate_version: SemVer | None = None
    summary: str = Field(min_length=1)
    details: Mapping[str, Any] = Field(default_factory=dict)
    created_at: AwareDatetime
    updated_at: AwareDatetime
    reviewer: str | None = None
    decided_at: AwareDatetime | None = None
    rationale: str | None = None

    @field_validator("experiment_id", "summary")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("value must not be blank")
        return value

    @field_validator("reviewer", "rationale")
    @classmethod
    def _optional_not_blank(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("value must not be blank when provided")
        return value

    @field_validator("details")
    @classmethod
    def _details_are_json(
        cls, value: Mapping[str, Any]
    ) -> Mapping[str, Any]:
        try:
            json.dumps(value, sort_keys=True, allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"details must be JSON-serializable: {exc}") from exc
        return value

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        if self.updated_at < self.created_at:
            raise ValueError("updated_at must not precede created_at")
        if (self.asset_kind is None) != (self.asset_name is None):
            raise ValueError("asset_kind and asset_name must be provided together")
        if self.candidate_version is not None and self.asset_name is None:
            raise ValueError("candidate_version requires an asset")
        if self.status in {
            ExperimentStatus.PENDING,
            ExperimentStatus.APPROVED,
            ExperimentStatus.REJECTED,
        } and (
            self.asset_kind is None
            or self.asset_name is None
            or self.candidate_version is None
        ):
            raise ValueError("candidate experiment states require an asset candidate")
        if self.status in {
            ExperimentStatus.APPROVED,
            ExperimentStatus.REJECTED,
        }:
            if self.reviewer is None or self.decided_at is None:
                raise ValueError("decided experiments require reviewer and decided_at")
        elif self.reviewer is not None or self.decided_at is not None:
            raise ValueError("only decided experiments carry reviewer and decided_at")
        return self
