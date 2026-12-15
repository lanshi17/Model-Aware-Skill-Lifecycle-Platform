"""Skill lift, cost-per-success, risk flags, and upgrade decisions."""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass

from skill_lifecycle.analytics.bootstrap import (
    BootstrapInterval,
    bootstrap_paired_differences,
)
from skill_lifecycle.analytics.keys import stable_id
from skill_lifecycle.analytics.models import ClusterPair, GroupMetrics, LiftRow
from skill_lifecycle.domain.evaluation import NEW_MODEL_CONFIGS, RunConfig


@dataclass(frozen=True)
class _Arm:
    group_ids: tuple[str, ...]
    evaluator_id: str
    n_cases: int
    successful_cases: int
    quality_mean: float
    success_rate: float
    cost_total: float
    cost_per_case: float
    regressions: int
    safety_violations: int


def _group_metrics(
    groups: tuple[GroupMetrics, ...],
) -> dict[tuple[str, str, str], list[GroupMetrics]]:
    grouped: dict[tuple[str, str, str], list[GroupMetrics]] = defaultdict(list)
    for group in groups:
        grouped[(group.model_id, group.task_set_id, group.config)].append(group)
    return grouped


def _new_model_ids(groups: tuple[GroupMetrics, ...]) -> list[str]:
    return sorted(
        {
            group.model_id
            for group in groups
            if group.config in NEW_MODEL_CONFIGS
        }
    )


def _model_scopes(
    grouped: dict[tuple[str, str, str], list[GroupMetrics]], model: str
) -> set[str]:
    return {
        task_set
        for (candidate_model, task_set, config) in grouped
        if candidate_model == model and config in NEW_MODEL_CONFIGS
    }


def _config_scopes(
    grouped: dict[tuple[str, str, str], list[GroupMetrics]],
    model: str,
    config: str,
) -> list[str]:
    return sorted(
        task_set
        for (candidate_model, task_set, candidate_config) in grouped
        if candidate_model == model and candidate_config == config
    )


def _build_scope_pairs(
    grouped: dict[tuple[str, str, str], list[GroupMetrics]],
    *,
    model: str,
    config: str,
    scopes: list[str],
) -> tuple[list[ClusterPair], set[str]]:
    scope_pairs: list[ClusterPair] = []
    missing_baseline: set[str] = set()
    for task_set in scopes:
        config_arm = _combine(grouped[(model, task_set, config)])
        baseline_groups = grouped.get(
            (model, task_set, RunConfig.NEW_NO_SKILL.value),
            [],
        )
        if not baseline_groups:
            missing_baseline.add(task_set)
            continue
        baseline_arm = _combine(baseline_groups)
        scope_pairs.append(
            _make_pair(
                task_set=task_set,
                evaluator=config_arm.evaluator_id,
                model=model,
                config=config,
                config_arm=config_arm,
                baseline_arm=baseline_arm,
            )
        )
    return scope_pairs, missing_baseline


def _old_config_groups(
    groups: tuple[GroupMetrics, ...], model: str
) -> list[GroupMetrics]:
    return [
        group
        for group in groups
        if group.model_id == model
        and group.config == RunConfig.OLD_MODEL_OLD_SKILL.value
    ]


def _handled_old_rows(lifts: list[LiftRow]) -> set[tuple[str, str]]:
    return {
        (lift.model_id, lift.config)
        for lift in lifts
        if lift.config == RunConfig.OLD_MODEL_OLD_SKILL.value
    }


def _append_old_rows_for_models(
    groups: tuple[GroupMetrics, ...],
    models: list[str],
    lifts: list[LiftRow],
) -> None:
    for model in models:
        old_groups = _old_config_groups(groups, model)
        if old_groups:
            lifts.append(_old_model_row(model, old_groups))


def _append_remaining_old_rows(
    groups: tuple[GroupMetrics, ...],
    lifts: list[LiftRow],
) -> None:
    # Models that only appear in the old configuration are not in ``models``.
    handled_old = _handled_old_rows(lifts)
    for group in groups:
        if group.config != RunConfig.OLD_MODEL_OLD_SKILL.value:
            continue
        if (group.model_id, group.config) in handled_old:
            continue
        lifts.append(
            _old_model_row(
                group.model_id,
                _old_config_groups(groups, group.model_id),
            )
        )
        handled_old.add((group.model_id, group.config))


def _append_old_model_rows(
    groups: tuple[GroupMetrics, ...],
    models: list[str],
    lifts: list[LiftRow],
) -> None:
    _append_old_rows_for_models(groups, models, lifts)
    _append_remaining_old_rows(groups, lifts)


def _sort_pairs(pairs: list[ClusterPair]) -> list[ClusterPair]:
    return sorted(
        pairs,
        key=lambda pair: (
            pair.model_id,
            _config_order(pair.config),
            pair.task_set_id,
            pair.evaluator_id,
        ),
    )


def _sort_lifts(lifts: list[LiftRow]) -> list[LiftRow]:
    return sorted(
        lifts,
        key=lambda lift: (
            lift.model_id,
            _config_order(lift.config),
            lift.lift_id,
        ),
    )


