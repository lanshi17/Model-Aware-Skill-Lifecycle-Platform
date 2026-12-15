"""Pairwise model comparisons at the same task set and configuration."""

from __future__ import annotations

import math
import random
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from itertools import combinations
from typing import TypeVar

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


def _group_index(
    groups: tuple[GroupMetrics, ...],
) -> dict[tuple[str, str, str], GroupMetrics]:
    return {
        (group.task_set_id, group.model_id, group.config): group
        for group in groups
    }


def _groups_by_task_config(
    groups: tuple[GroupMetrics, ...],
) -> dict[tuple[str, str], dict[str, GroupMetrics]]:
    by_task_config: dict[tuple[str, str], dict[str, GroupMetrics]] = defaultdict(dict)
    for group in groups:
        by_task_config[(group.task_set_id, group.config)][group.model_id] = group
    return by_task_config


def _task_config_clusters(
    *,
    task_set: str,
    config: str,
    models: dict[str, GroupMetrics],
    index: dict[tuple[str, str, str], GroupMetrics],
) -> list[ModelPairCluster]:
    clusters: list[ModelPairCluster] = []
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
    return clusters


def _build_clusters(
    groups: tuple[GroupMetrics, ...],
) -> list[ModelPairCluster]:
    index = _group_index(groups)
    by_task_config = _groups_by_task_config(groups)
    clusters: list[ModelPairCluster] = []
    for (task_set, config), models in sorted(by_task_config.items()):
        clusters.extend(
            _task_config_clusters(
                task_set=task_set,
                config=config,
                models=models,
                index=index,
            )
        )
    return clusters


