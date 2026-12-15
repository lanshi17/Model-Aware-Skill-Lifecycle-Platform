"""Skill lift, cost-per-success, risk flags, and upgrade decisions."""

from __future__ import annotations

import math
from collections import defaultdict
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
    grouped: dict[tuple[str, str, str], list[GroupMetrics]] = defaultdict(list)
    for group in groups:
        grouped[(group.model_id, group.task_set_id, group.config)].append(group)

    models = sorted(
        {
            group.model_id
            for group in groups
            if group.config in NEW_MODEL_CONFIGS
        }
    )
    all_pairs: list[ClusterPair] = []
    lifts: list[LiftRow] = []

    for model in models:
        model_scopes = {
            task_set
            for (candidate_model, task_set, config) in grouped
            if candidate_model == model and config in NEW_MODEL_CONFIGS
        }
        for config in _new_config_order():
            scopes = sorted(
                task_set
                for (candidate_model, task_set, candidate_config) in grouped
                if candidate_model == model and candidate_config == config
            )
            if not scopes:
                continue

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

            pairs = _merge_pairs_per_task_set(scope_pairs)
            all_pairs.extend(pairs)
            missing_config = sorted(
                task_set
                for task_set in sorted(model_scopes)
                if task_set not in {pair.task_set_id for pair in pairs}
                and task_set not in missing_baseline
            )
            lifts.append(
                _make_lift_row(
                    model=model,
                    config=config,
                    pairs=pairs,
                    missing_baseline=sorted(missing_baseline),
                    missing_config=missing_config,
                    bootstrap_samples=bootstrap_samples,
                    seed=seed,
                    cost_threshold_pct=cost_threshold_pct,
                    max_regression_rate_increase=max_regression_rate_increase,
                    max_safety_violations=max_safety_violations,
                )
            )

        old_groups = [
            group
            for group in groups
            if group.model_id == model
            and group.config == RunConfig.OLD_MODEL_OLD_SKILL.value
        ]
        if old_groups:
            lifts.append(_old_model_row(model, old_groups))

    # Models that only appear in the old configuration are not in ``models``.
    handled_old = {
        (lift.model_id, lift.config)
        for lift in lifts
        if lift.config == RunConfig.OLD_MODEL_OLD_SKILL.value
    }
    for group in groups:
        if group.config != RunConfig.OLD_MODEL_OLD_SKILL.value:
            continue
        if (group.model_id, group.config) in handled_old:
            continue
        old_groups = [
            item
            for item in groups
            if item.model_id == group.model_id
            and item.config == RunConfig.OLD_MODEL_OLD_SKILL.value
        ]
        lifts.append(_old_model_row(group.model_id, old_groups))
        handled_old.add((group.model_id, group.config))

    all_pairs.sort(
        key=lambda pair: (
            pair.model_id,
            _config_order(pair.config),
            pair.task_set_id,
            pair.evaluator_id,
        )
    )
    lifts.sort(
        key=lambda lift: (
            lift.model_id,
            _config_order(lift.config),
            lift.lift_id,
        )
    )
    return tuple(all_pairs), tuple(lifts)


