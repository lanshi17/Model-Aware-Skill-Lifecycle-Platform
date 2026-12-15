"""Deterministic Markdown/CSV upgrade analysis reports and manifests."""

from __future__ import annotations

import csv
import hashlib
import json
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from skill_lifecycle.analytics.crossmodel import build_model_comparisons
from skill_lifecycle.analytics.errors import AnalyticsError
from skill_lifecycle.analytics.lift import build_lift_analysis
from skill_lifecycle.analytics.metrics import (
    COST_ABS_TOLERANCE,
    QUALITY_ABS_TOLERANCE,
    SUCCESS_ABS_TOLERANCE,
    aggregate_facts,
    aggregate_task_sets,
    compare_summaries,
    find_quality_declines,
)
from skill_lifecycle.analytics.models import (
    AnalysisResult,
    ClusterPair,
    Fact,
    GroupMetrics,
    LiftRow,
    MetricComparison,
    ModelComparisonRow,
    ModelPairCluster,
    QualityDecline,
    QuarantineRow,
    SensitivityRow,
    SensitivitySummary,
    TaskSetMetrics,
)
from skill_lifecycle.analytics.sensitivity import build_sensitivity
from skill_lifecycle.analytics.store import AnalysisStore
from skill_lifecycle.domain.evaluation import RunConfig

_REPORT_FILES = (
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
)

_CASE_FACT_COLUMNS = (
    "fact_id",
    "natural_key",
    "task_set_id",
    "evaluator_id",
    "model_id",
    "config",
    "asset_version",
    "workflow_version",
    "case_id",
    "success",
    "quality",
    "cost_usd",
    "latency_ms",
    "tool_calls",
    "human_interventions",
    "regression",
    "safety_violation",
    "trace_ref",
    "artifact_ref",
    "run_id",
    "comparison_id",
    "old_model_id",
    "new_model_id",
    "payload_hash",
    "source_file",
    "source_line",
    "source_content_hash",
)

_GROUP_COLUMNS = (
    "triple_id",
    "group_id",
    "task_set_id",
    "evaluator_id",
    "model_id",
    "config",
    "asset_version",
    "workflow_version",
    "n_cases",
    "successful_cases",
    "quality_mean",
    "success_rate",
    "cost_total_usd",
    "cost_per_case_usd",
    "latency_p50_ms",
    "latency_p95_ms",
    "tool_calls_total",
    "tool_calls_per_case",
    "human_interventions_total",
    "human_interventions_per_case",
    "regressions",
    "regression_rate",
    "safety_violations",
    "safety_violation_rate",
    "cost_per_success_usd",
    "fact_ids",
    "fact_refs",
)

_TASK_SET_COLUMNS = (
    "task_set_id",
    "config",
    "evaluator_ids",
    "model_ids",
    "group_ids",
    "n_cases",
    "successful_cases",
    "quality_mean",
    "success_rate",
    "cost_total_usd",
    "cost_per_case_usd",
    "latency_p50_ms",
    "latency_p95_ms",
    "tool_calls_total",
    "human_interventions_total",
    "regressions",
    "safety_violations",
)

_QUALITY_DECLINE_COLUMNS = (
    "task_set_id",
    "evaluator_id",
    "model_id",
    "config",
    "rank",
    "case_id",
    "quality",
    "baseline_quality",
    "quality_delta",
    "source_file",
    "source_line",
    "baseline_source_file",
    "baseline_source_line",
)

_SENSITIVITY_COLUMNS = (
    "analysis_type",
    "target_id",
    "label",
    "omitted_task_set",
    "remaining_task_sets",
    "status",
    "point_estimate",
    "ci_low",
    "ci_high",
    "significance",
    "decision",
    "conclusion_changed",
    "detail",
)

_SENSITIVITY_SUMMARY_COLUMNS = (
    "analysis_type",
    "target_id",
    "label",
    "status",
    "full_conclusion",
    "evaluated_omissions",
    "changed_omissions",
    "stable",
    "changed_task_sets",
)

_LIFT_COLUMNS = (
    "lift_id",
    "model_id",
    "config",
    "status",
    "decision",
    "cost_verdict",
    "ci_status",
    "ci_excludes_zero",
    "risk_flags",
    "pair_ids",
    "config_group_ids",
    "baseline_group_ids",
    "task_sets",
    "missing_baseline_task_sets",
    "missing_config_task_sets",
    "n_config",
    "n_baseline",
    "quality_lift",
    "quality_ci_low_2_5",
    "quality_ci_high_97_5",
    "success_delta",
    "success_ci_low_2_5",
    "success_ci_high_97_5",
    "cost_delta_usd_per_case",
    "cost_ci_low",
    "cost_ci_high",
    "cost_per_success_config_usd",
    "cost_per_success_baseline_usd",
    "cost_per_success_change_pct",
    "regression_rate_config",
    "regression_rate_baseline",
    "regression_rate_delta",
    "safety_violations_config",
    "safety_violations_baseline",
    "safety_rate_config",
    "safety_rate_baseline",
    "sample_detail",
)

_PAIR_COLUMNS = (
    "pair_id",
    "task_set_id",
    "evaluator_id",
    "model_id",
    "config",
    "config_group_ids",
    "baseline_group_ids",
    "n_config",
    "n_baseline",
    "successful_config",
    "successful_baseline",
    "quality_config",
    "quality_baseline",
    "quality_lift",
    "success_rate_config",
    "success_rate_baseline",
    "success_delta",
    "cost_per_case_config_usd",
    "cost_per_case_baseline_usd",
    "cost_per_case_delta_usd",
    "cost_total_config_usd",
    "cost_total_baseline_usd",
    "regressions_config",
    "regressions_baseline",
    "safety_config",
    "safety_baseline",
)

_MODEL_COMPARISON_COLUMNS = (
    "comparison_id",
    "config",
    "model_a",
    "model_b",
    "status",
    "baseline_status",
    "baseline_adjusted_status",
    "quality_significance",
    "quality_significant",
    "cost_significance",
    "cost_significant",
    "p95_significance",
    "p95_significant",
    "n_task_sets",
    "task_sets",
    "pair_ids",
    "group_a_ids",
    "group_b_ids",
    "baseline_a_group_ids",
    "baseline_b_group_ids",
    "missing_baseline_task_sets",
    "n_a",
    "n_b",
    "quality_a_mean",
    "quality_b_mean",
    "quality_delta_a_minus_b",
    "quality_ci_low_2_5",
    "quality_ci_high_97_5",
    "cost_per_success_a_usd",
    "cost_per_success_b_usd",
    "cost_per_success_delta_a_minus_b",
    "cost_ci_low",
    "cost_ci_high",
    "cost_valid_bootstrap_replicates",
    "p95_a_mean_ms",
    "p95_b_mean_ms",
    "p95_delta_a_minus_b_ms",
    "p95_ci_low",
    "p95_ci_high",
    "baseline_quality_lift_a",
    "baseline_quality_lift_b",
    "baseline_quality_lift_delta_a_minus_b",
    "baseline_p95_change_a_ms",
    "baseline_p95_change_b_ms",
    "baseline_p95_change_delta_a_minus_b_ms",
    "sample_detail",
)

_MODEL_PAIR_COLUMNS = (
    "pair_id",
    "task_set_id",
    "config",
    "model_a",
    "model_b",
    "group_a_id",
    "group_b_id",
    "baseline_a_group_ids",
    "baseline_b_group_ids",
    "n_a",
    "n_b",
    "successful_a",
    "successful_b",
    "quality_a",
    "quality_b",
    "quality_delta_a_minus_b",
    "cost_total_a_usd",
    "cost_total_b_usd",
    "cost_per_success_a_usd",
    "cost_per_success_b_usd",
    "cost_per_success_delta_a_minus_b",
    "p95_a_ms",
    "p95_b_ms",
    "p95_delta_a_minus_b_ms",
    "baseline_status",
    "quality_lift_a",
    "quality_lift_b",
    "quality_lift_delta_a_minus_b",
    "p95_change_a_ms",
    "p95_change_b_ms",
    "p95_change_delta_a_minus_b_ms",
)

