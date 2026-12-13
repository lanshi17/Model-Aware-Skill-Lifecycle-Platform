"""Registry record consistency rules."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from skill_lifecycle.domain.revision import (
    AssetKind,
    CandidateRevision,
    ReleaseRevision,
    ReleaseState,
)
from skill_lifecycle.domain.types import ContentRef
from skill_lifecycle.storage.records import SkillRecord, WorkflowRecord

_NOW = datetime(2026, 1, 1, tzinfo=UTC)


def _release(
    kind: AssetKind = AssetKind.SKILL,
    name: str = "medical-literature",
    version: str = "1.0.0",
) -> ReleaseState:
    release = ReleaseRevision(
        asset_kind=kind,
        asset_name=name,
        version=version,
        content_ref=ContentRef(
            commit_sha="a" * 40, path=f"{kind.directory}/{name}"
        ),
        reviewer="reviewer",
        promoted_at=_NOW,
    )
    return ReleaseState(
        asset_kind=kind,
        asset_name=name,
        current=release,
        history=(release,),
    )


def _candidate(
    kind: AssetKind = AssetKind.SKILL,
    name: str = "medical-literature",
    version: str = "1.1.0",
    parent: str | None = "1.0.0",
) -> CandidateRevision:
    return CandidateRevision(
        asset_kind=kind,
        asset_name=name,
        version=version,
        parent_version=parent,
        content_ref=ContentRef(
            commit_sha="b" * 40, path=f"{kind.directory}/{name}"
        ),
        proposed_by="optimizer",
        created_at=_NOW,
    )


def _skill_record(
    candidates: tuple[CandidateRevision, ...] = (),
    release: ReleaseState | None = None,
    updated_at: datetime = _NOW,
) -> SkillRecord:
    return SkillRecord(
        name="medical-literature",
        description="Search and grade medical literature.",
        release=_release() if release is None else release,
        candidates=candidates,
        created_at=_NOW,
        updated_at=updated_at,
    )


def test_skill_record_accepts_pending_candidate() -> None:
    record = _skill_record(candidates=(_candidate(),))
    assert record.candidates[0].version == "1.1.0"


def test_release_for_other_asset_kind_is_rejected() -> None:
    with pytest.raises(ValidationError):
        _skill_record(release=_release(kind=AssetKind.WORKFLOW))


def test_release_for_other_name_is_rejected() -> None:
    with pytest.raises(ValidationError):
        _skill_record(release=_release(name="other-skill"))


def test_candidate_for_other_skill_is_rejected() -> None:
    with pytest.raises(ValidationError):
        _skill_record(candidates=(_candidate(name="other-skill"),))


def test_candidate_for_released_version_is_rejected() -> None:
    with pytest.raises(ValidationError):
        _skill_record(candidates=(_candidate(version="1.0.0", parent=None),))


def test_duplicate_candidate_versions_are_rejected() -> None:
    with pytest.raises(ValidationError):
        _skill_record(candidates=(_candidate(), _candidate()))


def test_updated_at_must_not_precede_created_at() -> None:
    with pytest.raises(ValidationError):
        _skill_record(updated_at=datetime(2025, 12, 31, tzinfo=UTC))


def test_workflow_record_accepts_workflow_release() -> None:
    record = WorkflowRecord(
        name="review-pipeline",
        release=_release(kind=AssetKind.WORKFLOW, name="review-pipeline"),
        created_at=_NOW,
        updated_at=_NOW,
    )
    assert record.description == ""


def test_workflow_record_rejects_skill_release() -> None:
    with pytest.raises(ValidationError):
        WorkflowRecord(
            name="review-pipeline",
            release=_release(kind=AssetKind.SKILL, name="review-pipeline"),
            created_at=_NOW,
            updated_at=_NOW,
        )
