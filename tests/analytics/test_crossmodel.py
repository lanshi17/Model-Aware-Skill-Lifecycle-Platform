"""Cross-model pairwise differences and cluster bootstrap intervals."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from skill_lifecycle.analytics.ingest import ingest_directory
from skill_lifecycle.analytics.report import build_analysis, write_report
from skill_lifecycle.analytics.store import AnalysisStore
from skill_lifecycle.cli import main
from skill_lifecycle.domain.evaluation import RunConfig


def _record(
    *,
    task_set: str,
    model: str,
    config: RunConfig,
    case_id: str,
    quality: float,
    cost: float,
    latency: int,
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
        "cost_usd": cost,
        "latency_ms": latency,
        "tool_calls": 1,
        "human_interventions": 0,
        "regression": False,
        "safety_violation": False,
        "trace_ref": f"trace/{task_set}/{model}/{config.value}/{case_id}",
        "artifact_ref": f"artifact/{task_set}/{model}/{config.value}",
        "run_id": "run-1",
        "comparison_id": f"m0->{model}",
        "old_model_id": "m0",
        "new_model_id": model,
    }


def _write_task_set(
    root: Path,
    task_set: str,
    *,
    include_baselines: bool,
) -> None:
    rows: list[dict[str, Any]] = []
    for model, quality, cost, latency in (
        ("model-a", 0.8, 0.20, 100),
        ("model-b", 0.6, 0.10, 200),
    ):
        if include_baselines:
            for index in range(4):
                rows.append(
                    _record(
                        task_set=task_set,
                        model=model,
                        config=RunConfig.NEW_NO_SKILL,
                        case_id=f"b{index}",
                        quality=0.5,
                        cost=0.10,
                        latency=100,
                    )
                )
        for index in range(4):
            rows.append(
                _record(
                    task_set=task_set,
                    model=model,
                    config=RunConfig.NEW_CORE_ADAPTER,
                    case_id=f"c{index}",
                    quality=quality,
                    cost=cost,
                    latency=latency,
                )
            )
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


def test_cross_model_quality_cost_p95_and_baseline_adjusted_differences(
    tmp_path: Path,
) -> None:
    input_dir = tmp_path / "input"
    _write_task_set(input_dir, "ts1", include_baselines=True)
    _write_task_set(input_dir, "ts2", include_baselines=True)
    database = tmp_path / "analysis.db"
    _ingest(input_dir, database)

    with AnalysisStore(database) as store:
        analysis = build_analysis(
            store, bootstrap_samples=200, seed=42, cost_threshold_pct=25.0
        )
    row = next(
        item
        for item in analysis.model_comparisons
        if item.config == RunConfig.NEW_CORE_ADAPTER.value
        and item.model_a == "model-a"
        and item.model_b == "model-b"
    )

    assert row.task_sets == ("ts1", "ts2")
    assert row.n_a == row.n_b == 8
    assert row.quality_delta == pytest.approx(0.2)
    assert row.quality_ci_low is not None and row.quality_ci_low > 0
    assert row.quality_significance == "SIGNIFICANT_A_HIGHER"
    assert row.cost_per_success_delta == pytest.approx(0.1)
    assert row.cost_ci_low is not None and row.cost_ci_low > 0
    assert row.cost_significance == "SIGNIFICANT_A_HIGHER"
    assert row.p95_delta == -100
    assert row.p95_ci_high is not None and row.p95_ci_high < 0
    assert row.p95_significance == "SIGNIFICANT_A_LOWER"
    assert row.baseline_status == "OK"
    assert row.baseline_quality_lift_a == pytest.approx(0.3)
    assert row.baseline_quality_lift_b == pytest.approx(0.1)
    assert row.baseline_quality_lift_delta == pytest.approx(0.2)
    assert row.baseline_p95_change_delta == -100

    output = tmp_path / "report"
    write_report(
        analysis,
        output,
        seed=42,
        bootstrap_samples=200,
        cost_threshold_pct=25.0,
    )
    markdown = (output / "report.md").read_text(encoding="utf-8")
    assert "Cross-model comparisons" in markdown
    assert row.comparison_id in markdown
    assert "SIGNIFICANT_A_HIGHER" in markdown
    assert (output / "model-comparison-by-task-set.csv").exists()


def test_missing_baseline_blanks_adjusted_values_but_not_raw_intervals(
    tmp_path: Path,
) -> None:
    input_dir = tmp_path / "input"
    _write_task_set(input_dir, "ts1", include_baselines=False)
    _write_task_set(input_dir, "ts2", include_baselines=False)
    database = tmp_path / "analysis.db"
    _ingest(input_dir, database)

    with AnalysisStore(database) as store:
        analysis = build_analysis(
            store, bootstrap_samples=100, seed=42, cost_threshold_pct=25.0
        )
    row = next(
        item
        for item in analysis.model_comparisons
        if item.config == RunConfig.NEW_CORE_ADAPTER.value
    )

    assert row.baseline_status == "MISSING_BASELINE"
    assert row.status == "RAW_COMPUTED_BASELINE_ADJUSTED_NOT_COMPUTABLE"
    assert row.missing_baseline_task_sets == ("ts1", "ts2")
    assert row.baseline_quality_lift_a is None
    assert row.baseline_quality_lift_b is None
    assert row.baseline_quality_lift_delta is None
    assert row.baseline_p95_change_delta is None
    # Raw same-config comparison is still valid across the two task sets.
    assert row.quality_ci_low is not None
    assert row.quality_ci_high is not None

    output = tmp_path / "report"
    write_report(
        analysis,
        output,
        seed=42,
        bootstrap_samples=100,
        cost_threshold_pct=25.0,
    )
    lines = (output / "model-comparisons.csv").read_text(encoding="utf-8").splitlines()
    header = lines[0].split(",")
    values = next(line for line in lines[1:] if "new-model+core-adapter" in line).split(",")
    record = dict(zip(header, values, strict=True))
    assert record["baseline_status"] == "MISSING_BASELINE"
    assert record["baseline_quality_lift_delta_a_minus_b"] == ""
    assert record["baseline_p95_change_delta_a_minus_b_ms"] == ""


def test_compare_subcommand_writes_report_and_csv(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    input_dir = tmp_path / "input"
    _write_task_set(input_dir, "ts1", include_baselines=True)
    _write_task_set(input_dir, "ts2", include_baselines=True)
    database = tmp_path / "compare.db"
    _ingest(input_dir, database)
    output = tmp_path / "compare-report"

    exit_code = main(
        [
            "compare",
            str(database),
            "--output-dir",
            str(output),
            "--bootstrap",
            "20",
            "--seed",
            "7",
        ]
    )

    assert exit_code == 0
    stdout = capsys.readouterr().out
    assert "report written:" in stdout
    assert "model_comparisons=2" in stdout
    assert (output / "report.md").exists()
    assert (output / "model-comparisons.csv").exists()
    assert (output / "model-comparison-by-task-set.csv").exists()


def test_single_task_set_cross_model_intervals_are_not_computable(
    tmp_path: Path,
) -> None:
    input_dir = tmp_path / "input"
    _write_task_set(input_dir, "ts1", include_baselines=True)
    database = tmp_path / "analysis.db"
    _ingest(input_dir, database)

    with AnalysisStore(database) as store:
        analysis = build_analysis(
            store, bootstrap_samples=100, seed=42, cost_threshold_pct=25.0
        )
    row = next(
        item
        for item in analysis.model_comparisons
        if item.config == RunConfig.NEW_CORE_ADAPTER.value
    )

    assert row.status == "POINT_ONLY_INSUFFICIENT_TASK_SETS"
    assert row.quality_delta == pytest.approx(0.2)
    assert row.quality_ci_low is None and row.quality_ci_high is None
    assert row.cost_ci_low is None and row.cost_ci_high is None
    assert row.p95_ci_low is None and row.p95_ci_high is None
    assert row.quality_significance == "NOT_COMPUTABLE_FEWER_THAN_2_TASK_SETS"
    assert row.p95_significance == "NOT_COMPUTABLE_FEWER_THAN_2_TASK_SETS"
    assert row.cost_significance == "NOT_COMPUTABLE_FEWER_THAN_2_TASK_SETS"
