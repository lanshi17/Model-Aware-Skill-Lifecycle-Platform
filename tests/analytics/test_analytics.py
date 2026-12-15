"""End-to-end coverage for ingestion, DQ, recompute, lift, and reports."""

from __future__ import annotations

import csv
import hashlib
import json
import os
from collections import Counter
from collections.abc import Sequence
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from skill_lifecycle.analytics.ingest import ingest_directory
from skill_lifecycle.analytics.metrics import (
    COST_ABS_TOLERANCE,
    QUALITY_ABS_TOLERANCE,
    SUCCESS_ABS_TOLERANCE,
)
from skill_lifecycle.analytics.report import build_analysis, write_report
from skill_lifecycle.analytics.store import AnalysisStore
from skill_lifecycle.cli import main
from skill_lifecycle.demo.synthetic import generate_dataset
from skill_lifecycle.domain.evaluation import NEW_MODEL_CONFIGS, RunConfig
from skill_lifecycle.execution.models import HarnessOutcome
from skill_lifecycle.execution.replay import aggregate

_FIXED_NOW = datetime(2026, 1, 1, tzinfo=UTC)


def case_record(**overrides: Any) -> dict[str, Any]:
    record: dict[str, Any] = {
        "task_set_id": "ts1",
        "evaluator_id": "ev1",
        "model_id": "m1",
        "config": RunConfig.NEW_CORE_ADAPTER.value,
        "asset_version": "1.0.0",
        "workflow_version": None,
        "case_id": "c1",
        "success": True,
        "quality": 0.8,
        "cost_usd": 0.10,
        "latency_ms": 10,
        "tool_calls": 2,
        "human_interventions": 0,
        "regression": False,
        "safety_violation": False,
        "trace_ref": "trace-1",
        "artifact_ref": "artifact/ts1/core-adapter",
        "run_id": "run-1",
        "comparison_id": "m0->m1",
        "old_model_id": "m0",
        "new_model_id": "m1",
    }
    record.update(overrides)
    return record


def baseline_record(**overrides: Any) -> dict[str, Any]:
    record = case_record(
        config=RunConfig.NEW_NO_SKILL.value,
        asset_version=None,
        quality=0.5,
        success=False,
        artifact_ref="artifact/ts1/no-skill",
    )
    record.update(overrides)
    return record


def write_jsonl(path: Path, rows: Sequence[dict[str, Any] | str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines: list[str] = []
    for row in rows:
        text = row if isinstance(row, str) else json.dumps(row)
        lines.append(text if text.endswith("\n") else text + "\n")
    path.write_text("".join(lines), encoding="utf-8")


def summary_run_from_records(
    records: list[dict[str, Any]],
) -> dict[str, Any]:
    first = records[0]
    outcomes = [
        HarnessOutcome(
            success=record["success"],
            quality=record["quality"],
            cost_usd=record["cost_usd"],
            latency_ms=record["latency_ms"],
            tool_calls=record["tool_calls"],
            human_interventions=record["human_interventions"],
            regression=record["regression"],
            safety_violation=record["safety_violation"],
            trace_ref=record["trace_ref"],
        )
        for record in records
    ]
    metrics = aggregate(outcomes).model_dump(mode="json")
    return {
        "config": first["config"],
        "model_id": first["model_id"],
        "asset_version": first.get("asset_version"),
        "workflow_version": first.get("workflow_version"),
        "task_set_id": first["task_set_id"],
        "evaluator_id": first["evaluator_id"],
        "metrics": metrics,
        "artifact_ref": first.get("artifact_ref", "artifact/run"),
    }


def write_summary(
    path: Path,
    runs: list[dict[str, Any]],
    *,
    old_model_id: str = "m0",
    new_model_id: str = "m1",
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "comparison": {
                    "old_model_id": old_model_id,
                    "new_model_id": new_model_id,
                    "runs": runs,
                },
                "traces": {},
            },
            indent=2,
        ),
        encoding="utf-8",
    )


def run_ingest(
    input_dir: Path,
    database: Path,
    *,
    batch_id: str | None = None,
) -> Any:
    with AnalysisStore(database) as store:
        return ingest_directory(
            input_dir,
            store,
            batch_id=batch_id,
            now=_FIXED_NOW,
        )


def build(database: Path, *, samples: int = 200, seed: int = 42) -> Any:
    with AnalysisStore(database) as store:
        return build_analysis(
            store,
            bootstrap_samples=samples,
            seed=seed,
            cost_threshold_pct=25.0,
        )


