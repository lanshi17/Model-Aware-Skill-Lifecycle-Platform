"""Recompute run metrics from case facts and compare them with summaries."""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Iterable

from skill_lifecycle.analytics.keys import stable_id
from skill_lifecycle.analytics.models import (
    Fact,
    GroupMetrics,
    MetricComparison,
    QualityDecline,
    SummaryRun,
    TaskSetMetrics,
)
from skill_lifecycle.domain.evaluation import NEW_MODEL_CONFIGS, RunConfig
from skill_lifecycle.execution.replay import nearest_rank_percentile

QUALITY_ABS_TOLERANCE = 1e-9
SUCCESS_ABS_TOLERANCE = 1e-9
COST_ABS_TOLERANCE = 1e-6
EXACT_TOLERANCE = 0.0
# Binary floating subtraction can overshoot a decimal boundary by a few ulps.
# This guard is one millionth of the nominal tolerance (at least 1e-15).
FLOAT_TOLERANCE_GUARD_FACTOR = 1e-6
MIN_FLOAT_TOLERANCE_GUARD = 1e-15

METRIC_SPECS: tuple[tuple[str, str, float, str], ...] = (
    ("quality", "quality_mean", QUALITY_ABS_TOLERANCE, "absolute"),
    ("success_rate", "success_rate", SUCCESS_ABS_TOLERANCE, "absolute"),
    ("cost_usd", "cost_total", COST_ABS_TOLERANCE, "absolute"),
    ("latency_p50_ms", "latency_p50_ms", EXACT_TOLERANCE, "exact"),
    ("latency_p95_ms", "latency_p95_ms", EXACT_TOLERANCE, "exact"),
    ("tool_calls", "tool_calls_total", EXACT_TOLERANCE, "exact"),
    ("human_interventions", "human_interventions_total", EXACT_TOLERANCE, "exact"),
    ("regressions", "regressions", EXACT_TOLERANCE, "exact"),
    ("safety_violations", "safety_violations", EXACT_TOLERANCE, "exact"),
)


def aggregate_facts(facts: Iterable[Fact]) -> tuple[GroupMetrics, ...]:
    """Aggregate exactly by ``task_set x model x config``.

    Evaluator and asset/workflow versions are retained as sorted, semicolon
    separated values on the row so a pooled triple never loses its dimensions.
    Latency percentiles are recomputed from every accepted case, not by
    averaging per-run percentiles.
    """
    grouped: dict[tuple[str, str, str], list[Fact]] = defaultdict(list)
    for fact in facts:
        key = (fact.task_set_id, fact.model_id, fact.config)
        grouped[key].append(fact)

    results: list[GroupMetrics] = []
    for key, members in grouped.items():
        task_set, model, config = key
        evaluator = _joined({fact.evaluator_id for fact in members})
        asset = _joined({fact.asset_version for fact in members if fact.asset_version})
        workflow = _joined(
            {fact.workflow_version for fact in members if fact.workflow_version}
        )
        ordered = sorted(members, key=lambda fact: (fact.case_id, fact.fact_id))
        count = len(ordered)
        latencies = sorted(fact.latency_ms for fact in ordered)
        successes = sum(1 for fact in ordered if fact.success)
        regressions = sum(1 for fact in ordered if fact.regression)
        safety = sum(1 for fact in ordered if fact.safety_violation)
        quality_total = math.fsum(fact.quality for fact in ordered)
        cost_total = math.fsum(fact.cost_usd for fact in ordered)
        quality_mean = quality_total / count
        success_rate = successes / count
        group_id = stable_id("grp", *key)
        triple_id = stable_id("triple", task_set, model, config)
        results.append(
            GroupMetrics(
                group_id=group_id,
                triple_id=triple_id,
                task_set_id=task_set,
                evaluator_id=evaluator,
                model_id=model,
                config=config,
                asset_version=asset,
                workflow_version=workflow,
                n_cases=count,
                successful_cases=successes,
                quality_mean=quality_mean,
                success_rate=success_rate,
                cost_total=cost_total,
                cost_per_case=cost_total / count,
                latency_p50_ms=nearest_rank_percentile(latencies, 0.50),
                latency_p95_ms=nearest_rank_percentile(latencies, 0.95),
                tool_calls_total=sum(fact.tool_calls for fact in ordered),
                human_interventions_total=sum(
                    fact.human_interventions for fact in ordered
                ),
                regressions=regressions,
                safety_violations=safety,
                regression_rate=regressions / count,
                safety_violation_rate=safety / count,
                cost_per_success=(cost_total / successes if successes else None),
                fact_ids=tuple(fact.fact_id for fact in ordered),
                fact_refs=tuple(
                    f"{fact.source_path}:{fact.source_line}" for fact in ordered
                ),
            )
        )

    return tuple(
        sorted(
            results,
            key=lambda group: (
                group.task_set_id,
                group.evaluator_id,
                group.model_id,
                _config_order(group.config),
                group.asset_version,
                group.workflow_version,
                group.group_id,
            ),
        )
    )


