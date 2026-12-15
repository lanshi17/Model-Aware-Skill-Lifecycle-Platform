"""Domain validation edge cases for skills and merge/split plans."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from skill_lifecycle.domain.operation import (
    MergePlan,
    OperationKind,
    Provenance,
    SplitPlan,
)
from skill_lifecycle.domain.skill import (
    Applicability,
    ModelAdapter,
    SkillCore,
    SkillDefinition,
)


def test_skill_core_adapter_and_applicability_validations() -> None:
    with pytest.raises(ValidationError, match="must not be blank"):
        Applicability(task_types=frozenset({" "}))
    with pytest.raises(ValidationError, match="must not be blank"):
        SkillCore(instructions=" ")
    with pytest.raises(ValidationError, match="entries must be unique"):
        SkillCore(instructions="do", references=("a", "a"))
    with pytest.raises(ValidationError, match="entries must not be blank"):
        SkillCore(instructions="do", scripts=(" ",))
    with pytest.raises(ValidationError, match="must not be blank"):
        ModelAdapter(adapter_key="claude", instructions=" ")
    with pytest.raises(ValidationError, match="targets must be unique"):
        ModelAdapter(
            adapter_key="claude",
            instructions="do",
            targets=("a", "a"),
        )
    adapter = ModelAdapter(adapter_key="other", instructions="do")
    with pytest.raises(ValidationError, match="does not match"):
        SkillDefinition(
            name="alpha",
            core=SkillCore(instructions="do"),
            adapters={"claude": adapter},
        )
    with pytest.raises(ValidationError, match="depend on itself"):
        SkillDefinition(
            name="alpha",
            core=SkillCore(instructions="do"),
            dependencies=("alpha",),
        )
    with pytest.raises(ValidationError, match="dependencies must be unique"):
        SkillDefinition(
            name="alpha",
            core=SkillCore(instructions="do"),
            dependencies=("beta", "beta"),
        )


def _provenance(**overrides: object) -> Provenance:
    values: dict[str, object] = {
        "operation": OperationKind.COMPOSE,
        "source_skills": ("alpha", "beta"),
        "result_name": "result",
        "task_sets": ("ts",),
        "rollback_version": "1.0.0",
        "dependencies": (),
        "components_retained": True,
        "reviewer": "reviewer",
    }
    values.update(overrides)
    return Provenance(**values)  # type: ignore[arg-type]


def test_provenance_validation_errors() -> None:
    with pytest.raises(ValidationError, match="reviewer must not be blank"):
        _provenance(reviewer=" ")
    with pytest.raises(ValidationError, match="exactly one source"):
        _provenance(
            operation=OperationKind.SPLIT,
            source_skills=("alpha", "beta"),
            components_retained=False,
        )
    with pytest.raises(ValidationError, match="must differ from its source"):
        _provenance(
            operation=OperationKind.SPLIT,
            source_skills=("alpha",),
            result_name="alpha",
            components_retained=False,
        )
    with pytest.raises(ValidationError, match="source_skills must be unique"):
        _provenance(source_skills=("alpha", "alpha"))
    with pytest.raises(ValidationError, match="at least two source skills"):
        _provenance(source_skills=("alpha",))
    with pytest.raises(ValidationError, match="task_sets must be unique"):
        _provenance(task_sets=("ts", "ts"))
    with pytest.raises(ValidationError, match="only compose retains"):
        _provenance(operation=OperationKind.CONSOLIDATE)


def test_merge_and_split_plan_validations() -> None:
    with pytest.raises(ValidationError, match="splits use SplitPlan"):
        MergePlan(
            operation=OperationKind.SPLIT,
            sources=("alpha", "beta"),
            result_name="result",
            task_sets=("ts",),
            rollback_version="1.0.0",
        )
    with pytest.raises(ValidationError, match="sources must be unique"):
        MergePlan(
            operation=OperationKind.COMPOSE,
            sources=("alpha", "alpha"),
            result_name="result",
            task_sets=("ts",),
            rollback_version="1.0.0",
        )
    with pytest.raises(ValidationError, match="result_name must be a source"):
        MergePlan(
            operation=OperationKind.DEDUPLICATE,
            sources=("alpha", "beta"),
            result_name="gamma",
            task_sets=("ts",),
            rollback_version="1.0.0",
        )
    with pytest.raises(ValidationError, match="must differ from every source"):
        MergePlan(
            operation=OperationKind.CONSOLIDATE,
            sources=("alpha", "beta"),
            result_name="alpha",
            task_sets=("ts",),
            rollback_version="1.0.0",
        )
    with pytest.raises(ValidationError, match="cannot depend on itself"):
        MergePlan(
            operation=OperationKind.COMPOSE,
            sources=("alpha", "beta"),
            result_name="result",
            task_sets=("ts",),
            rollback_version="1.0.0",
            dependencies=("result",),
        )
    with pytest.raises(ValidationError, match="dependencies must be unique"):
        MergePlan(
            operation=OperationKind.COMPOSE,
            sources=("alpha", "beta"),
            result_name="result",
            task_sets=("ts",),
            rollback_version="1.0.0",
            dependencies=("alpha", "alpha"),
        )
    with pytest.raises(ValidationError, match="task_sets must be unique"):
        MergePlan(
            operation=OperationKind.COMPOSE,
            sources=("alpha", "beta"),
            result_name="result",
            task_sets=("ts", "ts"),
            rollback_version="1.0.0",
        )
    with pytest.raises(ValidationError, match="results must be unique"):
        SplitPlan(
            source="source",
            results=("one", "one"),
            task_sets=("ts",),
            rollback_version="1.0.0",
        )
    with pytest.raises(ValidationError, match="must differ from the source"):
        SplitPlan(
            source="source",
            results=("source", "other"),
            task_sets=("ts",),
            rollback_version="1.0.0",
        )
    with pytest.raises(ValidationError, match="task_sets must be unique"):
        SplitPlan(
            source="source",
            results=("one", "two"),
            task_sets=("ts", "ts"),
            rollback_version="1.0.0",
        )
    plan = SplitPlan(
        source="source",
        results=("one", "two"),
        task_sets=("ts",),
        rollback_version="1.0.0",
    )
    with pytest.raises(ValueError, match="not one of the split results"):
        plan.provenance_for("missing")
