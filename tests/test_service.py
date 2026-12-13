"""Import, decide, and rollback service behaviour."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from skill_lifecycle.domain.errors import (
    DecisionMismatchError,
    RollbackError,
)
from skill_lifecycle.domain.revision import (
    ApprovalDecision,
    AssetKind,
    ValidationOutcome,
)
from skill_lifecycle.service import (
    CandidateNotFoundError,
    SkillConflictError,
    SkillNotFoundError,
    SkillService,
)
from skill_lifecycle.spec.report import SkillValidationError
from skill_lifecycle.storage.git import GitContentStore
from skill_lifecycle.storage.memory import InMemoryMetadataRegistry

_NAME = "medical-literature"
_NOW = datetime(2026, 1, 1, tzinfo=UTC)


def _files(
    description: str = "Search and grade medical literature.",
    body: str = "Use the protocol.",
) -> dict[str, str]:
    return {
        f"skills/{_NAME}/SKILL.md": (
            "---\n"
            f"name: {_NAME}\n"
            f"description: {description}\n"
            "---\n"
            "# Instructions\n"
            "\n"
            f"{body}\n"
        ),
        f"skills/{_NAME}/references/PROTOCOL.md": "# Protocol\n",
    }


def _decision(
    version: str,
    *,
    approval: ValidationOutcome = ValidationOutcome.PASSED,
    name: str = _NAME,
) -> ApprovalDecision:
    return ApprovalDecision(
        asset_kind=AssetKind.SKILL,
        asset_name=name,
        version=version,
        replay=ValidationOutcome.PASSED,
        approval=approval,
        reviewer="reviewer",
        decided_at=_NOW,
    )


def _service(
    tmp_path: Path,
) -> tuple[SkillService, GitContentStore, InMemoryMetadataRegistry]:
    store = GitContentStore(tmp_path / "repo")
    store.init()
    registry = InMemoryMetadataRegistry()
    service = SkillService(store, registry, clock=lambda: _NOW)
    return service, store, registry


def test_import_without_approval_registers_candidate(tmp_path: Path) -> None:
    service, store, _ = _service(tmp_path)

    result = service.import_skill(_files(), version="1.0.0")

    assert result.status == "pending"
    assert result.record.release.current is None
    assert [item.version for item in result.record.candidates] == ["1.0.0"]
    assert result.record.description == "Search and grade medical literature."
    assert result.record.created_at == _NOW
    assert store.list_versions(AssetKind.SKILL, _NAME) == ("1.0.0",)


def test_import_with_passing_approval_releases(tmp_path: Path) -> None:
    service, _, _ = _service(tmp_path)

    result = service.import_skill(
        _files(), version="1.0.0", approval=_decision("1.0.0")
    )

    assert result.status == "promoted"
    assert result.record.release.current is not None
    assert result.record.release.current.version == "1.0.0"
    assert result.record.candidates == ()


def test_new_version_stays_pending_without_approval(tmp_path: Path) -> None:
    service, _, _ = _service(tmp_path)
    service.import_skill(_files(), version="1.0.0", approval=_decision("1.0.0"))

    result = service.import_skill(_files("Updated description."), version="1.1.0")

    assert result.record.release.current is not None
    assert result.record.release.current.version == "1.0.0"
    assert result.record.description == "Search and grade medical literature."
    assert result.record.candidates[0].parent_version == "1.0.0"


def test_duplicate_released_version_is_rejected_before_commit(
    tmp_path: Path,
) -> None:
    service, store, _ = _service(tmp_path)
    service.import_skill(_files(), version="1.0.0", approval=_decision("1.0.0"))

    with pytest.raises(SkillConflictError):
        service.import_skill(_files("Different body."), version="1.0.0")

    assert store.list_versions(AssetKind.SKILL, _NAME) == ("1.0.0",)


def test_duplicate_pending_version_is_rejected(tmp_path: Path) -> None:
    service, _, _ = _service(tmp_path)
    service.import_skill(_files(), version="1.0.0")

    with pytest.raises(SkillConflictError):
        service.import_skill(_files(), version="1.0.0")


def test_version_must_exceed_every_release(tmp_path: Path) -> None:
    service, _, _ = _service(tmp_path)
    service.import_skill(_files(), version="1.0.0", approval=_decision("1.0.0"))
    service.import_skill(_files("v2"), version="2.0.0", approval=_decision("2.0.0"))

    with pytest.raises(SkillConflictError):
        service.import_skill(_files("older"), version="1.5.0")


def test_invalid_bundle_is_rejected(tmp_path: Path) -> None:
    service, store, _ = _service(tmp_path)
    files = _files()
    files[f"skills/{_NAME}/SKILL.md"] = (
        f"---\nname: {_NAME}\n---\n# Instructions\n"
    )

    with pytest.raises(SkillValidationError):
        service.import_skill(files, version="1.0.0")

    assert store.list_versions(AssetKind.SKILL, _NAME) == ()


def test_failed_approval_records_rejection(tmp_path: Path) -> None:
    service, store, _ = _service(tmp_path)

    result = service.import_skill(
        _files(),
        version="1.0.0",
        approval=_decision("1.0.0", approval=ValidationOutcome.FAILED),
    )

    assert result.status == "rejected"
    assert result.record.release.current is None
    assert len(result.record.release.rejections) == 1
    assert [item.version for item in result.record.candidates] == ["1.0.0"]
    assert store.list_versions(AssetKind.SKILL, _NAME) == ("1.0.0",)


def test_approval_for_other_asset_is_rejected_before_commit(
    tmp_path: Path,
) -> None:
    service, store, _ = _service(tmp_path)

    with pytest.raises(DecisionMismatchError):
        service.import_skill(
            _files(),
            version="1.0.0",
            approval=_decision("1.0.0", name="other-skill"),
        )

    assert store.list_versions(AssetKind.SKILL, _NAME) == ()


def test_decide_promotes_candidate_and_refreshes_summary(tmp_path: Path) -> None:
    service, _, _ = _service(tmp_path)
    service.import_skill(
        _files("Published description."),
        version="1.0.0",
        approval=_decision("1.0.0"),
    )
    service.import_skill(_files("Candidate description."), version="1.1.0")

    record = service.decide_skill(_NAME, "1.1.0", reviewer="reviewer")

    assert record.release.current is not None
    assert record.release.current.version == "1.1.0"
    assert record.description == "Candidate description."
    assert record.candidates == ()


def test_decide_rejection_keeps_candidate_and_release(tmp_path: Path) -> None:
    service, _, _ = _service(tmp_path)
    service.import_skill(
        _files("Published description."),
        version="1.0.0",
        approval=_decision("1.0.0"),
    )
    service.import_skill(_files("Candidate description."), version="1.1.0")

    record = service.decide_skill(
        _NAME, "1.1.0", reviewer="reviewer", approval=ValidationOutcome.FAILED
    )

    assert record.release.current is not None
    assert record.release.current.version == "1.0.0"
    assert record.description == "Published description."
    assert [item.version for item in record.candidates] == ["1.1.0"]
    assert len(record.release.rejections) == 1


def test_unknown_candidate_is_reported(tmp_path: Path) -> None:
    service, _, _ = _service(tmp_path)
    service.import_skill(_files(), version="1.0.0")

    with pytest.raises(CandidateNotFoundError):
        service.decide_skill(_NAME, "2.0.0", reviewer="reviewer")


def test_unknown_skill_is_reported(tmp_path: Path) -> None:
    service, _, _ = _service(tmp_path)
    with pytest.raises(SkillNotFoundError):
        service.get_skill(_NAME)


def test_rollback_moves_pointer_and_refreshes_summary(tmp_path: Path) -> None:
    service, _, _ = _service(tmp_path)
    service.import_skill(
        _files("Version one."), version="1.0.0", approval=_decision("1.0.0")
    )
    service.import_skill(
        _files("Version two."), version="1.1.0", approval=_decision("1.1.0")
    )

    record = service.rollback_skill(
        _NAME, "1.0.0", reviewer="on-call", reason="regression"
    )

    assert record.release.current is not None
    assert record.release.current.version == "1.0.0"
    assert record.description == "Version one."
    assert len(record.release.rollbacks) == 1
    assert [item.version for item in record.release.history] == ["1.0.0", "1.1.0"]


def test_rollback_to_current_version_is_rejected(tmp_path: Path) -> None:
    service, _, _ = _service(tmp_path)
    service.import_skill(_files(), version="1.0.0", approval=_decision("1.0.0"))

    with pytest.raises(RollbackError):
        service.rollback_skill(_NAME, "1.0.0", reviewer="on-call")


def test_import_after_rollback_keeps_history_monotonic(tmp_path: Path) -> None:
    service, store, _ = _service(tmp_path)
    service.import_skill(
        _files("Version one."), version="1.0.0", approval=_decision("1.0.0")
    )
    service.import_skill(
        _files("Version two."), version="1.1.0", approval=_decision("1.1.0")
    )
    service.rollback_skill(_NAME, "1.0.0", reviewer="on-call")

    with pytest.raises(SkillConflictError):
        service.import_skill(_files("Reused."), version="1.1.0")

    pending = service.import_skill(_files("Version three."), version="1.2.0")
    assert pending.candidate.parent_version == "1.0.0"

    record = service.decide_skill(_NAME, "1.2.0", reviewer="reviewer")
    assert [item.version for item in record.release.history] == [
        "1.0.0",
        "1.1.0",
        "1.2.0",
    ]
    assert record.release.current is not None
    assert record.release.current.version == "1.2.0"
    assert store.list_versions(AssetKind.SKILL, _NAME) == (
        "1.0.0",
        "1.1.0",
        "1.2.0",
    )


def test_unrelated_files_are_not_committed(tmp_path: Path) -> None:
    service, store, _ = _service(tmp_path)
    files = _files()
    files["README.md"] = "# Repo\n"

    result = service.import_skill(files, version="1.0.0")

    assert set(store.read_revision(result.content_ref)) == {
        f"skills/{_NAME}/SKILL.md",
        f"skills/{_NAME}/references/PROTOCOL.md",
    }


def test_list_skills_returns_saved_records(tmp_path: Path) -> None:
    service, _, _ = _service(tmp_path)
    result = service.import_skill(_files(), version="1.0.0")

    assert service.list_skills() == (result.record,)