def lift_for(analysis: Any, model: str, config: RunConfig) -> Any:
    return next(
        lift
        for lift in analysis.lifts
        if lift.model_id == model and lift.config == config.value
    )


def read_csv(path: Path) -> list[dict[str, str]]:
    with path.open(encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


def test_ingest_persists_fact_source_hash_and_batch(tmp_path: Path) -> None:
    input_dir = tmp_path / "input"
    rows = [case_record(case_id="c1"), case_record(case_id="c2", quality=0.9)]
    write_jsonl(input_dir / "cases.jsonl", rows)
    write_summary(
        input_dir / "summary.json", [summary_run_from_records(rows)]
    )
    database = tmp_path / "analysis.db"

    result = run_ingest(input_dir, database, batch_id="batch-1")

    assert result.case_records.total == 2
    assert result.case_records.accepted == 2
    assert result.case_records.conserved
    assert result.summary_runs.accepted == 1
    with AnalysisStore(database) as store:
        facts = store.all_facts()
        files = store.source_files()
        batches = store.batches()
    assert len(facts) == 2
    assert [fact.source_line for fact in facts] == [1, 2]
    assert facts[0].source_path == "cases.jsonl"
    assert len(facts[0].source_hash) == 64
    assert facts[0].first_batch_id == "batch-1"
    assert files[0].content_hash == hashlib.sha256(
        (input_dir / "cases.jsonl").read_bytes()
    ).hexdigest()
    assert batches[0].accepted == 2


def test_reingest_same_content_is_idempotent_even_if_mtime_changes(
    tmp_path: Path,
) -> None:
    input_dir = tmp_path / "input"
    path = input_dir / "cases.jsonl"
    write_jsonl(path, [case_record(case_id="c1")])
    database = tmp_path / "analysis.db"
    first = run_ingest(input_dir, database)
    assert first.case_records.accepted == 1

    future = datetime(2030, 1, 1, tzinfo=UTC).timestamp()
    os.utime(path, (future, future))
    second = run_ingest(input_dir, database)

    assert second.files_skipped == 1
    assert second.case_records.total == 1
    assert second.case_records.skipped == 1
    assert second.case_records.accepted == 0
    with AnalysisStore(database) as store:
        assert len(store.all_facts()) == 1


def test_same_natural_key_conflict_keeps_first_and_quarantines_incoming(
    tmp_path: Path,
) -> None:
    input_dir = tmp_path / "input"
    write_jsonl(input_dir / "cases.jsonl", [case_record(quality=0.8)])
    database = tmp_path / "analysis.db"
    run_ingest(input_dir, database, batch_id="batch-first")

    write_jsonl(
        input_dir / "conflict.jsonl",
        [case_record(quality=0.9, trace_ref="changed-trace")],
    )
    second = run_ingest(input_dir, database, batch_id="batch-second")

    assert second.case_records.conflicts == 1
    assert second.case_records.accepted == 0
    assert second.case_records.conserved
    with AnalysisStore(database) as store:
        facts = store.all_facts()
        quarantine = store.all_quarantine()
    assert len(facts) == 1
    assert facts[0].quality == pytest.approx(0.8)
    conflict = next(
        item
        for item in quarantine
        if item.reason_code == "NATURAL_KEY_CONFLICT"
        and item.category == "conflict"
    )
    assert conflict.source_path == "conflict.jsonl"
    assert conflict.line_number == 1
    assert conflict.batch_id == "batch-second"
    assert "fact_id=1" in conflict.detail


def test_dirty_data_reasons_and_count_conservation(tmp_path: Path) -> None:
    input_dir = tmp_path / "input"
    rows: list[dict[str, Any] | str] = [
        "{not json",
        case_record(case_id="missing-case"),
    ]
    missing = case_record(case_id="missing-field")
    del missing["case_id"]
    rows[1] = missing
    rows.extend(
        [
            case_record(case_id="quality-bad", quality=1.5),
            case_record(case_id="success-bad", success=2),
            case_record(case_id="cost-bad", cost_usd=-0.1),
            case_record(case_id="latency-bad", latency_ms=-5),
            case_record(case_id="task-bad", task_set_id="other-ts"),
            case_record(case_id="evaluator-bad", evaluator_id="other-ev"),
            case_record(
                case_id="model-bad",
                config=RunConfig.NEW_NO_SKILL.value,
                asset_version=None,
                model_id="m0",
            ),
            case_record(case_id="valid-a"),
            case_record(case_id="valid-b"),
        ]
    )
    duplicate_first = case_record(case_id="dup-key", quality=0.6)
    duplicate_second = case_record(case_id="dup-key", quality=0.7)
    rows.extend([duplicate_first, duplicate_second])
    duplicate_case_first = case_record(case_id="dup-case", asset_version="1.0.0")
    duplicate_case_second = case_record(case_id="dup-case", asset_version="2.0.0")
    rows.extend([duplicate_case_first, duplicate_case_second])
    incomplete = case_record(case_id="incomplete")
    del incomplete["asset_version"]
    rows.append(incomplete)
    oversized = case_record(case_id="oversized", quality=10**400)
    rows.append(oversized)
    missing_trace = case_record(case_id="missing-trace")
    del missing_trace["trace_ref"]
    rows.append(missing_trace)
    write_jsonl(input_dir / "dirty.jsonl", rows)

    bad_latency = {
        "config": RunConfig.NEW_OLD_SKILL.value,
        "model_id": "m1",
        "asset_version": "1.0.0",
        "workflow_version": None,
        "task_set_id": "ts1",
        "evaluator_id": "ev1",
        "artifact_ref": "artifact/bad-latency",
        "metrics": {
            "quality": 0.5,
            "success_rate": 0.5,
            "cost_usd": 1.0,
            "latency_p50_ms": 100,
            "latency_p95_ms": 1,
            "tool_calls": 1,
            "human_interventions": 0,
            "regressions": 0,
            "safety_violations": 0,
        },
    }
    write_summary(input_dir / "bad-summary.json", [bad_latency])
    database = tmp_path / "analysis.db"

    result = run_ingest(input_dir, database)

    counts = result.case_records
    assert counts.total == len(rows)
    assert counts.accepted + counts.quarantined + counts.conflicts + counts.skipped == (
        counts.total
    )
    assert counts.conserved
    assert result.summary_runs.quarantined == 1
    with AnalysisStore(database) as store:
        quarantine = store.all_quarantine()
    reason_codes = {item.reason_code for item in quarantine}
    expected = {
        "PARSE_ERROR",
        "MISSING_FIELD",
        "QUALITY_OUT_OF_RANGE",
        "SUCCESS_OUT_OF_RANGE",
        "NEGATIVE_COST",
        "NEGATIVE_LATENCY",
        "INCONSISTENT_TASK_SET",
        "INCONSISTENT_EVALUATOR",
        "MODEL_CONFIG_MISMATCH",
        "DUPLICATE_NATURAL_KEY",
        "DUPLICATE_CASE_ID",
        "INCOMPLETE_CONFIG",
        "INVALID_VALUE",
        "LATENCY_ORDER",
    }
    assert expected <= reason_codes
    row_issues = [item for item in quarantine if item.category != "group_issue"]
    assert all(item.source_path and item.line_number >= 1 for item in row_issues)

    output = tmp_path / "dq-report"
    analysis = build(database)
    write_report(
        analysis,
        output,
        seed=42,
        bootstrap_samples=20,
        cost_threshold_pct=25.0,
    )
    quarantine_rows = read_csv(output / "quarantine.csv")
    locations = [
        (row["category"], row["source_file"], row["line_number"])
        for row in quarantine_rows
    ]
    assert len(locations) == len(set(locations))
    conflict_row = next(
        row
        for row in quarantine_rows
        if row["reason_code"] == "NATURAL_KEY_CONFLICT"
    )
    assert "DUPLICATE_NATURAL_KEY" in conflict_row["reason_codes"]
    assert (output / "group-issues.csv").exists()


def test_missing_baseline_and_incomplete_config_remain_blank(tmp_path: Path) -> None:
    input_dir = tmp_path / "input"
    records = [case_record(case_id=f"c{i}") for i in range(3)]
    write_jsonl(input_dir / "core.jsonl", records)
    write_summary(
        input_dir / "summary.json", [summary_run_from_records(records)]
    )
    database = tmp_path / "analysis.db"
    run_ingest(input_dir, database)

    analysis = build(database)
    lift = lift_for(analysis, "m1", RunConfig.NEW_CORE_ADAPTER)

    assert lift.quality_lift is None
    assert lift.quality_ci_low is None
    assert lift.status == "MISSING_BASELINE"
    assert lift.decision == "NOT_EVALUABLE_MISSING_BASELINE"
    assert "MISSING_BASELINE" in {item.reason_code for item in analysis.quarantines}
    assert "INCOMPLETE_CONFIG" in {item.reason_code for item in analysis.quarantines}

    output = tmp_path / "report"
    write_report(
        analysis,
        output,
        seed=42,
        bootstrap_samples=20,
        cost_threshold_pct=25.0,
    )
    lift_rows = read_csv(output / "lift.csv")
    row = next(item for item in lift_rows if item["config"] == lift.config)
    assert row["quality_lift"] == ""
    assert row["quality_ci_low_2_5"] == ""
    assert row["n_baseline"] == "0"


def test_recompute_metrics_and_detect_tampered_summary(tmp_path: Path) -> None:
    records = [
        case_record(
            case_id=f"c{i}",
            quality=quality,
            success=success,
            cost_usd=cost,
            latency_ms=latency,
            tool_calls=tools,
            human_interventions=human,
            regression=regression,
            safety_violation=safety,
        )
        for i, (quality, success, cost, latency, tools, human, regression, safety) in enumerate(
            [
                (0.5, False, 0.1, 10, 1, 0, True, False),
                (0.7, True, 0.2, 20, 2, 1, False, True),
                (0.9, True, 0.3, 30, 3, 0, False, False),
                (1.0, True, 0.4, 40, 4, 2, False, False),
            ]
        )
    ]
    summary = summary_run_from_records(records)
    input_dir = tmp_path / "input"
    write_jsonl(input_dir / "cases.jsonl", records)
    write_summary(input_dir / "summary.json", [summary])
    database = tmp_path / "analysis.db"
    run_ingest(input_dir, database)

    analysis = build(database)
    group = analysis.groups[0]
    assert group.n_cases == 4
    assert group.quality_mean == pytest.approx(0.775)
    assert group.success_rate == pytest.approx(0.75)
    assert group.cost_total == pytest.approx(1.0)
    assert group.latency_p50_ms == 20
    assert group.latency_p95_ms == 40
    assert group.tool_calls_total == 10
    assert group.human_interventions_total == 3
    assert group.regressions == 1
    assert group.regression_rate == pytest.approx(0.25)
    assert group.safety_violations == 1
    assert len(analysis.mismatches) == 0

    tampered = json.loads(json.dumps(summary))
    tampered["metrics"]["quality"] = 0.9
    tampered["metrics"]["tool_calls"] = 99
    tampered["metrics"]["latency_p95_ms"] = 41
    tampered_dir = tmp_path / "tampered-input"
    write_jsonl(tampered_dir / "cases.jsonl", records)
    write_summary(tampered_dir / "summary.json", [tampered])
    tampered_db = tmp_path / "tampered.db"
    run_ingest(tampered_dir, tampered_db)
    tampered_analysis = build(tampered_db)
    mismatched = {item.metric for item in tampered_analysis.mismatches}
    assert {"quality", "tool_calls", "latency_p95_ms"} <= mismatched

    output = tmp_path / "quality-report"
    write_report(
        tampered_analysis,
        output,
        seed=42,
        bootstrap_samples=20,
        cost_threshold_pct=25.0,
    )
    quality_rows = read_csv(output / "quality-report.csv")
    mismatch_rows = [
        row for row in quality_rows if row["report_type"] == "metric_mismatch"
    ]
    assert {row["metric"] for row in mismatch_rows} >= {
        "quality",
        "tool_calls",
        "latency_p95_ms",
    }
    assert any(row["group_id"] for row in mismatch_rows)


@pytest.mark.parametrize(
    ("metric", "delta", "expected_match"),
    [
        ("quality", QUALITY_ABS_TOLERANCE / 2, True),
        ("quality", QUALITY_ABS_TOLERANCE * 2, False),
        ("success_rate", SUCCESS_ABS_TOLERANCE / 2, True),
        ("success_rate", SUCCESS_ABS_TOLERANCE * 2, False),
        ("cost_usd", COST_ABS_TOLERANCE / 2, True),
        ("cost_usd", COST_ABS_TOLERANCE * 2, False),
    ],
)
def test_summary_float_tolerance_boundaries(
    tmp_path: Path,
    metric: str,
    delta: float,
    expected_match: bool,
) -> None:
    records = [case_record(case_id="c1")]
    summary = summary_run_from_records(records)
    summary["metrics"][metric] += delta
    input_dir = tmp_path / f"input-{metric}-{delta}"
    write_jsonl(input_dir / "cases.jsonl", records)
    write_summary(input_dir / "summary.json", [summary])
    database = tmp_path / f"db-{metric}-{delta}.db"
    run_ingest(input_dir, database)
    analysis = build(database)
    comparison = next(
        item for item in analysis.comparisons if item.metric == metric
    )
    assert comparison.match is expected_match


def test_decimal_cost_tolerance_boundary_is_not_rejected_by_float_error(
    tmp_path: Path,
) -> None:
    records = [case_record(case_id="c1", cost_usd=0.1)]
    summary = summary_run_from_records(records)
    summary["metrics"]["cost_usd"] = 0.100001
    input_dir = tmp_path / "input"
    write_jsonl(input_dir / "cases.jsonl", records)
    write_summary(input_dir / "summary.json", [summary])
    database = tmp_path / "boundary.db"
    run_ingest(input_dir, database)

    analysis = build(database)
    cost_comparison = next(
        item for item in analysis.comparisons if item.metric == "cost_usd"
    )
    assert cost_comparison.absolute_difference == pytest.approx(1e-6, abs=1e-16)
    assert cost_comparison.match is True


@pytest.mark.parametrize(
    "field", ["asset_version", "workflow_version", "trace_ref"]
)
def test_nullable_output_keys_are_still_required_on_ingest(
    tmp_path: Path, field: str
) -> None:
    record = baseline_record(case_id="c1")
    del record[field]
    input_dir = tmp_path / field
    write_jsonl(input_dir / "cases.jsonl", [record])
    database = tmp_path / f"{field}.db"

    result = run_ingest(input_dir, database)

    assert result.case_records.accepted == 0
    assert result.case_records.quarantined == 1
    with AnalysisStore(database) as store:
        reasons = {item.reason_code for item in store.all_quarantine()}
    assert "MISSING_FIELD" in reasons


def test_summary_runs_are_checked_for_model_and_file_consistency(
    tmp_path: Path,
) -> None:
    input_dir = tmp_path / "input"
    wrong_model = summary_run_from_records(
        [baseline_record(case_id="b0", model_id="m0")]
    )
    correct_core = summary_run_from_records(
        [case_record(case_id="c1", task_set_id="ts1", evaluator_id="ev1")]
    )
    write_summary(
        input_dir / "model-mismatch.json",
        [wrong_model, correct_core],
    )

    ts1_baseline = summary_run_from_records(
        [baseline_record(task_set_id="ts1", evaluator_id="ev1", case_id="b1")]
    )
    ts1_core = summary_run_from_records(
        [case_record(task_set_id="ts1", evaluator_id="ev1", case_id="c2")]
    )
    ts2_other = summary_run_from_records(
        [
            case_record(
                task_set_id="ts2",
                evaluator_id="ev2",
                case_id="c3",
                artifact_ref="artifact/ts2/core",
            )
        ]
    )
    write_summary(
        input_dir / "mixed-scope.json",
        [ts1_baseline, ts1_core, ts2_other],
    )
    database = tmp_path / "summary-context.db"

    result = run_ingest(input_dir, database)

    assert result.summary_runs.total == 5
    assert result.summary_runs.quarantined == 2
    with AnalysisStore(database) as store:
        quarantine = store.all_quarantine()
    codes_by_file: dict[str, set[str]] = {}
    for item in quarantine:
        codes_by_file.setdefault(item.source_path, set()).add(item.reason_code)
    assert "MODEL_CONFIG_MISMATCH" in codes_by_file["model-mismatch.json"]
    assert "INCONSISTENT_TASK_SET" in codes_by_file["mixed-scope.json"]
    assert "INCONSISTENT_EVALUATOR" in codes_by_file["mixed-scope.json"]


def test_jsonl_only_valid_old_and_new_models_are_not_mismatched(
    tmp_path: Path,
) -> None:
    input_dir = tmp_path / "input"
    old_run = case_record(
        case_id="old-case",
        model_id="m0",
        config=RunConfig.OLD_MODEL_OLD_SKILL.value,
        artifact_ref="artifact/old",
    )
    del old_run["old_model_id"]
    del old_run["new_model_id"]
    rows: list[dict[str, Any]] = [old_run]
    for config in RunConfig:
        if config not in NEW_MODEL_CONFIGS:
            continue
        optimized = config is RunConfig.NEW_OPTIMIZED_WORKFLOW
        no_skill = config is RunConfig.NEW_NO_SKILL
        row = case_record(
            case_id=f"case-{config.value}",
            model_id="m1",
            config=config.value,
            asset_version=None if optimized or no_skill else "1.0.0",
            workflow_version="2.0.0" if optimized else None,
            artifact_ref=f"artifact/{config.value}",
        )
        del row["old_model_id"]
        del row["new_model_id"]
        rows.append(row)
    write_jsonl(input_dir / "valid-without-summary.jsonl", rows)
    database = tmp_path / "jsonl-only.db"

    result = run_ingest(input_dir, database)

    assert result.case_records.total == 6
    assert result.case_records.accepted == 6
    assert result.case_records.quarantined == 0
    with AnalysisStore(database) as store:
        assert not any(
            issue.reason_code == "MODEL_CONFIG_MISMATCH"
            for issue in store.all_quarantine()
        )


def test_old_model_mismatch_is_detected_before_old_config_file_is_read(
    tmp_path: Path,
) -> None:
    input_dir = tmp_path / "input"
    wrong_new = baseline_record(case_id="new-1", model_id="m0")
    del wrong_new["old_model_id"]
    del wrong_new["new_model_id"]
    old_run = case_record(
        case_id="old-1",
        model_id="m0",
        config=RunConfig.OLD_MODEL_OLD_SKILL.value,
        artifact_ref="artifact/old",
    )
    del old_run["old_model_id"]
    del old_run["new_model_id"]
    write_jsonl(input_dir / "a-new.jsonl", [wrong_new])
    write_jsonl(input_dir / "z-old.jsonl", [old_run])
    database = tmp_path / "order.db"

    result = run_ingest(input_dir, database)

    assert result.case_records.accepted == 1
    assert result.case_records.quarantined == 1
    with AnalysisStore(database) as store:
        mismatch = next(
            item
            for item in store.all_quarantine()
            if item.reason_code == "MODEL_CONFIG_MISMATCH"
        )
    assert mismatch.source_path == "a-new.jsonl"


def test_lift_point_estimate_and_cost_per_success_are_recomputable(
    tmp_path: Path,
) -> None:
    input_dir = tmp_path / "input"
    for task_set, baseline_quality, config_quality in (
        ("ts1", 0.5, 0.7),
        ("ts2", 0.6, 0.9),
    ):
        baseline = [
            baseline_record(
                task_set_id=task_set,
                case_id=f"b{i}",
                quality=baseline_quality,
                success=i < (1 if task_set == "ts1" else 2),
                cost_usd=0.10,
                artifact_ref=f"artifact/{task_set}/no-skill",
            )
            for i in range(4)
        ]
        config = [
            case_record(
                task_set_id=task_set,
                case_id=f"s{i}",
                quality=config_quality,
                success=True,
                cost_usd=0.15,
                artifact_ref=f"artifact/{task_set}/core-adapter",
            )
            for i in range(4)
        ]
        write_jsonl(input_dir / task_set / "no-skill.jsonl", baseline)
        write_jsonl(input_dir / task_set / "core.jsonl", config)
    database = tmp_path / "analysis.db"
    run_ingest(input_dir, database)

    analysis = build(database)
    lift = lift_for(analysis, "m1", RunConfig.NEW_CORE_ADAPTER)

    assert lift.quality_lift == pytest.approx(0.25)
    assert lift.success_delta == pytest.approx(0.625)
    assert lift.cost_delta_per_case == pytest.approx(0.05)
    assert lift.n_config == 8
    assert lift.n_baseline == 8
    assert lift.cost_per_success_config == pytest.approx(1.2 / 8)
    assert lift.cost_per_success_baseline == pytest.approx(0.8 / 3)

    output = tmp_path / "report"
    write_report(
        analysis,
        output,
        seed=42,
        bootstrap_samples=100,
        cost_threshold_pct=25.0,
    )
    pair_rows = read_csv(output / "lift-by-task-set.csv")
    relevant = [row for row in pair_rows if row["config"] == lift.config]
    assert [float(row["quality_lift"]) for row in relevant] == pytest.approx(
        [0.2, 0.3]
    )
    assert sum(float(row["quality_lift"]) for row in relevant) / len(relevant) == (
        pytest.approx(0.25)
    )


def test_single_task_set_interval_is_not_computable(tmp_path: Path) -> None:
    input_dir = tmp_path / "input"
    baseline = [baseline_record(case_id=f"b{i}") for i in range(4)]
    config = [case_record(case_id=f"s{i}", quality=0.8) for i in range(4)]
    write_jsonl(input_dir / "no-skill.jsonl", baseline)
    write_jsonl(input_dir / "core.jsonl", config)
    database = tmp_path / "analysis.db"
    run_ingest(input_dir, database)

    analysis = build(database, samples=100)
    lift = lift_for(analysis, "m1", RunConfig.NEW_CORE_ADAPTER)
    assert lift.quality_lift == pytest.approx(0.3)
    assert lift.quality_ci_low is None
    assert lift.quality_ci_high is None
    assert lift.ci_excludes_zero == "NOT_COMPUTABLE"
    assert "FEWER_THAN_2_TASK_SETS" in lift.ci_status

    output = tmp_path / "report"
    write_report(
        analysis,
        output,
        seed=42,
        bootstrap_samples=100,
        cost_threshold_pct=25.0,
    )
    rows = read_csv(output / "lift.csv")
    row = next(item for item in rows if item["config"] == lift.config)
    assert row["quality_ci_low_2_5"] == ""
    assert "not computable" in (output / "report.md").read_text(encoding="utf-8")


def test_seed_changes_intervals_but_not_point_estimates(tmp_path: Path) -> None:
    input_dir = tmp_path / "input"
    lifts = (-0.2, -0.1, 0.0, 0.05, 0.1, 0.15, 0.2, 0.3)
    for index, lift_value in enumerate(lifts):
        task_set = f"ts{index}"
        baseline = [
            baseline_record(
                task_set_id=task_set,
                case_id=f"b{i}",
                quality=0.5,
                success=True,
            )
            for i in range(8)
        ]
        config = [
            case_record(
                task_set_id=task_set,
                case_id=f"s{i}",
                quality=0.5 + lift_value,
                success=True,
            )
            for i in range(8)
        ]
        write_jsonl(input_dir / task_set / "no-skill.jsonl", baseline)
        write_jsonl(input_dir / task_set / "core.jsonl", config)
    database = tmp_path / "analysis.db"
    run_ingest(input_dir, database)

    first = build(database, samples=500, seed=42)
    second = build(database, samples=500, seed=43)
    first_lift = lift_for(first, "m1", RunConfig.NEW_CORE_ADAPTER)
    second_lift = lift_for(second, "m1", RunConfig.NEW_CORE_ADAPTER)

    first_data = asdict(first_lift)
    second_data = asdict(second_lift)
    ci_fields = {
        "quality_ci_low",
        "quality_ci_high",
        "success_ci_low",
        "success_ci_high",
        "cost_ci_low",
        "cost_ci_high",
    }
    for field in first_data:
        if field in ci_fields:
            continue
        if field in {"decision", "risk_flags", "ci_status", "ci_excludes_zero"}:
            continue
        assert first_data[field] == second_data[field]
    assert first_lift.quality_lift == pytest.approx(second_lift.quality_lift)
    assert (
        first_lift.quality_ci_low != second_lift.quality_ci_low
        or first_lift.quality_ci_high != second_lift.quality_ci_high
    )


def test_report_is_byte_reproducible_and_numbers_trace_to_facts(
    tmp_path: Path,
) -> None:
    input_dir = tmp_path / "synthetic"
    generate_dataset(
        input_dir,
        seed=20261214,
        cases_per_task_set=3,
        include_anomalies=True,
    )
    db_a = tmp_path / "a.db"
    db_b = tmp_path / "b.db"
    run_ingest(input_dir, db_a, batch_id="batch-a")
    run_ingest(input_dir, db_b, batch_id="batch-b")
    analysis_a = build(db_a, samples=50)
    analysis_b = build(db_b, samples=50)
    output_a = tmp_path / "report-a"
    output_b = tmp_path / "report-b"
    write_report(
        analysis_a,
        output_a,
        seed=42,
        bootstrap_samples=50,
        cost_threshold_pct=25.0,
        generated_at="2026-01-01T00:00:00Z",
    )
    write_report(
        analysis_b,
        output_b,
        seed=42,
        bootstrap_samples=50,
        cost_threshold_pct=25.0,
        generated_at="2026-01-02T00:00:00Z",
    )

    for name in (
        "report.md",
        "group-metrics.csv",
        "task-set-metrics.csv",
        "quality-regressions.csv",
        "sensitivity.csv",
        "sensitivity-summary.csv",
        "lift.csv",
        "lift-by-task-set.csv",
        "model-comparisons.csv",
        "model-comparison-by-task-set.csv",
        "metric-comparison.csv",
        "quality-report.csv",
        "quarantine.csv",
        "group-issues.csv",
        "case-facts.csv",
    ):
        assert (output_a / name).read_bytes() == (output_b / name).read_bytes(), name

    manifest_a = json.loads((output_a / "manifest.json").read_text())
    manifest_b = json.loads((output_b / "manifest.json").read_text())
    manifest_a.pop("generated_at")
    manifest_b.pop("generated_at")
    manifest_a.pop("batches")
    manifest_b.pop("batches")
    assert manifest_a == manifest_b

    group_rows = read_csv(output_a / "group-metrics.csv")
    fact_rows = {
        row["fact_id"]: row for row in read_csv(output_a / "case-facts.csv")
    }
    assert group_rows
    for group in group_rows:
        fact_ids = group["fact_ids"].split(";")
        assert len(fact_ids) == int(group["n_cases"])
        assert all(fact_id in fact_rows for fact_id in fact_ids)

    lift_rows = read_csv(output_a / "lift.csv")
    pair_rows = {
        row["pair_id"]: row
        for row in read_csv(output_a / "lift-by-task-set.csv")
    }
    group_ids = {row["group_id"] for row in group_rows}
    target = next(
        row
        for row in lift_rows
        if row["config"] == RunConfig.NEW_CORE_ADAPTER.value and row["quality_lift"]
    )
    assert set(target["config_group_ids"].split(";")) <= group_ids
    assert set(target["baseline_group_ids"].split(";")) <= group_ids
    pair_ids = target["pair_ids"].split(";")
    assert set(pair_ids) <= set(pair_rows)
    point = sum(float(pair_rows[pair_id]["quality_lift"]) for pair_id in pair_ids) / len(
        pair_ids
    )
    assert point == pytest.approx(float(target["quality_lift"]), abs=1e-10)
    markdown = (output_a / "report.md").read_text(encoding="utf-8")
    assert target["lift_id"] in markdown
    assert f"{point:+.6f}" in markdown

    first_input = manifest_a["input_files"][0]
    actual_hash = hashlib.sha256(
        (input_dir / first_input["path"]).read_bytes()
    ).hexdigest()
    assert first_input["sha256"] == actual_hash


def test_synthetic_dataset_has_required_scale_and_ingests_cleanly(
    tmp_path: Path,
) -> None:
    input_dir = tmp_path / "synthetic-full"
    result = generate_dataset(input_dir, seed=20261214)
    assert result.models == ("model-alpha", "model-beta", "model-gamma")
    assert result.task_sets == ("medical-qa-v3", "literature-search-v2")
    assert result.case_records == 3 * 6 * 2 * 20
    assert result.summary_runs == 3 * 2 * 6

    database = tmp_path / "synthetic.db"
    ingested = run_ingest(input_dir, database)
    assert ingested.case_records.accepted == 720
    assert ingested.case_records.quarantined == 0
    assert ingested.summary_runs.accepted == 36
    with AnalysisStore(database) as store:
        facts = store.all_facts()
    assert len({fact.model_id for fact in facts}) == 3
    assert len({fact.config for fact in facts}) == 6
    assert len({fact.task_set_id for fact in facts}) == 2
    counts = Counter(
        (fact.task_set_id, fact.model_id, fact.config) for fact in facts
    )
    assert len(counts) == 36
    assert set(counts.values()) == {20}


def test_cli_ingest_and_report_support_positional_database(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    input_dir = tmp_path / "input"
    baseline = [baseline_record(case_id=f"b{i}") for i in range(3)]
    config = [case_record(case_id=f"s{i}") for i in range(3)]
    write_jsonl(input_dir / "no-skill.jsonl", baseline)
    write_jsonl(input_dir / "core.jsonl", config)
    database = tmp_path / "cli.db"

    assert (
        main(
            [
                "ingest",
                str(input_dir),
                "--database",
                str(database),
                "--json",
            ]
        )
        == 0
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload["case_records"]["accepted"] == 6
    assert payload["case_records"]["conserved"] is True

    output = tmp_path / "cli-report"
    assert (
        main(
            [
                "report",
                str(database),
                "--output-dir",
                str(output),
                "--bootstrap",
                "10",
                "--seed",
                "7",
            ]
        )
        == 0
    )
    assert (output / "report.md").exists()
    assert "seed=7 bootstrap=10" in capsys.readouterr().out


def test_strict_quality_returns_nonzero_for_tampered_summary(
    tmp_path: Path,
) -> None:
    input_dir = tmp_path / "input"
    records = [case_record(case_id="c1")]
    summary = summary_run_from_records(records)
    summary["metrics"]["quality"] = 0.123
    write_jsonl(input_dir / "cases.jsonl", records)
    write_summary(input_dir / "summary.json", [summary])
    database = tmp_path / "strict.db"
    run_ingest(input_dir, database)

    output = tmp_path / "strict-report"
    exit_code = main(
        [
            "report",
            "--database",
            str(database),
            "--output-dir",
            str(output),
            "--bootstrap",
            "10",
            "--strict-quality",
        ]
    )
    assert exit_code == 1
