"""Recompute run metrics from case facts and compare them with summaries."""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from typing import Any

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


def _group_sort_key(
    group: GroupMetrics,
) -> tuple[str, str, str, int, str, str, str]:
    return (
        group.task_set_id,
        group.evaluator_id,
        group.model_id,
        _config_order(group.config),
        group.asset_version,
        group.workflow_version,
        group.group_id,
    )


@dataclass(frozen=True)
class _FactTotals:
    n_cases: int
    successes: int
    regressions: int
    safety: int
    cost_total: float
    quality_mean: float
    success_rate: float
    latency_p50_ms: int
    latency_p95_ms: int
    tool_calls_total: int
    human_interventions_total: int


@dataclass(frozen=True)
class _GroupFacts:
    n_cases: int
    successes: int
    regressions: int
    safety: int
    cost_total: float
    quality_mean: float
    success_rate: float
    latency_p50_ms: int
    latency_p95_ms: int
    tool_calls_total: int
    human_interventions_total: int
    fact_ids: tuple[int, ...]
    fact_refs: tuple[str, ...]


def _group_versions(members: list[Fact]) -> tuple[str, str, str]:
    return (
        _joined({fact.evaluator_id for fact in members}),
        _joined({fact.asset_version for fact in members if fact.asset_version}),
        _joined(
            {fact.workflow_version for fact in members if fact.workflow_version}
        ),
    )


def _fact_count(
    ordered: list[Fact], predicate: Callable[[Fact], bool]
) -> int:
    return sum(1 for fact in ordered if predicate(fact))


def _fact_int_sum(
    ordered: list[Fact], selector: Callable[[Fact], int]
) -> int:
    return sum(selector(fact) for fact in ordered)


def _fact_float_sum(
    ordered: list[Fact], selector: Callable[[Fact], float]
) -> float:
    return math.fsum(selector(fact) for fact in ordered)


def _sorted_latencies(ordered: list[Fact]) -> list[int]:
    return sorted(fact.latency_ms for fact in ordered)


def _fact_totals(ordered: list[Fact]) -> _FactTotals:
    count = len(ordered)
    latencies = _sorted_latencies(ordered)
    successes = _fact_count(ordered, lambda fact: fact.success)
    regressions = _fact_count(ordered, lambda fact: fact.regression)
    safety = _fact_count(ordered, lambda fact: fact.safety_violation)
    quality_total = _fact_float_sum(ordered, lambda fact: fact.quality)
    cost_total = _fact_float_sum(ordered, lambda fact: fact.cost_usd)
    return _FactTotals(
        n_cases=count,
        successes=successes,
        regressions=regressions,
        safety=safety,
        cost_total=cost_total,
        quality_mean=quality_total / count,
        success_rate=successes / count,
        latency_p50_ms=nearest_rank_percentile(latencies, 0.50),
        latency_p95_ms=nearest_rank_percentile(latencies, 0.95),
        tool_calls_total=_fact_int_sum(ordered, lambda fact: fact.tool_calls),
        human_interventions_total=_fact_int_sum(
            ordered, lambda fact: fact.human_interventions
        ),
    )


def _fact_ids(ordered: list[Fact]) -> tuple[int, ...]:
    return tuple(fact.fact_id for fact in ordered)


def _fact_refs(ordered: list[Fact]) -> tuple[str, ...]:
    return tuple(
        f"{fact.source_path}:{fact.source_line}" for fact in ordered
    )


def _group_facts(members: list[Fact]) -> _GroupFacts:
    ordered = sorted(members, key=lambda fact: (fact.case_id, fact.fact_id))
    totals = _fact_totals(ordered)
    return _GroupFacts(
        n_cases=totals.n_cases,
        successes=totals.successes,
        regressions=totals.regressions,
        safety=totals.safety,
        cost_total=totals.cost_total,
        quality_mean=totals.quality_mean,
        success_rate=totals.success_rate,
        latency_p50_ms=totals.latency_p50_ms,
        latency_p95_ms=totals.latency_p95_ms,
        tool_calls_total=totals.tool_calls_total,
        human_interventions_total=totals.human_interventions_total,
        fact_ids=_fact_ids(ordered),
        fact_refs=_fact_refs(ordered),
    )