@dataclass(frozen=True)
class _LiftOptions:
    bootstrap_samples: int
    seed: int
    cost_threshold_pct: float
    max_regression_rate_increase: float
    max_safety_violations: int


def _build_model_config(
    grouped: dict[tuple[str, str, str], list[GroupMetrics]],
    *,
    model: str,
    config: str,
    model_scopes: set[str],
    options: _LiftOptions,
) -> tuple[list[ClusterPair], LiftRow | None]:
    scopes = _config_scopes(grouped, model, config)
    if not scopes:
        return [], None
    scope_pairs, missing_baseline = _build_scope_pairs(
        grouped,
        model=model,
        config=config,
        scopes=scopes,
    )
    pairs = _merge_pairs_per_task_set(scope_pairs)
    paired_scopes = {pair.task_set_id for pair in pairs}
    missing_config = sorted(
        task_set
        for task_set in sorted(model_scopes)
        if task_set not in paired_scopes
        and task_set not in missing_baseline
    )
    lift = _make_lift_row(
        model=model,
        config=config,
        pairs=pairs,
        missing_baseline=sorted(missing_baseline),
        missing_config=missing_config,
        bootstrap_samples=options.bootstrap_samples,
        seed=options.seed,
        cost_threshold_pct=options.cost_threshold_pct,
        max_regression_rate_increase=options.max_regression_rate_increase,
        max_safety_violations=options.max_safety_violations,
    )
    return pairs, lift


def _build_new_model_rows(
    grouped: dict[tuple[str, str, str], list[GroupMetrics]],
    models: list[str],
    options: _LiftOptions,
) -> tuple[list[ClusterPair], list[LiftRow]]:
    all_pairs: list[ClusterPair] = []
    lifts: list[LiftRow] = []
    for model in models:
        model_scopes = _model_scopes(grouped, model)
        for config in _new_config_order():
            pairs, lift = _build_model_config(
                grouped,
                model=model,
                config=config,
                model_scopes=model_scopes,
                options=options,
            )
            all_pairs.extend(pairs)
            if lift is not None:
                lifts.append(lift)
    return all_pairs, lifts


def build_lift_analysis(
    groups: tuple[GroupMetrics, ...],
    *,
    bootstrap_samples: int,
    seed: int,
    cost_threshold_pct: float = 25.0,
    max_regression_rate_increase: float = 0.0,
    max_safety_violations: int = 0,
) -> tuple[tuple[ClusterPair, ...], tuple[LiftRow, ...]]:
    """Build paired task-set rows and one overall row per model/config."""
    grouped = _group_metrics(groups)
    models = _new_model_ids(groups)
    options = _LiftOptions(
        bootstrap_samples=bootstrap_samples,
        seed=seed,
        cost_threshold_pct=cost_threshold_pct,
        max_regression_rate_increase=max_regression_rate_increase,
        max_safety_violations=max_safety_violations,
    )
    all_pairs, lifts = _build_new_model_rows(grouped, models, options)
    _append_old_model_rows(groups, models, lifts)
    return tuple(_sort_pairs(all_pairs)), tuple(_sort_lifts(lifts))


@dataclass(frozen=True)
class _ArmTotals:
    group_ids: tuple[str, ...]
    evaluator_id: str
    n_cases: int
    successful_cases: int
    quality_total: float
    cost_total: float
    regressions: int
    safety_violations: int


def _group_int_sum(
    ordered: list[GroupMetrics], selector: Callable[[GroupMetrics], int]
) -> int:
    return sum(selector(group) for group in ordered)


def _group_float_sum(
    ordered: list[GroupMetrics], selector: Callable[[GroupMetrics], float]
) -> float:
    return math.fsum(selector(group) for group in ordered)


def _group_ids(ordered: list[GroupMetrics]) -> tuple[str, ...]:
    return tuple(group.group_id for group in ordered)


def _group_evaluator_id(ordered: list[GroupMetrics]) -> str:
    return ";".join(
        sorted({group.evaluator_id for group in ordered if group.evaluator_id})
    )


def _arm_totals(ordered: list[GroupMetrics]) -> _ArmTotals:
    return _ArmTotals(
        group_ids=_group_ids(ordered),
        evaluator_id=_group_evaluator_id(ordered),
        n_cases=_group_int_sum(ordered, lambda group: group.n_cases),
        successful_cases=_group_int_sum(
            ordered, lambda group: group.successful_cases
        ),
        quality_total=_group_float_sum(
            ordered,
            lambda group: group.quality_mean * group.n_cases,
        ),
        cost_total=_group_float_sum(ordered, lambda group: group.cost_total),
        regressions=_group_int_sum(ordered, lambda group: group.regressions),
        safety_violations=_group_int_sum(
            ordered, lambda group: group.safety_violations
        ),
    )