_COMPARISON_COLUMNS = (
    "summary_run_id",
    "group_id",
    "task_set_id",
    "evaluator_id",
    "model_id",
    "config",
    "metric",
    "summary_value",
    "recomputed_value",
    "absolute_difference",
    "tolerance",
    "comparison_mode",
    "match",
    "source_file",
    "source_line",
)

_QUARANTINE_COLUMNS = (
    "category",
    "reason_code",
    "reason_codes",
    "detail",
    "task_set_id",
    "evaluator_id",
    "model_id",
    "config",
    "case_id",
    "source_file",
    "line_number",
    "record_hash",
    "record_json",
)

_QUALITY_COLUMNS = (
    "report_type",
    "reason_code",
    "detail",
    "task_set_id",
    "evaluator_id",
    "model_id",
    "config",
    "source_file",
    "line_number",
    "group_id",
    "metric",
    "summary_value",
    "recomputed_value",
    "absolute_difference",
    "tolerance",
)


@dataclass(frozen=True)
class ReportOutcome:
    output_dir: Path
    groups: int
    lift_rows: int
    comparisons: int
    mismatches: int
    quarantine_rows: int
    model_comparisons: int = 0


def build_analysis(
    store: AnalysisStore,
    *,
    bootstrap_samples: int,
    seed: int,
    cost_threshold_pct: float,
    sensitivity_samples: int | None = None,
) -> AnalysisResult:
    facts = store.all_facts()
    summaries = store.all_summaries()
    quarantines = store.all_quarantine()
    groups = aggregate_facts(facts)
    task_set_metrics = aggregate_task_sets(facts, groups)
    quality_declines = find_quality_declines(facts)
    comparisons = compare_summaries(summaries, groups)
    pairs, lifts = build_lift_analysis(
        groups,
        bootstrap_samples=bootstrap_samples,
        seed=seed,
        cost_threshold_pct=cost_threshold_pct,
    )
    model_pairs, model_comparisons = build_model_comparisons(
        groups,
        bootstrap_samples=bootstrap_samples,
        seed=seed,
    )
    resolved_sensitivity_samples = (
        min(1000, bootstrap_samples)
        if sensitivity_samples is None
        else sensitivity_samples
    )
    if resolved_sensitivity_samples <= 0:
        raise AnalyticsError("sensitivity bootstrap samples must be positive")
    sensitivity_rows, sensitivity_summaries, sensitivity_status = build_sensitivity(
        groups,
        full_lifts=lifts,
        full_comparisons=model_comparisons,
        bootstrap_samples=resolved_sensitivity_samples,
        seed=seed,
        cost_threshold_pct=cost_threshold_pct,
    )
    return AnalysisResult(
        groups=groups,
        comparisons=comparisons,
        mismatches=tuple(item for item in comparisons if not item.match),
        pairs=pairs,
        lifts=lifts,
        quarantines=quarantines,
        facts=facts,
        summaries=summaries,
        source_files=store.source_files(),
        batches=store.batches(),
        group_issue_count=sum(
            1 for item in quarantines if item.category == "group_issue"
        ),
        model_pairs=model_pairs,
        model_comparisons=model_comparisons,
        schema_version=store.schema_version,
        task_set_metrics=task_set_metrics,
        quality_declines=quality_declines,
        sensitivity_rows=sensitivity_rows,
        sensitivity_summaries=sensitivity_summaries,
        sensitivity_status=sensitivity_status,
        sensitivity_samples=resolved_sensitivity_samples,
    )


def write_report(
    analysis: AnalysisResult,
    output_dir: Path,
    *,
    seed: int,
    bootstrap_samples: int,
    cost_threshold_pct: float,
    generated_at: str | None = None,
) -> ReportOutcome:
    output_dir.mkdir(parents=True, exist_ok=True)
    _write_csv(
        output_dir / "case-facts.csv",
        _CASE_FACT_COLUMNS,
        [_fact_row(fact) for fact in analysis.facts],
    )
    _write_csv(
        output_dir / "group-metrics.csv",
        _GROUP_COLUMNS,
        [_group_row(group) for group in analysis.groups],
    )
    _write_csv(
        output_dir / "task-set-metrics.csv",
        _TASK_SET_COLUMNS,
        [_task_set_row(row) for row in analysis.task_set_metrics],
    )
    _write_csv(
        output_dir / "quality-regressions.csv",
        _QUALITY_DECLINE_COLUMNS,
        [_quality_decline_row(row) for row in analysis.quality_declines],
    )
    _write_csv(
        output_dir / "sensitivity.csv",
        _SENSITIVITY_COLUMNS,
        [_sensitivity_row(row) for row in analysis.sensitivity_rows],
    )
    _write_csv(
        output_dir / "sensitivity-summary.csv",
        _SENSITIVITY_SUMMARY_COLUMNS,
        [_sensitivity_summary_row(row) for row in analysis.sensitivity_summaries],
    )
    _write_csv(
        output_dir / "lift.csv",
        _LIFT_COLUMNS,
        [_lift_row(lift) for lift in analysis.lifts],
    )
    _write_csv(
        output_dir / "lift-by-task-set.csv",
        _PAIR_COLUMNS,
        [_pair_row(pair) for pair in analysis.pairs],
    )
    _write_csv(
        output_dir / "model-comparisons.csv",
        _MODEL_COMPARISON_COLUMNS,
        [_model_comparison_row(row) for row in analysis.model_comparisons],
    )
    _write_csv(
        output_dir / "model-comparison-by-task-set.csv",
        _MODEL_PAIR_COLUMNS,
        [_model_pair_row(pair) for pair in analysis.model_pairs],
    )
    _write_csv(
        output_dir / "metric-comparison.csv",
        _COMPARISON_COLUMNS,
        [_comparison_row(item) for item in analysis.comparisons],
    )
    quarantine_records, group_issue_rows = _quarantine_csv_rows(
        analysis.quarantines
    )
    _write_csv(
        output_dir / "quarantine.csv",
        _QUARANTINE_COLUMNS,
        quarantine_records,
    )
    _write_csv(
        output_dir / "group-issues.csv",
        _QUARANTINE_COLUMNS,
        group_issue_rows,
    )
    _write_csv(
        output_dir / "quality-report.csv",
        _QUALITY_COLUMNS,
        _quality_rows(analysis),
    )

    markdown = _render_markdown(
        analysis,
        seed=seed,
        bootstrap_samples=bootstrap_samples,
        cost_threshold_pct=cost_threshold_pct,
    )
    (output_dir / "report.md").write_text(markdown, encoding="utf-8", newline="\n")

    timestamp = generated_at or _utc_timestamp()
    report_hashes = {
        name: _sha256_file(output_dir / name) for name in _REPORT_FILES
    }
    manifest = {
        "schema_version": 1,
        "analysis_schema_version": analysis.schema_version,
        "generated_at": timestamp,
        "seed": seed,
        "bootstrap_samples": bootstrap_samples,
        "sensitivity_bootstrap_samples": analysis.sensitivity_samples,
        "sensitivity_status": analysis.sensitivity_status,
        "confidence_level": 0.95,
        "bootstrap_percentiles": [0.025, 0.975],
        "cluster_unit": "task_set",
        "point_estimate": "equal-weight mean of paired task-set differences",
        "percentile_method": "linear interpolation (NumPy linear/type 7)",
        "randomness": "random.Random(f'{seed}:{lift_id}') per model/config",
        "cost_threshold_pct": cost_threshold_pct,
        "tolerances": {
            "quality_absolute": QUALITY_ABS_TOLERANCE,
            "success_rate_absolute": SUCCESS_ABS_TOLERANCE,
            "cost_usd_absolute": COST_ABS_TOLERANCE,
            "latency_and_counts": "exact",
            "floating_point_guard": "max(1e-15, tolerance * 1e-6)",
        },
        "row_counts": {
            "case_facts": len(analysis.facts),
            "summary_runs": len(analysis.summaries),
            "group_metric_rows": len(analysis.groups),
            "task_set_metric_rows": len(analysis.task_set_metrics),
            "quality_decline_rows": len(analysis.quality_declines),
            "sensitivity_rows": len(analysis.sensitivity_rows),
            "sensitivity_summary_rows": len(analysis.sensitivity_summaries),
            "task_set_pairs": len(analysis.pairs),
            "lift_rows": len(analysis.lifts),
            "model_comparison_rows": len(analysis.model_comparisons),
            "model_pair_rows": len(analysis.model_pairs),
            "metric_comparisons": len(analysis.comparisons),
            "metric_mismatches": len(analysis.mismatches),
            "quarantine_issue_rows": len(analysis.quarantines),
            "quarantined_input_records": len(quarantine_records),
            "group_issues": len(group_issue_rows),
        },
        "input_totals": {
            "files": len(analysis.source_files),
            "physical_lines": sum(file.line_count for file in analysis.source_files),
            "case_records": sum(file.record_count for file in analysis.source_files),
            "summary_runs": sum(
                file.summary_run_count for file in analysis.source_files
            ),
        },
        "input_files": [
            {
                "path": file.relative_path,
                "sha256": file.content_hash,
                "kind": file.kind,
                "line_count": file.line_count,
                "case_record_count": file.record_count,
                "summary_run_count": file.summary_run_count,
            }
            for file in sorted(
                analysis.source_files,
                key=lambda item: (item.relative_path, item.content_hash),
            )
        ],
        "batches": [
            {"batch_id": batch.batch_id, "started_at": batch.started_at}
            for batch in sorted(analysis.batches, key=lambda item: item.batch_id)
        ],
        "report_files": report_hashes,
    }
    (output_dir / "manifest.json").write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    return ReportOutcome(
        output_dir=output_dir,
        groups=len(analysis.groups),
        lift_rows=len(analysis.lifts),
        comparisons=len(analysis.comparisons),
        mismatches=len(analysis.mismatches),
        quarantine_rows=len(quarantine_records) + len(group_issue_rows),
        model_comparisons=len(analysis.model_comparisons),
    )


