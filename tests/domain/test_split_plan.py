"""Merge and split plans, including the split provenance shape."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from skill_lifecycle.domain.operation import (
    MergePlan,
    OperationKind,
    Provenance,
    SplitPlan,
)


def test_merge_plan_rejects_split() -> None:
    with pytest.raises(ValidationError):
        MergePlan(
            operation=OperationKind.SPLIT,
            sources=("literature-search", "evidence-grading"),
            result_name="literature-review",
            task_sets=("medical-qa-v3",),
            rollback_version="1.4.0",
        )


def test_split_requires_new_results() -> None:
    with pytest.raises(ValidationError):
        SplitPlan(
            source="literature-review",
            results=("literature-review", "evidence-grading"),
            task_sets=("medical-qa-v3",),
            rollback_version="1.4.0",
        )


def test_split_requires_two_results() -> None:
    with pytest.raises(ValidationError):
        SplitPlan(
            source="literature-review",
            results=("literature-search",),
            task_sets=("medical-qa-v3",),
            rollback_version="1.4.0",
        )


def test_split_provenance_has_one_source() -> None:
    plan = SplitPlan(
        source="literature-review",
        results=("literature-search", "evidence-grading"),
        task_sets=("medical-qa-v3",),
        rollback_version="1.4.0",
    )

    provenance = plan.provenance_for("evidence-grading")
    assert provenance.operation is OperationKind.SPLIT
    assert provenance.source_skills == ("literature-review",)
    assert provenance.result_name == "evidence-grading"
    assert provenance.components_retained is False


def test_split_provenance_rejects_unknown_result() -> None:
    plan = SplitPlan(
        source="literature-review",
        results=("literature-search", "evidence-grading"),
        task_sets=("medical-qa-v3",),
        rollback_version="1.4.0",
    )
    with pytest.raises(ValueError):
        plan.provenance_for("other-skill")


def test_split_provenance_requires_exactly_one_source() -> None:
    with pytest.raises(ValidationError):
        Provenance(
            operation=OperationKind.SPLIT,
            source_skills=("literature-review", "evidence-grading"),
            result_name="literature-search",
            task_sets=("medical-qa-v3",),
            rollback_version="1.4.0",
            components_retained=False,
        )


def test_merge_provenance_requires_two_sources() -> None:
    with pytest.raises(ValidationError):
        Provenance(
            operation=OperationKind.CONSOLIDATE,
            source_skills=("literature-search",),
            result_name="literature-review",
            task_sets=("medical-qa-v3",),
            rollback_version="1.4.0",
            components_retained=False,
        )