def _combine(groups: list[GroupMetrics]) -> _Arm:
    ordered = sorted(groups, key=lambda group: group.group_id)
    totals = _arm_totals(ordered)
    if totals.n_cases == 0:  # pragma: no cover - groups are never empty
        raise ValueError("cannot combine empty groups")
    return _Arm(
        group_ids=totals.group_ids,
        evaluator_id=totals.evaluator_id,
        n_cases=totals.n_cases,
        successful_cases=totals.successful_cases,
        quality_mean=totals.quality_total / totals.n_cases,
        success_rate=totals.successful_cases / totals.n_cases,
        cost_total=totals.cost_total,
        cost_per_case=totals.cost_total / totals.n_cases,
        regressions=totals.regressions,
        safety_violations=totals.safety_violations,
    )


def _make_pair(
    *,
    task_set: str,
    evaluator: str,
    model: str,
    config: str,
    config_arm: _Arm,
    baseline_arm: _Arm,
) -> ClusterPair:
    pair_id = stable_id(
        "pair",
        task_set,
        evaluator,
        model,
        config,
        config_arm.group_ids,
        baseline_arm.group_ids,
    )
    return ClusterPair(
        pair_id=pair_id,
        task_set_id=task_set,
        evaluator_id=evaluator,
        model_id=model,
        config=config,
        config_group_ids=config_arm.group_ids,
        baseline_group_ids=baseline_arm.group_ids,
        n_config=config_arm.n_cases,
        n_baseline=baseline_arm.n_cases,
        successful_config=config_arm.successful_cases,
        successful_baseline=baseline_arm.successful_cases,
        quality_config=config_arm.quality_mean,
        quality_baseline=baseline_arm.quality_mean,
        quality_lift=config_arm.quality_mean - baseline_arm.quality_mean,
        success_rate_config=config_arm.success_rate,
        success_rate_baseline=baseline_arm.success_rate,
        success_delta=config_arm.success_rate - baseline_arm.success_rate,
        cost_per_case_config=config_arm.cost_per_case,
        cost_per_case_baseline=baseline_arm.cost_per_case,
        cost_per_case_delta=(
            config_arm.cost_per_case - baseline_arm.cost_per_case
        ),
        cost_total_config=config_arm.cost_total,
        cost_total_baseline=baseline_arm.cost_total,
        regressions_config=config_arm.regressions,
        regressions_baseline=baseline_arm.regressions,
        safety_config=config_arm.safety_violations,
        safety_baseline=baseline_arm.safety_violations,
    )


@dataclass(frozen=True)
class _MergedPairTotals:
    n_config: int
    n_baseline: int
    cost_config: float
    cost_baseline: float
    successful_config: int
    successful_baseline: int
    quality_config: float
    quality_baseline: float
    config_groups: tuple[str, ...]
    baseline_groups: tuple[str, ...]
    evaluators: str
    regressions_config: int
    regressions_baseline: int
    safety_config: int
    safety_baseline: int


def _pair_int_sum(
    scoped: list[ClusterPair], selector: Callable[[ClusterPair], int]
) -> int:
    return sum(selector(pair) for pair in scoped)


def _pair_float_sum(
    scoped: list[ClusterPair], selector: Callable[[ClusterPair], float]
) -> float:
    return math.fsum(selector(pair) for pair in scoped)


def _pair_weighted_mean(
    scoped: list[ClusterPair],
    selector: Callable[[ClusterPair], float],
    weight_selector: Callable[[ClusterPair], int],
    total_weight: int,
) -> float:
    return (
        math.fsum(selector(pair) * weight_selector(pair) for pair in scoped)
        / total_weight
    )


def _pair_group_union(
    scoped: list[ClusterPair],
    selector: Callable[[ClusterPair], tuple[str, ...]],
) -> tuple[str, ...]:
    return tuple(sorted({group for pair in scoped for group in selector(pair)}))


def _pair_evaluators(scoped: list[ClusterPair]) -> str:
    return ";".join(sorted({pair.evaluator_id for pair in scoped}))


def _scoped_pair_totals(scoped: list[ClusterPair]) -> _MergedPairTotals:
    n_config = _pair_int_sum(scoped, lambda pair: pair.n_config)
    n_baseline = _pair_int_sum(scoped, lambda pair: pair.n_baseline)
    return _MergedPairTotals(
        n_config=n_config,
        n_baseline=n_baseline,
        cost_config=_pair_float_sum(scoped, lambda pair: pair.cost_total_config),
        cost_baseline=_pair_float_sum(scoped, lambda pair: pair.cost_total_baseline),
        successful_config=_pair_int_sum(scoped, lambda pair: pair.successful_config),
        successful_baseline=_pair_int_sum(
            scoped, lambda pair: pair.successful_baseline
        ),
        quality_config=_pair_weighted_mean(
            scoped,
            lambda pair: pair.quality_config,
            lambda pair: pair.n_config,
            n_config,
        ),
        quality_baseline=_pair_weighted_mean(
            scoped,
            lambda pair: pair.quality_baseline,
            lambda pair: pair.n_baseline,
            n_baseline,
        ),
        config_groups=_pair_group_union(
            scoped, lambda pair: pair.config_group_ids
        ),
        baseline_groups=_pair_group_union(
            scoped, lambda pair: pair.baseline_group_ids
        ),
        evaluators=_pair_evaluators(scoped),
        regressions_config=_pair_int_sum(
            scoped, lambda pair: pair.regressions_config
        ),
        regressions_baseline=_pair_int_sum(
            scoped, lambda pair: pair.regressions_baseline
        ),
        safety_config=_pair_int_sum(scoped, lambda pair: pair.safety_config),
        safety_baseline=_pair_int_sum(scoped, lambda pair: pair.safety_baseline),
    )