def _fact_row(fact: Fact) -> dict[str, object]:
    return {
        "fact_id": fact.fact_id,
        "natural_key": fact.natural_key,
        "task_set_id": fact.task_set_id,
        "evaluator_id": fact.evaluator_id,
        "model_id": fact.model_id,
        "config": fact.config,
        "asset_version": fact.asset_version,
        "workflow_version": fact.workflow_version,
        "case_id": fact.case_id,
        "success": int(fact.success),
        "quality": _float(fact.quality, 12),
        "cost_usd": _float(fact.cost_usd, 9),
        "latency_ms": fact.latency_ms,
        "tool_calls": fact.tool_calls,
        "human_interventions": fact.human_interventions,
        "regression": int(fact.regression),
        "safety_violation": int(fact.safety_violation),
        "trace_ref": fact.trace_ref or "",
        "artifact_ref": fact.artifact_ref,
        "run_id": fact.run_id,
        "comparison_id": fact.comparison_id,
        "old_model_id": fact.old_model_id or "",
        "new_model_id": fact.new_model_id or "",
        "payload_hash": fact.payload_hash,
        "source_file": fact.source_path,
        "source_line": fact.source_line,
        "source_content_hash": fact.source_hash,
    }


def _group_row(group: GroupMetrics) -> dict[str, object]:
    return {
        "triple_id": group.triple_id,
        "group_id": group.group_id,
        "task_set_id": group.task_set_id,
        "evaluator_id": group.evaluator_id,
        "model_id": group.model_id,
        "config": group.config,
        "asset_version": group.asset_version,
        "workflow_version": group.workflow_version,
        "n_cases": group.n_cases,
        "successful_cases": group.successful_cases,
        "quality_mean": _float(group.quality_mean, 12),
        "success_rate": _float(group.success_rate, 12),
        "cost_total_usd": _float(group.cost_total, 9),
        "cost_per_case_usd": _float(group.cost_per_case, 9),
        "latency_p50_ms": group.latency_p50_ms,
        "latency_p95_ms": group.latency_p95_ms,
        "tool_calls_total": group.tool_calls_total,
        "tool_calls_per_case": _float(
            group.tool_calls_total / group.n_cases, 12
        ),
        "human_interventions_total": group.human_interventions_total,
        "human_interventions_per_case": _float(
            group.human_interventions_total / group.n_cases, 12
        ),
        "regressions": group.regressions,
        "regression_rate": _float(group.regression_rate, 12),
        "safety_violations": group.safety_violations,
        "safety_violation_rate": _float(group.safety_violation_rate, 12),
        "cost_per_success_usd": _float(group.cost_per_success, 9),
        "fact_ids": ";".join(str(value) for value in group.fact_ids),
        "fact_refs": ";".join(group.fact_refs),
    }


def _task_set_row(row: TaskSetMetrics) -> dict[str, object]:
    return {
        "task_set_id": row.task_set_id,
        "config": row.config,
        "evaluator_ids": row.evaluator_ids,
        "model_ids": row.model_ids,
        "group_ids": ";".join(row.group_ids),
        "n_cases": row.n_cases,
        "successful_cases": row.successful_cases,
        "quality_mean": _float(row.quality_mean, 12),
        "success_rate": _float(row.success_rate, 12),
        "cost_total_usd": _float(row.cost_total, 9),
        "cost_per_case_usd": _float(row.cost_per_case, 9),
        "latency_p50_ms": row.latency_p50_ms,
        "latency_p95_ms": row.latency_p95_ms,
        "tool_calls_total": row.tool_calls_total,
        "human_interventions_total": row.human_interventions_total,
        "regressions": row.regressions,
        "safety_violations": row.safety_violations,
    }


def _quality_decline_row(row: QualityDecline) -> dict[str, object]:
    return {
        "task_set_id": row.task_set_id,
        "evaluator_id": row.evaluator_id,
        "model_id": row.model_id,
        "config": row.config,
        "rank": row.rank,
        "case_id": row.case_id,
        "quality": _float(row.quality, 12),
        "baseline_quality": _float(row.baseline_quality, 12),
        "quality_delta": _float(row.quality_delta, 12),
        "source_file": row.source_path,
        "source_line": row.source_line,
        "baseline_source_file": row.baseline_source_path,
        "baseline_source_line": row.baseline_source_line,
    }


def _sensitivity_row(row: SensitivityRow) -> dict[str, object]:
    return {
        "analysis_type": row.analysis_type,
        "target_id": row.target_id,
        "label": row.label,
        "omitted_task_set": row.omitted_task_set,
        "remaining_task_sets": row.remaining_task_sets,
        "status": row.status,
        "point_estimate": _float(row.point_estimate, 12),
        "ci_low": _float(row.ci_low, 12),
        "ci_high": _float(row.ci_high, 12),
        "significance": row.significance,
        "decision": row.decision,
        "conclusion_changed": str(row.conclusion_changed).lower(),
        "detail": row.detail,
    }


def _sensitivity_summary_row(row: SensitivitySummary) -> dict[str, object]:
    return {
        "analysis_type": row.analysis_type,
        "target_id": row.target_id,
        "label": row.label,
        "status": row.status,
        "full_conclusion": row.full_conclusion,
        "evaluated_omissions": row.evaluated_omissions,
        "changed_omissions": row.changed_omissions,
        "stable": "" if row.stable is None else str(row.stable).lower(),
        "changed_task_sets": ";".join(row.changed_task_sets),
    }


