"""Metadata records for registered assets; content lives in the content store."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from skill_lifecycle.domain.operation import Provenance
from skill_lifecycle.domain.revision import (
    AssetKind,
    CandidateRevision,
    ReleaseState,
)
from skill_lifecycle.domain.types import SkillName


class SkillRecord(BaseModel):
    """Registry row for one skill: summary metadata, release, candidates."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: SkillName
    description: str = Field(min_length=1, max_length=1024)
    license: str | None = None
    compatibility: str | None = None
    metadata: Mapping[str, str] = Field(default_factory=dict)
    dependencies: tuple[SkillName, ...] = ()
    provenance: Provenance | None = None
    release: ReleaseState
    candidates: tuple[CandidateRevision, ...] = ()
    created_at: AwareDatetime
    updated_at: AwareDatetime

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        _check_release(self.release, AssetKind.SKILL, self.name)
        _check_candidates(self.release, self.candidates, AssetKind.SKILL, self.name)
        if self.updated_at < self.created_at:
            raise ValueError("updated_at must not precede created_at")
        return self


class WorkflowRecord(BaseModel):
    """Registry row for one workflow: summary metadata, release, candidates."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: SkillName
    description: str = ""
    release: ReleaseState
    candidates: tuple[CandidateRevision, ...] = ()
    created_at: AwareDatetime
    updated_at: AwareDatetime

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        _check_release(self.release, AssetKind.WORKFLOW, self.name)
        _check_candidates(self.release, self.candidates, AssetKind.WORKFLOW, self.name)
        if self.updated_at < self.created_at:
            raise ValueError("updated_at must not precede created_at")
        return self


def _check_release(release: ReleaseState, kind: AssetKind, name: str) -> None:
    if release.asset_kind is not kind or release.asset_name != name:
        raise ValueError(
            f"release state must belong to {kind.value}/{name}"
        )


def _check_candidates(
    release: ReleaseState,
    candidates: tuple[CandidateRevision, ...],
    kind: AssetKind,
    name: str,
) -> None:
    released = {revision.version for revision in release.history}
    seen: set[str] = set()
    for candidate in candidates:
        if candidate.asset_kind is not kind or candidate.asset_name != name:
            raise ValueError(f"candidates must belong to {kind.value}/{name}")
        if candidate.version in seen:
            raise ValueError(f"duplicate candidate version {candidate.version!r}")
        if candidate.version in released:
            raise ValueError(
                f"candidate version {candidate.version!r} is already released"
            )
        seen.add(candidate.version)
