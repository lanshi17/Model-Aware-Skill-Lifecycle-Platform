"""Merge plans distinguish deduplicate, consolidate, and compose."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from skill_lifecycle.domain.operation import MergePlan, OperationKind


def test_compose_keeps_component_skills() -> None:
    plan = MergePlan(
        operation=OperationKind.COMPOSE,
        sources=("literature-search", "evidence-grading"),
        result_name="literature-review",
        task_sets=("medical-qa-v3",),
        rollback_version="1.4.0",
    )
    provenance = plan.provenance()
    assert plan.retains_components is True
    assert provenance.components_retained is True
    assert provenance.source_skills == ("literature-search", "evidence-grading")
    assert provenance.rollback_version == "1.4.0"


def test_consolidate_does_not_retain_components() -> None:
    plan = MergePlan(
        operation=OperationKind.CONSOLIDATE,
        sources=("literature-search", "evidence-grading"),
        result_name="literature-review",
        task_sets=("medical-qa-v3",),
        rollback_version="1.4.0",
    )
    assert plan.retains_components is False
    assert plan.provenance().components_retained is False


def test_deduplicate_keeps_a_source_name() -> None:
    plan = MergePlan(
        operation=OperationKind.DEDUPLICATE,
        sources=("literature-search", "literature-search-v2"),
        result_name="literature-search",
        task_sets=("medical-qa-v3",),
        rollback_version="1.4.0",
    )
    assert plan.result_name == "literature-search"


def test_deduplicate_requires_result_to_be_a_source() -> None:
    with pytest.raises(ValidationError):
        MergePlan(
            operation=OperationKind.DEDUPLICATE,
            sources=("literature-search", "literature-search-v2"),
            result_name="literature-review",
            task_sets=("medical-qa-v3",),
            rollback_version="1.4.0",
        )


def test_consolidate_requires_new_result_name() -> None:
    with pytest.raises(ValidationError):
        MergePlan(
            operation=OperationKind.CONSOLIDATE,
            sources=("literature-search", "evidence-grading"),
            result_name="literature-search",
            task_sets=("medical-qa-v3",),
            rollback_version="1.4.0",
        )


def test_duplicate_sources_are_rejected() -> None:
    with pytest.raises(ValidationError):
        MergePlan(
            operation=OperationKind.CONSOLIDATE,
            sources=("literature-search", "literature-search"),
            result_name="literature-review",
            task_sets=("medical-qa-v3",),
            rollback_version="1.4.0",
        )


def test_task_sets_must_be_preserved_and_unique() -> None:
    with pytest.raises(ValidationError):
        MergePlan(
            operation=OperationKind.CONSOLIDATE,
            sources=("literature-search", "evidence-grading"),
            result_name="literature-review",
            task_sets=("medical-qa-v3", "medical-qa-v3"),
            rollback_version="1.4.0",
        )


def test_rollback_version_must_be_semver() -> None:
    with pytest.raises(ValidationError):
        MergePlan(
            operation=OperationKind.CONSOLIDATE,
            sources=("literature-search", "evidence-grading"),
            result_name="literature-review",
            task_sets=("medical-qa-v3",),
            rollback_version="latest",
        )
