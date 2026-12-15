"""Leave-one-task-set-out sensitivity for lift and model-pair conclusions."""

from __future__ import annotations

from skill_lifecycle.analytics.crossmodel import build_model_comparisons
from skill_lifecycle.analytics.lift import build_lift_analysis
from skill_lifecycle.analytics.models import (
    GroupMetrics,
    LiftRow,
    ModelComparisonRow,
    SensitivityRow,
    SensitivitySummary,
)

_NOT_APPLICABLE = "NOT_APPLICABLE_FEWER_THAN_3_TASK_SETS"


def _not_applicable_outputs(
    targets: list[tuple[str, str, str, str, int]],
    *,
    task_set_count: int,
) -> tuple[list[SensitivityRow], list[SensitivitySummary]]:
    rows: list[SensitivityRow] = []
    summaries: list[SensitivitySummary] = []
    for analysis_type, target_id, label, conclusion, _count in targets:
        rows.append(
            SensitivityRow(
                analysis_type=analysis_type,
                target_id=target_id,
                label=label,
                omitted_task_set="",
                remaining_task_sets=0,
                status=_NOT_APPLICABLE,
                point_estimate=None,
                ci_low=None,
                ci_high=None,
                significance=_NOT_APPLICABLE,
                decision=_NOT_APPLICABLE,
                conclusion_changed=False,
                detail=f"only {task_set_count} task sets are available",
            )
        )
        summaries.append(
            SensitivitySummary(
                analysis_type=analysis_type,
                target_id=target_id,
                label=label,
                status=_NOT_APPLICABLE,
                full_conclusion=conclusion,
                evaluated_omissions=0,
                changed_omissions=0,
                stable=None,
                changed_task_sets=(),
            )
        )
    return rows, summaries


def _append_small_target_rows(
    rows: list[SensitivityRow],
    full_lifts: tuple[LiftRow, ...],
    full_comparisons: tuple[ModelComparisonRow, ...],
) -> None:
    for full in full_lifts:
        if len(full.task_sets) < 3:
            rows.append(
                _not_applicable_row(
                    "lift", full.lift_id, _lift_label(full), len(full.task_sets)
                )
            )
    for full_comparison in full_comparisons:
        if len(full_comparison.task_sets) < 3:
            rows.append(
                _not_applicable_row(
                    "cross_model",
                    full_comparison.comparison_id,
                    _comparison_label(full_comparison),
                    len(full_comparison.task_sets),
                )
            )


def _lift_omission_row(
    full: LiftRow,
    current: LiftRow | None,
    omitted: str,
) -> SensitivityRow:
    if current is None:
        return _missing_row("lift", full.lift_id, _lift_label(full), omitted)
    changed = (
        current.decision != full.decision
        or current.ci_excludes_zero != full.ci_excludes_zero
    )
    return SensitivityRow(
        analysis_type="lift",
        target_id=full.lift_id,
        label=_lift_label(full),
        omitted_task_set=omitted,
        remaining_task_sets=len(full.task_sets) - 1,
        status=current.status,
        point_estimate=current.quality_lift,
        ci_low=current.quality_ci_low,
        ci_high=current.quality_ci_high,
        significance=current.ci_excludes_zero,
        decision=current.decision,
        conclusion_changed=changed,
        detail=(
            f"decision {full.decision} -> {current.decision}; "
            f"quality CI class {full.ci_excludes_zero} -> "
            f"{current.ci_excludes_zero}"
        ),
    )


def _comparison_omission_row(
    full: ModelComparisonRow,
    current: ModelComparisonRow | None,
    omitted: str,
) -> SensitivityRow:
    if current is None:
        return _missing_row(
            "cross_model",
            full.comparison_id,
            _comparison_label(full),
            omitted,
        )
    full_signature = _comparison_signature(full)
    current_signature = _comparison_signature(current)
    return SensitivityRow(
        analysis_type="cross_model",
        target_id=full.comparison_id,
        label=_comparison_label(full),
        omitted_task_set=omitted,
        remaining_task_sets=len(full.task_sets) - 1,
        status=current.status,
        point_estimate=current.quality_delta,
        ci_low=current.quality_ci_low,
        ci_high=current.quality_ci_high,
        significance=current.quality_significance,
        decision=current_signature,
        conclusion_changed=full_signature != current_signature,
        detail=f"significance {full_signature} -> {current_signature}",
    )


def _lift_omission_rows(
    full_lifts: tuple[LiftRow, ...],
    lifts_by_id: dict[str, LiftRow],
    omitted: str,
) -> list[SensitivityRow]:
    rows: list[SensitivityRow] = []
    for full in full_lifts:
        if len(full.task_sets) < 3 or omitted not in full.task_sets:
            continue
        rows.append(
            _lift_omission_row(full, lifts_by_id.get(full.lift_id), omitted)
        )
    return rows