def _lift_row(lift: LiftRow) -> dict[str, object]:
    return {
        "lift_id": lift.lift_id,
        "model_id": lift.model_id,
        "config": lift.config,
        "status": lift.status,
        "decision": lift.decision,
        "cost_verdict": lift.cost_verdict,
        "ci_status": lift.ci_status,
        "ci_excludes_zero": lift.ci_excludes_zero,
        "risk_flags": ";".join(lift.risk_flags),
        "pair_ids": ";".join(lift.pair_ids),
        "config_group_ids": ";".join(lift.config_group_ids),
        "baseline_group_ids": ";".join(lift.baseline_group_ids),
        "task_sets": ";".join(lift.task_sets),
        "missing_baseline_task_sets": ";".join(lift.missing_baseline_task_sets),
        "missing_config_task_sets": ";".join(lift.missing_config_task_sets),
        "n_config": lift.n_config,
        "n_baseline": lift.n_baseline,
        "quality_lift": _float(lift.quality_lift, 12),
        "quality_ci_low_2_5": _float(lift.quality_ci_low, 12),
        "quality_ci_high_97_5": _float(lift.quality_ci_high, 12),
        "success_delta": _float(lift.success_delta, 12),
        "success_ci_low_2_5": _float(lift.success_ci_low, 12),
        "success_ci_high_97_5": _float(lift.success_ci_high, 12),
        "cost_delta_usd_per_case": _float(lift.cost_delta_per_case, 9),
        "cost_ci_low": _float(lift.cost_ci_low, 9),
        "cost_ci_high": _float(lift.cost_ci_high, 9),
        "cost_per_success_config_usd": _float(lift.cost_per_success_config, 9),
        "cost_per_success_baseline_usd": _float(lift.cost_per_success_baseline, 9),
        "cost_per_success_change_pct": _float(
            lift.cost_per_success_change_pct, 6
        ),
        "regression_rate_config": _float(lift.regression_rate_config, 12),
        "regression_rate_baseline": _float(lift.regression_rate_baseline, 12),
        "regression_rate_delta": _float(lift.regression_rate_delta, 12),
        "safety_violations_config": lift.safety_violations_config,
        "safety_violations_baseline": lift.safety_violations_baseline,
        "safety_rate_config": _float(lift.safety_rate_config, 12),
        "safety_rate_baseline": _float(lift.safety_rate_baseline, 12),
        "sample_detail": lift.sample_detail,
    }


def _pair_row(pair: ClusterPair) -> dict[str, object]:
    return {
        "pair_id": pair.pair_id,
        "task_set_id": pair.task_set_id,
        "evaluator_id": pair.evaluator_id,
        "model_id": pair.model_id,
        "config": pair.config,
        "config_group_ids": ";".join(pair.config_group_ids),
        "baseline_group_ids": ";".join(pair.baseline_group_ids),
        "n_config": pair.n_config,
        "n_baseline": pair.n_baseline,
        "successful_config": pair.successful_config,
        "successful_baseline": pair.successful_baseline,
        "quality_config": _float(pair.quality_config, 12),
        "quality_baseline": _float(pair.quality_baseline, 12),
        "quality_lift": _float(pair.quality_lift, 12),
        "success_rate_config": _float(pair.success_rate_config, 12),
        "success_rate_baseline": _float(pair.success_rate_baseline, 12),
        "success_delta": _float(pair.success_delta, 12),
        "cost_per_case_config_usd": _float(pair.cost_per_case_config, 9),
        "cost_per_case_baseline_usd": _float(pair.cost_per_case_baseline, 9),
        "cost_per_case_delta_usd": _float(pair.cost_per_case_delta, 9),
        "cost_total_config_usd": _float(pair.cost_total_config, 9),
        "cost_total_baseline_usd": _float(pair.cost_total_baseline, 9),
        "regressions_config": pair.regressions_config,
        "regressions_baseline": pair.regressions_baseline,
        "safety_config": pair.safety_config,
        "safety_baseline": pair.safety_baseline,
    }


def _model_comparison_row(row: ModelComparisonRow) -> dict[str, object]:
    return {
        "comparison_id": row.comparison_id,
        "config": row.config,
        "model_a": row.model_a,
        "model_b": row.model_b,
        "status": row.status,
        "baseline_status": row.baseline_status,
        "baseline_adjusted_status": row.baseline_status,
        "quality_significance": row.quality_significance,
        "quality_significant": _significant(row.quality_significance),
        "cost_significance": row.cost_significance,
        "cost_significant": _significant(row.cost_significance),
        "p95_significance": row.p95_significance,
        "p95_significant": _significant(row.p95_significance),
        "n_task_sets": len(row.task_sets),
        "task_sets": ";".join(row.task_sets),
        "pair_ids": ";".join(row.pair_ids),
        "group_a_ids": ";".join(row.group_a_ids),
        "group_b_ids": ";".join(row.group_b_ids),
        "baseline_a_group_ids": ";".join(row.baseline_a_group_ids),
        "baseline_b_group_ids": ";".join(row.baseline_b_group_ids),
        "missing_baseline_task_sets": ";".join(row.missing_baseline_task_sets),
        "n_a": row.n_a,
        "n_b": row.n_b,
        "quality_a_mean": _float(row.quality_a_mean, 12),
        "quality_b_mean": _float(row.quality_b_mean, 12),
        "quality_delta_a_minus_b": _float(row.quality_delta, 12),
        "quality_ci_low_2_5": _float(row.quality_ci_low, 12),
        "quality_ci_high_97_5": _float(row.quality_ci_high, 12),
        "cost_per_success_a_usd": _float(row.cost_per_success_a, 9),
        "cost_per_success_b_usd": _float(row.cost_per_success_b, 9),
        "cost_per_success_delta_a_minus_b": _float(
            row.cost_per_success_delta, 9
        ),
        "cost_ci_low": _float(row.cost_ci_low, 9),
        "cost_ci_high": _float(row.cost_ci_high, 9),
        "cost_valid_bootstrap_replicates": row.cost_valid_replicates,
        "p95_a_mean_ms": _float(row.p95_a_mean, 6),
        "p95_b_mean_ms": _float(row.p95_b_mean, 6),
        "p95_delta_a_minus_b_ms": _float(row.p95_delta, 6),
        "p95_ci_low": _float(row.p95_ci_low, 6),
        "p95_ci_high": _float(row.p95_ci_high, 6),
        "baseline_quality_lift_a": _float(row.baseline_quality_lift_a, 12),
        "baseline_quality_lift_b": _float(row.baseline_quality_lift_b, 12),
        "baseline_quality_lift_delta_a_minus_b": _float(
            row.baseline_quality_lift_delta, 12
        ),
        "baseline_p95_change_a_ms": _float(row.baseline_p95_change_a, 6),
        "baseline_p95_change_b_ms": _float(row.baseline_p95_change_b, 6),
        "baseline_p95_change_delta_a_minus_b_ms": _float(
            row.baseline_p95_change_delta, 6
        ),
        "sample_detail": row.sample_detail,
    }