def _group_metrics(
    key: tuple[str, str, str], members: list[Fact]
) -> GroupMetrics:
    task_set, model, config = key
    evaluator, asset, workflow = _group_versions(members)
    facts = _group_facts(members)
    return GroupMetrics(
        group_id=stable_id("grp", *key),
        triple_id=stable_id("triple", task_set, model, config),
        task_set_id=task_set,
        evaluator_id=evaluator,
        model_id=model,
        config=config,
        asset_version=asset,
        workflow_version=workflow,
        n_cases=facts.n_cases,
        successful_cases=facts.successes,
        quality_mean=facts.quality_mean,
        success_rate=facts.success_rate,
        cost_total=facts.cost_total,
        cost_per_case=facts.cost_total / facts.n_cases,
        latency_p50_ms=facts.latency_p50_ms,
        latency_p95_ms=facts.latency_p95_ms,
        tool_calls_total=facts.tool_calls_total,
        human_interventions_total=facts.human_interventions_total,
        regressions=facts.regressions,
        safety_violations=facts.safety,
        regression_rate=facts.regressions / facts.n_cases,
        safety_violation_rate=facts.safety / facts.n_cases,
        cost_per_success=(
            facts.cost_total / facts.successes if facts.successes else None
        ),
        fact_ids=facts.fact_ids,
        fact_refs=facts.fact_refs,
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
    return tuple(
        sorted(
            (_group_metrics(key, members) for key, members in grouped.items()),
            key=_group_sort_key,
        )
    )


def _task_set_sort_key(
    row: TaskSetMetrics,
) -> tuple[str, int]:
    return row.task_set_id, _config_order(row.config)


def _task_set_labels(ordered: list[Fact]) -> tuple[str, str]:
    return (
        _joined({fact.evaluator_id for fact in ordered}),
        _joined({fact.model_id for fact in ordered}),
    )


def _task_set_metrics(
    task_set: str,
    config: str,
    members: list[Fact],
    group_ids: list[str],
) -> TaskSetMetrics:
    ordered = sorted(
        members, key=lambda fact: (fact.model_id, fact.case_id, fact.fact_id)
    )
    totals = _fact_totals(ordered)
    evaluator_ids, model_ids = _task_set_labels(ordered)
    return TaskSetMetrics(
        task_set_id=task_set,
        config=config,
        evaluator_ids=evaluator_ids,
        model_ids=model_ids,
        group_ids=tuple(sorted(group_ids)),
        n_cases=totals.n_cases,
        successful_cases=totals.successes,
        quality_mean=totals.quality_mean,
        success_rate=totals.success_rate,
        cost_total=totals.cost_total,
        cost_per_case=totals.cost_total / totals.n_cases,
        latency_p50_ms=totals.latency_p50_ms,
        latency_p95_ms=totals.latency_p95_ms,
        tool_calls_total=totals.tool_calls_total,
        human_interventions_total=totals.human_interventions_total,
        regressions=totals.regressions,
        safety_violations=totals.safety,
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
    rows = [
        _task_set_metrics(
            task_set,
            config,
            members,
            group_ids[(task_set, config)],
        )
        for (task_set, config), members in grouped.items()
    ]
    return tuple(sorted(rows, key=_task_set_sort_key))


def _quality_baselines(
    fact_list: list[Fact],
) -> dict[tuple[str, str, str, str], Fact]:
    baselines: dict[tuple[str, str, str, str], Fact] = {}
    for fact in fact_list:
        if fact.config != RunConfig.NEW_NO_SKILL.value:
            continue
        key = (fact.task_set_id, fact.evaluator_id, fact.model_id, fact.case_id)
        baselines.setdefault(key, fact)
    return baselines


def _quality_decline_for_fact(
    fact: Fact,
    baselines: dict[tuple[str, str, str, str], Fact],
) -> QualityDecline | None:
    if (
        fact.config not in NEW_MODEL_CONFIGS
        or fact.config == RunConfig.NEW_NO_SKILL.value
    ):
        return None
    baseline = baselines.get(
        (fact.task_set_id, fact.evaluator_id, fact.model_id, fact.case_id)
    )
    if baseline is None:
        return None
    delta = fact.quality - baseline.quality
    if delta >= 0:
        return None
    return QualityDecline(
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


def _ranked_quality_declines(
    declines: dict[tuple[str, str, str], list[QualityDecline]],
) -> list[QualityDecline]:
    ranked: list[QualityDecline] = []
    for items in declines.values():
        ordered = sorted(
            items, key=lambda item: (item.quality_delta, item.case_id)
        )[:5]
        ranked.extend(
            replace(item, rank=rank)
            for rank, item in enumerate(ordered, start=1)
        )
    return ranked


def _quality_decline_sort_key(
    item: QualityDecline,
) -> tuple[str, str, int, int]:
    return (
        item.task_set_id,
        item.model_id,
        _config_order(item.config),
        item.rank,
    )


def find_quality_declines(facts: Iterable[Fact]) -> tuple[QualityDecline, ...]:
    """Rank the five worst per-case quality changes versus same-case no-skill."""
    fact_list = sorted(facts, key=lambda fact: fact.fact_id)
    baselines = _quality_baselines(fact_list)
    declines: dict[tuple[str, str, str], list[QualityDecline]] = defaultdict(list)
    for fact in fact_list:
        decline = _quality_decline_for_fact(fact, baselines)
        if decline is not None:
            key = (decline.task_set_id, decline.model_id, decline.config)
            declines[key].append(decline)
    ranked = _ranked_quality_declines(declines)
    return tuple(sorted(ranked, key=_quality_decline_sort_key))


def _groups_by_triple(
    groups: Iterable[GroupMetrics],
) -> dict[tuple[str, str, str], list[GroupMetrics]]:
    by_triple: dict[tuple[str, str, str], list[GroupMetrics]] = defaultdict(list)
    for candidate_group in groups:
        by_triple[
            (
                candidate_group.task_set_id,
                candidate_group.model_id,
                candidate_group.config,
            )
        ].append(candidate_group)
    return by_triple


def _metric_match(
    summary_value: Any,
    recomputed_value: Any,
    *,
    tolerance: float,
    mode: str,
) -> tuple[float | None, bool]:
    if summary_value is None or recomputed_value is None:
        return None, False
    numeric_summary = float(summary_value)
    numeric_recomputed = float(recomputed_value)
    difference = abs(numeric_recomputed - numeric_summary)
    if mode == "exact":
        return difference, summary_value == recomputed_value
    guard = max(
        MIN_FLOAT_TOLERANCE_GUARD,
        tolerance * FLOAT_TOLERANCE_GUARD_FACTOR,
    )
    return difference, difference <= tolerance + guard


def _compare_summary_metric(
    summary: SummaryRun,
    group: GroupMetrics | None,
    metric: str,
    recomputed_field: str,
    tolerance: float,
    mode: str,
) -> MetricComparison:
    summary_value: Any = getattr(summary, metric)
    recomputed_value: Any = (
        getattr(group, recomputed_field) if group is not None else None
    )
    difference, match = _metric_match(
        summary_value,
        recomputed_value,
        tolerance=tolerance,
        mode=mode,
    )
    return MetricComparison(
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
        absolute_difference=difference,
        tolerance=tolerance,
        comparison_mode=mode,
        match=match,
        source_path=summary.source_path,
        source_line=summary.source_line,
    )


def compare_summaries(
    summaries: Iterable[SummaryRun], groups: Iterable[GroupMetrics]
) -> tuple[MetricComparison, ...]:
    by_triple = _groups_by_triple(groups)
    comparisons: list[MetricComparison] = []
    for summary in sorted(summaries, key=lambda run: run.summary_run_id):
        candidates = by_triple[
            (summary.task_set_id, summary.model_id, summary.config)
        ]
        group = candidates[0] if len(candidates) == 1 else None
        for metric, recomputed_field, tolerance, mode in METRIC_SPECS:
            comparisons.append(
                _compare_summary_metric(
                    summary,
                    group,
                    metric,
                    recomputed_field,
                    tolerance,
                    mode,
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
