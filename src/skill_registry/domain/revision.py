"""Candidate, approval, and release transitions for versioned assets."""

from __future__ import annotations

from collections.abc import Iterable
from enum import StrEnum
from typing import Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from skill_registry.domain.errors import (
    DecisionMismatchError,
    PromotionError,
    RollbackError,
    StaleCandidateError,
)
from skill_registry.domain.types import ContentRef, SemVer, SkillName, version_key


class AssetKind(StrEnum):
    """The independently versioned asset types owned by the management plane."""

    SKILL = "skill"
    WORKFLOW = "workflow"
    PROMPT = "prompt"

    @property
    def directory(self) -> str:
        if self is AssetKind.SKILL:
            return "skills"
        if self is AssetKind.WORKFLOW:
            return "workflows"
        return "prompts"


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
        seen = _validate_release_history(
            self.history, self.asset_kind, self.asset_name
        )
        _validate_release_current(
            self.current,
            history=self.history,
            rollbacks=self.rollbacks,
            asset_kind=self.asset_kind,
            asset_name=self.asset_name,
        )
        _validate_rollbacks(self.rollbacks, seen)
        return self


def _validate_history_asset(
    release: ReleaseRevision,
    *,
    asset_kind: AssetKind,
    asset_name: SkillName,
) -> None:
    if release.asset_kind is not asset_kind or release.asset_name != asset_name:
        raise ValueError("history contains a release for a different asset")


def _validate_history_order(
    previous: ReleaseRevision | None,
    release: ReleaseRevision,
) -> None:
    if previous is not None and version_key(release.version) <= version_key(
        previous.version
    ):
        raise ValueError("history must be ordered by increasing version")


def _validate_release_history(
    history: tuple[ReleaseRevision, ...],
    asset_kind: AssetKind,
    asset_name: SkillName,
) -> set[str]:
    seen: set[str] = set()
    previous: ReleaseRevision | None = None
    for release in history:
        _validate_history_asset(
            release,
            asset_kind=asset_kind,
            asset_name=asset_name,
        )
        if release.version in seen:
            raise ValueError(f"duplicate release version {release.version!r} in history")
        _validate_history_order(previous, release)
        seen.add(release.version)
        previous = release
    return seen


def _validate_no_current_release(
    history: tuple[ReleaseRevision, ...],
    rollbacks: tuple[RollbackEvent, ...],
) -> None:
    if history:
        raise ValueError("history must be empty when no revision is released")
    if rollbacks:
        raise ValueError("rollbacks require a released revision")


def _validate_current_release(
    current: ReleaseRevision,
    *,
    history: tuple[ReleaseRevision, ...],
    asset_kind: AssetKind,
    asset_name: SkillName,
) -> None:
    if (
        current.asset_kind is not asset_kind
        or current.asset_name != asset_name
    ):
        raise ValueError("current release belongs to a different asset")
    if not any(release == current for release in history):
        raise ValueError("current release must be one of the history entries")


def _validate_release_current(
    current: ReleaseRevision | None,
    *,
    history: tuple[ReleaseRevision, ...],
    rollbacks: tuple[RollbackEvent, ...],
    asset_kind: AssetKind,
    asset_name: SkillName,
) -> None:
    if current is None:
        _validate_no_current_release(history, rollbacks)
        return
    _validate_current_release(
        current,
        history=history,
        asset_kind=asset_kind,
        asset_name=asset_name,
    )


def _validate_rollback_event(event: RollbackEvent, seen: set[str]) -> None:
    if event.from_version not in seen or event.to_version not in seen:
        raise ValueError("rollback events must reference released versions")
    if event.from_version == event.to_version:
        raise ValueError("rollback event must change the current version")


def _rollbacks_ordered(rollbacks: tuple[RollbackEvent, ...]) -> bool:
    timestamps = [event.rolled_back_at for event in rollbacks]
    return timestamps == sorted(timestamps)