def _build_comparison_rows(
    clusters: list[ModelPairCluster],
    *,
    bootstrap_samples: int,
    seed: int,
) -> list[ModelComparisonRow]:
    grouped: dict[tuple[str, str, str], list[ModelPairCluster]] = defaultdict(list)
    for cluster in clusters:
        grouped[(cluster.config, cluster.model_a, cluster.model_b)].append(cluster)
    rows: list[ModelComparisonRow] = []
    for (config, model_a, model_b), members in grouped.items():
        rows.append(
            _make_overall(
                config=config,
                model_a=model_a,
                model_b=model_b,
                clusters=sorted(members, key=lambda item: item.task_set_id),
                bootstrap_samples=bootstrap_samples,
                seed=seed,
            )
        )
    return rows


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
    clusters = _build_clusters(groups)
    rows = _build_comparison_rows(
        clusters, bootstrap_samples=bootstrap_samples, seed=seed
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


def _optional_delta(
    left: float | None, right: float | None
) -> float | None:
    if left is None or right is None:
        return None
    return left - right


def _optional_int_delta(
    left: int | None, right: int | None
) -> int | None:
    if left is None or right is None:
        return None
    return left - right


def _quality_baseline_delta(
    group: GroupMetrics,
    baseline: GroupMetrics | None,
    baseline_status: str,
) -> float | None:
    if baseline is None or baseline_status != "OK":
        return None
    return group.quality_mean - baseline.quality_mean


def _p95_baseline_delta(
    group: GroupMetrics,
    baseline: GroupMetrics | None,
    baseline_status: str,
) -> int | None:
    if baseline is None or baseline_status != "OK":
        return None
    return group.latency_p95_ms - baseline.latency_p95_ms


def _baseline_group_ids(group: GroupMetrics | None) -> tuple[str, ...]:
    if group is None:
        return ()
    return (group.group_id,)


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
    quality_lift_a = _quality_baseline_delta(group_a, baseline_a, baseline_status)
    quality_lift_b = _quality_baseline_delta(group_b, baseline_b, baseline_status)
    p95_change_a = _p95_baseline_delta(group_a, baseline_a, baseline_status)
    p95_change_b = _p95_baseline_delta(group_b, baseline_b, baseline_status)
    return ModelPairCluster(
        pair_id=pair_id,
        task_set_id=task_set,
        config=config,
        model_a=model_a,
        model_b=model_b,
        group_a_id=group_a.group_id,
        group_b_id=group_b.group_id,
        baseline_a_group_ids=_baseline_group_ids(baseline_a),
        baseline_b_group_ids=_baseline_group_ids(baseline_b),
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
        cost_per_success_delta=_optional_delta(cps_a, cps_b),
        p95_a=group_a.latency_p95_ms,
        p95_b=group_b.latency_p95_ms,
        p95_delta=group_a.latency_p95_ms - group_b.latency_p95_ms,
        baseline_status=baseline_status,
        quality_lift_a=quality_lift_a,
        quality_lift_b=quality_lift_b,
        quality_lift_delta=_optional_delta(quality_lift_a, quality_lift_b),
        p95_change_a=p95_change_a,
        p95_change_b=p95_change_b,
        p95_change_delta=_optional_int_delta(p95_change_a, p95_change_b),
    )


@dataclass(frozen=True)
class _BootstrapBounds:
    quality_low: float | None
    quality_high: float | None
    p95_low: float | None
    p95_high: float | None
    cost_low: float | None
    cost_high: float | None
    cost_valid: int | None


@dataclass(frozen=True)
class _BaselineAdjustments:
    quality_a: float | None
    quality_b: float | None
    quality_delta: float | None
    p95_a: float | None
    p95_b: float | None
    p95_delta: float | None


@dataclass(frozen=True)
class _OverallStatus:
    status: str
    baseline_status: str
    quality_significance: str
    cost_significance: str
    p95_significance: str
    missing_baseline: tuple[str, ...]


def _cost_significance(
    cps_delta: float | None, bounds: _BootstrapBounds
) -> str:
    if cps_delta is None:
        return "NOT_COMPUTABLE_ZERO_SUCCESSES"
    if bounds.cost_valid == 0:
        return "NOT_COMPUTABLE_NO_VALID_BOOTSTRAP_REPLICATES"
    return _significance(bounds.cost_low, bounds.cost_high)


def _computed_statuses(
    count: int,
    *,
    bounds: _BootstrapBounds,
    cps_delta: float | None,
) -> tuple[str, str, str, str]:
    if count < 2:
        not_computable = "NOT_COMPUTABLE_FEWER_THAN_2_TASK_SETS"
        return (
            "POINT_ONLY_INSUFFICIENT_TASK_SETS",
            not_computable,
            not_computable,
            not_computable,
        )
    return (
        "COMPUTED",
        _significance(bounds.quality_low, bounds.quality_high),
        _cost_significance(cps_delta, bounds),
        _significance(bounds.p95_low, bounds.p95_high),
    )


def _missing_baseline_task_sets(
    clusters: list[ModelPairCluster],
) -> tuple[str, ...]:
    return tuple(
        item.task_set_id
        for item in clusters
        if item.baseline_status.startswith("MISSING_BASELINE")
    )


def _overall_baseline_status(
    config: str, missing_baseline: tuple[str, ...]
) -> str:
    if config == _OLD_CONFIG:
        return "NOT_APPLICABLE_OLD_MODEL"
    if missing_baseline:
        return "MISSING_BASELINE"
    return "OK"


def _overall_status(
    clusters: list[ModelPairCluster],
    *,
    config: str,
    bounds: _BootstrapBounds,
    cps_delta: float | None,
) -> _OverallStatus:
    count = len(clusters)
    status, quality_significance, cost_significance, p95_significance = (
        _computed_statuses(count, bounds=bounds, cps_delta=cps_delta)
    )
    missing_baseline = _missing_baseline_task_sets(clusters)
    baseline_status = _overall_baseline_status(config, missing_baseline)
    if baseline_status == "MISSING_BASELINE" and count >= 2:
        status = "RAW_COMPUTED_BASELINE_ADJUSTED_NOT_COMPUTABLE"
    return _OverallStatus(
        status=status,
        baseline_status=baseline_status,
        quality_significance=quality_significance,
        cost_significance=cost_significance,
        p95_significance=p95_significance,
        missing_baseline=missing_baseline,
    )


def _resample_bounds(
    clusters: list[ModelPairCluster],
    *,
    rng: random.Random,
    bootstrap_samples: int,
) -> tuple[list[float], list[float], list[float]]:
    count = len(clusters)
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
    return quality_samples, p95_samples, cost_samples


def _interval(values: list[float]) -> tuple[float, float]:
    return (
        linear_percentile(values, 0.025),
        linear_percentile(values, 0.975),
    )


def _bootstrap_bounds(
    clusters: list[ModelPairCluster],
    *,
    comparison_id: str,
    bootstrap_samples: int,
    seed: int,
) -> _BootstrapBounds:
    if len(clusters) < 2:
        return _BootstrapBounds(None, None, None, None, None, None, None)
    rng = random.Random(f"{seed}:{comparison_id}:cross-model")
    quality_samples, p95_samples, cost_samples = _resample_bounds(
        clusters, rng=rng, bootstrap_samples=bootstrap_samples
    )
    quality_low, quality_high = _interval(quality_samples)
    p95_low, p95_high = _interval(p95_samples)
    cost_low: float | None = None
    cost_high: float | None = None
    if cost_samples:
        cost_low, cost_high = _interval(cost_samples)
    return _BootstrapBounds(
        quality_low=quality_low,
        quality_high=quality_high,
        p95_low=p95_low,
        p95_high=p95_high,
        cost_low=cost_low,
        cost_high=cost_high,
        cost_valid=len(cost_samples),
    )


def _mean_optional_nonempty(
    values: list[float | None],
) -> float | None:
    if not values:
        return None
    return _mean_optional(values)


_T = TypeVar("_T")


def _cluster_values(
    clusters: list[ModelPairCluster],
    selector: Callable[[ModelPairCluster], _T],
) -> list[_T]:
    values: list[_T] = []
    for item in clusters:
        values.append(selector(item))
    return values


def _p95_values(
    clusters: list[ModelPairCluster],
    selector: Callable[[ModelPairCluster], int | None],
) -> list[float | None]:
    values: list[float | None] = []
    for value in _cluster_values(clusters, selector):
        values.append(None if value is None else float(value))
    return values


def _baseline_lists(
    clusters: list[ModelPairCluster],
) -> tuple[
    list[float | None],
    list[float | None],
    list[float | None],
    list[float | None],
    list[float | None],
    list[float | None],
]:
    return (
        _cluster_values(clusters, lambda item: item.quality_lift_a),
        _cluster_values(clusters, lambda item: item.quality_lift_b),
        _cluster_values(clusters, lambda item: item.quality_lift_delta),
        _p95_values(clusters, lambda item: item.p95_change_a),
        _p95_values(clusters, lambda item: item.p95_change_b),
        _p95_values(clusters, lambda item: item.p95_change_delta),
    )


def _baseline_adjustments(
    clusters: list[ModelPairCluster], baseline_status: str
) -> _BaselineAdjustments:
    if baseline_status != "OK":
        return _BaselineAdjustments(None, None, None, None, None, None)
    quality_a, quality_b, quality_delta, p95_a, p95_b, p95_delta = (
        _baseline_lists(clusters)
    )
    return _BaselineAdjustments(
        quality_a=_mean_optional(quality_a),
        quality_b=_mean_optional(quality_b),
        quality_delta=_mean_optional_nonempty(quality_delta),
        p95_a=_mean_optional(p95_a),
        p95_b=_mean_optional(p95_b),
        p95_delta=_mean_optional_nonempty(p95_delta),
    )


@dataclass(frozen=True)
class _OverallMeans:
    quality_a: float
    quality_b: float
    quality_delta: float
    p95_a: float
    p95_b: float
    p95_delta: float


@dataclass(frozen=True)
class _ComparisonIds:
    task_sets: tuple[str, ...]
    pair_ids: tuple[str, ...]
    group_a_ids: tuple[str, ...]
    group_b_ids: tuple[str, ...]
    baseline_a_group_ids: tuple[str, ...]
    baseline_b_group_ids: tuple[str, ...]
    n_a: int
    n_b: int
    sample_detail: str


def _mean_field(
    clusters: list[ModelPairCluster],
    selector: Callable[[ModelPairCluster], float],
) -> float:
    return _mean([selector(item) for item in clusters])


def _overall_means(clusters: list[ModelPairCluster]) -> _OverallMeans:
    return _OverallMeans(
        quality_a=_mean_field(clusters, lambda item: item.quality_a),
        quality_b=_mean_field(clusters, lambda item: item.quality_b),
        quality_delta=_mean_field(clusters, lambda item: item.quality_delta),
        p95_a=_mean_field(clusters, lambda item: float(item.p95_a)),
        p95_b=_mean_field(clusters, lambda item: float(item.p95_b)),
        p95_delta=_mean_field(clusters, lambda item: float(item.p95_delta)),
    )


def _cost_totals(clusters: list[ModelPairCluster]) -> tuple[float, float]:
    return (
        math.fsum(item.cost_total_a for item in clusters),
        math.fsum(item.cost_total_b for item in clusters),
    )


def _success_totals(clusters: list[ModelPairCluster]) -> tuple[int, int]:
    return (
        sum(item.successful_a for item in clusters),
        sum(item.successful_b for item in clusters),
    )


def _cost_per_success(cost: float, successes: int) -> float | None:
    return cost / successes if successes else None


def _overall_cost_per_success(
    clusters: list[ModelPairCluster],
) -> tuple[float | None, float | None, float | None]:
    cost_a, cost_b = _cost_totals(clusters)
    successes_a, successes_b = _success_totals(clusters)
    cps_a = _cost_per_success(cost_a, successes_a)
    cps_b = _cost_per_success(cost_b, successes_b)
    return cps_a, cps_b, _optional_delta(cps_a, cps_b)


def _cluster_unique(
    clusters: list[ModelPairCluster],
    selector: Callable[[ModelPairCluster], str],
) -> tuple[str, ...]:
    return tuple(dict.fromkeys(selector(item) for item in clusters))


def _cluster_group_ids(
    clusters: list[ModelPairCluster],
    selector: Callable[[ModelPairCluster], tuple[str, ...]],
) -> tuple[str, ...]:
    return tuple(
        dict.fromkeys(
            group for item in clusters for group in selector(item)
        )
    )


def _cluster_sum(
    clusters: list[ModelPairCluster],
    selector: Callable[[ModelPairCluster], int],
) -> int:
    return sum(selector(item) for item in clusters)


def _comparison_sample_detail(clusters: list[ModelPairCluster]) -> str:
    return ";".join(
        f"{item.task_set_id}:{item.n_a}/{item.n_b}" for item in clusters
    )


def _comparison_ids(clusters: list[ModelPairCluster]) -> _ComparisonIds:
    return _ComparisonIds(
        task_sets=_cluster_unique(clusters, lambda item: item.task_set_id),
        pair_ids=_cluster_unique(clusters, lambda item: item.pair_id),
        group_a_ids=_cluster_unique(clusters, lambda item: item.group_a_id),
        group_b_ids=_cluster_unique(clusters, lambda item: item.group_b_id),
        baseline_a_group_ids=_cluster_group_ids(
            clusters, lambda item: item.baseline_a_group_ids
        ),
        baseline_b_group_ids=_cluster_group_ids(
            clusters, lambda item: item.baseline_b_group_ids
        ),
        n_a=_cluster_sum(clusters, lambda item: item.n_a),
        n_b=_cluster_sum(clusters, lambda item: item.n_b),
        sample_detail=_comparison_sample_detail(clusters),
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
    means = _overall_means(clusters)
    cps_a, cps_b, cps_delta = _overall_cost_per_success(clusters)
    bounds = _bootstrap_bounds(
        clusters,
        comparison_id=comparison_id,
        bootstrap_samples=bootstrap_samples,
        seed=seed,
    )
    overall = _overall_status(
        clusters,
        config=config,
        bounds=bounds,
        cps_delta=cps_delta,
    )
    baseline = _baseline_adjustments(clusters, overall.baseline_status)
    ids = _comparison_ids(clusters)
    return ModelComparisonRow(
        comparison_id=comparison_id,
        config=config,
        model_a=model_a,
        model_b=model_b,
        status=overall.status,
        baseline_status=overall.baseline_status,
        quality_significance=overall.quality_significance,
        cost_significance=overall.cost_significance,
        p95_significance=overall.p95_significance,
        task_sets=ids.task_sets,
        pair_ids=ids.pair_ids,
        group_a_ids=ids.group_a_ids,
        group_b_ids=ids.group_b_ids,
        baseline_a_group_ids=ids.baseline_a_group_ids,
        baseline_b_group_ids=ids.baseline_b_group_ids,
        missing_baseline_task_sets=overall.missing_baseline,
        n_a=ids.n_a,
        n_b=ids.n_b,
        quality_a_mean=means.quality_a,
        quality_b_mean=means.quality_b,
        quality_delta=means.quality_delta,
        quality_ci_low=bounds.quality_low,
        quality_ci_high=bounds.quality_high,
        cost_per_success_a=cps_a,
        cost_per_success_b=cps_b,
        cost_per_success_delta=cps_delta,
        cost_ci_low=bounds.cost_low,
        cost_ci_high=bounds.cost_high,
        cost_valid_replicates=bounds.cost_valid,
        p95_a_mean=means.p95_a,
        p95_b_mean=means.p95_b,
        p95_delta=means.p95_delta,
        p95_ci_low=bounds.p95_low,
        p95_ci_high=bounds.p95_high,
        baseline_quality_lift_a=baseline.quality_a,
        baseline_quality_lift_b=baseline.quality_b,
        baseline_quality_lift_delta=baseline.quality_delta,
        baseline_p95_change_a=baseline.p95_a,
        baseline_p95_change_b=baseline.p95_b,
        baseline_p95_change_delta=baseline.p95_delta,
        sample_detail=ids.sample_detail,
    )


_BASELINE_CONFIG_STATUS = {
    _OLD_CONFIG: "NOT_APPLICABLE_OLD_MODEL",
    _NO_SKILL_CONFIG: "OK",
}


def _baseline_config_status(config: str) -> str | None:
    return _BASELINE_CONFIG_STATUS.get(config)


def _missing_baseline_labels(
    baseline_a_present: bool, baseline_b_present: bool
) -> list[str]:
    missing: list[str] = []
    if not baseline_a_present:
        missing.append("A")
    if not baseline_b_present:
        missing.append("B")
    return missing


def _baseline_status(
    config: str, baseline_a_present: bool, baseline_b_present: bool
) -> str:
    special = _baseline_config_status(config)
    if special is not None:
        return special
    missing = _missing_baseline_labels(baseline_a_present, baseline_b_present)
    if not missing:
        return "OK"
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
