"""Edge cases for evaluation case and summary validation."""

from __future__ import annotations

from typing import Any

from skill_lifecycle.analytics.validation import (
    config_issues,
    parse_case,
    parse_summary_run,
)
from skill_lifecycle.domain.evaluation import RunConfig


def _case(**overrides: Any) -> dict[str, Any]:
    record: dict[str, Any] = {
        "task_set_id": "ts",
        "evaluator_id": "ev",
        "model_id": "model",
        "config": RunConfig.NEW_CORE_ADAPTER.value,
        "asset_version": "1.0.0",
        "workflow_version": None,
        "case_id": "case",
        "success": True,
        "quality": 0.8,
        "cost_usd": 0.1,
        "latency_ms": 10,
        "tool_calls": 1,
        "human_interventions": 0,
        "regression": False,
        "safety_violation": False,
        "trace_ref": None,
    }
    record.update(overrides)
    return record


def _summary_metrics(**overrides: Any) -> dict[str, Any]:
    metrics: dict[str, Any] = {
        "quality": 0.8,
        "success_rate": 0.9,
        "cost_usd": 0.1,
        "latency_p50_ms": 10,
        "latency_p95_ms": 20,
        "tool_calls": 2,
        "human_interventions": 0,
        "regressions": 0,
        "safety_violations": 0,
    }
    metrics.update(overrides)
    return metrics


def _summary(**overrides: Any) -> dict[str, Any]:
    record: dict[str, Any] = {
        "task_set_id": "ts",
        "evaluator_id": "ev",
        "model_id": "model",
        "config": RunConfig.NEW_NO_SKILL.value,
        "asset_version": None,
        "workflow_version": None,
        "artifact_ref": None,
        "metrics": _summary_metrics(),
    }
    record.update(overrides)
    return record


def _codes(issues: tuple[Any, ...]) -> set[str]:
    return {issue.reason_code for issue in issues}


def test_parse_case_rejects_non_object_and_invalid_config_types() -> None:
    non_object = parse_case([], line_number=1, raw_text="[]")
    assert non_object.values is None
    assert _codes(non_object.issues) == {"RECORD_NOT_OBJECT"}

    bad_type = parse_case(
        _case(config=123),
        line_number=1,
        raw_text="{}",
    )
    assert "INVALID_CONFIG" in _codes(bad_type.issues)
    unknown = parse_case(
        _case(config="unknown-config"),
        line_number=1,
        raw_text="{}",
    )
    assert "INVALID_CONFIG" in _codes(unknown.issues)


def test_parse_case_reports_field_outcome_and_numeric_edge_cases() -> None:
    valid = parse_case(_case(), line_number=1, raw_text="{}")
    assert valid.issues == ()
    assert valid.values is not None

    missing = parse_case(
        {key: value for key, value in _case().items() if key != "success"},
        line_number=1,
        raw_text="{}",
    )
    assert "MISSING_FIELD" in _codes(missing.issues)

    invalid = parse_case(
        _case(
            task_set_id=123,
            evaluator_id=" ",
            case_id=456,
            quality="high",
            cost_usd=-1,
            latency_ms=1.5,
            tool_calls=-2,
            human_interventions=True,
            regression="no",
            safety_violation=0.5,
            trace_ref=123,
            asset_version="  ",
            workflow_version="1.0.0",
        ),
        line_number=1,
        raw_text="{}",
    )
    codes = _codes(invalid.issues)
    assert {
        "INVALID_TYPE",
        "NEGATIVE_COST",
        "NEGATIVE_VALUE",
        "INVALID_CONFIG",
    } <= codes

    overflow = parse_case(
        _case(quality=10**400),
        line_number=1,
        raw_text="{}",
    )
    assert "INVALID_VALUE" in _codes(overflow.issues)

    non_finite = parse_case(
        _case(quality=float("nan")),
        line_number=1,
        raw_text="{}",
    )
    assert "INVALID_VALUE" in _codes(non_finite.issues)

    boolean_out_of_range = parse_case(
        _case(success=2, regression=2),
        line_number=1,
        raw_text="{}",
    )
    assert "SUCCESS_OUT_OF_RANGE" in _codes(boolean_out_of_range.issues)