def _merge_scope_pairs(task_set: str, scoped: list[ClusterPair]) -> ClusterPair:
    first = scoped[0]
    totals = _scoped_pair_totals(scoped)
    pair_id = stable_id(
        "pair",
        task_set,
        first.model_id,
        first.config,
        totals.config_groups,
        totals.baseline_groups,
    )
    return ClusterPair(
        pair_id=pair_id,
        task_set_id=task_set,
        evaluator_id=totals.evaluators,
        model_id=first.model_id,
        config=first.config,
        config_group_ids=totals.config_groups,
        baseline_group_ids=totals.baseline_groups,
        n_config=totals.n_config,
        n_baseline=totals.n_baseline,
        successful_config=totals.successful_config,
        successful_baseline=totals.successful_baseline,
        quality_config=totals.quality_config,
        quality_baseline=totals.quality_baseline,
        quality_lift=totals.quality_config - totals.quality_baseline,
        success_rate_config=totals.successful_config / totals.n_config,
        success_rate_baseline=totals.successful_baseline / totals.n_baseline,
        success_delta=(
            totals.successful_config / totals.n_config
            - totals.successful_baseline / totals.n_baseline
        ),
        cost_per_case_config=totals.cost_config / totals.n_config,
        cost_per_case_baseline=totals.cost_baseline / totals.n_baseline,
        cost_per_case_delta=(
            totals.cost_config / totals.n_config
            - totals.cost_baseline / totals.n_baseline
        ),
        cost_total_config=totals.cost_config,
        cost_total_baseline=totals.cost_baseline,
        regressions_config=totals.regressions_config,
        regressions_baseline=totals.regressions_baseline,
        safety_config=totals.safety_config,
        safety_baseline=totals.safety_baseline,
    )


def _merge_pairs_per_task_set(pairs: list[ClusterPair]) -> list[ClusterPair]:
    by_task: dict[str, list[ClusterPair]] = defaultdict(list)
    for pair in pairs:
        by_task[pair.task_set_id].append(pair)
    merged: list[ClusterPair] = []
    for task_set in sorted(by_task):
        scoped = sorted(by_task[task_set], key=lambda pair: pair.evaluator_id)
        if len(scoped) == 1:
            merged.append(scoped[0])
            continue
        merged.append(_merge_scope_pairs(task_set, scoped))
    return merged


@dataclass(frozen=True)
class _IntervalSummary:
    interval: BootstrapInterval | None
    status: str
    excludes_zero: str


@dataclass(frozen=True)
class _CostSummary:
    config: float | None
    baseline: float | None
    change_pct: float | None
    verdict: str


@dataclass(frozen=True)
class _RiskMetrics:
    regression_config: float | None
    regression_baseline: float | None
    regression_delta: float | None
    safety_config: int
    safety_baseline: int
    safety_rate_config: float | None
    safety_rate_baseline: float | None


def _zero_interval() -> BootstrapInterval:
    return BootstrapInterval(0.0, 0.0, 0.0, 0.0, 0.0, 0.0)


def _lift_series(
    pairs: list[ClusterPair],
) -> tuple[list[float], list[float], list[float]]:
    return (
        [pair.quality_lift for pair in pairs],
        [pair.success_delta for pair in pairs],
        [pair.cost_per_case_delta for pair in pairs],
    )


def _bootstrap_interval(
    pairs: list[ClusterPair],
    *,
    is_baseline: bool,
    lift_id: str,
    bootstrap_samples: int,
    seed: int,
) -> BootstrapInterval | None:
    if len(pairs) < 2:
        return None
    if is_baseline:
        return _zero_interval()
    quality, success, cost = _lift_series(pairs)
    return bootstrap_paired_differences(
        quality=quality,
        success=success,
        cost_per_case=cost,
        samples=bootstrap_samples,
        seed=seed,
        key=lift_id,
    )


def _excludes_zero(interval: BootstrapInterval) -> str:
    if interval.quality_low > 0:
        return "YES_ABOVE"
    if interval.quality_high < 0:
        return "YES_BELOW"
    return "NO_CROSSES_ZERO"


def _interval_summary(
    pairs: list[ClusterPair],
    *,
    is_baseline: bool,
    lift_id: str,
    bootstrap_samples: int,
    seed: int,
) -> _IntervalSummary:
    interval = _bootstrap_interval(
        pairs,
        is_baseline=is_baseline,
        lift_id=lift_id,
        bootstrap_samples=bootstrap_samples,
        seed=seed,
    )
    if not pairs:
        return _IntervalSummary(
            interval=None,
            status="NOT_COMPUTABLE_NO_PAIRED_TASK_SETS",
            excludes_zero="NOT_COMPUTABLE",
        )
    if interval is None:
        return _IntervalSummary(
            interval=None,
            status="NOT_COMPUTABLE_FEWER_THAN_2_TASK_SETS",
            excludes_zero="NOT_COMPUTABLE",
        )
    return _IntervalSummary(
        interval=interval,
        status="COMPUTED",
        excludes_zero=_excludes_zero(interval),
    )