def _validate_rollbacks(
    rollbacks: tuple[RollbackEvent, ...], seen: set[str]
) -> None:
    for event in rollbacks:
        _validate_rollback_event(event, seen)
    if not _rollbacks_ordered(rollbacks):
        raise ValueError("rollbacks must be ordered by time")


def _version_exceeds_released(release: ReleaseState, version: SemVer) -> bool:
    return bool(release.history) and version_key(version) <= max(
        version_key(revision.version) for revision in release.history
    )


def version_conflict_reason(
    release: ReleaseState,
    version: SemVer,
    *,
    pending_versions: Iterable[SemVer] = (),
) -> str | None:
    """Return why a version cannot be imported, or None when it is free."""
    released = {revision.version for revision in release.history}
    if version in released:
        return f"version {version!r} is already released for {release.asset_name!r}"
    if version in set(pending_versions):
        return f"version {version!r} is already pending for {release.asset_name!r}"
    if _version_exceeds_released(release, version):
        return f"version {version!r} must be greater than every released version"
    return None


class PromotionStatus(StrEnum):
    PROMOTED = "promoted"
    REJECTED = "rejected"


class PromotionResult(BaseModel):
    """Outcome of attempting to promote one candidate."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    state: ReleaseState
    status: PromotionStatus
    reason: str | None = None


def _validate_promotion_target(
    state: ReleaseState, candidate: CandidateRevision
) -> None:
    if (
        candidate.asset_kind is not state.asset_kind
        or candidate.asset_name != state.asset_name
    ):
        raise PromotionError(
            f"candidate {candidate.asset_kind.value}/{candidate.asset_name} does not "
            f"belong to release state {state.asset_kind.value}/{state.asset_name}"
        )


def _validate_decision_target(
    candidate: CandidateRevision, decision: ApprovalDecision
) -> None:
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


def _rejection_reason(decision: ApprovalDecision) -> str:
    failed = [
        label
        for label, outcome in (
            ("replay", decision.replay),
            ("approval", decision.approval),
        )
        if outcome is ValidationOutcome.FAILED
    ]
    return " and ".join(failed) + " failed"


def _rejected_promotion(
    state: ReleaseState,
    candidate: CandidateRevision,
    decision: ApprovalDecision,
    reason: str,
) -> PromotionResult:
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


def _expected_parent_version(state: ReleaseState) -> SemVer | None:
    current = state.current
    if current is None:
        return None
    return current.version


def _validate_candidate_parent(
    candidate: CandidateRevision, expected_parent: SemVer | None
) -> None:
    if candidate.parent_version != expected_parent:
        raise StaleCandidateError(
            f"candidate parent {candidate.parent_version!r} does not match "
            f"released version {expected_parent!r}"
        )


def _candidate_exceeds_history(
    candidate: CandidateRevision,
    history: tuple[ReleaseRevision, ...],
) -> bool:
    return bool(history) and version_key(candidate.version) <= max(
        version_key(release.version) for release in history
    )


def _validate_candidate_version(
    candidate: CandidateRevision,
    history: tuple[ReleaseRevision, ...],
) -> None:
    history_versions = {release.version for release in history}
    if candidate.version in history_versions:
        raise StaleCandidateError(
            f"version {candidate.version!r} is already in the release history"
        )
    if _candidate_exceeds_history(candidate, history):
        raise StaleCandidateError(
            f"candidate version {candidate.version} must be greater than every "
            "released version"
        )


def _validate_fresh_candidate(
    state: ReleaseState, candidate: CandidateRevision
) -> None:
    _validate_candidate_parent(candidate, _expected_parent_version(state))
    _validate_candidate_version(candidate, state.history)


def _promoted_result(
    state: ReleaseState,
    candidate: CandidateRevision,
    decision: ApprovalDecision,
) -> PromotionResult:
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
    _validate_promotion_target(state, candidate)
    _validate_decision_target(candidate, decision)
    if not decision.granted:
        reason = _rejection_reason(decision)
        return _rejected_promotion(state, candidate, decision, reason)
    _validate_fresh_candidate(state, candidate)
    return _promoted_result(state, candidate, decision)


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
