"""Replay aggregation over per-case harness outcomes."""

from __future__ import annotations

from pathlib import Path

import pytest

from skill_lifecycle.execution.models import (
    HarnessOutcome,
    HarnessRequest,
    TaskCase,
    TaskSet,
)
from skill_lifecycle.execution.replay import aggregate, replay
from skill_lifecycle.storage.traces import DirectoryTraceStore


class FakeHarness:
    harness_id = "fake"

    def __init__(self, outcomes: list[HarnessOutcome]) -> None:
        self._outcomes = list(outcomes)
        self.requests: list[HarnessRequest] = []

    def run(self, request: HarnessRequest) -> HarnessOutcome:
        self.requests.append(request)
        return self._outcomes.pop(0)


def _outcome(
    quality: float,
    *,
    success: bool,
    latency_ms: int,
    cost: float = 0.1,
    tools: int = 1,
    human: int = 0,
    regression: bool = False,
    safety: bool = False,
    trace: str | None = None,
    trace_payload: dict[str, object] | None = None,
) -> HarnessOutcome:
    return HarnessOutcome(
        success=success,
        quality=quality,
        cost_usd=cost,
        latency_ms=latency_ms,
        tool_calls=tools,
        human_interventions=human,
        regression=regression,
        safety_violation=safety,
        trace_ref=trace,
        trace_payload=trace_payload,
    )


def _task_set() -> TaskSet:
    return TaskSet(
        task_set_id="medical-qa-v3",
        evaluator_id="grader-v1",
        cases=(
            TaskCase(id="c1", prompt="First.", metadata={"split": "dev"}),
            TaskCase(id="c2", prompt="Second."),
            TaskCase(id="c3", prompt="Third."),
            TaskCase(id="c4", prompt="Fourth."),
        ),
    )


def test_aggregate_computes_documented_metrics() -> None:
    metrics = aggregate(
        [
            _outcome(0.5, success=False, latency_ms=100, tools=1, human=1),
            _outcome(0.6, success=True, latency_ms=200, tools=2),
            _outcome(0.7, success=True, latency_ms=300, tools=3, regression=True),
            _outcome(
                0.8, success=True, latency_ms=400, tools=4, safety=True
            ),
        ]
    )

    assert metrics.quality == pytest.approx(0.65)
    assert metrics.success_rate == pytest.approx(0.75)
    assert metrics.cost_usd == pytest.approx(0.4)
    assert metrics.latency_p50_ms == 200
    assert metrics.latency_p95_ms == 400
    assert metrics.tool_calls == 10
    assert metrics.human_interventions == 1
    assert metrics.regressions == 1
    assert metrics.safety_violations == 1


def test_replay_passes_task_context_and_collects_traces() -> None:
    harness = FakeHarness(
        [
            _outcome(0.9, success=True, latency_ms=10, trace="trace/c1"),
            _outcome(0.7, success=True, latency_ms=20, trace=None),
            _outcome(0.8, success=True, latency_ms=30, trace="trace/c3"),
            _outcome(0.6, success=True, latency_ms=40),
        ]
    )

    result = replay(
        harness,
        _task_set(),
        model_id="claude-next",
        instructions="Core rules.",
        workdir="/tmp/work",
    )

    assert result.trace_refs == ("trace/c1", "trace/c3")
    assert result.metrics.quality == pytest.approx(0.75)
    first = harness.requests[0]
    assert first.model_id == "claude-next"
    assert first.instructions == "Core rules."
    assert first.workdir == "/tmp/work"
    assert first.task_set_id == "medical-qa-v3"
    assert first.task_id == "c1"
    assert first.prompt == "First."
    assert first.metadata == {"split": "dev"}


def test_empty_run_is_rejected() -> None:
    with pytest.raises(ValueError, match="empty run"):
        aggregate([])


def test_replay_persists_trace_payloads_when_store_is_configured(
    tmp_path: Path,
) -> None:
    store = DirectoryTraceStore(tmp_path / "traces")
    harness = FakeHarness(
        [
            _outcome(
                0.9,
                success=True,
                latency_ms=10,
                trace="trace/c1",
                trace_payload={"case": "c1"},
            ),
            _outcome(0.7, success=True, latency_ms=20),
            _outcome(0.8, success=True, latency_ms=30, trace="trace/c3"),
            _outcome(0.6, success=True, latency_ms=40),
        ]
    )

    result = replay(
        harness,
        _task_set(),
        model_id="claude-next",
        instructions="Core rules.",
        trace_store=store,
    )

    assert result.trace_refs == ("trace/c1", "trace/c3")
    assert result.persisted_traces == ("trace/c1",)
    assert store.load("trace/c1") == {"case": "c1"}
    assert store.load("trace/c3") is None
