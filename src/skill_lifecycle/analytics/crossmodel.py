"""Pairwise model comparisons at the same task set and configuration."""

from __future__ import annotations

import math
import random
from collections import defaultdict
from itertools import combinations

from skill_lifecycle.analytics.bootstrap import linear_percentile
from skill_lifecycle.analytics.errors import AnalyticsError
from skill_lifecycle.analytics.keys import stable_id
from skill_lifecycle.analytics.models import (
    GroupMetrics,
    ModelComparisonRow,
    ModelPairCluster,
)
from skill_lifecycle.domain.evaluation import RunConfig

_OLD_CONFIG = RunConfig.OLD_MODEL_OLD_SKILL.value
_NO_SKILL_CONFIG = RunConfig.NEW_NO_SKILL.value


def build_model_comparisons(
    groups: tuple[GroupMetrics, ...],
    *,
    bootstrap_samples: int,
    seed: int,
) -> tuple[tuple[ModelPairCluster, ...], tuple[ModelComparisonRow, ...]]:
    """Compare every unordered model pair sharing task set/config.

    Delta convention is always ``model_a - model_b`` with ``model_a`` sorting
    before ``model_b``. Bootstrap resamples whole task sets with replacement.
    """
    if bootstrap_samples <= 0:
        raise AnalyticsError("bootstrap samples must be a positive integer")
    index = {
        (group.task_set_id, group.model_id, group.config): group
        for group in groups
    }
    by_task_config: dict[tuple[str, str], dict[str, GroupMetrics]] = defaultdict(dict)
    for group in groups:
        by_task_config[(group.task_set_id, group.config)][group.model_id] = group

    clusters: list[ModelPairCluster] = []
    for (task_set, config), models in sorted(by_task_config.items()):
        for model_a, model_b in combinations(sorted(models), 2):
            group_a = models[model_a]
            group_b = models[model_b]
            baseline_a = index.get((task_set, model_a, _NO_SKILL_CONFIG))
            baseline_b = index.get((task_set, model_b, _NO_SKILL_CONFIG))
            baseline_status = _baseline_status(
                config, baseline_a is not None, baseline_b is not None
            )
            clusters.append(
                _make_cluster(
                    task_set=task_set,
                    config=config,
                    model_a=model_a,
                    model_b=model_b,
                    group_a=group_a,
                    group_b=group_b,
                    baseline_a=baseline_a,
                    baseline_b=baseline_b,
                    baseline_status=baseline_status,
                )
            )

    grouped: dict[tuple[str, str, str], list[ModelPairCluster]] = defaultdict(list)
    for cluster in clusters:
        grouped[(cluster.config, cluster.model_a, cluster.model_b)].append(cluster)

    rows: list[ModelComparisonRow] = []
    for (config, model_a, model_b), members in grouped.items():
        ordered = sorted(members, key=lambda item: item.task_set_id)
        rows.append(
            _make_overall(
                config=config,
                model_a=model_a,
                model_b=model_b,
                clusters=ordered,
                bootstrap_samples=bootstrap_samples,
                seed=seed,
            )
        )

    clusters.sort(
        key=lambda item: (
            _config_order(item.config),
            item.model_a,
            item.model_b,
            item.task_set_id,
        )
    )
    rows.sort(
        key=lambda item: (
            _config_order(item.config),
            item.model_a,
            item.model_b,
        )
    )
    return tuple(clusters), tuple(rows)


def _make_cluster(
    *,
    task_set: str,
    config: str,
    model_a: str,
    model_b: str,
    group_a: GroupMetrics,
    group_b: GroupMetrics,
    baseline_a: GroupMetrics | None,
    baseline_b: GroupMetrics | None,
    baseline_status: str,
) -> ModelPairCluster:
    pair_id = stable_id(
        "mpair", task_set, config, model_a, model_b, group_a.group_id, group_b.group_id
    )
    cps_a = group_a.cost_per_success
    cps_b = group_b.cost_per_success
    quality_lift_a = (
        group_a.quality_mean - baseline_a.quality_mean
        if baseline_a is not None and baseline_status == "OK"
        else None
    )
    quality_lift_b = (
        group_b.quality_mean - baseline_b.quality_mean
        if baseline_b is not None and baseline_status == "OK"
        else None
    )
    p95_change_a = (
        group_a.latency_p95_ms - baseline_a.latency_p95_ms
        if baseline_a is not None and baseline_status == "OK"
        else None
    )
    p95_change_b = (
        group_b.latency_p95_ms - baseline_b.latency_p95_ms
        if baseline_b is not None and baseline_status == "OK"
        else None
    )
    return ModelPairCluster(
        pair_id=pair_id,
        task_set_id=task_set,
        config=config,
        model_a=model_a,
        model_b=model_b,
        group_a_id=group_a.group_id,
        group_b_id=group_b.group_id,
        baseline_a_group_ids=(baseline_a.group_id,) if baseline_a else (),
        baseline_b_group_ids=(baseline_b.group_id,) if baseline_b else (),
        n_a=group_a.n_cases,
        n_b=group_b.n_cases,
        successful_a=group_a.successful_cases,
        successful_b=group_b.successful_cases,
        cost_total_a=group_a.cost_total,
        cost_total_b=group_b.cost_total,
        quality_a=group_a.quality_mean,
        quality_b=group_b.quality_mean,
        quality_delta=group_a.quality_mean - group_b.quality_mean,
        cost_per_success_a=cps_a,
        cost_per_success_b=cps_b,
        cost_per_success_delta=(
            cps_a - cps_b if cps_a is not None and cps_b is not None else None
        ),
        p95_a=group_a.latency_p95_ms,
        p95_b=group_b.latency_p95_ms,
        p95_delta=group_a.latency_p95_ms - group_b.latency_p95_ms,
        baseline_status=baseline_status,
        quality_lift_a=quality_lift_a,
        quality_lift_b=quality_lift_b,
        quality_lift_delta=(
            quality_lift_a - quality_lift_b
            if quality_lift_a is not None and quality_lift_b is not None
            else None
        ),
        p95_change_a=p95_change_a,
        p95_change_b=p95_change_b,
        p95_change_delta=(
            p95_change_a - p95_change_b
            if p95_change_a is not None and p95_change_b is not None
            else None
        ),
    )