def test_config_issues_cover_no_skill_and_optimized_workflow_rules() -> None:
    assert config_issues(RunConfig.NEW_NO_SKILL.value, None, None) == []
    no_skill = config_issues(
        RunConfig.NEW_NO_SKILL.value,
        "1.0.0",
        "workflow-1",
    )
    assert _codes(tuple(no_skill)) == {"INVALID_CONFIG"}

    optimized_missing = config_issues(
        RunConfig.NEW_OPTIMIZED_WORKFLOW.value,
        None,
        None,
    )
    assert _codes(tuple(optimized_missing)) == {"INCOMPLETE_CONFIG"}
    optimized_extra = config_issues(
        RunConfig.NEW_OPTIMIZED_WORKFLOW.value,
        "1.0.0",
        "workflow-1",
    )
    assert _codes(tuple(optimized_extra)) == {"INVALID_CONFIG"}
    other_workflow = config_issues(
        RunConfig.NEW_CORE_ADAPTER.value,
        "1.0.0",
        "workflow-1",
    )
    assert _codes(tuple(other_workflow)) == {"INVALID_CONFIG"}
    missing_asset = config_issues(
        RunConfig.NEW_CORE_ADAPTER.value,
        None,
        None,
    )
    assert _codes(tuple(missing_asset)) == {"INCOMPLETE_CONFIG"}


def test_parse_summary_run_validates_non_object_config_and_metrics() -> None:
    non_object = parse_summary_run(
        [],
        old_model_id=None,
        new_model_id=None,
    )
    assert non_object.values is None
    assert not non_object.storable
    assert _codes(non_object.issues) == {"RECORD_NOT_OBJECT"}

    valid = parse_summary_run(
        _summary(),
        old_model_id="old",
        new_model_id="new",
    )
    assert valid.valid
    assert valid.storable
    assert valid.values is not None
    assert valid.values["quality"] == 0.8

    with_artifact = parse_summary_run(
        _summary(artifact_ref="artifact/run"),
        old_model_id=None,
        new_model_id=None,
    )
    assert with_artifact.valid
    assert with_artifact.values is not None
    assert with_artifact.values["artifact_ref"] == "artifact/run"

    bad_metrics = parse_summary_run(
        _summary(metrics=[]),
        old_model_id=None,
        new_model_id=None,
    )
    assert "INVALID_TYPE" in _codes(bad_metrics.issues)
    assert not bad_metrics.storable

    missing_metrics = parse_summary_run(
        _summary(metrics={"quality": 0.8}),
        old_model_id=None,
        new_model_id=None,
    )
    assert "MISSING_FIELD" in _codes(missing_metrics.issues)
    assert not missing_metrics.storable

    invalid_fields = parse_summary_run(
        _summary(
            task_set_id=123,
            evaluator_id=" ",
            asset_version=123,
            config=RunConfig.NEW_NO_SKILL.value,
        ),
        old_model_id=None,
        new_model_id=None,
    )
    assert "INVALID_TYPE" in _codes(invalid_fields.issues)

    bad_values = parse_summary_run(
        _summary(
            metrics=_summary_metrics(
                quality=2,
                success_rate=-1,
                cost_usd=-1,
                latency_p50_ms=20,
                latency_p95_ms=-1,
                tool_calls=1.5,
                human_interventions=-1,
                regressions="many",
                safety_violations=-1,
            )
        ),
        old_model_id=None,
        new_model_id=None,
    )
    codes = _codes(bad_values.issues)
    assert {
        "QUALITY_OUT_OF_RANGE",
        "SUCCESS_OUT_OF_RANGE",
        "NEGATIVE_COST",
        "LATENCY_ORDER",
        "NEGATIVE_LATENCY",
        "INVALID_TYPE",
        "NEGATIVE_VALUE",
    } <= codes
