"""Metadata records for registered assets; content lives in the content store."""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum
from typing import Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from skill_registry.domain.operation import Provenance
from skill_registry.domain.revision import (
    AssetKind,
    CandidateRevision,
    ReleaseState,
)
from skill_registry.domain.types import SkillName


class RecordStatus(StrEnum):
    """Whether a skill is still maintained as an asset of its own."""

    ACTIVE = "active"
    RETIRED = "retired"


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
    provenance_history: tuple[Provenance, ...] = ()
    status: RecordStatus = RecordStatus.ACTIVE
    superseded_by: SkillName | None = None
    retired_at: AwareDatetime | None = None
    release: ReleaseState
    candidates: tuple[CandidateRevision, ...] = ()
    created_at: AwareDatetime
    updated_at: AwareDatetime

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        _check_release(self.release, AssetKind.SKILL, self.name)
        _check_candidates(self.release, self.candidates, AssetKind.SKILL, self.name)
        _check_status(
            self.status, self.superseded_by, self.retired_at, self.name
        )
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


class PromptRecord(BaseModel):
    """Registry row for one prompt asset: release and pending candidates."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: SkillName
    release: ReleaseState
    candidates: tuple[CandidateRevision, ...] = ()
    created_at: AwareDatetime
    updated_at: AwareDatetime

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        _check_release(self.release, AssetKind.PROMPT, self.name)
        _check_candidates(self.release, self.candidates, AssetKind.PROMPT, self.name)
        if self.updated_at < self.created_at:
            raise ValueError("updated_at must not precede created_at")
        return self


def _validate_retirement(
    superseded_by: SkillName | None,
    retired_at: AwareDatetime | None,
    name: str,
) -> None:
    if superseded_by is not None and superseded_by == name:
        raise ValueError("a skill cannot supersede itself")
    if retired_at is None:
        raise ValueError("a retired skill must record when it was retired")


def _validate_active_status(
    superseded_by: SkillName | None,
    retired_at: AwareDatetime | None,
) -> None:
    if superseded_by is not None or retired_at is not None:
        raise ValueError("only retired skills carry superseded_by and retired_at")


def _check_status(
    status: RecordStatus,
    superseded_by: SkillName | None,
    retired_at: AwareDatetime | None,
    name: str,
) -> None:
    if status is RecordStatus.RETIRED:
        _validate_retirement(superseded_by, retired_at, name)
        return
    _validate_active_status(superseded_by, retired_at)


def _check_release(release: ReleaseState, kind: AssetKind, name: str) -> None:
    if release.asset_kind is not kind or release.asset_name != name:
        raise ValueError(
            f"release state must belong to {kind.value}/{name}"
        )


def _check_candidate_identity(
    candidate: CandidateRevision,
    kind: AssetKind,
    name: str,
) -> None:
    if candidate.asset_kind is not kind or candidate.asset_name != name:
        raise ValueError(f"candidates must belong to {kind.value}/{name}")


def _check_candidate_version(
    candidate: CandidateRevision,
    seen: set[str],
    released: set[str],
) -> None:
    if candidate.version in seen:
        raise ValueError(f"duplicate candidate version {candidate.version!r}")
    if candidate.version in released:
        raise ValueError(
            f"candidate version {candidate.version!r} is already released"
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
        _check_candidate_identity(candidate, kind, name)
        _check_candidate_version(candidate, seen, released)
        seen.add(candidate.version)