def _cost_per_success(
    pairs: list[ClusterPair],
) -> tuple[float | None, float | None]:
    cost_config = _pair_float_sum(pairs, lambda pair: pair.cost_total_config)
    cost_baseline = _pair_float_sum(pairs, lambda pair: pair.cost_total_baseline)
    successes_config = _pair_int_sum(pairs, lambda pair: pair.successful_config)
    successes_baseline = _pair_int_sum(
        pairs, lambda pair: pair.successful_baseline
    )
    return (
        cost_config / successes_config if successes_config else None,
        cost_baseline / successes_baseline if successes_baseline else None,
    )


def _zero_baseline_verdict(cps_config: float) -> str:
    return "ACCEPTABLE" if cps_config == 0 else "ABOVE_THRESHOLD"


def _threshold_verdict(change_pct: float, cost_threshold_pct: float) -> str:
    return (
        "ACCEPTABLE"
        if change_pct <= cost_threshold_pct
        else "ABOVE_THRESHOLD"
    )


def _cost_change(
    cps_config: float | None,
    cps_baseline: float | None,
    cost_threshold_pct: float,
) -> tuple[float | None, str]:
    if cps_config is None or cps_baseline is None:
        return None, "UNKNOWN_ZERO_SUCCESSES"
    if cps_baseline == 0:
        return None, _zero_baseline_verdict(cps_config)
    change_pct = (cps_config / cps_baseline - 1.0) * 100.0
    return change_pct, _threshold_verdict(change_pct, cost_threshold_pct)


def _cost_summary(
    pairs: list[ClusterPair], cost_threshold_pct: float
) -> _CostSummary:
    cps_config, cps_baseline = _cost_per_success(pairs)
    change_pct, verdict = _cost_change(
        cps_config, cps_baseline, cost_threshold_pct
    )
    return _CostSummary(
        config=cps_config,
        baseline=cps_baseline,
        change_pct=change_pct,
        verdict=verdict,
    )


def _rate(total: int, denominator: int) -> float | None:
    if denominator == 0:
        return None
    return total / denominator


def _rate_delta(
    config_rate: float | None, baseline_rate: float | None
) -> float | None:
    if config_rate is None or baseline_rate is None:
        return None
    return config_rate - baseline_rate


def _risk_metrics(
    pairs: list[ClusterPair],
    *,
    n_config: int,
    n_baseline: int,
) -> _RiskMetrics:
    regression_config = _rate(
        _pair_int_sum(pairs, lambda pair: pair.regressions_config),
        n_config,
    )
    regression_baseline = _rate(
        _pair_int_sum(pairs, lambda pair: pair.regressions_baseline),
        n_baseline,
    )
    safety_config = _pair_int_sum(pairs, lambda pair: pair.safety_config)
    safety_baseline = _pair_int_sum(pairs, lambda pair: pair.safety_baseline)
    return _RiskMetrics(
        regression_config=regression_config,
        regression_baseline=regression_baseline,
        regression_delta=_rate_delta(regression_config, regression_baseline),
        safety_config=safety_config,
        safety_baseline=safety_baseline,
        safety_rate_config=_rate(safety_config, n_config),
        safety_rate_baseline=_rate(safety_baseline, n_baseline),
    )


def _append_flag(flags: list[str], condition: bool, code: str) -> None:
    if condition:
        flags.append(code)


def _risk_flags(
    *,
    pairs: list[ClusterPair],
    missing_baseline: list[str],
    missing_config: list[str],
    interval: BootstrapInterval | None,
    cost_verdict: str,
    risk: _RiskMetrics,
    max_regression_rate_increase: float,
    max_safety_violations: int,
) -> tuple[str, ...]:
    flags: list[str] = []
    _append_flag(
        flags,
        risk.safety_config > max_safety_violations,
        "SAFETY_VIOLATIONS",
    )
    _append_flag(
        flags,
        risk.regression_delta is not None
        and risk.regression_delta > max_regression_rate_increase,
        "REGRESSION_RATE_INCREASE",
    )
    _append_flag(
        flags,
        cost_verdict == "ABOVE_THRESHOLD",
        "COST_PER_SUCCESS_ABOVE_THRESHOLD",
    )
    _append_flag(flags, bool(missing_baseline), "MISSING_BASELINE_TASK_SETS")
    _append_flag(flags, bool(missing_config), "MISSING_CONFIG_TASK_SETS")
    _append_flag(
        flags,
        bool(pairs) and interval is None,
        "INSUFFICIENT_TASK_SETS",
    )
    return tuple(sorted(flags))


def _pair_status_decision(
    pairs: list[ClusterPair],
    missing_baseline: list[str],
) -> tuple[str, str] | None:
    if pairs:
        return None
    if missing_baseline:
        return "MISSING_BASELINE", "NOT_EVALUABLE_MISSING_BASELINE"
    return "INCOMPLETE_CONFIG", "NOT_EVALUABLE_INCOMPLETE_CONFIG"


