"""Candidate, approval, and release transitions for versioned assets."""

from __future__ import annotations

from enum import StrEnum
from typing import Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from skill_lifecycle.domain.errors import (
    DecisionMismatchError,
    PromotionError,
    RollbackError,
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


class RollbackEvent(BaseModel):
    """Audit record written when a release pointer moves to an older version."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    from_version: SemVer
    to_version: SemVer
    reviewer: str = Field(min_length=1)
    reason: str | None = None
    rolled_back_at: AwareDatetime


class ReleaseState(BaseModel):
    """The released pointer plus history, rejections, and rollbacks."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    asset_kind: AssetKind
    asset_name: SkillName
    current: ReleaseRevision | None = None
    history: tuple[ReleaseRevision, ...] = ()
    rejections: tuple[PromotionRejection, ...] = ()
    rollbacks: tuple[RollbackEvent, ...] = ()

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
            if self.rollbacks:
                raise ValueError("rollbacks require a released revision")
        else:
            if (
                self.current.asset_kind is not self.asset_kind
                or self.current.asset_name != self.asset_name
            ):
                raise ValueError("current release belongs to a different asset")
            if not any(release == self.current for release in self.history):
                raise ValueError("current release must be one of the history entries")
        for event in self.rollbacks:
            if event.from_version not in seen or event.to_version not in seen:
                raise ValueError("rollback events must reference released versions")
            if event.from_version == event.to_version:
                raise ValueError("rollback event must change the current version")
        timestamps = [event.rolled_back_at for event in self.rollbacks]
        if timestamps != sorted(timestamps):
            raise ValueError("rollbacks must be ordered by time")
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

    history_versions = {release.version for release in state.history}
    if candidate.version in history_versions:
        raise StaleCandidateError(
            f"version {candidate.version!r} is already in the release history"
        )
    if state.history and version_key(candidate.version) <= max(
        version_key(release.version) for release in state.history
    ):
        raise StaleCandidateError(
            f"candidate version {candidate.version} must be greater than every "
            "released version"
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
        rollbacks=state.rollbacks,
    )
    return PromotionResult(state=promoted_state, status=PromotionStatus.PROMOTED)


def rollback(
    state: ReleaseState,
    target_version: SemVer,
    *,
    reviewer: str,
    at: AwareDatetime,
    reason: str | None = None,
) -> ReleaseState:
    """Move the released pointer to an existing, older history entry.

    History and content are unchanged; the move is recorded as a rollback
    event so a later promotion still has to exceed every released version.
    """
    current = state.current
    if current is None:
        raise RollbackError(
            f"{state.asset_kind.value}/{state.asset_name} has no release to roll back"
        )
    if target_version == current.version:
        raise RollbackError(f"{target_version!r} is already the current release")
    target = next(
        (release for release in state.history if release.version == target_version),
        None,
    )
    if target is None:
        raise RollbackError(
            f"version {target_version!r} is not in the release history"
        )
    event = RollbackEvent(
        from_version=current.version,
        to_version=target_version,
        reviewer=reviewer,
        reason=reason,
        rolled_back_at=at,
    )
    return ReleaseState(
        asset_kind=state.asset_kind,
        asset_name=state.asset_name,
        current=target,
        history=state.history,
        rejections=state.rejections,
        rollbacks=(*state.rollbacks, event),
    )
