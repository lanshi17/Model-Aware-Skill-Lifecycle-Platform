"""Workflow import, decide, and rollback service behaviour."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from skill_lifecycle.domain.errors import DecisionMismatchError, RollbackError
from skill_lifecycle.domain.revision import (
    ApprovalDecision,
    AssetKind,
    ValidationOutcome,
)
from skill_lifecycle.domain.workflow import WorkflowDefinition, WorkflowStep
from skill_lifecycle.spec.workflow import WorkflowBundleError, workflow_files
from skill_lifecycle.storage.git import GitContentStore
from skill_lifecycle.storage.memory import InMemoryMetadataRegistry
from skill_lifecycle.workflow_service import (
    WorkflowCandidateNotFoundError,
    WorkflowConflictError,
    WorkflowNotFoundError,
    WorkflowService,
)

_NAME = "review-pipeline"
_NOW = datetime(2026, 1, 1, tzinfo=UTC)


def _files(
    description: str = "Grade evidence.",
    prompt: str = "Grade evidence.",
) -> dict[str, str]:
    return workflow_files(
        WorkflowDefinition(
            name=_NAME,
            description=description,
            steps=(WorkflowStep(step_id="grade", prompt=prompt),),
        )
    )


def _decision(
    version: str,
    *,
    approval: ValidationOutcome = ValidationOutcome.PASSED,
    name: str = _NAME,
) -> ApprovalDecision:
    return ApprovalDecision(
        asset_kind=AssetKind.WORKFLOW,
        asset_name=name,
        version=version,
        replay=ValidationOutcome.PASSED,
        approval=approval,
        reviewer="reviewer",
        decided_at=_NOW,
    )


def _service(
    tmp_path: Path,
) -> tuple[WorkflowService, GitContentStore, InMemoryMetadataRegistry]:
    store = GitContentStore(tmp_path / "repo")
    store.init()
    registry = InMemoryMetadataRegistry()
    service = WorkflowService(store, registry, clock=lambda: _NOW)
    return service, store, registry


def test_import_without_approval_registers_candidate(tmp_path: Path) -> None:
    service, store, _ = _service(tmp_path)

    result = service.import_workflow(_files(), version="1.0.0")

    assert result.status == "pending"
    assert result.record.release.current is None
    assert [item.version for item in result.record.candidates] == ["1.0.0"]
    assert result.record.description == "Grade evidence."
    assert store.list_versions(AssetKind.WORKFLOW, _NAME) == ("1.0.0",)


def test_import_with_passing_approval_releases(tmp_path: Path) -> None:
    service, _, _ = _service(tmp_path)

    result = service.import_workflow(
        _files(description="Approved."),
        version="1.0.0",
        approval=_decision("1.0.0"),
    )

    assert result.status == "promoted"
    assert result.record.release.current is not None
    assert result.record.release.current.version == "1.0.0"
    assert result.record.candidates == ()
    assert result.record.description == "Approved."


def test_decide_promotes_candidate_and_refreshes_description(
    tmp_path: Path,
) -> None:
    service, _, _ = _service(tmp_path)
    service.import_workflow(
        _files(description="First."),
        version="1.0.0",
        approval=_decision("1.0.0"),
    )
    service.import_workflow(_files(description="Second."), version="1.1.0")

    record = service.decide_workflow(_NAME, "1.1.0", reviewer="reviewer")

    assert record.release.current is not None
    assert record.release.current.version == "1.1.0"
    assert record.description == "Second."
    assert record.candidates == ()


def test_decide_rejection_keeps_candidate_and_release(tmp_path: Path) -> None:
    service, _, _ = _service(tmp_path)
    service.import_workflow(
        _files(description="First."),
        version="1.0.0",
        approval=_decision("1.0.0"),
    )
    service.import_workflow(_files(description="Second."), version="1.1.0")

    record = service.decide_workflow(
        _NAME, "1.1.0", reviewer="reviewer", approval=ValidationOutcome.FAILED
    )

    assert record.release.current is not None
    assert record.release.current.version == "1.0.0"
    assert [item.version for item in record.candidates] == ["1.1.0"]
    assert len(record.release.rejections) == 1
    assert record.description == "First."


def test_rollback_moves_pointer_and_refreshes_description(tmp_path: Path) -> None:
    service, _, _ = _service(tmp_path)
    service.import_workflow(
        _files(description="First."),
        version="1.0.0",
        approval=_decision("1.0.0"),
    )
    service.import_workflow(
        _files(description="Second."),
        version="1.1.0",
        approval=_decision("1.1.0"),
    )

    record = service.rollback_workflow(_NAME, "1.0.0", reviewer="on-call")

    assert record.release.current is not None
    assert record.release.current.version == "1.0.0"
    assert record.description == "First."
    assert len(record.release.rollbacks) == 1


def test_version_conflicts_are_rejected_before_commit(tmp_path: Path) -> None:
    service, store, _ = _service(tmp_path)
    service.import_workflow(
        _files(), version="1.0.0", approval=_decision("1.0.0")
    )
    service.import_workflow(_files(description="Second."), version="1.1.0")

    with pytest.raises(WorkflowConflictError, match="already released"):
        service.import_workflow(_files(description="Other."), version="1.0.0")
    with pytest.raises(WorkflowConflictError, match="already pending"):
        service.import_workflow(_files(description="Third."), version="1.1.0")
    with pytest.raises(WorkflowConflictError, match="greater than"):
        service.import_workflow(_files(description="Older."), version="0.9.0")

    assert store.list_versions(AssetKind.WORKFLOW, _NAME) == ("1.0.0", "1.1.0")


def test_invalid_bundle_is_rejected(tmp_path: Path) -> None:
    service, store, _ = _service(tmp_path)

    with pytest.raises(WorkflowBundleError):
        service.import_workflow(
            {"workflows/review-pipeline/workflow.json": "{"}, version="1.0.0"
        )

    assert store.list_versions(AssetKind.WORKFLOW, _NAME) == ()


def test_approval_for_other_asset_is_rejected_before_commit(
    tmp_path: Path,
) -> None:
    service, store, _ = _service(tmp_path)

    with pytest.raises(DecisionMismatchError):
        service.import_workflow(
            _files(),
            version="1.0.0",
            approval=ApprovalDecision(
                asset_kind=AssetKind.SKILL,
                asset_name=_NAME,
                version="1.0.0",
                replay=ValidationOutcome.PASSED,
                approval=ValidationOutcome.PASSED,
                reviewer="reviewer",
                decided_at=_NOW,
            ),
        )

    assert store.list_versions(AssetKind.WORKFLOW, _NAME) == ()


def test_unknown_workflow_and_candidate_are_reported(tmp_path: Path) -> None:
    service, _, _ = _service(tmp_path)

    with pytest.raises(WorkflowNotFoundError):
        service.get_workflow(_NAME)
    service.import_workflow(_files(), version="1.0.0")
    with pytest.raises(WorkflowCandidateNotFoundError):
        service.decide_workflow(_NAME, "2.0.0", reviewer="reviewer")


def test_rollback_to_current_version_is_rejected(tmp_path: Path) -> None:
    service, _, _ = _service(tmp_path)
    service.import_workflow(
        _files(), version="1.0.0", approval=_decision("1.0.0")
    )

    with pytest.raises(RollbackError):
        service.rollback_workflow(_NAME, "1.0.0", reviewer="on-call")
