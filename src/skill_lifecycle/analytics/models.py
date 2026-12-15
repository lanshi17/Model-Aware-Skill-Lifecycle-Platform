"""Typed rows and analysis results used by the evaluation analytics store."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class Fact:
    fact_id: int
    natural_key: str
    task_set_id: str
    evaluator_id: str
    model_id: str
    config: str
    asset_version: str
    workflow_version: str
    case_id: str
    success: bool
    quality: float
    cost_usd: float
    latency_ms: int
    tool_calls: int
    human_interventions: int
    regression: bool
    safety_violation: bool
    trace_ref: str | None
    artifact_ref: str
    run_id: str
    comparison_id: str
    old_model_id: str | None
    new_model_id: str | None
    payload_hash: str
    payload_json: str
    source_file_id: int
    source_path: str
    source_line: int
    source_hash: str
    first_batch_id: str


@dataclass(frozen=True)
class SummaryRun:
    summary_run_id: int
    natural_key: str
    task_set_id: str
    evaluator_id: str
    model_id: str
    config: str
    asset_version: str
    workflow_version: str
    artifact_ref: str
    old_model_id: str | None
    new_model_id: str | None
    quality: float | None
    success_rate: float | None
    cost_usd: float | None
    latency_p50_ms: int | None
    latency_p95_ms: int | None
    tool_calls: int | None
    human_interventions: int | None
    regressions: int | None
    safety_violations: int | None
    valid: bool
    payload_hash: str
    payload_json: str
    source_file_id: int
    source_path: str
    source_line: int
    source_hash: str
    first_batch_id: str


@dataclass(frozen=True)
class QuarantineRow:
    issue_id: int
    batch_id: str
    category: str
    reason_code: str
    detail: str
    source_path: str
    line_number: int
    record_hash: str
    record_json: str | None
    task_set_id: str | None
    evaluator_id: str | None
    model_id: str | None
    config: str | None
    case_id: str | None
    created_at: str


@dataclass(frozen=True)
class GroupIssue:
    reason_code: str
    detail: str
    task_set_id: str
    evaluator_id: str
    source_path: str
    line_number: int
    model_id: str | None = None
    config: str | None = None


@dataclass(frozen=True)
class SourceFile:
    file_id: int
    relative_path: str
    content_hash: str
    kind: str
    line_count: int
    record_count: int
    summary_run_count: int
    first_batch_id: str
    first_seen_at: str


@dataclass(frozen=True)
class Batch:
    batch_id: str
    started_at: str
    input_root: str
    total_records: int
    accepted: int
    quarantined: int
    conflicts: int
    skipped: int
    summary_total: int
    summary_accepted: int
    summary_quarantined: int
    summary_conflicts: int
    summary_skipped: int


@dataclass(frozen=True)
class IngestCounts:
    total: int = 0
    accepted: int = 0
    quarantined: int = 0
    conflicts: int = 0
    skipped: int = 0

    def as_dict(self) -> dict[str, int]:
        return {
            "total": self.total,
            "accepted": self.accepted,
            "quarantined": self.quarantined,
            "conflicts": self.conflicts,
            "skipped": self.skipped,
        }

    @property
    def conserved(self) -> bool:
        return self.accepted + self.quarantined + self.conflicts + self.skipped == self.total


@dataclass(frozen=True)
class IngestResult:
    batch_id: str
    case_records: IngestCounts
    summary_runs: IngestCounts
    files_scanned: int
    files_skipped: int
    group_issues: int

    @property
    def new_anomaly_records(self) -> int:
        return (
            self.case_records.quarantined
            + self.case_records.conflicts
            + self.summary_runs.quarantined
            + self.summary_runs.conflicts
        )

    def as_dict(self) -> dict[str, object]:
        cases = self.case_records
        summaries = self.summary_runs
        combined = IngestCounts(
            total=cases.total + summaries.total,
            accepted=cases.accepted + summaries.accepted,
            quarantined=cases.quarantined + summaries.quarantined,
            conflicts=cases.conflicts + summaries.conflicts,
            skipped=cases.skipped + summaries.skipped,
        )
        return {
            "batch_id": self.batch_id,
            "files_scanned": self.files_scanned,
            "files_skipped": self.files_skipped,
            # Top-level aliases describe JSONL case records, the primary unit.
            "total": cases.total,
            "accepted": cases.accepted,
            "quarantined": cases.quarantined,
            "conflicts": cases.conflicts,
            "skipped": cases.skipped,
            "conserved": cases.conserved,
            "case_records": {**cases.as_dict(), "conserved": cases.conserved},
            "summary_runs": {
                **summaries.as_dict(),
                "conserved": summaries.conserved,
            },
            "summary": {**summaries.as_dict(), "conserved": summaries.conserved},
            "all_records": {**combined.as_dict(), "conserved": combined.conserved},
            "new_anomaly_records": self.new_anomaly_records,
            "group_issues": self.group_issues,
        }


@dataclass(frozen=True)
class GroupMetrics:
    group_id: str
    triple_id: str
    task_set_id: str
    evaluator_id: str
    model_id: str
    config: str
    asset_version: str
    workflow_version: str
    n_cases: int
    successful_cases: int
    quality_mean: float
    success_rate: float
    cost_total: float
    cost_per_case: float
    latency_p50_ms: int
    latency_p95_ms: int
    tool_calls_total: int
    human_interventions_total: int
    regressions: int
    safety_violations: int
    regression_rate: float
    safety_violation_rate: float
    cost_per_success: float | None
    fact_ids: tuple[int, ...]
    fact_refs: tuple[str, ...]


@dataclass(frozen=True)
class TaskSetMetrics:
    task_set_id: str
    config: str
    evaluator_ids: str
    model_ids: str
    group_ids: tuple[str, ...]
    n_cases: int
    successful_cases: int
    quality_mean: float
    success_rate: float
    cost_total: float
    cost_per_case: float
    latency_p50_ms: int
    latency_p95_ms: int
    tool_calls_total: int
    human_interventions_total: int
    regressions: int
    safety_violations: int


@dataclass(frozen=True)
class QualityDecline:
    task_set_id: str
    evaluator_id: str
    model_id: str
    config: str
    case_id: str
    quality: float
    baseline_quality: float
    quality_delta: float
    source_path: str
    source_line: int
    baseline_source_path: str
    baseline_source_line: int
    rank: int


@dataclass(frozen=True)
class MetricComparison:
    summary_run_id: int
    group_id: str | None
    task_set_id: str
    evaluator_id: str
    model_id: str
    config: str
    metric: str
    summary_value: float | None
    recomputed_value: float | None
    absolute_difference: float | None
    tolerance: float
    comparison_mode: str
    match: bool
    source_path: str
    source_line: int


@dataclass(frozen=True)
class ClusterPair:
    pair_id: str
    task_set_id: str
    evaluator_id: str
    model_id: str
    config: str
    config_group_ids: tuple[str, ...]
    baseline_group_ids: tuple[str, ...]
    n_config: int
    n_baseline: int
    successful_config: int
    successful_baseline: int
    quality_config: float
    quality_baseline: float
    quality_lift: float
    success_rate_config: float
    success_rate_baseline: float
    success_delta: float
    cost_per_case_config: float
    cost_per_case_baseline: float
    cost_per_case_delta: float
    cost_total_config: float
    cost_total_baseline: float
    regressions_config: int
    regressions_baseline: int
    safety_config: int
    safety_baseline: int


@dataclass(frozen=True)
class LiftRow:
    lift_id: str
    model_id: str
    config: str
    status: str
    decision: str
    cost_verdict: str
    ci_status: str
    ci_excludes_zero: str
    risk_flags: tuple[str, ...]
    pair_ids: tuple[str, ...]
    config_group_ids: tuple[str, ...]
    baseline_group_ids: tuple[str, ...]
    task_sets: tuple[str, ...]
    missing_baseline_task_sets: tuple[str, ...]
    missing_config_task_sets: tuple[str, ...]
    n_config: int
    n_baseline: int
    quality_lift: float | None
    quality_ci_low: float | None
    quality_ci_high: float | None
    success_delta: float | None
    success_ci_low: float | None
    success_ci_high: float | None
    cost_delta_per_case: float | None
    cost_ci_low: float | None
    cost_ci_high: float | None
    cost_per_success_config: float | None
    cost_per_success_baseline: float | None
    cost_per_success_change_pct: float | None
    regression_rate_config: float | None
    regression_rate_baseline: float | None
    regression_rate_delta: float | None
    safety_violations_config: int
    safety_violations_baseline: int | None
    safety_rate_config: float | None
    safety_rate_baseline: float | None
    sample_detail: str


@dataclass(frozen=True)
class ModelPairCluster:
    """One task-set-level comparison of two models at the same config."""

    pair_id: str
    task_set_id: str
    config: str
    model_a: str
    model_b: str
    group_a_id: str
    group_b_id: str
    baseline_a_group_ids: tuple[str, ...]
    baseline_b_group_ids: tuple[str, ...]
    n_a: int
    n_b: int
    successful_a: int
    successful_b: int
    cost_total_a: float
    cost_total_b: float
    quality_a: float
    quality_b: float
    quality_delta: float
    cost_per_success_a: float | None
    cost_per_success_b: float | None
    cost_per_success_delta: float | None
    p95_a: int
    p95_b: int
    p95_delta: int
    baseline_status: str
    quality_lift_a: float | None
    quality_lift_b: float | None
    quality_lift_delta: float | None
    p95_change_a: int | None
    p95_change_b: int | None
    p95_change_delta: int | None


@dataclass(frozen=True)
class ModelComparisonRow:
    """Overall pairwise model difference across task sets for one config."""

    comparison_id: str
    config: str
    model_a: str
    model_b: str
    status: str
    baseline_status: str
    quality_significance: str
    cost_significance: str
    p95_significance: str
    task_sets: tuple[str, ...]
    pair_ids: tuple[str, ...]
    group_a_ids: tuple[str, ...]
    group_b_ids: tuple[str, ...]
    baseline_a_group_ids: tuple[str, ...]
    baseline_b_group_ids: tuple[str, ...]
    missing_baseline_task_sets: tuple[str, ...]
    n_a: int
    n_b: int
    quality_a_mean: float
    quality_b_mean: float
    quality_delta: float
    quality_ci_low: float | None
    quality_ci_high: float | None
    cost_per_success_a: float | None
    cost_per_success_b: float | None
    cost_per_success_delta: float | None
    cost_ci_low: float | None
    cost_ci_high: float | None
    cost_valid_replicates: int | None
    p95_a_mean: float
    p95_b_mean: float
    p95_delta: float
    p95_ci_low: float | None
    p95_ci_high: float | None
    baseline_quality_lift_a: float | None
    baseline_quality_lift_b: float | None
    baseline_quality_lift_delta: float | None
    baseline_p95_change_a: float | None
    baseline_p95_change_b: float | None
    baseline_p95_change_delta: float | None
    sample_detail: str


@dataclass(frozen=True)
class SensitivityRow:
    analysis_type: str
    target_id: str
    label: str
    omitted_task_set: str
    remaining_task_sets: int
    status: str
    point_estimate: float | None
    ci_low: float | None
    ci_high: float | None
    significance: str
    decision: str
    conclusion_changed: bool
    detail: str


@dataclass(frozen=True)
class SensitivitySummary:
    analysis_type: str
    target_id: str
    label: str
    status: str
    full_conclusion: str
    evaluated_omissions: int
    changed_omissions: int
    stable: bool | None
    changed_task_sets: tuple[str, ...]


@dataclass(frozen=True)
class AnalysisResult:
    groups: tuple[GroupMetrics, ...]
    comparisons: tuple[MetricComparison, ...]
    mismatches: tuple[MetricComparison, ...]
    pairs: tuple[ClusterPair, ...]
    lifts: tuple[LiftRow, ...]
    quarantines: tuple[QuarantineRow, ...]
    facts: tuple[Fact, ...]
    summaries: tuple[SummaryRun, ...]
    source_files: tuple[SourceFile, ...]
    batches: tuple[Batch, ...]
    group_issue_count: int = field(default=0)
    model_pairs: tuple[ModelPairCluster, ...] = ()
    model_comparisons: tuple[ModelComparisonRow, ...] = ()
    schema_version: int = 2
    task_set_metrics: tuple[TaskSetMetrics, ...] = ()
    quality_declines: tuple[QualityDecline, ...] = ()
    sensitivity_rows: tuple[SensitivityRow, ...] = ()
    sensitivity_summaries: tuple[SensitivitySummary, ...] = ()
    sensitivity_status: str = "NOT_RUN"
    sensitivity_samples: int = 0