def aggregate_task_sets(
    facts: Iterable[Fact], groups: Iterable[GroupMetrics]
) -> tuple[TaskSetMetrics, ...]:
    """Aggregate every model together at ``task_set x config`` granularity."""
    grouped: dict[tuple[str, str], list[Fact]] = defaultdict(list)
    for fact in facts:
        grouped[(fact.task_set_id, fact.config)].append(fact)
    group_ids: dict[tuple[str, str], list[str]] = defaultdict(list)
    for group in groups:
        group_ids[(group.task_set_id, group.config)].append(group.group_id)

    rows: list[TaskSetMetrics] = []
    for (task_set, config), members in grouped.items():
        ordered = sorted(members, key=lambda fact: (fact.model_id, fact.case_id, fact.fact_id))
        count = len(ordered)
        successes = sum(1 for fact in ordered if fact.success)
        cost_total = math.fsum(fact.cost_usd for fact in ordered)
        latencies = sorted(fact.latency_ms for fact in ordered)
        rows.append(
            TaskSetMetrics(
                task_set_id=task_set,
                config=config,
                evaluator_ids=_joined({fact.evaluator_id for fact in ordered}),
                model_ids=_joined({fact.model_id for fact in ordered}),
                group_ids=tuple(sorted(group_ids[(task_set, config)])),
                n_cases=count,
                successful_cases=successes,
                quality_mean=math.fsum(fact.quality for fact in ordered) / count,
                success_rate=successes / count,
                cost_total=cost_total,
                cost_per_case=cost_total / count,
                latency_p50_ms=nearest_rank_percentile(latencies, 0.50),
                latency_p95_ms=nearest_rank_percentile(latencies, 0.95),
                tool_calls_total=sum(fact.tool_calls for fact in ordered),
                human_interventions_total=sum(
                    fact.human_interventions for fact in ordered
                ),
                regressions=sum(1 for fact in ordered if fact.regression),
                safety_violations=sum(
                    1 for fact in ordered if fact.safety_violation
                ),
            )
        )
    return tuple(
        sorted(
            rows,
            key=lambda row: (row.task_set_id, _config_order(row.config)),
        )
    )


