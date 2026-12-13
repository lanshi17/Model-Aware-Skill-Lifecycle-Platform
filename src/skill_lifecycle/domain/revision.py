"""Candidate, approval, and release transitions for versioned assets."""

from __future__ import annotations

from enum import StrEnum
from typing import Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from skill_lifecycle.domain.errors import (
    DecisionMismatchError,
    PromotionError,
    StaleCandidateError,
)
from skill_lifecycle.domain.types import ContentRef, SemVer, SkillName, version_key


class AssetKind(StrEnum):
    """The independently versioned asset types owned by the management plane."""

    SKILL = "skill"
    WORKFLOW = "workflow"

    @property
    def directory(self) -> str:
        return "skills" if self is AssetKind.SKILL else "workflows"


class RevisionOrigin(StrEnum):
    """Who proposed a candidate revision."""

    HUMAN = "human"
    OPTIMIZER = "optimizer"


class ValidationOutcome(StrEnum):
    """Result of one independent gate on a candidate."""

    PASSED = "passed"
    FAILED = "failed"


def _validate_asset_path(kind: AssetKind, name: str, content_ref: ContentRef) -> None:
    expected = f"{kind.directory}/{name}"
    path = content_ref.path
    if path != expected and not path.startswith(f"{expected}/"):
        raise ValueError(f"content path {path!r} must live under {expected!r}")


class CandidateRevision(BaseModel):
    """A proposed revision; executions cannot see it until it is promoted."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    asset_kind: AssetKind
    asset_name: SkillName
    version: SemVer
    parent_version: SemVer | None = None
    content_ref: ContentRef
    origin: RevisionOrigin = RevisionOrigin.HUMAN
    proposed_by: str = Field(min_length=1)
    created_at: AwareDatetime

    @model_validator(mode="after")
    def _rules(self) -> Self:
        _validate_asset_path(self.asset_kind, self.asset_name, self.content_ref)
        if self.parent_version is not None and version_key(
            self.parent_version
        ) >= version_key(self.version):
            raise ValueError("candidate version must be newer than parent_version")
        return self


class ReleaseRevision(BaseModel):
    """A published revision that executions are resolved against."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    asset_kind: AssetKind
    asset_name: SkillName
    version: SemVer
    parent_version: SemVer | None = None
    content_ref: ContentRef
    reviewer: str = Field(min_length=1)
    promoted_at: AwareDatetime
    rationale: str | None = None

    @model_validator(mode="after")
    def _path_belongs_to_asset(self) -> Self:
        _validate_asset_path(self.asset_kind, self.asset_name, self.content_ref)
        return self


class ApprovalDecision(BaseModel):
    """Independent replay and approval verdicts for one candidate."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    asset_kind: AssetKind
    asset_name: SkillName
    version: SemVer
    replay: ValidationOutcome
    approval: ValidationOutcome
    reviewer: str = Field(min_length=1)
    decided_at: AwareDatetime
    rationale: str | None = None

    @property
    def granted(self) -> bool:
        return (
            self.replay is ValidationOutcome.PASSED
            and self.approval is ValidationOutcome.PASSED
        )


class PromotionRejection(BaseModel):
    """Audit record written when a candidate fails a gate."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    version: SemVer
    reason: str = Field(min_length=1)
    reviewer: str = Field(min_length=1)
    decided_at: AwareDatetime


class ReleaseState(BaseModel):
    """The released pointer plus history and rejections for one asset."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    asset_kind: AssetKind
    asset_name: SkillName
    current: ReleaseRevision | None = None
    history: tuple[ReleaseRevision, ...] = ()
    rejections: tuple[PromotionRejection, ...] = ()

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        seen: set[str] = set()
        previous: ReleaseRevision | None = None
        for release in self.history:
            if (
                release.asset_kind is not self.asset_kind
                or release.asset_name != self.asset_name
            ):
                raise ValueError("history contains a release for a different asset")
            if release.version in seen:
                raise ValueError(f"duplicate release version {release.version!r} in history")
            if previous is not None and version_key(release.version) <= version_key(
                previous.version
            ):
                raise ValueError("history must be ordered by increasing version")
            seen.add(release.version)
            previous = release

        if self.current is None:
            if self.history:
                raise ValueError("history must be empty when no revision is released")
        else:
            if (
                self.current.asset_kind is not self.asset_kind
                or self.current.asset_name != self.asset_name
            ):
                raise ValueError("current release belongs to a different asset")
            if not self.history or self.history[-1].version != self.current.version:
                raise ValueError("current release must be the last history entry")
        return self


class PromotionStatus(StrEnum):
    PROMOTED = "promoted"
    REJECTED = "rejected"


class PromotionResult(BaseModel):
    """Outcome of attempting to promote one candidate."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    state: ReleaseState
    status: PromotionStatus
    reason: str | None = None


def promote(
    state: ReleaseState,
    candidate: CandidateRevision,
    decision: ApprovalDecision,
) -> PromotionResult:
    """Advance the released pointer only for an approved, fresh candidate.

    A failed replay or approval returns the original pointer unchanged and
    appends a rejection record. Stale candidates raise instead of silently
    overwriting a newer release.
    """
    if (
        candidate.asset_kind is not state.asset_kind
        or candidate.asset_name != state.asset_name
    ):
        raise PromotionError(
            f"candidate {candidate.asset_kind.value}/{candidate.asset_name} does not "
            f"belong to release state {state.asset_kind.value}/{state.asset_name}"
        )

    if (
        decision.asset_kind is not candidate.asset_kind
        or decision.asset_name != candidate.asset_name
        or decision.version != candidate.version
    ):
        raise DecisionMismatchError(
            f"decision approves {decision.asset_kind.value}/{decision.asset_name}"
            f"@{decision.version}, not {candidate.asset_kind.value}/"
            f"{candidate.asset_name}@{candidate.version}"
        )

    if not decision.granted:
        failed = [
            label
            for label, outcome in (("replay", decision.replay), ("approval", decision.approval))
            if outcome is ValidationOutcome.FAILED
        ]
        reason = " and ".join(failed) + " failed"
        rejected_state = ReleaseState(
            asset_kind=state.asset_kind,
            asset_name=state.asset_name,
            current=state.current,
            history=state.history,
            rejections=(
                *state.rejections,
                PromotionRejection(
                    version=candidate.version,
                    reason=reason,
                    reviewer=decision.reviewer,
                    decided_at=decision.decided_at,
                ),
            ),
        )
        return PromotionResult(
            state=rejected_state,
            status=PromotionStatus.REJECTED,
            reason=reason,
        )

    current = state.current
    expected_parent = current.version if current is not None else None
    if candidate.parent_version != expected_parent:
        raise StaleCandidateError(
            f"candidate parent {candidate.parent_version!r} does not match "
            f"released version {expected_parent!r}"
        )

    release = ReleaseRevision(
        asset_kind=candidate.asset_kind,
        asset_name=candidate.asset_name,
        version=candidate.version,
        parent_version=candidate.parent_version,
        content_ref=candidate.content_ref,
        reviewer=decision.reviewer,
        promoted_at=decision.decided_at,
        rationale=decision.rationale,
    )
    promoted_state = ReleaseState(
        asset_kind=state.asset_kind,
        asset_name=state.asset_name,
        current=release,
        history=(*state.history, release),
        rejections=state.rejections,
    )
    return PromotionResult(state=promoted_state, status=PromotionStatus.PROMOTED)