def _combine(groups: list[GroupMetrics]) -> _Arm:
    ordered = sorted(groups, key=lambda group: group.group_id)
    n_cases = sum(group.n_cases for group in ordered)
    if n_cases == 0:  # pragma: no cover - groups are never empty
        raise ValueError("cannot combine empty groups")
    cost_total = math.fsum(group.cost_total for group in ordered)
    return _Arm(
        group_ids=tuple(group.group_id for group in ordered),
        evaluator_id=";".join(
            sorted({group.evaluator_id for group in ordered if group.evaluator_id})
        ),
        n_cases=n_cases,
        successful_cases=sum(group.successful_cases for group in ordered),
        quality_mean=math.fsum(
            group.quality_mean * group.n_cases for group in ordered
        )
        / n_cases,
        success_rate=sum(group.successful_cases for group in ordered) / n_cases,
        cost_total=cost_total,
        cost_per_case=cost_total / n_cases,
        regressions=sum(group.regressions for group in ordered),
        safety_violations=sum(group.safety_violations for group in ordered),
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
        first = scoped[0]
        n_config = sum(pair.n_config for pair in scoped)
        n_baseline = sum(pair.n_baseline for pair in scoped)
        cost_config = math.fsum(pair.cost_total_config for pair in scoped)
        cost_baseline = math.fsum(pair.cost_total_baseline for pair in scoped)
        successful_config = sum(pair.successful_config for pair in scoped)
        successful_baseline = sum(pair.successful_baseline for pair in scoped)
        quality_config = math.fsum(
            pair.quality_config * pair.n_config for pair in scoped
        ) / n_config
        quality_baseline = math.fsum(
            pair.quality_baseline * pair.n_baseline for pair in scoped
        ) / n_baseline
        config_groups = tuple(
            sorted({group for pair in scoped for group in pair.config_group_ids})
        )
        baseline_groups = tuple(
            sorted({group for pair in scoped for group in pair.baseline_group_ids})
        )
        pair_id = stable_id(
            "pair", task_set, first.model_id, first.config, config_groups, baseline_groups
        )
        merged.append(
            ClusterPair(
                pair_id=pair_id,
                task_set_id=task_set,
                evaluator_id=";".join(sorted({pair.evaluator_id for pair in scoped})),
                model_id=first.model_id,
                config=first.config,
                config_group_ids=config_groups,
                baseline_group_ids=baseline_groups,
                n_config=n_config,
                n_baseline=n_baseline,
                successful_config=successful_config,
                successful_baseline=successful_baseline,
                quality_config=quality_config,
                quality_baseline=quality_baseline,
                quality_lift=quality_config - quality_baseline,
                success_rate_config=successful_config / n_config,
                success_rate_baseline=successful_baseline / n_baseline,
                success_delta=(
                    successful_config / n_config
                    - successful_baseline / n_baseline
                ),
                cost_per_case_config=cost_config / n_config,
                cost_per_case_baseline=cost_baseline / n_baseline,
                cost_per_case_delta=cost_config / n_config - cost_baseline / n_baseline,
                cost_total_config=cost_config,
                cost_total_baseline=cost_baseline,
                regressions_config=sum(p.regressions_config for p in scoped),
                regressions_baseline=sum(p.regressions_baseline for p in scoped),
                safety_config=sum(p.safety_config for p in scoped),
                safety_baseline=sum(p.safety_baseline for p in scoped),
            )
        )
    return merged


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
    if pairs:
        quality_lift = _mean([pair.quality_lift for pair in pairs])
        success_delta = _mean([pair.success_delta for pair in pairs])
        cost_delta = _mean([pair.cost_per_case_delta for pair in pairs])
    else:
        quality_lift = None
        success_delta = None
        cost_delta = None

    interval: BootstrapInterval | None = None
    if len(pairs) >= 2 and not is_baseline:
        interval = bootstrap_paired_differences(
            quality=[pair.quality_lift for pair in pairs],
            success=[pair.success_delta for pair in pairs],
            cost_per_case=[pair.cost_per_case_delta for pair in pairs],
            samples=bootstrap_samples,
            seed=seed,
            key=lift_id,
        )
    elif len(pairs) >= 2 and is_baseline:
        interval = BootstrapInterval(0.0, 0.0, 0.0, 0.0, 0.0, 0.0)

    if not pairs:
        ci_status = "NOT_COMPUTABLE_NO_PAIRED_TASK_SETS"
        ci_excludes_zero = "NOT_COMPUTABLE"
    elif interval is None:
        ci_status = "NOT_COMPUTABLE_FEWER_THAN_2_TASK_SETS"
        ci_excludes_zero = "NOT_COMPUTABLE"
    else:
        ci_status = "COMPUTED"
        if interval.quality_low > 0:
            ci_excludes_zero = "YES_ABOVE"
        elif interval.quality_high < 0:
            ci_excludes_zero = "YES_BELOW"
        else:
            ci_excludes_zero = "NO_CROSSES_ZERO"

    n_config = sum(pair.n_config for pair in pairs)
    n_baseline = sum(pair.n_baseline for pair in pairs)
    cost_config = math.fsum(pair.cost_total_config for pair in pairs)
    cost_baseline = math.fsum(pair.cost_total_baseline for pair in pairs)
    successes_config = sum(pair.successful_config for pair in pairs)
    successes_baseline = sum(pair.successful_baseline for pair in pairs)
    cps_config = cost_config / successes_config if successes_config else None
    cps_baseline = cost_baseline / successes_baseline if successes_baseline else None
    cost_change: float | None = None
    if cps_config is None or cps_baseline is None:
        cost_verdict = "UNKNOWN_ZERO_SUCCESSES"
    elif cps_baseline == 0:
        cost_verdict = "ACCEPTABLE" if cps_config == 0 else "ABOVE_THRESHOLD"
    else:
        cost_change = (cps_config / cps_baseline - 1.0) * 100.0
        cost_verdict = (
            "ACCEPTABLE"
            if cost_change <= cost_threshold_pct
            else "ABOVE_THRESHOLD"
        )

    regression_config = (
        sum(pair.regressions_config for pair in pairs) / n_config
        if n_config
        else None
    )
    regression_baseline = (
        sum(pair.regressions_baseline for pair in pairs) / n_baseline
        if n_baseline
        else None
    )
    regression_delta = (
        regression_config - regression_baseline
        if regression_config is not None and regression_baseline is not None
        else None
    )
    safety_config = sum(pair.safety_config for pair in pairs)
    safety_baseline = sum(pair.safety_baseline for pair in pairs)
    safety_rate_config = safety_config / n_config if n_config else None
    safety_rate_baseline = safety_baseline / n_baseline if n_baseline else None

    risk_flags: list[str] = []
    if safety_config > max_safety_violations:
        risk_flags.append("SAFETY_VIOLATIONS")
    if (
        regression_delta is not None
        and regression_delta > max_regression_rate_increase
    ):
        risk_flags.append("REGRESSION_RATE_INCREASE")
    if cost_verdict == "ABOVE_THRESHOLD":
        risk_flags.append("COST_PER_SUCCESS_ABOVE_THRESHOLD")
    if missing_baseline:
        risk_flags.append("MISSING_BASELINE_TASK_SETS")
    if missing_config:
        risk_flags.append("MISSING_CONFIG_TASK_SETS")
    if pairs and interval is None:
        risk_flags.append("INSUFFICIENT_TASK_SETS")

    if is_baseline:
        status = "BASELINE"
        decision = "BASELINE_NO_LIFT"
    elif not pairs and missing_baseline:
        status = "MISSING_BASELINE"
        decision = "NOT_EVALUABLE_MISSING_BASELINE"
    elif not pairs:
        status = "INCOMPLETE_CONFIG"
        decision = "NOT_EVALUABLE_INCOMPLETE_CONFIG"
    elif missing_baseline or missing_config:
        status = "PARTIAL_TASK_SET_COVERAGE"
    else:
        status = "OK"

    if not is_baseline and pairs:
        if safety_config > max_safety_violations:
            decision = "DO_NOT_PROMOTE_SAFETY_RISK"
        elif interval is not None and interval.quality_high < 0:
            decision = "DO_NOT_PROMOTE_QUALITY_REGRESSION"
        elif interval is None:
            decision = "INCONCLUSIVE_INSUFFICIENT_TASK_SETS"
        elif interval.quality_low > 0:
            if cost_verdict == "UNKNOWN_ZERO_SUCCESSES":
                decision = "REVIEW_POSITIVE_LIFT_COST_UNKNOWN"
            elif (
                cost_verdict == "ABOVE_THRESHOLD"
                or (
                    regression_delta is not None
                    and regression_delta > max_regression_rate_increase
                )
            ):
                decision = "REVIEW_POSITIVE_LIFT_WITH_RISK"
            else:
                decision = "PROMOTE_CANDIDATE"
        else:
            decision = "INCONCLUSIVE_CI_CROSSES_ZERO"

    sample_detail = ";".join(
        f"{pair.task_set_id}:{pair.n_config}/{pair.n_baseline}"
        for pair in pairs
    )
    return LiftRow(
        lift_id=lift_id,
        model_id=model,
        config=config,
        status=status,
        decision=decision,
        cost_verdict=cost_verdict,
        ci_status=ci_status,
        ci_excludes_zero=ci_excludes_zero,
        risk_flags=tuple(sorted(risk_flags)),
        pair_ids=tuple(pair.pair_id for pair in pairs),
        config_group_ids=tuple(
            sorted({group for pair in pairs for group in pair.config_group_ids})
        ),
        baseline_group_ids=tuple(
            sorted({group for pair in pairs for group in pair.baseline_group_ids})
        ),
        task_sets=tuple(pair.task_set_id for pair in pairs),
        missing_baseline_task_sets=tuple(missing_baseline),
        missing_config_task_sets=tuple(missing_config),
        n_config=n_config,
        n_baseline=n_baseline,
        quality_lift=quality_lift,
        quality_ci_low=interval.quality_low if interval else None,
        quality_ci_high=interval.quality_high if interval else None,
        success_delta=success_delta,
        success_ci_low=interval.success_low if interval else None,
        success_ci_high=interval.success_high if interval else None,
        cost_delta_per_case=cost_delta,
        cost_ci_low=interval.cost_low if interval else None,
        cost_ci_high=interval.cost_high if interval else None,
        cost_per_success_config=cps_config,
        cost_per_success_baseline=cps_baseline,
        cost_per_success_change_pct=cost_change,
        regression_rate_config=regression_config,
        regression_rate_baseline=regression_baseline,
        regression_rate_delta=regression_delta,
        safety_violations_config=safety_config,
        safety_violations_baseline=safety_baseline,
        safety_rate_config=safety_rate_config,
        safety_rate_baseline=safety_rate_baseline,
        sample_detail=sample_detail,
    )


def _old_model_row(model: str, groups: list[GroupMetrics]) -> LiftRow:
    ordered = sorted(groups, key=lambda group: (group.task_set_id, group.group_id))
    n_cases = sum(group.n_cases for group in ordered)
    cost_total = math.fsum(group.cost_total for group in ordered)
    successes = sum(group.successful_cases for group in ordered)
    regressions = sum(group.regressions for group in ordered)
    safety = sum(group.safety_violations for group in ordered)
    return LiftRow(
        lift_id=stable_id("lift", model, RunConfig.OLD_MODEL_OLD_SKILL.value),
        model_id=model,
        config=RunConfig.OLD_MODEL_OLD_SKILL.value,
        status="NOT_APPLICABLE_OLD_MODEL",
        decision="NOT_APPLICABLE_OLD_MODEL",
        cost_verdict="NO_SAME_MODEL_NO_SKILL_BASELINE",
        ci_status="NOT_APPLICABLE",
        ci_excludes_zero="NOT_APPLICABLE",
        risk_flags=tuple(
            flag
            for flag, present in (
                ("SAFETY_VIOLATIONS", safety > 0),
                ("REGRESSIONS_PRESENT", regressions > 0),
            )
            if present
        ),
        pair_ids=(),
        config_group_ids=tuple(group.group_id for group in ordered),
        baseline_group_ids=(),
        task_sets=tuple(sorted({group.task_set_id for group in ordered})),
        missing_baseline_task_sets=(),
        missing_config_task_sets=(),
        n_config=n_cases,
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
        cost_per_success_config=cost_total / successes if successes else None,
        cost_per_success_baseline=None,
        cost_per_success_change_pct=None,
        regression_rate_config=regressions / n_cases if n_cases else None,
        regression_rate_baseline=None,
        regression_rate_delta=None,
        safety_violations_config=safety,
        safety_violations_baseline=None,
        safety_rate_config=safety / n_cases if n_cases else None,
        safety_rate_baseline=None,
        sample_detail=";".join(
            f"{group.task_set_id}:{group.n_cases}" for group in ordered
        ),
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