def _model_pair_row(pair: ModelPairCluster) -> dict[str, object]:
    return {
        "pair_id": pair.pair_id,
        "task_set_id": pair.task_set_id,
        "config": pair.config,
        "model_a": pair.model_a,
        "model_b": pair.model_b,
        "group_a_id": pair.group_a_id,
        "group_b_id": pair.group_b_id,
        "baseline_a_group_ids": ";".join(pair.baseline_a_group_ids),
        "baseline_b_group_ids": ";".join(pair.baseline_b_group_ids),
        "n_a": pair.n_a,
        "n_b": pair.n_b,
        "successful_a": pair.successful_a,
        "successful_b": pair.successful_b,
        "quality_a": _float(pair.quality_a, 12),
        "quality_b": _float(pair.quality_b, 12),
        "quality_delta_a_minus_b": _float(pair.quality_delta, 12),
        "cost_total_a_usd": _float(pair.cost_total_a, 9),
        "cost_total_b_usd": _float(pair.cost_total_b, 9),
        "cost_per_success_a_usd": _float(pair.cost_per_success_a, 9),
        "cost_per_success_b_usd": _float(pair.cost_per_success_b, 9),
        "cost_per_success_delta_a_minus_b": _float(
            pair.cost_per_success_delta, 9
        ),
        "p95_a_ms": pair.p95_a,
        "p95_b_ms": pair.p95_b,
        "p95_delta_a_minus_b_ms": pair.p95_delta,
        "baseline_status": pair.baseline_status,
        "quality_lift_a": _float(pair.quality_lift_a, 12),
        "quality_lift_b": _float(pair.quality_lift_b, 12),
        "quality_lift_delta_a_minus_b": _float(
            pair.quality_lift_delta, 12
        ),
        "p95_change_a_ms": pair.p95_change_a,
        "p95_change_b_ms": pair.p95_change_b,
        "p95_change_delta_a_minus_b_ms": pair.p95_change_delta,
    }


def _comparison_row(item: MetricComparison) -> dict[str, object]:
    return {
        "summary_run_id": item.summary_run_id,
        "group_id": item.group_id or "",
        "task_set_id": item.task_set_id,
        "evaluator_id": item.evaluator_id,
        "model_id": item.model_id,
        "config": item.config,
        "metric": item.metric,
        "summary_value": _metric_value(item.metric, item.summary_value),
        "recomputed_value": _metric_value(item.metric, item.recomputed_value),
        "absolute_difference": _float(item.absolute_difference, 12),
        "tolerance": _tolerance_text(item.tolerance),
        "comparison_mode": item.comparison_mode,
        "match": str(item.match).lower(),
        "source_file": item.source_path,
        "source_line": item.source_line,
    }


def _quarantine_row(item: QuarantineRow) -> dict[str, object]:
    return {
        "category": item.category,
        "reason_code": item.reason_code,
        "reason_codes": item.reason_code,
        "detail": item.detail,
        "task_set_id": item.task_set_id or "",
        "evaluator_id": item.evaluator_id or "",
        "model_id": item.model_id or "",
        "config": item.config or "",
        "case_id": item.case_id or "",
        "source_file": item.source_path,
        "line_number": item.line_number,
        "record_hash": item.record_hash,
        "record_json": item.record_json or "",
    }


def _quarantine_csv_rows(
    rows: tuple[QuarantineRow, ...],
) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
    """Collapse multiple reason codes for one source record into one CSV row."""
    grouped: dict[tuple[str, str, int, str], list[QuarantineRow]] = {}
    group_issues: list[QuarantineRow] = []
    for item in rows:
        if item.category == "group_issue":
            group_issues.append(item)
            continue
        key = (item.category, item.source_path, item.line_number, item.record_hash)
        grouped.setdefault(key, []).append(item)

    records: list[dict[str, object]] = []
    for items in grouped.values():
        first = items[0]
        codes = list(dict.fromkeys(item.reason_code for item in items))
        row = _quarantine_row(first)
        row["reason_code"] = codes[0]
        row["reason_codes"] = ";".join(codes)
        row["detail"] = (
            first.detail
            if len(items) == 1
            else " | ".join(f"{item.reason_code}: {item.detail}" for item in items)
        )
        records.append(row)
    records.sort(
        key=lambda row: (
            str(row["source_file"]),
            int(str(row["line_number"])),
            str(row["category"]),
            str(row["reason_code"]),
            str(row["record_hash"]),
        )
    )

    issue_rows = [
        _quarantine_row(item)
        for item in _sorted_quarantine(tuple(group_issues))
    ]
    return records, issue_rows


def _quality_rows(analysis: AnalysisResult) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    for item in _sorted_quarantine(analysis.quarantines):
        rows.append(
            {
                "report_type": item.category,
                "reason_code": item.reason_code,
                "detail": item.detail,
                "task_set_id": item.task_set_id or "",
                "evaluator_id": item.evaluator_id or "",
                "model_id": item.model_id or "",
                "config": item.config or "",
                "source_file": item.source_path,
                "line_number": item.line_number,
                "group_id": "",
                "metric": "",
                "summary_value": "",
                "recomputed_value": "",
                "absolute_difference": "",
                "tolerance": "",
            }
        )
    for mismatch in analysis.mismatches:
        rows.append(
            {
                "report_type": "metric_mismatch",
                "reason_code": "SUMMARY_METRIC_MISMATCH",
                "detail": (
                    f"summary {mismatch.metric} differs from recomputed value "
                    f"({mismatch.comparison_mode}, tolerance {mismatch.tolerance:g})"
                ),
                "task_set_id": mismatch.task_set_id,
                "evaluator_id": mismatch.evaluator_id,
                "model_id": mismatch.model_id,
                "config": mismatch.config,
                "source_file": mismatch.source_path,
                "line_number": mismatch.source_line,
                "group_id": mismatch.group_id or "",
                "metric": mismatch.metric,
                "summary_value": _metric_value(
                    mismatch.metric, mismatch.summary_value
                ),
                "recomputed_value": _metric_value(
                    mismatch.metric, mismatch.recomputed_value
                ),
                "absolute_difference": _float(mismatch.absolute_difference, 12),
                "tolerance": _tolerance_text(mismatch.tolerance),
            }
        )
    return sorted(
        rows,
        key=lambda row: (
            str(row["report_type"]),
            str(row["source_file"]),
            int(str(row["line_number"] or 0)),
            str(row["reason_code"]),
            str(row["metric"]),
            str(row["detail"]),
        ),
    )