def _coverage_status(
    missing_baseline: list[str],
    missing_config: list[str],
) -> tuple[str, str]:
    if missing_baseline or missing_config:
        return "PARTIAL_TASK_SET_COVERAGE", ""
    return "OK", ""


def _base_status_decision(
    *,
    is_baseline: bool,
    pairs: list[ClusterPair],
    missing_baseline: list[str],
    missing_config: list[str],
) -> tuple[str, str]:
    if is_baseline:
        return "BASELINE", "BASELINE_NO_LIFT"
    pair_status = _pair_status_decision(pairs, missing_baseline)
    if pair_status is not None:
        return pair_status
    return _coverage_status(missing_baseline, missing_config)


def _positive_lift_decision(
    *,
    cost_verdict: str,
    risk: _RiskMetrics,
    max_regression_rate_increase: float,
) -> str:
    if cost_verdict == "UNKNOWN_ZERO_SUCCESSES":
        return "REVIEW_POSITIVE_LIFT_COST_UNKNOWN"
    if (
        cost_verdict == "ABOVE_THRESHOLD"
        or (
            risk.regression_delta is not None
            and risk.regression_delta > max_regression_rate_increase
        )
    ):
        return "REVIEW_POSITIVE_LIFT_WITH_RISK"
    return "PROMOTE_CANDIDATE"


def _regression_decision(interval: BootstrapInterval | None) -> str | None:
    if interval is not None and interval.quality_high < 0:
        return "DO_NOT_PROMOTE_QUALITY_REGRESSION"
    return None


def _interval_decision(
    *,
    interval: BootstrapInterval | None,
    cost_verdict: str,
    risk: _RiskMetrics,
    max_regression_rate_increase: float,
) -> str:
    if interval is None:
        return "INCONCLUSIVE_INSUFFICIENT_TASK_SETS"
    if interval.quality_low > 0:
        return _positive_lift_decision(
            cost_verdict=cost_verdict,
            risk=risk,
            max_regression_rate_increase=max_regression_rate_increase,
        )
    return "INCONCLUSIVE_CI_CROSSES_ZERO"


def _pair_decision(
    *,
    interval: BootstrapInterval | None,
    cost_verdict: str,
    risk: _RiskMetrics,
    max_regression_rate_increase: float,
    max_safety_violations: int,
) -> str:
    if risk.safety_config > max_safety_violations:
        return "DO_NOT_PROMOTE_SAFETY_RISK"
    regression = _regression_decision(interval)
    if regression is not None:
        return regression
    return _interval_decision(
        interval=interval,
        cost_verdict=cost_verdict,
        risk=risk,
        max_regression_rate_increase=max_regression_rate_increase,
    )


def _status_and_decision(
    *,
    is_baseline: bool,
    pairs: list[ClusterPair],
    missing_baseline: list[str],
    missing_config: list[str],
    interval: BootstrapInterval | None,
    cost_verdict: str,
    risk: _RiskMetrics,
    max_regression_rate_increase: float,
    max_safety_violations: int,
) -> tuple[str, str]:
    status, decision = _base_status_decision(
        is_baseline=is_baseline,
        pairs=pairs,
        missing_baseline=missing_baseline,
        missing_config=missing_config,
    )
    if not is_baseline and pairs:
        decision = _pair_decision(
            interval=interval,
            cost_verdict=cost_verdict,
            risk=risk,
            max_regression_rate_increase=max_regression_rate_increase,
            max_safety_violations=max_safety_violations,
        )
    return status, decision


@dataclass(frozen=True)
class _LiftAggregates:
    quality_lift: float | None
    success_delta: float | None
    cost_delta: float | None
    n_config: int
    n_baseline: int
    config_group_ids: tuple[str, ...]
    baseline_group_ids: tuple[str, ...]
    task_sets: tuple[str, ...]
    sample_detail: str


def _lift_means(
    pairs: list[ClusterPair],
) -> tuple[float | None, float | None, float | None]:
    if not pairs:
        return None, None, None
    return (
        _mean([pair.quality_lift for pair in pairs]),
        _mean([pair.success_delta for pair in pairs]),
        _mean([pair.cost_per_case_delta for pair in pairs]),
    )


def _lift_sample_detail(pairs: list[ClusterPair]) -> str:
    return ";".join(
        f"{pair.task_set_id}:{pair.n_config}/{pair.n_baseline}"
        for pair in pairs
    )


def _lift_aggregates(pairs: list[ClusterPair]) -> _LiftAggregates:
    quality_lift, success_delta, cost_delta = _lift_means(pairs)
    return _LiftAggregates(
        quality_lift=quality_lift,
        success_delta=success_delta,
        cost_delta=cost_delta,
        n_config=_pair_int_sum(pairs, lambda pair: pair.n_config),
        n_baseline=_pair_int_sum(pairs, lambda pair: pair.n_baseline),
        config_group_ids=_pair_group_union(
            pairs, lambda pair: pair.config_group_ids
        ),
        baseline_group_ids=_pair_group_union(
            pairs, lambda pair: pair.baseline_group_ids
        ),
        task_sets=tuple(pair.task_set_id for pair in pairs),
        sample_detail=_lift_sample_detail(pairs),
    )


