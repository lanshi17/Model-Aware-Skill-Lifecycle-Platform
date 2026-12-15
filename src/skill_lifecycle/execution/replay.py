"""Replay a task set through a harness and aggregate run metrics."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from math import ceil

from skill_lifecycle.domain.evaluation import RunMetrics
from skill_lifecycle.execution.harness import Harness
from skill_lifecycle.execution.models import HarnessOutcome, HarnessRequest, TaskSet
from skill_lifecycle.ports import TraceStore


@dataclass(frozen=True)
class CaseOutcome:
    """The task-set case id paired with its harness outcome."""

    case_id: str
    outcome: HarnessOutcome


@dataclass(frozen=True)
class ReplayResult:
    """Aggregated metrics, trace references, and ordered per-case outcomes."""

    metrics: RunMetrics
    trace_refs: tuple[str, ...]
    cases: tuple[CaseOutcome, ...] = ()
    persisted_traces: tuple[str, ...] = ()


def replay(
    harness: Harness,
    task_set: TaskSet,
    *,
    model_id: str,
    instructions: str | None,
    workdir: str | None = None,
    trace_store: TraceStore | None = None,
) -> ReplayResult:
    """Run every case once and aggregate; a harness error aborts the replay."""
    outcomes: list[HarnessOutcome] = []
    case_outcomes: list[CaseOutcome] = []
    traces: list[str] = []
    persisted: list[str] = []
    for case in task_set.cases:
        request = HarnessRequest(
            task_set_id=task_set.task_set_id,
            task_id=case.id,
            prompt=case.prompt,
            model_id=model_id,
            instructions=instructions,
            workdir=workdir,
            metadata=case.metadata,
        )
        outcome = harness.run(request)
        outcomes.append(outcome)
        case_outcomes.append(CaseOutcome(case_id=case.id, outcome=outcome))
        if outcome.trace_ref is not None:
            traces.append(outcome.trace_ref)
            if trace_store is not None and outcome.trace_payload is not None:
                trace_store.save(outcome.trace_ref, outcome.trace_payload)
                persisted.append(outcome.trace_ref)
    return ReplayResult(
        metrics=aggregate(outcomes),
        trace_refs=tuple(traces),
        cases=tuple(case_outcomes),
        persisted_traces=tuple(persisted),
    )


@dataclass(frozen=True)
class _OutcomeSums:
    quality: float
    success_rate: float
    cost_usd: float
    latency_p50_ms: int
    latency_p95_ms: int
    tool_calls: int
    human_interventions: int
    regressions: int
    safety_violations: int


def _outcome_flag_count(
    outcomes: list[HarnessOutcome],
    predicate: Callable[[HarnessOutcome], bool],
) -> int:
    return sum(1 for outcome in outcomes if predicate(outcome))


def _outcome_float_sum(
    outcomes: list[HarnessOutcome], selector: Callable[[HarnessOutcome], float]
) -> float:
    return sum(selector(outcome) for outcome in outcomes)


def _outcome_int_sum(
    outcomes: list[HarnessOutcome], selector: Callable[[HarnessOutcome], int]
) -> int:
    return sum(selector(outcome) for outcome in outcomes)


def _sorted_latencies(outcomes: list[HarnessOutcome]) -> list[int]:
    return sorted(outcome.latency_ms for outcome in outcomes)


def _outcome_sums(outcomes: list[HarnessOutcome]) -> _OutcomeSums:
    count = len(outcomes)
    latencies = _sorted_latencies(outcomes)
    return _OutcomeSums(
        quality=_outcome_float_sum(
            outcomes, lambda outcome: outcome.quality
        )
        / count,
        success_rate=_outcome_flag_count(
            outcomes, lambda outcome: outcome.success
        )
        / count,
        cost_usd=_outcome_float_sum(
            outcomes, lambda outcome: outcome.cost_usd
        ),
        latency_p50_ms=nearest_rank_percentile(latencies, 0.50),
        latency_p95_ms=nearest_rank_percentile(latencies, 0.95),
        tool_calls=_outcome_int_sum(
            outcomes, lambda outcome: outcome.tool_calls
        ),
        human_interventions=_outcome_int_sum(
            outcomes, lambda outcome: outcome.human_interventions
        ),
        regressions=_outcome_flag_count(
            outcomes, lambda outcome: outcome.regression
        ),
        safety_violations=_outcome_flag_count(
            outcomes, lambda outcome: outcome.safety_violation
        ),
    )


def aggregate(outcomes: list[HarnessOutcome]) -> RunMetrics:
    """Combine per-case outcomes into the documented run metrics."""
    if not outcomes:
        raise ValueError("cannot aggregate an empty run")
    sums = _outcome_sums(outcomes)
    return RunMetrics(
        quality=sums.quality,
        success_rate=sums.success_rate,
        cost_usd=sums.cost_usd,
        latency_p50_ms=sums.latency_p50_ms,
        latency_p95_ms=sums.latency_p95_ms,
        tool_calls=sums.tool_calls,
        human_interventions=sums.human_interventions,
        regressions=sums.regressions,
        safety_violations=sums.safety_violations,
    )


def nearest_rank_percentile(sorted_values: list[int], quantile: float) -> int:
    """Return the nearest-rank value used by the existing replay aggregator."""
    if not sorted_values:
        raise ValueError("cannot compute a percentile of an empty sequence")
    index = max(0, min(len(sorted_values) - 1, ceil(quantile * len(sorted_values)) - 1))
    return sorted_values[index]


def _percentile(sorted_values: list[int], quantile: float) -> int:
    """Backward-compatible private alias for the former helper."""
    return nearest_rank_percentile(sorted_values, quantile)