def _render_markdown(
    analysis: AnalysisResult,
    *,
    seed: int,
    bootstrap_samples: int,
    cost_threshold_pct: float,
) -> str:
    lines: list[str] = [
        "# Evaluation Upgrade Analysis",
        "",
        "This report is generated from accepted case-level facts. Quarantined or "
        "conflicting records never enter metric recomputation. Missing baselines "
        "and missing configurations are shown as unavailable, never as zero lift.",
        "",
        "## Decision policy",
        "",
        f"- Quality lift: paired cluster bootstrap over task sets; "
        f"{bootstrap_samples:,} replicates, seed `{seed}`, 2.5%/97.5% percentile interval.",
        f"- Cost per successful task is acceptable when its increase is at most "
        f"{_float(cost_threshold_pct, 6)}% (config versus same-model no-skill baseline).",
        "- Any candidate safety violation blocks promotion; any increase in regression "
        "rate is flagged for review.",
        "- `PROMOTE_CANDIDATE` requires a quality CI entirely above zero, acceptable "
        "cost per success, and no regression-rate increase or safety violation.",
        "",
        "## Executive conclusions",
        "",
    ]

    skill_lifts = [
        lift
        for lift in analysis.lifts
        if lift.config in NEW_CONFIG_VALUES
        and lift.config != RunConfig.NEW_NO_SKILL.value
    ]
    if not skill_lifts:
        lines.append("No new-model skill configurations have accepted case facts.")
    for lift in skill_lifts:
        lines.extend(_conclusion_lines(lift))

    lines.extend(["", "### Intervals relative to zero", ""])
    above = [
        lift
        for lift in skill_lifts
        if lift.ci_excludes_zero == "YES_ABOVE"
    ]
    below = [
        lift
        for lift in skill_lifts
        if lift.ci_excludes_zero == "YES_BELOW"
    ]
    other = [
        lift
        for lift in skill_lifts
        if lift.ci_excludes_zero not in {"YES_ABOVE", "YES_BELOW"}
    ]
    lines.append(
        "- Entirely above zero: "
        + (", ".join(_lift_label(lift) for lift in above) or "none")
    )
    lines.append(
        "- Entirely below zero: "
        + (", ".join(_lift_label(lift) for lift in below) or "none")
    )
    lines.append(
        "- Crossing zero or not computable: "
        + (", ".join(_lift_label(lift) for lift in other) or "none")
    )

    risk_lifts = [
        lift
        for lift in analysis.lifts
        if lift.safety_violations_config > 0
        or (
            lift.status == "NOT_APPLICABLE_OLD_MODEL"
            and lift.regression_rate_config is not None
            and lift.regression_rate_config > 0
        )
        or (lift.regression_rate_delta is not None and lift.regression_rate_delta > 0)
        or "MISSING_BASELINE_TASK_SETS" in lift.risk_flags
    ]
    lines.extend(["", "### Regression, safety, and baseline risks", ""])
    if not risk_lifts:
        lines.append("No accepted group reports safety violations, regression-rate "
                     "increase, or a missing baseline.")
    for lift in risk_lifts:
        lines.append(
            f"- {_lift_label(lift)}: safety={lift.safety_violations_config}, "
            f"regression rate={_na(_float(lift.regression_rate_config, 6))} "
            f"(baseline {_na(_float(lift.regression_rate_baseline, 6))}), "
            f"missing baseline task sets={_join(lift.missing_baseline_task_sets) or 'none'}."
        )

    lines.extend(
        [
            "",
            "## Lift and cost differences",
            "",
            "Point estimates are equal-weight means of paired task-set differences. "
            "`n config/baseline` counts accepted cases in the clusters used for the "
            "point estimate; `sample_detail` in `lift.csv` gives every task-set split.",
            "",
        ]
    )
    lift_headers = (
        "model",
        "config",
        "lift_id",
        "task sets",
        "n config/base",
        "quality lift",
        "95% CI",
        "vs 0",
        "success delta",
        "cost/case delta",
        "cost/success config/base",
        "cost verdict",
        "regression rate config/base",
        "safety config/base",
        "status",
        "decision",
    )
    lift_rows: list[tuple[str, ...]] = []
    for lift in analysis.lifts:
        ci = (
            f"[{_float(lift.quality_ci_low, 6)}, {_float(lift.quality_ci_high, 6)}]"
            if lift.quality_ci_low is not None
            else "not computable"
        )
        safety_baseline = _na(
            ""
            if lift.safety_violations_baseline is None
            else str(lift.safety_violations_baseline)
        )
        lift_rows.append(
            (
                lift.model_id,
                lift.config,
                lift.lift_id,
                str(len(lift.task_sets)),
                f"{lift.n_config}/{lift.n_baseline}",
                _signed(lift.quality_lift, 6),
                ci,
                lift.ci_excludes_zero,
                _signed(lift.success_delta, 6),
                _signed(lift.cost_delta_per_case, 6),
                f"{_na(_float(lift.cost_per_success_config, 6))}/"
                f"{_na(_float(lift.cost_per_success_baseline, 6))}",
                lift.cost_verdict,
                f"{_na(_float(lift.regression_rate_config, 6))}/"
                f"{_na(_float(lift.regression_rate_baseline, 6))}",
                f"{lift.safety_violations_config}/{safety_baseline}",
                lift.status,
                lift.decision,
            )
        )
    lines.extend(_markdown_table(lift_headers, lift_rows))

    lines.extend(
        [
            "",
            "## Cross-model comparisons",
            "",
            "For every unordered model pair at the same task set and config, "
            "delta is **model_a - model_b**. Quality and p95 point estimates "
            "and intervals use equal-weight means of paired task-set "
            "differences; cost per success uses pooled cost divided by pooled "
            "successful cases, and its bootstrap resamples task-set cost and "
            "success totals. Fewer than two task sets means point-only with "
            "all intervals marked not computable. Raw same-config differences "
            "remain available when a no-skill baseline is missing; "
            "**baseline-adjusted lift/change fields are blank and marked "
            "`MISSING_BASELINE` rather than zero**.",
            "",
        ]
    )
    if not analysis.model_comparisons:
        lines.append("No task set/config has two models to compare.")
    for model_row in analysis.model_comparisons:
        lines.extend(_model_conclusion_lines(model_row))

    model_headers = (
        "config",
        "model_a",
        "model_b",
        "task sets",
        "n a/b",
        "quality delta [95% CI]",
        "quality significance",
        "cost/success a/b; delta [95% CI]",
        "cost significance",
        "p95 delta ms [95% CI]",
        "p95 significance",
        "baseline-adjusted",
    )
    model_rows: list[tuple[str, ...]] = []
    for row in analysis.model_comparisons:
        quality_ci = _interval(row.quality_ci_low, row.quality_ci_high, 6)
        cost_ci = _interval(row.cost_ci_low, row.cost_ci_high, 6)
        p95_ci = _interval(row.p95_ci_low, row.p95_ci_high, 3)
        model_rows.append(
            (
                row.config,
                row.model_a,
                row.model_b,
                str(len(row.task_sets)),
                f"{row.n_a}/{row.n_b}",
                f"{_signed(row.quality_delta, 6)} {quality_ci}",
                row.quality_significance,
                f"{_na(_float(row.cost_per_success_a, 6))}/"
                f"{_na(_float(row.cost_per_success_b, 6))}; "
                f"{_signed(row.cost_per_success_delta, 6)} {cost_ci}",
                row.cost_significance,
                f"{_signed(row.p95_delta, 3)} {p95_ci}",
                row.p95_significance,
                row.baseline_status,
            )
        )
    lines.extend(["", "### Pairwise table", ""])
    lines.extend(_markdown_table(model_headers, model_rows))

    lines.extend(
        [
            "",
            "## Recomputed group metrics",
            "",
            "Each `group_id` joins to `group-metrics.csv`, whose `fact_ids` and "
            "`fact_refs` columns identify the exact case-fact rows.",
            "",
        ]
    )
    group_headers = (
        "group_id",
        "task set",
        "evaluator",
        "model",
        "config",
        "asset",
        "workflow",
        "n",
        "success",
        "quality",
        "cost total",
        "p50/p95 ms",
        "tools",
        "human",
        "regressions",
        "safety",
        "cost/success",
    )
    group_rows = [
        (
            group.group_id,
            group.task_set_id,
            group.evaluator_id,
            group.model_id,
            group.config,
            group.asset_version or "-",
            group.workflow_version or "-",
            str(group.n_cases),
            _float(group.success_rate, 6),
            _float(group.quality_mean, 6),
            _float(group.cost_total, 6),
            f"{group.latency_p50_ms}/{group.latency_p95_ms}",
            str(group.tool_calls_total),
            str(group.human_interventions_total),
            f"{group.regressions} ({_float(group.regression_rate, 6)})",
            f"{group.safety_violations} ({_float(group.safety_violation_rate, 6)})",
            _float(group.cost_per_success, 6),
        )
        for group in analysis.groups
    ]
    lines.extend(_markdown_table(group_headers, group_rows))

    lines.extend(["", "## Task-set drill-down", ""])
    lines.append(
        "This table pools all models at `task_set × config`; `model_ids` and "
        "`group_ids` preserve the model-specific scope. Percentiles are "
        "recomputed from every accepted case."
    )
    lines.append("")
    task_set_headers = (
        "task set",
        "config",
        "models",
        "n",
        "quality",
        "success",
        "cost total",
        "p50/p95 ms",
        "tools",
        "human",
        "regressions",
        "safety",
    )
    task_set_rows = [
        (
            row.task_set_id,
            row.config,
            row.model_ids,
            str(row.n_cases),
            _float(row.quality_mean, 6),
            _float(row.success_rate, 6),
            _float(row.cost_total, 6),
            f"{row.latency_p50_ms}/{row.latency_p95_ms}",
            str(row.tool_calls_total),
            str(row.human_interventions_total),
            str(row.regressions),
            str(row.safety_violations),
        )
        for row in analysis.task_set_metrics
    ]
    lines.extend(_markdown_table(task_set_headers, task_set_rows))

    lines.extend(["", "### Top quality declines within each task set", ""])
    lines.append(
        "Each case is compared with the same model/task-set/case_id no-skill "
        "baseline. Only negative deltas are ranked; up to five worst cases "
        "per task set across all models/configs are shown here. The CSV "
        "additionally keeps a top-five ranking for every model/config and "
        "both source locations. Cases without a matching baseline are not "
        "assigned a zero delta."
    )
    lines.append("")
    declines_by_task: dict[str, list[QualityDecline]] = {}
    for decline in analysis.quality_declines:
        declines_by_task.setdefault(decline.task_set_id, []).append(decline)
    for task_set in sorted({row.task_set_id for row in analysis.task_set_metrics}):
        lines.append(f"#### {task_set}")
        lines.append("")
        declined = sorted(
            declines_by_task.get(task_set, []),
            key=lambda item: (item.quality_delta, item.model_id, item.config, item.case_id),
        )[:5]
        if not declined:
            lines.append("No negative same-case quality decline with a baseline match.")
            lines.append("")
            continue
        decline_headers = ("rank", "model", "config", "case_id", "quality", "baseline", "delta")
        decline_rows = [
            (
                str(rank),
                item.model_id,
                item.config,
                item.case_id,
                _float(item.quality, 6),
                _float(item.baseline_quality, 6),
                _signed(item.quality_delta, 6),
            )
            for rank, item in enumerate(declined, start=1)
        ]
        lines.extend(_markdown_table(decline_headers, decline_rows))
        lines.append("")

    lines.extend(["", "## Leave-one-task-set-out sensitivity", ""])
    if analysis.sensitivity_status == _SENSITIVITY_NA:
        lines.append(
            "**NOT APPLICABLE: fewer than 3 task sets.** No omission or "
            "pseudo-interval was computed. `sensitivity-summary.csv` marks "
            "each lift/model comparison as not applicable."
        )
    else:
        changed = [
            row
            for row in analysis.sensitivity_summaries
            if row.stable is False and row.status in {"COMPUTED", "TARGET_REMOVED"}
        ]
        lines.append(
            f"Recomputed lift and cross-model conclusions after omitting "
            f"each task set using "
            f"{analysis.sensitivity_samples} bootstrap replicates per "
            f"omission. Targets with fewer than three task sets are marked "
            f"not applicable. Full per-omission values are in "
            f"`sensitivity.csv`."
        )
        lines.append("")
        if not changed:
            lines.append(
                "No lift decision or cross-model quality/cost/p95 "
                "significance classification changed under a single-task-set "
                "omission for targets with at least three task sets."
            )
        else:
            sensitivity_headers = (
                "type",
                "target",
                "label",
                "changed omissions",
                "full conclusion",
            )
            sensitivity_rows = [
                (
                    row.analysis_type,
                    row.target_id,
                    row.label,
                    ";".join(row.changed_task_sets),
                    row.full_conclusion,
                )
                for row in changed
            ]
            lines.extend(_markdown_table(sensitivity_headers, sensitivity_rows))

    lines.extend(["", "## Summary metric reconciliation", ""])
    mismatch_word = "mismatch" if len(analysis.mismatches) == 1 else "mismatches"
    lines.append(
        f"Compared {len(analysis.summaries)} summary runs across "
        f"{len(analysis.comparisons)} metric cells; "
        f"**{len(analysis.mismatches)} {mismatch_word}**."
    )
    lines.append("")
    lines.append(
        "Tolerances: quality and success_rate absolute error ≤ 1e-9; cost_usd "
        "absolute error ≤ 1e-6; latency p50/p95, tool_calls, "
        "human_interventions, regressions, and safety_violations must match exactly. "
        "Floating comparisons use `abs(recomputed - summary) <= tolerance + "
        "max(1e-15, tolerance * 1e-6)` to absorb binary rounding; exact metrics "
        "use equality."
    )
    lines.append("")
    if analysis.mismatches:
        mismatch_headers = (
            "source",
            "line",
            "model",
            "config",
            "metric",
            "summary",
            "recomputed",
            "abs diff",
            "tolerance",
            "group_id",
        )
        mismatch_rows = [
            (
                item.source_path,
                str(item.source_line),
                item.model_id,
                item.config,
                item.metric,
                _metric_value(item.metric, item.summary_value),
                _metric_value(item.metric, item.recomputed_value),
                _float(item.absolute_difference, 12),
                _tolerance_text(item.tolerance),
                item.group_id or "NO_CASE_GROUP",
            )
            for item in analysis.mismatches
        ]
        lines.extend(_markdown_table(mismatch_headers, mismatch_rows))
    else:
        lines.append("No summary mismatch was detected for the available comparisons.")

    lines.extend(["", "## Data quality and quarantine", ""])
    category_counts = Counter(item.category for item in analysis.quarantines)
    reason_counts = Counter(
        (item.category, item.reason_code) for item in analysis.quarantines
    )
    lines.append(
        f"Accepted facts: **{len(analysis.facts)}**; summary runs: "
        f"**{len(analysis.summaries)}**; quarantine issue rows: "
        f"**{len(analysis.quarantines)}** "
        f"(quarantined={category_counts.get('quarantined', 0)}, "
        f"conflict={category_counts.get('conflict', 0)}, "
        f"group_issue={category_counts.get('group_issue', 0)}). "
        "`quarantine.csv` has one row per isolated source record with all "
        "reason codes; `group-issues.csv` has current group-level findings."
    )
    lines.append("")
    if reason_counts:
        reason_headers = ("category", "reason_code", "rows", "example source")
        reason_rows: list[tuple[str, ...]] = []
        for (category, code), count in sorted(reason_counts.items()):
            example = next(
                item
                for item in analysis.quarantines
                if item.category == category and item.reason_code == code
            )
            reason_rows.append(
                (
                    category,
                    code,
                    str(count),
                    f"{example.source_path}:{example.line_number}",
                )
            )
        lines.extend(_markdown_table(reason_headers, reason_rows))
    else:
        lines.append("No quarantine or group-quality issues were recorded.")

    group_issues = [
        item for item in analysis.quarantines if item.category == "group_issue"
    ]
    if group_issues:
        lines.extend(["", "### Missing baselines and incomplete configurations", ""])
        issue_headers = (
            "reason",
            "task set",
            "evaluator",
            "model",
            "config",
            "detail",
            "source",
        )
        issue_rows = [
            (
                item.reason_code,
                item.task_set_id or "",
                item.evaluator_id or "",
                item.model_id or "",
                item.config or "",
                item.detail,
                f"{item.source_path}:{item.line_number}",
            )
            for item in group_issues
        ]
        lines.extend(_markdown_table(issue_headers, issue_rows))

    lines.extend(
        [
            "",
            "## Traceability and reproducibility",
            "",
            "- `case-facts.csv` contains every accepted fact, its source file/line, "
            "payload hash, and source-content hash.",
            "- `group-metrics.csv` maps each `group_id` to `fact_ids` and `fact_refs`.",
            "- `lift-by-task-set.csv` contains every `pair_id` and both group IDs; "
            "the overall point estimate is the unweighted mean of its `quality_lift`, "
            "`success_delta`, and `cost_per_case_delta` values for the relevant "
            "model/config.",
            "- `lift.csv` lists the exact `pair_ids`, `config_group_ids`, and "
            "`baseline_group_ids` behind each overall row and reports sample sizes.",
            "- `model-comparison-by-task-set.csv` contains one `mpair` per "
            "task set/model pair with both group IDs and optional baseline "
            "IDs; `model-comparisons.csv` lists all `pair_ids` and group IDs "
            "behind each overall pairwise interval.",
            "- `quarantine.csv` preserves all reason codes, source file, line "
            "number, record hash, and raw record, one row per isolated record; "
            "`group-issues.csv` lists missing baselines and incomplete "
            "comparisons, and `quality-report.csv` additionally lists "
            "summary-metric mismatches.",
            "- `manifest.json` records input SHA-256 hashes, row/line counts, seed, "
            "bootstrap settings, tolerances, and report-file hashes. Only its "
            "`generated_at` and `batches` are expected to vary between runs.",
            "",
        ]
    )
    return "\n".join(lines)


