"""Model-upgrade comparison rules and lift computation."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from skill_lifecycle.domain.errors import ComparisonError
from skill_lifecycle.domain.evaluation import (
    EvaluationRun,
    RunConfig,
    RunMetrics,
    UpgradeComparison,
)


def _metrics(quality: float) -> RunMetrics:
    return RunMetrics(
        quality=quality,
        success_rate=0.9,
        cost_usd=1.0,
        latency_p50_ms=500,
        latency_p95_ms=1_000,
        tool_calls=12,
        human_interventions=1,
        regressions=0,
        safety_violations=0,
    )


def _run(
    config: RunConfig,
    quality: float,
    *,
    model_id: str | None = None,
    task_set: str = "medical-qa-v3",
) -> EvaluationRun:
    resolved_model = model_id
    if resolved_model is None:
        resolved_model = (
            "claude-prev" if config is RunConfig.OLD_MODEL_OLD_SKILL else "claude-next"
        )
    return EvaluationRun(
        config=config,
        model_id=resolved_model,
        asset_version=None if config is RunConfig.NEW_NO_SKILL else "1.2.0",
        workflow_version="2.0.0" if config is RunConfig.NEW_OPTIMIZED_WORKFLOW else None,
        task_set_id=task_set,
        evaluator_id="grader-v1",
        metrics=_metrics(quality),
        artifact_ref=f"s3://traces/{config.value}",
    )


def _runs() -> list[EvaluationRun]:
    return [
        _run(RunConfig.OLD_MODEL_OLD_SKILL, 0.60),
        _run(RunConfig.NEW_NO_SKILL, 0.55),
        _run(RunConfig.NEW_OLD_SKILL, 0.70),
        _run(RunConfig.NEW_CORE_ONLY, 0.65),
        _run(RunConfig.NEW_CORE_ADAPTER, 0.78),
        _run(RunConfig.NEW_OPTIMIZED_WORKFLOW, 0.80),
    ]


def _comparison(runs: list[EvaluationRun] | None = None) -> UpgradeComparison:
    return UpgradeComparison(
        old_model_id="claude-prev",
        new_model_id="claude-next",
        runs=tuple(runs if runs is not None else _runs()),
    )


def test_skill_lift_measures_against_no_skill_baseline() -> None:
    comparison = _comparison()
    assert comparison.skill_lift(RunConfig.NEW_OLD_SKILL) == pytest.approx(0.15)
    assert comparison.skill_lift(RunConfig.NEW_CORE_ONLY) == pytest.approx(0.10)
    assert comparison.skill_lift(RunConfig.NEW_CORE_ADAPTER) == pytest.approx(0.23)


def test_baseline_has_no_lift() -> None:
    with pytest.raises(ComparisonError):
        _comparison().skill_lift(RunConfig.NEW_NO_SKILL)


def test_missing_config_is_rejected() -> None:
    runs = [run for run in _runs() if run.config is not RunConfig.NEW_CORE_ONLY]
    with pytest.raises(ValidationError):
        _comparison(runs)


def test_new_config_on_old_model_is_rejected() -> None:
    runs = [
        _run(run.config, run.metrics.quality, model_id="claude-prev")
        if run.config is RunConfig.NEW_CORE_ADAPTER
        else run
        for run in _runs()
    ]
    with pytest.raises(ValidationError):
        _comparison(runs)


def test_mixed_task_sets_are_rejected() -> None:
    runs = _runs()
    runs[-1] = _run(
        RunConfig.NEW_OPTIMIZED_WORKFLOW, 0.80, task_set="another-task-set"
    )
    with pytest.raises(ValidationError):
        _comparison(runs)


def test_duplicate_config_is_rejected() -> None:
    runs = [*_runs(), _run(RunConfig.NEW_NO_SKILL, 0.50)]
    with pytest.raises(ValidationError):
        _comparison(runs)


def test_delta_reports_difference_from_baseline() -> None:
    delta = _comparison().delta(RunConfig.NEW_CORE_ADAPTER)
    assert delta.quality == pytest.approx(0.23)
    assert delta.latency_p95_ms == 0
    assert delta.regressions == 0