def _comparison_omission_rows(
    full_comparisons: tuple[ModelComparisonRow, ...],
    comparisons_by_id: dict[str, ModelComparisonRow],
    omitted: str,
) -> list[SensitivityRow]:
    rows: list[SensitivityRow] = []
    for full_comparison in full_comparisons:
        if (
            len(full_comparison.task_sets) < 3
            or omitted not in full_comparison.task_sets
        ):
            continue
        rows.append(
            _comparison_omission_row(
                full_comparison,
                comparisons_by_id.get(full_comparison.comparison_id),
                omitted,
            )
        )
    return rows


def _omission_rows(
    groups: tuple[GroupMetrics, ...],
    omitted: str,
    *,
    full_lifts: tuple[LiftRow, ...],
    full_comparisons: tuple[ModelComparisonRow, ...],
    bootstrap_samples: int,
    seed: int,
    cost_threshold_pct: float,
) -> list[SensitivityRow]:
    filtered = tuple(group for group in groups if group.task_set_id != omitted)
    _pairs, lifts = build_lift_analysis(
        filtered,
        bootstrap_samples=bootstrap_samples,
        seed=seed,
        cost_threshold_pct=cost_threshold_pct,
    )
    _model_pairs, comparisons = build_model_comparisons(
        filtered,
        bootstrap_samples=bootstrap_samples,
        seed=seed,
    )
    lifts_by_id = {lift.lift_id: lift for lift in lifts}
    comparisons_by_id = {item.comparison_id: item for item in comparisons}
    rows = _lift_omission_rows(full_lifts, lifts_by_id, omitted)
    rows.extend(
        _comparison_omission_rows(
            full_comparisons, comparisons_by_id, omitted
        )
    )
    return rows


def build_sensitivity(
    groups: tuple[GroupMetrics, ...],
    *,
    full_lifts: tuple[LiftRow, ...],
    full_comparisons: tuple[ModelComparisonRow, ...],
    bootstrap_samples: int,
    seed: int,
    cost_threshold_pct: float,
) -> tuple[tuple[SensitivityRow, ...], tuple[SensitivitySummary, ...], str]:
    task_sets = sorted({group.task_set_id for group in groups})
    targets = _targets(full_lifts, full_comparisons)
    if len(task_sets) < 3:
        na_rows, na_summaries = _not_applicable_outputs(
            targets,
            task_set_count=len(task_sets),
        )
        return tuple(na_rows), tuple(na_summaries), _NOT_APPLICABLE

    rows: list[SensitivityRow] = []
    _append_small_target_rows(rows, full_lifts, full_comparisons)
    for omitted in task_sets:
        rows.extend(
            _omission_rows(
                groups,
                omitted,
                full_lifts=full_lifts,
                full_comparisons=full_comparisons,
                bootstrap_samples=bootstrap_samples,
                seed=seed,
                cost_threshold_pct=cost_threshold_pct,
            )
        )

    summaries = _summaries(full_lifts, full_comparisons, rows)
    rows.sort(
        key=lambda row: (
            row.analysis_type,
            row.target_id,
            row.omitted_task_set,
        )
    )
    summaries.sort(key=lambda item: (item.analysis_type, item.target_id))
    return tuple(rows), tuple(summaries), "COMPUTED"


def _targets(
    lifts: tuple[LiftRow, ...],
    comparisons: tuple[ModelComparisonRow, ...],
) -> list[tuple[str, str, str, str, int]]:
    targets = [
        (
            "lift",
            lift.lift_id,
            _lift_label(lift),
            lift.decision,
            len(lift.task_sets),
        )
        for lift in lifts
    ]
    targets.extend(
        (
            "cross_model",
            item.comparison_id,
            _comparison_label(item),
            _comparison_signature(item),
            len(item.task_sets),
        )
        for item in comparisons
    )
    return targets


def _target_labels(
    lifts: tuple[LiftRow, ...],
    comparisons: tuple[ModelComparisonRow, ...],
) -> tuple[dict[tuple[str, str], str], dict[tuple[str, str], str]]:
    conclusions = {("lift", lift.lift_id): lift.decision for lift in lifts}
    conclusions.update(
        {
            ("cross_model", item.comparison_id): _comparison_signature(item)
            for item in comparisons
        }
    )
    labels = {("lift", lift.lift_id): _lift_label(lift) for lift in lifts}
    labels.update(
        {
            ("cross_model", item.comparison_id): _comparison_label(item)
            for item in comparisons
        }
    )
    return conclusions, labels