def _interval(low: float | None, high: float | None, digits: int) -> str:
    if low is None or high is None:
        return "[not computable]"
    return f"[{_signed(low, digits)}, {_signed(high, digits)}]"


def _model_conclusion_lines(row: ModelComparisonRow) -> list[str]:
    quality_ci = _interval(row.quality_ci_low, row.quality_ci_high, 6)
    cost_ci = _interval(row.cost_ci_low, row.cost_ci_high, 6)
    p95_ci = _interval(row.p95_ci_low, row.p95_ci_high, 3)
    if row.baseline_status == "OK":
        adjusted = (
            "baseline-adjusted quality-lift delta "
            f"{_signed(row.baseline_quality_lift_delta, 6)}, p95-change delta "
            f"{_signed(row.baseline_p95_change_delta, 3)} ms"
        )
    elif row.baseline_status == "NOT_APPLICABLE_OLD_MODEL":
        adjusted = "baseline adjustment not applicable for old-model/old-skill"
    else:
        adjusted = (
            "baseline-adjusted differences NOT COMPUTABLE (missing no-skill "
            f"baseline in: {_join(row.missing_baseline_task_sets) or 'unknown'})"
        )
    return [
        f"- {row.config}: **{row.model_a} vs {row.model_b}** "
        f"(`{row.comparison_id}`): quality delta "
        f"{_signed(row.quality_delta, 6)} {quality_ci} -> "
        f"{row.quality_significance}; cost/success delta "
        f"{_signed(row.cost_per_success_delta, 6)} {cost_ci} -> "
        f"{row.cost_significance}; p95 delta "
        f"{_signed(row.p95_delta, 3)} ms {p95_ci} -> "
        f"{row.p95_significance}; sample n={row.n_a}/{row.n_b} across "
        f"{len(row.task_sets)} task sets ({row.sample_detail}); {adjusted}."
    ]


