"""Paired cluster bootstrap over task sets."""

from __future__ import annotations

import random
from collections.abc import Sequence
from dataclasses import dataclass

from skill_lifecycle.analytics.errors import AnalyticsError


@dataclass(frozen=True)
class BootstrapInterval:
    quality_low: float
    quality_high: float
    success_low: float
    success_high: float
    cost_low: float
    cost_high: float


def _validate_bootstrap_inputs(
    *,
    quality: Sequence[float],
    success: Sequence[float],
    cost_per_case: Sequence[float],
    samples: int,
) -> None:
    if samples <= 0:
        raise AnalyticsError("bootstrap samples must be a positive integer")
    if not (len(quality) == len(success) == len(cost_per_case)):
        raise AnalyticsError("bootstrap metric sequences must have equal lengths")


def _resample_paired_clusters(
    *,
    quality: Sequence[float],
    success: Sequence[float],
    cost_per_case: Sequence[float],
    samples: int,
    cluster_count: int,
    rng: random.Random,
) -> tuple[list[float], list[float], list[float]]:
    quality_values: list[float] = []
    success_values: list[float] = []
    cost_values: list[float] = []
    for _ in range(samples):
        quality_total = 0.0
        success_total = 0.0
        cost_total = 0.0
        for _ in range(cluster_count):
            index = rng.randrange(cluster_count)
            quality_total += quality[index]
            success_total += success[index]
            cost_total += cost_per_case[index]
        quality_values.append(quality_total / cluster_count)
        success_values.append(success_total / cluster_count)
        cost_values.append(cost_total / cluster_count)
    return quality_values, success_values, cost_values


def bootstrap_paired_differences(
    *,
    quality: Sequence[float],
    success: Sequence[float],
    cost_per_case: Sequence[float],
    samples: int,
    seed: int,
    key: str,
) -> BootstrapInterval | None:
    """Resample task-set clusters with replacement, preserving pairing.

    The same cluster indices are used for quality, success, and cost in each
    replicate. ``None`` means fewer than two clusters, for which a percentile
    interval is deliberately not reported.
    """
    _validate_bootstrap_inputs(
        quality=quality,
        success=success,
        cost_per_case=cost_per_case,
        samples=samples,
    )
    cluster_count = len(quality)
    if cluster_count < 2:
        return None

    rng = random.Random(f"{seed}:{key}")
    quality_values, success_values, cost_values = _resample_paired_clusters(
        quality=quality,
        success=success,
        cost_per_case=cost_per_case,
        samples=samples,
        cluster_count=cluster_count,
        rng=rng,
    )
    return BootstrapInterval(
        quality_low=linear_percentile(quality_values, 0.025),
        quality_high=linear_percentile(quality_values, 0.975),
        success_low=linear_percentile(success_values, 0.025),
        success_high=linear_percentile(success_values, 0.975),
        cost_low=linear_percentile(cost_values, 0.025),
        cost_high=linear_percentile(cost_values, 0.975),
    )


def linear_percentile(values: list[float], quantile: float) -> float:
    """Linear-interpolation sample quantile (NumPy's default ``linear`` method)."""
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    position = (len(ordered) - 1) * quantile
    lower = int(position)
    upper = min(lower + 1, len(ordered) - 1)
    fraction = position - lower
    return ordered[lower] + (ordered[upper] - ordered[lower]) * fraction