def _all_not_applicable(items: list[SensitivityRow]) -> bool:
    return len(items) == 1 and items[0].status == _NOT_APPLICABLE


def _has_target_removed(items: list[SensitivityRow]) -> bool:
    return any(item.status == "TARGET_REMOVED" for item in items)


def _has_conclusion_change(items: list[SensitivityRow]) -> bool:
    return any(item.conclusion_changed for item in items)


def _summary_status(items: list[SensitivityRow]) -> tuple[str, bool | None]:
    if _all_not_applicable(items):
        return _NOT_APPLICABLE, None
    if _has_target_removed(items):
        return "TARGET_REMOVED", False
    return "COMPUTED", not _has_conclusion_change(items)


def _summary_for_group(
    key: tuple[str, str],
    items: list[SensitivityRow],
    *,
    labels: dict[tuple[str, str], str],
    conclusions: dict[tuple[str, str], str],
) -> SensitivitySummary:
    changed = [item for item in items if item.conclusion_changed]
    evaluated = [
        item
        for item in items
        if item.omitted_task_set and item.status != _NOT_APPLICABLE
    ]
    status, stable = _summary_status(items)
    return SensitivitySummary(
        analysis_type=key[0],
        target_id=key[1],
        label=labels[key],
        status=status,
        full_conclusion=conclusions[key],
        evaluated_omissions=len(evaluated),
        changed_omissions=len(changed),
        stable=stable,
        changed_task_sets=tuple(item.omitted_task_set for item in changed),
    )


def _uncovered_summaries(
    covered: set[tuple[str, str]],
    lifts: tuple[LiftRow, ...],
    comparisons: tuple[ModelComparisonRow, ...],
) -> list[SensitivitySummary]:
    summaries: list[SensitivitySummary] = []
    for analysis_type, target_id, label, conclusion, count in _targets(
        lifts, comparisons
    ):
        if (analysis_type, target_id) in covered or count >= 3:
            continue
        summaries.append(
            SensitivitySummary(
                analysis_type=analysis_type,
                target_id=target_id,
                label=label,
                status=_NOT_APPLICABLE,
                full_conclusion=conclusion,
                evaluated_omissions=0,
                changed_omissions=0,
                stable=None,
                changed_task_sets=(),
            )
        )
    return summaries


def _summaries(
    lifts: tuple[LiftRow, ...],
    comparisons: tuple[ModelComparisonRow, ...],
    rows: list[SensitivityRow],
) -> list[SensitivitySummary]:
    conclusions, labels = _target_labels(lifts, comparisons)
    grouped: dict[tuple[str, str], list[SensitivityRow]] = {}
    for row in rows:
        grouped.setdefault((row.analysis_type, row.target_id), []).append(row)
    summaries = [
        _summary_for_group(
            key,
            items,
            labels=labels,
            conclusions=conclusions,
        )
        for key, items in grouped.items()
    ]
    # Targets with fewer than three task sets have no per-omission rows yet.
    summaries.extend(_uncovered_summaries(set(grouped), lifts, comparisons))
    return summaries


def _not_applicable_row(
    analysis_type: str, target_id: str, label: str, task_set_count: int
) -> SensitivityRow:
    return SensitivityRow(
        analysis_type=analysis_type,
        target_id=target_id,
        label=label,
        omitted_task_set="",
        remaining_task_sets=0,
        status=_NOT_APPLICABLE,
        point_estimate=None,
        ci_low=None,
        ci_high=None,
        significance=_NOT_APPLICABLE,
        decision=_NOT_APPLICABLE,
        conclusion_changed=False,
        detail=f"only {task_set_count} paired task sets are available",
    )


def _missing_row(
    analysis_type: str, target_id: str, label: str, omitted: str
) -> SensitivityRow:
    return SensitivityRow(
        analysis_type=analysis_type,
        target_id=target_id,
        label=label,
        omitted_task_set=omitted,
        remaining_task_sets=0,
        status="TARGET_REMOVED",
        point_estimate=None,
        ci_low=None,
        ci_high=None,
        significance="NOT_COMPUTABLE",
        decision="TARGET_REMOVED",
        conclusion_changed=True,
        detail="target disappeared after omitting the task set",
    )


def _lift_label(lift: LiftRow) -> str:
    return f"{lift.model_id}/{lift.config}"


def _comparison_label(row: ModelComparisonRow) -> str:
    return f"{row.config}: {row.model_a} vs {row.model_b}"


def _comparison_signature(row: ModelComparisonRow) -> str:
    return (
        f"quality={row.quality_significance};"
        f"cost={row.cost_significance};p95={row.p95_significance}"
    )
