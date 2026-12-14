"""Merge and split orchestration against released skills."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from skill_lifecycle.domain.operation import MergePlan, OperationKind, SplitPlan
from skill_lifecycle.domain.revision import (
    ApprovalDecision,
    AssetKind,
    ValidationOutcome,
)
from skill_lifecycle.merge import MergeService, MergeStateError
from skill_lifecycle.service import SkillService
from skill_lifecycle.storage.git import GitContentStore
from skill_lifecycle.storage.memory import InMemoryMetadataRegistry
from skill_lifecycle.storage.records import RecordStatus

_NOW = datetime(2026, 1, 1, tzinfo=UTC)
_DESCRIPTION = "Search and grade medical literature."


def _files(
    name: str,
    *,
    body: str = "Use the protocol.",
    task_sets: tuple[str, ...] = ("medical-qa-v3",),
    description: str = _DESCRIPTION,
) -> dict[str, str]:
    files = {
        f"skills/{name}/SKILL.md": (
            "---\n"
            f"name: {name}\n"
            f"description: {description}\n"
            "---\n"
            "# Instructions\n"
            "\n"
            f"{body}\n"
        )
    }
    for task_set in task_sets:
        files[f"skills/{name}/evaluations/{task_set}/cases.json"] = '{"cases": []}'
    return files


def _decision(
    name: str,
    version: str,
    *,
    approval: ValidationOutcome = ValidationOutcome.PASSED,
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


def _setup(
    tmp_path: Path,
) -> tuple[SkillService, MergeService, InMemoryMetadataRegistry]:
    store = GitContentStore(tmp_path / "repo")
    store.init()
    registry = InMemoryMetadataRegistry()
    service = SkillService(store, registry, clock=lambda: _NOW)
    merge = MergeService(store, registry, clock=lambda: _NOW)
    return service, merge, registry


def _release(
    service: SkillService,
    name: str,
    *,
    version: str = "1.0.0",
    body: str = "Use the protocol.",
    task_sets: tuple[str, ...] = ("medical-qa-v3",),
) -> None:
    service.import_skill(
        _files(name, body=body, task_sets=task_sets),
        version=version,
        approval=_decision(name, version),
    )


def _dedupe_plan(
    sources: tuple[str, str],
    *,
    result: str,
    task_sets: tuple[str, ...] = ("medical-qa-v3",),
) -> MergePlan:
    return MergePlan(
        operation=OperationKind.DEDUPLICATE,
        sources=sources,
        result_name=result,
        task_sets=task_sets,
        rollback_version="1.0.0",
    )


def test_deduplicate_retires_duplicate_and_keeps_canonical(tmp_path: Path) -> None:
    service, merge, registry = _setup(tmp_path)
    _release(service, "literature-search")
    _release(service, "literature-search-v2")

    outcome = merge.merge(
        _dedupe_plan(
            ("literature-search", "literature-search-v2"),
            result="literature-search",
        ),
        reviewer="on-call",
    )

    assert outcome.status == "deduplicated"
    assert outcome.retired == ("literature-search-v2",)
    canonical = registry.get_skill("literature-search")
    duplicate = registry.get_skill("literature-search-v2")
    assert canonical is not None and duplicate is not None
    assert canonical.status is RecordStatus.ACTIVE
    assert duplicate.status is RecordStatus.RETIRED
    assert duplicate.superseded_by == "literature-search"
    assert duplicate.retired_at == _NOW
    assert canonical.release.current is not None
    assert canonical.release.current.version == "1.0.0"
    assert canonical.provenance is not None
    assert canonical.provenance.operation is OperationKind.DEDUPLICATE
    assert canonical.provenance.reviewer == "on-call"
    assert len(canonical.provenance_history) == 1
    assert len(duplicate.provenance_history) == 1


def test_deduplicate_requires_identical_content(tmp_path: Path) -> None:
    service, merge, _ = _setup(tmp_path)
    _release(service, "literature-search")
    _release(service, "literature-search-v2", body="Different instructions.")

    with pytest.raises(MergeStateError, match="identical released content"):
        merge.merge(
            _dedupe_plan(
                ("literature-search", "literature-search-v2"),
                result="literature-search",
            ),
            reviewer="on-call",
        )


def test_deduplicate_requires_reviewer(tmp_path: Path) -> None:
    service, merge, _ = _setup(tmp_path)
    _release(service, "literature-search")
    _release(service, "literature-search-v2")

    with pytest.raises(MergeStateError, match="requires a reviewer"):
        merge.merge(
            _dedupe_plan(
                ("literature-search", "literature-search-v2"),
                result="literature-search",
            )
        )


def test_plan_must_cover_every_source_task_set(tmp_path: Path) -> None:
    service, merge, _ = _setup(tmp_path)
    _release(service, "literature-search")
    _release(service, "literature-search-v2")

    with pytest.raises(MergeStateError, match="medical-qa-v3"):
        merge.merge(
            _dedupe_plan(
                ("literature-search", "literature-search-v2"),
                result="literature-search",
                task_sets=("other-suite",),
            ),
            reviewer="on-call",
        )


def test_sources_without_evaluations_are_rejected(tmp_path: Path) -> None:
    service, merge, _ = _setup(tmp_path)
    _release(service, "literature-search", task_sets=())
    _release(service, "literature-search-v2", task_sets=())

    with pytest.raises(MergeStateError, match="no evaluations"):
        merge.merge(
            _dedupe_plan(
                ("literature-search", "literature-search-v2"),
                result="literature-search",
            ),
            reviewer="on-call",
        )


def test_unknown_source_is_reported(tmp_path: Path) -> None:
    service, merge, _ = _setup(tmp_path)
    _release(service, "literature-search")

    with pytest.raises(MergeStateError, match="not registered"):
        merge.merge(
            _dedupe_plan(
                ("literature-search", "literature-search-v2"),
                result="literature-search",
            ),
            reviewer="on-call",
        )


def _consolidate_plan() -> MergePlan:
    return MergePlan(
        operation=OperationKind.CONSOLIDATE,
        sources=("literature-search", "evidence-grading"),
        result_name="literature-review",
        task_sets=("medical-qa-v3", "grading-qa-v2"),
        rollback_version="1.0.0",
    )


def _consolidate_sources(service: SkillService) -> None:
    _release(service, "literature-search")
    _release(service, "evidence-grading", task_sets=("grading-qa-v2",))


def test_consolidate_promotes_result_and_retires_sources(tmp_path: Path) -> None:
    service, merge, registry = _setup(tmp_path)
    _consolidate_sources(service)
    plan = _consolidate_plan()

    outcome = merge.merge(
        plan,
        version="1.0.0",
        files=_files(
            "literature-review",
            body="Authored merged guidance.",
            task_sets=("medical-qa-v3", "grading-qa-v2"),
        ),
        decision=_decision("literature-review", "1.0.0"),
    )

    assert outcome.status == "promoted"
    assert outcome.retired == ("literature-search", "evidence-grading")
    result = registry.get_skill("literature-review")
    assert result is not None
    assert result.status is RecordStatus.ACTIVE
    assert result.release.current is not None
    assert result.release.current.version == "1.0.0"
    assert result.provenance is not None
    assert result.provenance.operation is OperationKind.CONSOLIDATE
    assert result.provenance.source_skills == (
        "literature-search",
        "evidence-grading",
    )
    for name in ("literature-search", "evidence-grading"):
        source = registry.get_skill(name)
        assert source is not None
        assert source.status is RecordStatus.RETIRED
        assert source.superseded_by == "literature-review"


def test_consolidate_rejection_keeps_sources_active(tmp_path: Path) -> None:
    service, merge, registry = _setup(tmp_path)
    _consolidate_sources(service)

    outcome = merge.merge(
        _consolidate_plan(),
        version="1.0.0",
        files=_files("literature-review", body="Authored merged guidance."),
        decision=_decision(
            "literature-review", "1.0.0", approval=ValidationOutcome.FAILED
        ),
    )

    assert outcome.status == "rejected"
    assert outcome.retired == ()
    for name in ("literature-search", "evidence-grading"):
        source = registry.get_skill(name)
        assert source is not None
        assert source.status is RecordStatus.ACTIVE
    result = registry.get_skill("literature-review")
    assert result is not None
    assert result.release.current is None
    assert [item.version for item in result.candidates] == ["1.0.0"]
    assert len(result.release.rejections) == 1


def test_consolidate_requires_decision(tmp_path: Path) -> None:
    service, merge, _ = _setup(tmp_path)
    _consolidate_sources(service)

    with pytest.raises(MergeStateError, match="approval decision"):
        merge.merge(
            _consolidate_plan(),
            version="1.0.0",
            files=_files("literature-review"),
        )


def test_result_bundle_name_must_match_plan(tmp_path: Path) -> None:
    service, merge, registry = _setup(tmp_path)
    _consolidate_sources(service)

    with pytest.raises(MergeStateError, match="declares skill"):
        merge.merge(
            _consolidate_plan(),
            version="1.0.0",
            files=_files("other-name"),
            decision=_decision("literature-review", "1.0.0"),
        )
    assert registry.get_skill("literature-review") is None


def test_registered_result_name_is_rejected(tmp_path: Path) -> None:
    service, merge, _ = _setup(tmp_path)
    _consolidate_sources(service)
    _release(service, "literature-review")

    with pytest.raises(MergeStateError, match="already registered"):
        merge.merge(
            _consolidate_plan(),
            version="1.0.0",
            files=_files("literature-review"),
            decision=_decision("literature-review", "1.0.0"),
        )


def test_unknown_dependency_is_rejected(tmp_path: Path) -> None:
    service, merge, _ = _setup(tmp_path)
    _consolidate_sources(service)
    plan = _consolidate_plan().model_copy(update={"dependencies": ("ghost-skill",)})

    with pytest.raises(MergeStateError, match="unknown dependency"):
        merge.merge(
            plan,
            version="1.0.0",
            files=_files("literature-review"),
            decision=_decision("literature-review", "1.0.0"),
        )


def test_compose_keeps_components_active(tmp_path: Path) -> None:
    service, merge, registry = _setup(tmp_path)
    _consolidate_sources(service)
    plan = MergePlan(
        operation=OperationKind.COMPOSE,
        sources=("literature-search", "evidence-grading"),
        result_name="literature-review",
        task_sets=("medical-qa-v3", "grading-qa-v2"),
        rollback_version="1.0.0",
        dependencies=("literature-search", "evidence-grading"),
    )

    outcome = merge.merge(
        plan,
        version="1.0.0",
        files=_files(
            "literature-review",
            body="Compose the component skills.",
            task_sets=("medical-qa-v3", "grading-qa-v2"),
        ),
        decision=_decision("literature-review", "1.0.0"),
    )

    assert outcome.status == "promoted"
    assert outcome.retired == ()
    for name in ("literature-search", "evidence-grading"):
        source = registry.get_skill(name)
        assert source is not None
        assert source.status is RecordStatus.ACTIVE
    result = registry.get_skill("literature-review")
    assert result is not None
    assert result.provenance is not None
    assert result.provenance.operation is OperationKind.COMPOSE
    assert result.provenance.components_retained is True
    assert result.dependencies == ("literature-search", "evidence-grading")


def _split_plan() -> SplitPlan:
    return SplitPlan(
        source="literature-review",
        results=("literature-search", "evidence-grading"),
        task_sets=("medical-qa-v3", "grading-qa-v2"),
        rollback_version="1.0.0",
    )


def _split_source(service: SkillService) -> None:
    _release(
        service,
        "literature-review",
        task_sets=("medical-qa-v3", "grading-qa-v2"),
    )


def test_split_publishes_children_with_split_provenance(tmp_path: Path) -> None:
    service, merge, registry = _setup(tmp_path)
    _split_source(service)
    plan = _split_plan()

    outcome = merge.split(
        plan,
        bundles={
            "literature-search": _files("literature-search"),
            "evidence-grading": _files(
                "evidence-grading", task_sets=("grading-qa-v2",)
            ),
        },
        versions={"literature-search": "1.0.0", "evidence-grading": "1.0.0"},
        decisions={
            "literature-search": _decision("literature-search", "1.0.0"),
        },
    )

    assert outcome.results["literature-search"].status == "promoted"
    assert outcome.results["evidence-grading"].status == "pending"
    source = registry.get_skill("literature-review")
    assert source is not None
    assert source.status is RecordStatus.ACTIVE
    assert source.provenance_history == ()
    first = registry.get_skill("literature-search")
    second = registry.get_skill("evidence-grading")
    assert first is not None and second is not None
    assert first.provenance is not None
    assert first.provenance.operation is OperationKind.SPLIT
    assert first.provenance.source_skills == ("literature-review",)
    assert first.provenance.result_name == "literature-search"
    assert second.provenance is not None
    assert second.provenance.result_name == "evidence-grading"


def test_split_rejects_existing_child(tmp_path: Path) -> None:
    service, merge, _ = _setup(tmp_path)
    _split_source(service)
    _release(service, "literature-search")

    with pytest.raises(MergeStateError, match="already registered"):
        merge.split(
            _split_plan(),
            bundles={
                "literature-search": _files("literature-search"),
                "evidence-grading": _files("evidence-grading"),
            },
            versions={"literature-search": "1.0.0", "evidence-grading": "1.0.0"},
        )


def test_split_validates_every_bundle_before_committing(tmp_path: Path) -> None:
    service, merge, registry = _setup(tmp_path)
    _split_source(service)

    with pytest.raises(MergeStateError, match="declares skill"):
        merge.split(
            _split_plan(),
            bundles={
                "literature-search": _files("evidence-grading"),
                "evidence-grading": _files("evidence-grading"),
            },
            versions={"literature-search": "1.0.0", "evidence-grading": "1.0.0"},
        )
    assert registry.get_skill("literature-search") is None
    assert registry.get_skill("evidence-grading") is None


def test_split_requires_versions_for_every_result(tmp_path: Path) -> None:
    service, merge, _ = _setup(tmp_path)
    _split_source(service)

    with pytest.raises(MergeStateError, match="versions must cover"):
        merge.split(
            _split_plan(),
            bundles={
                "literature-search": _files("literature-search"),
                "evidence-grading": _files("evidence-grading"),
            },
            versions={"literature-search": "1.0.0"},
        )


def test_split_requires_released_source(tmp_path: Path) -> None:
    service, merge, _ = _setup(tmp_path)
    service.import_skill(_files("literature-review"), version="1.0.0")

    with pytest.raises(MergeStateError, match="no released revision"):
        merge.split(
            _split_plan(),
            bundles={
                "literature-search": _files("literature-search"),
                "evidence-grading": _files("evidence-grading"),
            },
            versions={"literature-search": "1.0.0", "evidence-grading": "1.0.0"},
        )