def _quality_ci(
    interval: BootstrapInterval | None,
) -> tuple[float | None, float | None]:
    if interval is None:
        return None, None
    return interval.quality_low, interval.quality_high


def _success_ci(
    interval: BootstrapInterval | None,
) -> tuple[float | None, float | None]:
    if interval is None:
        return None, None
    return interval.success_low, interval.success_high


def _cost_ci(
    interval: BootstrapInterval | None,
) -> tuple[float | None, float | None]:
    if interval is None:
        return None, None
    return interval.cost_low, interval.cost_high


def _lift_decision_inputs(
    *,
    is_baseline: bool,
    pairs: list[ClusterPair],
    missing_baseline: list[str],
    missing_config: list[str],
    interval: _IntervalSummary,
    cost: _CostSummary,
    risk: _RiskMetrics,
    max_regression_rate_increase: float,
    max_safety_violations: int,
) -> tuple[str, str, tuple[str, ...]]:
    status, decision = _status_and_decision(
        is_baseline=is_baseline,
        pairs=pairs,
        missing_baseline=missing_baseline,
        missing_config=missing_config,
        interval=interval.interval,
        cost_verdict=cost.verdict,
        risk=risk,
        max_regression_rate_increase=max_regression_rate_increase,
        max_safety_violations=max_safety_violations,
    )
    flags = _risk_flags(
        pairs=pairs,
        missing_baseline=missing_baseline,
        missing_config=missing_config,
        interval=interval.interval,
        cost_verdict=cost.verdict,
        risk=risk,
        max_regression_rate_increase=max_regression_rate_increase,
        max_safety_violations=max_safety_violations,
    )
    return status, decision, flags


def _make_lift_row(
    *,
    model: str,
    config: str,
    pairs: list[ClusterPair],
    missing_baseline: list[str],
    missing_config: list[str],
    bootstrap_samples: int,
    seed: int,
    cost_threshold_pct: float,
    max_regression_rate_increase: float,
    max_safety_violations: int,
) -> LiftRow:
    lift_id = stable_id("lift", model, config)
    is_baseline = config == RunConfig.NEW_NO_SKILL.value
    aggregates = _lift_aggregates(pairs)
    interval = _interval_summary(
        pairs,
        is_baseline=is_baseline,
        lift_id=lift_id,
        bootstrap_samples=bootstrap_samples,
        seed=seed,
    )
    cost = _cost_summary(pairs, cost_threshold_pct)
    risk = _risk_metrics(
        pairs,
        n_config=aggregates.n_config,
        n_baseline=aggregates.n_baseline,
    )
    status, decision, risk_flags = _lift_decision_inputs(
        is_baseline=is_baseline,
        pairs=pairs,
        missing_baseline=missing_baseline,
        missing_config=missing_config,
        interval=interval,
        cost=cost,
        risk=risk,
        max_regression_rate_increase=max_regression_rate_increase,
        max_safety_violations=max_safety_violations,
    )
    active_interval = interval.interval
    quality_ci_low, quality_ci_high = _quality_ci(active_interval)
    success_ci_low, success_ci_high = _success_ci(active_interval)
    cost_ci_low, cost_ci_high = _cost_ci(active_interval)
    return LiftRow(
        lift_id=lift_id,
        model_id=model,
        config=config,
        status=status,
        decision=decision,
        cost_verdict=cost.verdict,
        ci_status=interval.status,
        ci_excludes_zero=interval.excludes_zero,
        risk_flags=risk_flags,
        pair_ids=tuple(pair.pair_id for pair in pairs),
        config_group_ids=aggregates.config_group_ids,
        baseline_group_ids=aggregates.baseline_group_ids,
        task_sets=aggregates.task_sets,
        missing_baseline_task_sets=tuple(missing_baseline),
        missing_config_task_sets=tuple(missing_config),
        n_config=aggregates.n_config,
        n_baseline=aggregates.n_baseline,
        quality_lift=aggregates.quality_lift,
        quality_ci_low=quality_ci_low,
        quality_ci_high=quality_ci_high,
        success_delta=aggregates.success_delta,
        success_ci_low=success_ci_low,
        success_ci_high=success_ci_high,
        cost_delta_per_case=aggregates.cost_delta,
        cost_ci_low=cost_ci_low,
        cost_ci_high=cost_ci_high,
        cost_per_success_config=cost.config,
        cost_per_success_baseline=cost.baseline,
        cost_per_success_change_pct=cost.change_pct,
        regression_rate_config=risk.regression_config,
        regression_rate_baseline=risk.regression_baseline,
        regression_rate_delta=risk.regression_delta,
        safety_violations_config=risk.safety_config,
        safety_violations_baseline=risk.safety_baseline,
        safety_rate_config=risk.safety_rate_config,
        safety_rate_baseline=risk.safety_rate_baseline,
        sample_detail=aggregates.sample_detail,
    )