def find_quality_declines(facts: Iterable[Fact]) -> tuple[QualityDecline, ...]:
    """Rank the five worst per-case quality changes versus same-case no-skill."""
    fact_list = sorted(facts, key=lambda fact: fact.fact_id)
    baselines: dict[tuple[str, str, str, str], Fact] = {}
    for fact in fact_list:
        if fact.config != RunConfig.NEW_NO_SKILL.value:
            continue
        key = (fact.task_set_id, fact.evaluator_id, fact.model_id, fact.case_id)
        baselines.setdefault(key, fact)

    declines: dict[tuple[str, str, str], list[QualityDecline]] = defaultdict(list)
    for fact in fact_list:
        if (
            fact.config not in NEW_MODEL_CONFIGS
            or fact.config == RunConfig.NEW_NO_SKILL.value
        ):
            continue
        baseline = baselines.get(
            (fact.task_set_id, fact.evaluator_id, fact.model_id, fact.case_id)
        )
        if baseline is None:
            continue
        delta = fact.quality - baseline.quality
        if delta >= 0:
            continue
        declines[(fact.task_set_id, fact.model_id, fact.config)].append(
            QualityDecline(
                task_set_id=fact.task_set_id,
                evaluator_id=fact.evaluator_id,
                model_id=fact.model_id,
                config=fact.config,
                case_id=fact.case_id,
                quality=fact.quality,
                baseline_quality=baseline.quality,
                quality_delta=delta,
                source_path=fact.source_path,
                source_line=fact.source_line,
                baseline_source_path=baseline.source_path,
                baseline_source_line=baseline.source_line,
                rank=0,
            )
        )

    ranked: list[QualityDecline] = []
    for _decline_key, items in declines.items():
        ordered = sorted(
            items, key=lambda item: (item.quality_delta, item.case_id)
        )[:5]
        for rank, item in enumerate(ordered, start=1):
            ranked.append(
                QualityDecline(
                    task_set_id=item.task_set_id,
                    evaluator_id=item.evaluator_id,
                    model_id=item.model_id,
                    config=item.config,
                    case_id=item.case_id,
                    quality=item.quality,
                    baseline_quality=item.baseline_quality,
                    quality_delta=item.quality_delta,
                    source_path=item.source_path,
                    source_line=item.source_line,
                    baseline_source_path=item.baseline_source_path,
                    baseline_source_line=item.baseline_source_line,
                    rank=rank,
                )
            )
    return tuple(
        sorted(
            ranked,
            key=lambda item: (
                item.task_set_id,
                item.model_id,
                _config_order(item.config),
                item.rank,
            ),
        )
    )


def compare_summaries(
    summaries: Iterable[SummaryRun], groups: Iterable[GroupMetrics]
) -> tuple[MetricComparison, ...]:
    by_triple: dict[tuple[str, str, str], list[GroupMetrics]] = defaultdict(list)
    for candidate_group in groups:
        by_triple[
            (
                candidate_group.task_set_id,
                candidate_group.model_id,
                candidate_group.config,
            )
        ].append(candidate_group)

    comparisons: list[MetricComparison] = []
    for summary in sorted(summaries, key=lambda run: run.summary_run_id):
        candidates = by_triple[
            (summary.task_set_id, summary.model_id, summary.config)
        ]
        group: GroupMetrics | None = candidates[0] if len(candidates) == 1 else None

        for metric, recomputed_field, tolerance, mode in METRIC_SPECS:
            summary_value = getattr(summary, metric)
            recomputed_value = (
                getattr(group, recomputed_field) if group is not None else None
            )
            absolute_difference: float | None = None
            match = False
            if summary_value is not None and recomputed_value is not None:
                numeric_summary = float(summary_value)
                numeric_recomputed = float(recomputed_value)
                absolute_difference = abs(numeric_recomputed - numeric_summary)
                if mode == "exact":
                    match = summary_value == recomputed_value
                else:
                    guard = max(
                        MIN_FLOAT_TOLERANCE_GUARD,
                        tolerance * FLOAT_TOLERANCE_GUARD_FACTOR,
                    )
                    match = absolute_difference <= tolerance + guard
            comparisons.append(
                MetricComparison(
                    summary_run_id=summary.summary_run_id,
                    group_id=group.group_id if group is not None else None,
                    task_set_id=summary.task_set_id,
                    evaluator_id=summary.evaluator_id,
                    model_id=summary.model_id,
                    config=summary.config,
                    metric=metric,
                    summary_value=(
                        float(summary_value) if summary_value is not None else None
                    ),
                    recomputed_value=(
                        float(recomputed_value) if recomputed_value is not None else None
                    ),
                    absolute_difference=absolute_difference,
                    tolerance=tolerance,
                    comparison_mode=mode,
                    match=match,
                    source_path=summary.source_path,
                    source_line=summary.source_line,
                )
            )
    return tuple(comparisons)


def _joined(values: set[str]) -> str:
    return ";".join(sorted(values))


def _config_order(config: str) -> int:
    try:
        return list(RunConfig).index(RunConfig(config))
    except ValueError:
        return len(RunConfig)