def _conclusion_lines(lift: LiftRow) -> list[str]:
    label = _lift_label(lift)
    if lift.quality_lift is None:
        return [
            f"- {label} (`{lift.lift_id}`): **{lift.decision}**; no paired point "
            f"estimate. status={lift.status}; n_config={lift.n_config}, "
            f"n_baseline={lift.n_baseline}; missing baseline task sets="
            f"{_join(lift.missing_baseline_task_sets) or 'none'}; missing config "
            f"task sets={_join(lift.missing_config_task_sets) or 'none'}."
        ]
    if lift.quality_ci_low is not None and lift.quality_ci_high is not None:
        interval = (
            f"[{_signed(lift.quality_ci_low, 6)}, "
            f"{_signed(lift.quality_ci_high, 6)}]"
        )
    else:
        interval = "not computable (fewer than 2 paired task sets)"
    risks = _join(lift.risk_flags) or "none"
    return [
        f"- {label} (`{lift.lift_id}`): **{lift.decision}**; quality lift "
        f"{_signed(lift.quality_lift, 6)} (95% CI {interval}; "
        f"{lift.ci_excludes_zero}); success delta "
        f"{_signed(lift.success_delta, 6)}; cost/case delta "
        f"{_signed(lift.cost_delta_per_case, 6)}; cost/success "
        f"{_na(_float(lift.cost_per_success_config, 6))} vs "
        f"{_na(_float(lift.cost_per_success_baseline, 6))} "
        f"({_na(_float(lift.cost_per_success_change_pct, 2))}%, {lift.cost_verdict}); "
        f"regression rate {_na(_float(lift.regression_rate_config, 6))} vs "
        f"{_na(_float(lift.regression_rate_baseline, 6))}; safety "
        f"{lift.safety_violations_config} vs {lift.safety_violations_baseline}; "
        f"sample n={lift.n_config}/{lift.n_baseline} across "
        f"{len(lift.task_sets)} task sets ({lift.sample_detail or 'none'}); "
        f"risks: {risks}."
    ]


def _lift_label(lift: LiftRow) -> str:
    return f"{lift.model_id}/{lift.config}"


def _markdown_table(
    headers: tuple[str, ...], rows: Sequence[Sequence[str]]
) -> list[str]:
    lines = [
        "| " + " | ".join(headers) + " |",
        "| " + " | ".join("---" for _ in headers) + " |",
    ]
    for row in rows:
        lines.append("| " + " | ".join(_md_cell(value) for value in row) + " |")
    if not rows:
        lines.append("| " + " | ".join("" for _ in headers) + " |")
    return lines


def _md_cell(value: str) -> str:
    return value.replace("|", "\\|").replace("\n", " ")


def _sorted_quarantine(rows: tuple[QuarantineRow, ...]) -> list[QuarantineRow]:
    return sorted(
        rows,
        key=lambda item: (
            item.category,
            item.source_path,
            item.line_number,
            item.reason_code,
            item.detail,
            item.record_hash,
        ),
    )


def _write_csv(
    path: Path, columns: tuple[str, ...], rows: list[dict[str, object]]
) -> None:
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(
            handle,
            fieldnames=columns,
            lineterminator="\n",
            extrasaction="ignore",
        )
        writer.writeheader()
        writer.writerows(rows)


def _float(value: float | None, digits: int) -> str:
    if value is None:
        return ""
    if value == 0 or f"{value:.{digits}f}" == f"{-0.0:.{digits}f}":
        value = 0.0
    return f"{value:.{digits}f}"


def _signed(value: float | None, digits: int) -> str:
    if value is None:
        return ""
    if value == 0 or f"{value:+.{digits}f}" == f"{-0.0:+.{digits}f}":
        value = 0.0
    return f"{value:+.{digits}f}"


def _metric_value(metric: str, value: float | None) -> str:
    if value is None:
        return ""
    if metric in INT_METRICS:
        return str(int(value))
    if metric == "cost_usd":
        return _float(value, 9)
    return _float(value, 12)


def _tolerance_text(tolerance: float) -> str:
    if tolerance == 0:
        return "exact"
    return f"{tolerance:.9f}".rstrip("0").rstrip(".")


def _join(values: tuple[str, ...]) -> str:
    return ";".join(values)


def _na(value: str) -> str:
    return value or "n/a"


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _utc_timestamp() -> str:
    return (
        datetime.now(UTC)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _significant(significance: str) -> str:
    if significance in {"SIGNIFICANT_A_HIGHER", "SIGNIFICANT_A_LOWER"}:
        return "YES"
    if significance == "NOT_SIGNIFICANT_CROSSES_ZERO":
        return "NO"
    return "NOT_COMPUTABLE"


_SENSITIVITY_NA = "NOT_APPLICABLE_FEWER_THAN_3_TASK_SETS"

INT_METRICS = frozenset(
    {
        "latency_p50_ms",
        "latency_p95_ms",
        "tool_calls",
        "human_interventions",
        "regressions",
        "safety_violations",
    }
)
NEW_CONFIG_VALUES = frozenset(config.value for config in RunConfig) - {
    RunConfig.OLD_MODEL_OLD_SKILL.value
}