def _make_overall(
    *,
    config: str,
    model_a: str,
    model_b: str,
    clusters: list[ModelPairCluster],
    bootstrap_samples: int,
    seed: int,
) -> ModelComparisonRow:
    comparison_id = stable_id("modelcmp", config, model_a, model_b)
    count = len(clusters)
    quality_delta = _mean([item.quality_delta for item in clusters])
    p95_delta = _mean([float(item.p95_delta) for item in clusters])
    quality_a_mean = _mean([item.quality_a for item in clusters])
    quality_b_mean = _mean([item.quality_b for item in clusters])
    p95_a_mean = _mean([float(item.p95_a) for item in clusters])
    p95_b_mean = _mean([float(item.p95_b) for item in clusters])

    cost_a = math.fsum(item.cost_total_a for item in clusters)
    cost_b = math.fsum(item.cost_total_b for item in clusters)
    successes_a = sum(item.successful_a for item in clusters)
    successes_b = sum(item.successful_b for item in clusters)
    cps_a = cost_a / successes_a if successes_a else None
    cps_b = cost_b / successes_b if successes_b else None
    cps_delta = cps_a - cps_b if cps_a is not None and cps_b is not None else None

    quality_low = quality_high = None
    p95_low = p95_high = None
    cost_low = cost_high = None
    cost_valid: int | None = None
    if count >= 2:
        rng = random.Random(f"{seed}:{comparison_id}:cross-model")
        quality_samples: list[float] = []
        p95_samples: list[float] = []
        cost_samples: list[float] = []
        for _ in range(bootstrap_samples):
            quality_total = 0.0
            p95_total = 0.0
            sampled_cost_a = 0.0
            sampled_cost_b = 0.0
            sampled_success_a = 0
            sampled_success_b = 0
            for _ in range(count):
                item = clusters[rng.randrange(count)]
                quality_total += item.quality_delta
                p95_total += item.p95_delta
                sampled_cost_a += item.cost_total_a
                sampled_cost_b += item.cost_total_b
                sampled_success_a += item.successful_a
                sampled_success_b += item.successful_b
            quality_samples.append(quality_total / count)
            p95_samples.append(p95_total / count)
            if sampled_success_a > 0 and sampled_success_b > 0:
                cost_samples.append(
                    sampled_cost_a / sampled_success_a
                    - sampled_cost_b / sampled_success_b
                )
        quality_low = linear_percentile(quality_samples, 0.025)
        quality_high = linear_percentile(quality_samples, 0.975)
        p95_low = linear_percentile(p95_samples, 0.025)
        p95_high = linear_percentile(p95_samples, 0.975)
        cost_valid = len(cost_samples)
        if cost_samples:
            cost_low = linear_percentile(cost_samples, 0.025)
            cost_high = linear_percentile(cost_samples, 0.975)

    if count < 2:
        status = "POINT_ONLY_INSUFFICIENT_TASK_SETS"
        quality_significance = "NOT_COMPUTABLE_FEWER_THAN_2_TASK_SETS"
        p95_significance = "NOT_COMPUTABLE_FEWER_THAN_2_TASK_SETS"
    else:
        status = "COMPUTED"
        quality_significance = _significance(quality_low, quality_high)
        p95_significance = _significance(p95_low, p95_high)
    if count < 2:
        cost_significance = "NOT_COMPUTABLE_FEWER_THAN_2_TASK_SETS"
    elif cps_delta is None:
        cost_significance = "NOT_COMPUTABLE_ZERO_SUCCESSES"
    elif cost_valid == 0:
        cost_significance = "NOT_COMPUTABLE_NO_VALID_BOOTSTRAP_REPLICATES"
    else:
        cost_significance = _significance(cost_low, cost_high)

    missing_baseline = tuple(
        item.task_set_id
        for item in clusters
        if item.baseline_status.startswith("MISSING_BASELINE")
    )
    if config == _OLD_CONFIG:
        baseline_status = "NOT_APPLICABLE_OLD_MODEL"
    elif missing_baseline:
        baseline_status = "MISSING_BASELINE"
        if count >= 2:
            status = "RAW_COMPUTED_BASELINE_ADJUSTED_NOT_COMPUTABLE"
    else:
        baseline_status = "OK"

    adjusted_quality = (
        [item.quality_lift_delta for item in clusters]
        if baseline_status == "OK"
        else []
    )
    adjusted_p95 = (
        [item.p95_change_delta for item in clusters]
        if baseline_status == "OK"
        else []
    )
    baseline_quality_a = (
        _mean_optional([item.quality_lift_a for item in clusters])
        if baseline_status == "OK"
        else None
    )
    baseline_quality_b = (
        _mean_optional([item.quality_lift_b for item in clusters])
        if baseline_status == "OK"
        else None
    )
    baseline_quality_delta = (
        _mean_optional(adjusted_quality)
        if baseline_status == "OK" and adjusted_quality
        else None
    )
    baseline_p95_a = (
        _mean_optional(
            [
                None if item.p95_change_a is None else float(item.p95_change_a)
                for item in clusters
            ]
        )
        if baseline_status == "OK"
        else None
    )
    baseline_p95_b = (
        _mean_optional(
            [
                None if item.p95_change_b is None else float(item.p95_change_b)
                for item in clusters
            ]
        )
        if baseline_status == "OK"
        else None
    )
    baseline_p95_delta = (
        _mean_optional(
            [None if value is None else float(value) for value in adjusted_p95]
        )
        if baseline_status == "OK" and adjusted_p95
        else None
    )

    return ModelComparisonRow(
        comparison_id=comparison_id,
        config=config,
        model_a=model_a,
        model_b=model_b,
        status=status,
        baseline_status=baseline_status,
        quality_significance=quality_significance,
        cost_significance=cost_significance,
        p95_significance=p95_significance,
        task_sets=tuple(item.task_set_id for item in clusters),
        pair_ids=tuple(item.pair_id for item in clusters),
        group_a_ids=tuple(dict.fromkeys(item.group_a_id for item in clusters)),
        group_b_ids=tuple(dict.fromkeys(item.group_b_id for item in clusters)),
        baseline_a_group_ids=tuple(
            dict.fromkeys(
                group
                for item in clusters
                for group in item.baseline_a_group_ids
            )
        ),
        baseline_b_group_ids=tuple(
            dict.fromkeys(
                group
                for item in clusters
                for group in item.baseline_b_group_ids
            )
        ),
        missing_baseline_task_sets=missing_baseline,
        n_a=sum(item.n_a for item in clusters),
        n_b=sum(item.n_b for item in clusters),
        quality_a_mean=quality_a_mean,
        quality_b_mean=quality_b_mean,
        quality_delta=quality_delta,
        quality_ci_low=quality_low,
        quality_ci_high=quality_high,
        cost_per_success_a=cps_a,
        cost_per_success_b=cps_b,
        cost_per_success_delta=cps_delta,
        cost_ci_low=cost_low,
        cost_ci_high=cost_high,
        cost_valid_replicates=cost_valid,
        p95_a_mean=p95_a_mean,
        p95_b_mean=p95_b_mean,
        p95_delta=p95_delta,
        p95_ci_low=p95_low,
        p95_ci_high=p95_high,
        baseline_quality_lift_a=baseline_quality_a,
        baseline_quality_lift_b=baseline_quality_b,
        baseline_quality_lift_delta=baseline_quality_delta,
        baseline_p95_change_a=baseline_p95_a,
        baseline_p95_change_b=baseline_p95_b,
        baseline_p95_change_delta=baseline_p95_delta,
        sample_detail=";".join(
            f"{item.task_set_id}:{item.n_a}/{item.n_b}" for item in clusters
        ),
    )


def _baseline_status(
    config: str, baseline_a_present: bool, baseline_b_present: bool
) -> str:
    if config == _OLD_CONFIG:
        return "NOT_APPLICABLE_OLD_MODEL"
    if config == _NO_SKILL_CONFIG:
        return "OK"
    if baseline_a_present and baseline_b_present:
        return "OK"
    missing: list[str] = []
    if not baseline_a_present:
        missing.append("A")
    if not baseline_b_present:
        missing.append("B")
    return "MISSING_BASELINE_" + "_AND_".join(missing)


def _significance(low: float | None, high: float | None) -> str:
    if low is None or high is None:
        return "NOT_COMPUTABLE"
    if low > 0:
        return "SIGNIFICANT_A_HIGHER"
    if high < 0:
        return "SIGNIFICANT_A_LOWER"
    return "NOT_SIGNIFICANT_CROSSES_ZERO"


def _mean(values: list[float]) -> float:
    return math.fsum(values) / len(values)


def _mean_optional(values: list[float | None]) -> float | None:
    if any(value is None for value in values):
        return None
    return _mean([value for value in values if value is not None])


def _config_order(config: str) -> int:
    try:
        return list(RunConfig).index(RunConfig(config))
    except ValueError:
        return len(RunConfig)
