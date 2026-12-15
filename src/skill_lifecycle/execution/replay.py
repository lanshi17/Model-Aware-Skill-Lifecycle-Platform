"""Replay a task set through a harness and aggregate run metrics."""

from __future__ import annotations

from dataclasses import dataclass
from math import ceil

from skill_lifecycle.domain.evaluation import RunMetrics
from skill_lifecycle.execution.harness import Harness
from skill_lifecycle.execution.models import HarnessOutcome, HarnessRequest, TaskSet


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


def replay(
    harness: Harness,
    task_set: TaskSet,
    *,
    model_id: str,
    instructions: str | None,
    workdir: str | None = None,
) -> ReplayResult:
    """Run every case once and aggregate; a harness error aborts the replay."""
    outcomes: list[HarnessOutcome] = []
    case_outcomes: list[CaseOutcome] = []
    traces: list[str] = []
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
    return ReplayResult(
        metrics=aggregate(outcomes),
        trace_refs=tuple(traces),
        cases=tuple(case_outcomes),
    )


def aggregate(outcomes: list[HarnessOutcome]) -> RunMetrics:
    """Combine per-case outcomes into the documented run metrics."""
    count = len(outcomes)
    if count == 0:
        raise ValueError("cannot aggregate an empty run")
    latencies = sorted(outcome.latency_ms for outcome in outcomes)
    return RunMetrics(
        quality=sum(outcome.quality for outcome in outcomes) / count,
        success_rate=sum(1 for outcome in outcomes if outcome.success) / count,
        cost_usd=sum(outcome.cost_usd for outcome in outcomes),
        latency_p50_ms=nearest_rank_percentile(latencies, 0.50),
        latency_p95_ms=nearest_rank_percentile(latencies, 0.95),
        tool_calls=sum(outcome.tool_calls for outcome in outcomes),
        human_interventions=sum(
            outcome.human_interventions for outcome in outcomes
        ),
        regressions=sum(1 for outcome in outcomes if outcome.regression),
        safety_violations=sum(
            1 for outcome in outcomes if outcome.safety_violation
        ),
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