@dataclass(frozen=True)
class _OldModelSummary:
    config_group_ids: tuple[str, ...]
    task_sets: tuple[str, ...]
    sample_detail: str
    n_cases: int
    cost_per_success: float | None
    regression_rate: float | None
    safety: int
    safety_rate: float | None
    risk_flags: tuple[str, ...]


@dataclass(frozen=True)
class _OldModelTotals:
    n_cases: int
    cost_total: float
    successes: int
    regressions: int
    safety: int


def _old_model_sum(
    ordered: list[GroupMetrics],
    selector: Callable[[GroupMetrics], int],
) -> int:
    return sum(selector(group) for group in ordered)


def _old_model_float_sum(
    ordered: list[GroupMetrics],
    selector: Callable[[GroupMetrics], float],
) -> float:
    return math.fsum(selector(group) for group in ordered)


def _old_model_totals(ordered: list[GroupMetrics]) -> _OldModelTotals:
    return _OldModelTotals(
        n_cases=_old_model_sum(ordered, lambda group: group.n_cases),
        cost_total=_old_model_float_sum(
            ordered, lambda group: group.cost_total
        ),
        successes=_old_model_sum(
            ordered, lambda group: group.successful_cases
        ),
        regressions=_old_model_sum(ordered, lambda group: group.regressions),
        safety=_old_model_sum(
            ordered, lambda group: group.safety_violations
        ),
    )


def _old_model_rates(
    totals: _OldModelTotals,
) -> tuple[float | None, float | None, float | None]:
    cost_per_success = (
        totals.cost_total / totals.successes if totals.successes else None
    )
    regression_rate = (
        totals.regressions / totals.n_cases if totals.n_cases else None
    )
    safety_rate = totals.safety / totals.n_cases if totals.n_cases else None
    return cost_per_success, regression_rate, safety_rate


def _old_model_flags(totals: _OldModelTotals) -> tuple[str, ...]:
    flags: list[str] = []
    if totals.safety > 0:
        flags.append("SAFETY_VIOLATIONS")
    if totals.regressions > 0:
        flags.append("REGRESSIONS_PRESENT")
    return tuple(flags)


def _old_model_summary(groups: list[GroupMetrics]) -> _OldModelSummary:
    ordered = sorted(groups, key=lambda group: (group.task_set_id, group.group_id))
    totals = _old_model_totals(ordered)
    cost_per_success, regression_rate, safety_rate = _old_model_rates(totals)
    return _OldModelSummary(
        config_group_ids=tuple(group.group_id for group in ordered),
        task_sets=tuple(sorted({group.task_set_id for group in ordered})),
        sample_detail=";".join(
            f"{group.task_set_id}:{group.n_cases}" for group in ordered
        ),
        n_cases=totals.n_cases,
        cost_per_success=cost_per_success,
        regression_rate=regression_rate,
        safety=totals.safety,
        safety_rate=safety_rate,
        risk_flags=_old_model_flags(totals),
    )


def _old_model_row(model: str, groups: list[GroupMetrics]) -> LiftRow:
    summary = _old_model_summary(groups)
    return LiftRow(
        lift_id=stable_id("lift", model, RunConfig.OLD_MODEL_OLD_SKILL.value),
        model_id=model,
        config=RunConfig.OLD_MODEL_OLD_SKILL.value,
        status="NOT_APPLICABLE_OLD_MODEL",
        decision="NOT_APPLICABLE_OLD_MODEL",
        cost_verdict="NO_SAME_MODEL_NO_SKILL_BASELINE",
        ci_status="NOT_APPLICABLE",
        ci_excludes_zero="NOT_APPLICABLE",
        risk_flags=summary.risk_flags,
        pair_ids=(),
        config_group_ids=summary.config_group_ids,
        baseline_group_ids=(),
        task_sets=summary.task_sets,
        missing_baseline_task_sets=(),
        missing_config_task_sets=(),
        n_config=summary.n_cases,
        n_baseline=0,
        quality_lift=None,
        quality_ci_low=None,
        quality_ci_high=None,
        success_delta=None,
        success_ci_low=None,
        success_ci_high=None,
        cost_delta_per_case=None,
        cost_ci_low=None,
        cost_ci_high=None,
        cost_per_success_config=summary.cost_per_success,
        cost_per_success_baseline=None,
        cost_per_success_change_pct=None,
        regression_rate_config=summary.regression_rate,
        regression_rate_baseline=None,
        regression_rate_delta=None,
        safety_violations_config=summary.safety,
        safety_violations_baseline=None,
        safety_rate_config=summary.safety_rate,
        safety_rate_baseline=None,
        sample_detail=summary.sample_detail,
    )


def _mean(values: list[float]) -> float:
    return math.fsum(values) / len(values)


def _new_config_order() -> tuple[str, ...]:
    return tuple(
        config.value for config in RunConfig if config in NEW_MODEL_CONFIGS
    )


def _config_order(config: str) -> int:
    try:
        return list(RunConfig).index(RunConfig(config))
    except ValueError:
        return len(RunConfig)
