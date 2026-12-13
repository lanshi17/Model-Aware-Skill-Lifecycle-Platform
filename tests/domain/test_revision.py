"""Candidate promotion and release-state guarantees."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from skill_lifecycle.domain.errors import DecisionMismatchError, StaleCandidateError
from skill_lifecycle.domain.revision import (
    ApprovalDecision,
    AssetKind,
    CandidateRevision,
    PromotionStatus,
    ReleaseState,
    ValidationOutcome,
    promote,
)
from skill_lifecycle.domain.types import ContentRef

_NOW = datetime(2026, 1, 1, tzinfo=UTC)


def _candidate(version: str = "1.0.0", parent: str | None = None) -> CandidateRevision:
    return CandidateRevision(
        asset_kind=AssetKind.SKILL,
        asset_name="medical-literature",
        version=version,
        parent_version=parent,
        content_ref=ContentRef(commit_sha="a" * 12, path="skills/medical-literature"),
        proposed_by="nightly-replay",
        created_at=_NOW,
    )


def _decision(
    version: str = "1.0.0",
    replay: ValidationOutcome = ValidationOutcome.PASSED,
    approval: ValidationOutcome = ValidationOutcome.PASSED,
) -> ApprovalDecision:
    return ApprovalDecision(
        asset_kind=AssetKind.SKILL,
        asset_name="medical-literature",
        version=version,
        replay=replay,
        approval=approval,
        reviewer="staff-engineer",
        decided_at=_NOW,
    )


def _state() -> ReleaseState:
    return ReleaseState(asset_kind=AssetKind.SKILL, asset_name="medical-literature")


def test_first_release_becomes_current() -> None:
    result = promote(_state(), _candidate(), _decision())
    assert result.status is PromotionStatus.PROMOTED
    assert result.state.current is not None
    assert result.state.current.version == "1.0.0"
    assert [release.version for release in result.state.history] == ["1.0.0"]
    assert result.state.rejections == ()


def test_successive_release_extends_history() -> None:
    first = promote(_state(), _candidate(), _decision()).state
    second = promote(first, _candidate("1.1.0", "1.0.0"), _decision("1.1.0")).state
    assert second.current is not None
    assert second.current.version == "1.1.0"
    assert [release.version for release in second.history] == ["1.0.0", "1.1.0"]


def test_failed_replay_keeps_released_revision() -> None:
    released = promote(_state(), _candidate(), _decision()).state
    result = promote(
        released,
        _candidate("1.1.0", "1.0.0"),
        _decision("1.1.0", replay=ValidationOutcome.FAILED),
    )
    assert result.status is PromotionStatus.REJECTED
    assert result.state.current is not None
    assert result.state.current.version == "1.0.0"
    assert result.state.rejections[0].version == "1.1.0"
    assert result.reason == "replay failed"


def test_failed_approval_keeps_released_revision() -> None:
    result = promote(_state(), _candidate(), _decision(approval=ValidationOutcome.FAILED))
    assert result.status is PromotionStatus.REJECTED
    assert result.state.current is None
    assert result.reason == "approval failed"


def test_decision_for_other_version_is_rejected() -> None:
    with pytest.raises(DecisionMismatchError):
        promote(_state(), _candidate("1.0.0"), _decision("2.0.0"))


def test_failed_decision_for_other_version_still_raises() -> None:
    with pytest.raises(DecisionMismatchError):
        promote(
            _state(),
            _candidate("1.0.0"),
            _decision("2.0.0", replay=ValidationOutcome.FAILED),
        )


def test_candidate_must_extend_current_release() -> None:
    released = promote(_state(), _candidate(), _decision()).state
    with pytest.raises(StaleCandidateError):
        promote(released, _candidate("1.1.0", parent=None), _decision("1.1.0"))


def test_candidate_version_must_be_newer_than_parent() -> None:
    with pytest.raises(ValidationError):
        _candidate("1.0.0", "1.0.0")


def test_candidate_path_must_belong_to_asset() -> None:
    with pytest.raises(ValidationError):
        CandidateRevision(
            asset_kind=AssetKind.SKILL,
            asset_name="medical-literature",
            version="1.0.0",
            content_ref=ContentRef(commit_sha="a" * 12, path="skills/other-skill"),
            proposed_by="nightly-replay",
            created_at=_NOW,
        )


def test_naive_timestamps_are_rejected() -> None:
    with pytest.raises(ValidationError):
        ApprovalDecision(
            asset_kind=AssetKind.SKILL,
            asset_name="medical-literature",
            version="1.0.0",
            replay=ValidationOutcome.PASSED,
            approval=ValidationOutcome.PASSED,
            reviewer="staff-engineer",
            decided_at=datetime(2026, 1, 1),
        )


def test_state_rejects_history_without_current() -> None:
    released = promote(_state(), _candidate(), _decision()).state
    with pytest.raises(ValidationError):
        ReleaseState(
            asset_kind=AssetKind.SKILL,
            asset_name="medical-literature",
            current=None,
            history=released.history,
        )
