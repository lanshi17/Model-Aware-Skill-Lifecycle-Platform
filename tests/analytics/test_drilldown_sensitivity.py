"""Task-set drill-down, quality declines, and leave-one-out sensitivity."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from skill_lifecycle.analytics.ingest import ingest_directory
from skill_lifecycle.analytics.report import build_analysis, write_report
from skill_lifecycle.analytics.store import AnalysisStore
from skill_lifecycle.domain.evaluation import RunConfig


def _record(
    *,
    task_set: str,
    model: str,
    config: RunConfig,
    case_id: str,
    quality: float,
    latency: int = 100,
) -> dict[str, Any]:
    return {
        "task_set_id": task_set,
        "evaluator_id": "ev1",
        "model_id": model,
        "config": config.value,
        "asset_version": "1.0.0" if config is not RunConfig.NEW_NO_SKILL else None,
        "workflow_version": None,
        "case_id": case_id,
        "success": True,
        "quality": quality,
        "cost_usd": 0.1,
        "latency_ms": latency,
        "tool_calls": 1,
        "human_interventions": 0,
        "regression": False,
        "safety_violation": False,
        "trace_ref": f"trace/{case_id}",
        "artifact_ref": f"artifact/{task_set}/{model}/{config.value}",
        "run_id": "run-1",
        "comparison_id": "m0->m1",
        "old_model_id": "m0",
        "new_model_id": model,
    }


def _write_rows(root: Path, task_set: str, rows: list[dict[str, Any]]) -> None:
    path = root / f"{task_set}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8"
    )


def _ingest(root: Path, database: Path) -> None:
    with AnalysisStore(database) as store:
        result = ingest_directory(root, store)
    assert result.case_records.quarantined == 0
    assert result.case_records.conflicts == 0


def test_task_set_metrics_pool_models_and_top_five_declines_are_limited(
    tmp_path: Path,
) -> None:
    input_dir = tmp_path / "input"
    rows: list[dict[str, Any]] = []
    for model, latency in (("model-a", 100), ("model-b", 200)):
        for index in range(7):
            rows.append(
                _record(
                    task_set="ts1",
                    model=model,
                    config=RunConfig.NEW_NO_SKILL,
                    case_id=f"c{index:02d}",
                    quality=0.9,
                    latency=latency,
                )
            )
            rows.append(
                _record(
                    task_set="ts1",
                    model=model,
                    config=RunConfig.NEW_CORE_ADAPTER,
                    case_id=f"c{index:02d}",
                    quality=0.1 + index * 0.1,
                    latency=latency,
                )
            )
    _write_rows(input_dir, "ts1", rows)
    database = tmp_path / "drill.db"
    _ingest(input_dir, database)

    with AnalysisStore(database) as store:
        analysis = build_analysis(
            store,
            bootstrap_samples=10,
            seed=42,
            cost_threshold_pct=25.0,
            sensitivity_samples=10,
        )
    core = next(
        row
        for row in analysis.task_set_metrics
        if row.config == RunConfig.NEW_CORE_ADAPTER.value
    )
    assert core.task_set_id == "ts1"
    assert core.n_cases == 14
    assert core.successful_cases == 14
    assert core.model_ids == "model-a;model-b"
    assert core.latency_p50_ms == 100
    assert core.latency_p95_ms == 200
    assert core.quality_mean == pytest.approx(
        sum(0.1 + index * 0.1 for index in range(7)) / 7
    )

    declines = analysis.quality_declines
    assert len(declines) == 10  # top five for each of two models
    for model in ("model-a", "model-b"):
        model_rows = [row for row in declines if row.model_id == model]
        assert [row.rank for row in model_rows] == [1, 2, 3, 4, 5]
        assert model_rows[0].case_id == "c00"
        assert model_rows[0].quality_delta == pytest.approx(-0.8)

    output = tmp_path / "report"
    write_report(
        analysis,
        output,
        seed=42,
        bootstrap_samples=10,
        cost_threshold_pct=25.0,
    )
    assert (output / "task-set-metrics.csv").exists()
    assert (output / "quality-regressions.csv").exists()
    markdown = (output / "report.md").read_text(encoding="utf-8")
    assert "Task-set drill-down" in markdown
    assert "Top quality declines within each task set" in markdown
    assert "c00" in markdown


def test_missing_baseline_does_not_create_zero_quality_decline(
    tmp_path: Path,
) -> None:
    input_dir = tmp_path / "input"
    rows = [
        _record(
            task_set="ts-no-baseline",
            model="model-a",
            config=RunConfig.NEW_CORE_ADAPTER,
            case_id="c1",
            quality=0.2,
        )
    ]
    _write_rows(input_dir, "ts-no-baseline", rows)
    database = tmp_path / "missing-baseline.db"
    _ingest(input_dir, database)

    with AnalysisStore(database) as store:
        analysis = build_analysis(
            store,
            bootstrap_samples=10,
            seed=42,
            cost_threshold_pct=25.0,
            sensitivity_samples=10,
        )
    assert len(analysis.task_set_metrics) == 1
    assert analysis.quality_declines == ()


def _write_sensitivity_task_set(
    root: Path, task_set: str, lift: float
) -> None:
    rows: list[dict[str, Any]] = []
    for model, config_quality in (
        ("model-a", 0.5 + lift),
        ("model-b", 0.5),
    ):
        for index in range(4):
            rows.append(
                _record(
                    task_set=task_set,
                    model=model,
                    config=RunConfig.NEW_NO_SKILL,
                    case_id=f"b{index}",
                    quality=0.5,
                )
            )
            rows.append(
                _record(
                    task_set=task_set,
                    model=model,
                    config=RunConfig.NEW_CORE_ADAPTER,
                    case_id=f"c{index}",
                    quality=config_quality,
                )
            )
    _write_rows(root, task_set, rows)


def test_leave_one_out_recomputes_and_flags_changed_conclusion(
    tmp_path: Path,
) -> None:
    input_dir = tmp_path / "input"
    for task_set, lift in (("ts1", 0.4), ("ts2", 0.4), ("ts3", -0.4)):
        _write_sensitivity_task_set(input_dir, task_set, lift)
    database = tmp_path / "sensitivity.db"
    _ingest(input_dir, database)

    with AnalysisStore(database) as store:
        analysis = build_analysis(
            store,
            bootstrap_samples=20,
            seed=42,
            cost_threshold_pct=25.0,
            sensitivity_samples=20,
        )

    assert analysis.sensitivity_status == "COMPUTED"
    lift_summary = next(
        row
        for row in analysis.sensitivity_summaries
        if row.analysis_type == "lift" and row.label == "model-a/new-model+core-adapter"
    )
    assert lift_summary.stable is False
    assert "ts3" in lift_summary.changed_task_sets
    omitted_ts3 = next(
        row
        for row in analysis.sensitivity_rows
        if row.analysis_type == "lift"
        and row.target_id == lift_summary.target_id
        and row.omitted_task_set == "ts3"
    )
    assert omitted_ts3.conclusion_changed is True
    assert omitted_ts3.ci_low is not None and omitted_ts3.ci_low > 0

    cross_summary = next(
        row
        for row in analysis.sensitivity_summaries
        if row.analysis_type == "cross_model"
        and "model-a vs model-b" in row.label
        and "core-adapter" in row.label
    )
    assert cross_summary.stable is False
    assert "ts3" in cross_summary.changed_task_sets


def test_leave_one_out_is_not_applicable_below_three_task_sets(
    tmp_path: Path,
) -> None:
    input_dir = tmp_path / "input"
    _write_sensitivity_task_set(input_dir, "ts1", 0.2)
    _write_sensitivity_task_set(input_dir, "ts2", 0.3)
    database = tmp_path / "sensitivity-na.db"
    _ingest(input_dir, database)

    with AnalysisStore(database) as store:
        analysis = build_analysis(
            store,
            bootstrap_samples=10,
            seed=42,
            cost_threshold_pct=25.0,
            sensitivity_samples=10,
        )
    assert analysis.sensitivity_status == "NOT_APPLICABLE_FEWER_THAN_3_TASK_SETS"
    assert analysis.sensitivity_summaries
    assert all(
        row.status == "NOT_APPLICABLE_FEWER_THAN_3_TASK_SETS"
        for row in analysis.sensitivity_summaries
    )
    assert all(row.stable is None for row in analysis.sensitivity_summaries)
    assert all(row.ci_low is None for row in analysis.sensitivity_rows)
