"""Six-configuration upgrade comparisons."""

from __future__ import annotations

from pathlib import Path

import pytest

from skill_lifecycle.domain.errors import AdapterNotAvailableError
from skill_lifecycle.domain.evaluation import RunConfig
from skill_lifecycle.domain.model import ModelProfile
from skill_lifecycle.domain.skill import ModelAdapter, SkillCore, SkillDefinition
from skill_lifecycle.domain.types import SemVer
from skill_lifecycle.domain.workflow import WorkflowDefinition, WorkflowStep
from skill_lifecycle.execution.harness import Harness
from skill_lifecycle.execution.models import (
    HarnessOutcome,
    HarnessRequest,
    TaskCase,
    TaskSet,
)
from skill_lifecycle.execution.upgrade import (
    ExecutionError,
    UpgradePlan,
    UpgradeRunner,
)
from skill_lifecycle.storage.traces import DirectoryTraceStore


class FakeHarness:
    harness_id = "fake"

    def __init__(self) -> None:
        self.requests: list[HarnessRequest] = []

    def run(self, request: HarnessRequest) -> HarnessOutcome:
        self.requests.append(request)
        instructions = request.instructions or ""
        quality = 0.5
        if instructions == "LEGACY RULES.":
            quality = 0.6
        elif instructions == "Core rules.":
            quality = 0.7
        elif "Adapter rules." in instructions:
            quality = 0.9
        elif "Grade evidence." in instructions:
            quality = 0.8
        return HarnessOutcome(
            success=quality >= 0.6,
            quality=quality,
            cost_usd=0.01,
            latency_ms=10,
            tool_calls=1,
            human_interventions=0,
            trace_ref=f"trace/{request.model_id}/{request.task_id}",
            trace_payload={"model": request.model_id, "task": request.task_id},
        )


def _model(model_id: str, adapter_key: str | None = None) -> ModelProfile:
    return ModelProfile(
        model_id=model_id,
        provider="test",
        display_name=model_id,
        context_window=1_000,
        max_output_tokens=100,
        adapter_key=adapter_key,
    )


def _skill(adapters: tuple[str, ...] = ("claude-next",)) -> SkillDefinition:
    return SkillDefinition(
        name="medical-literature",
        core=SkillCore(instructions="Core rules."),
        adapters={
            key: ModelAdapter(adapter_key=key, instructions="Adapter rules.")
            for key in adapters
        },
    )


def _task_set() -> TaskSet:
    return TaskSet(
        task_set_id="medical-qa-v3",
        evaluator_id="grader-v1",
        cases=(TaskCase(id="c1", prompt="First."), TaskCase(id="c2", prompt="Second.")),
    )


def _plan(
    *,
    skill: SkillDefinition | None = None,
    workflow: WorkflowDefinition | None = None,
    workflow_version: SemVer | None = "2.0.0",
) -> UpgradePlan:
    return UpgradePlan(
        old_model=_model("claude-prev"),
        new_model=_model("claude-next", adapter_key="claude-next"),
        legacy_instructions="LEGACY RULES.",
        skill=skill if skill is not None else _skill(),
        skill_version="1.2.0",
        task_set=_task_set(),
        artifact_prefix="traces/upgrade",
        workflow=workflow
        if workflow is not None
        else WorkflowDefinition(
            name="review-pipeline",
            steps=(WorkflowStep(step_id="grade", prompt="Grade evidence."),),
        ),
        workflow_version=workflow_version,
    )


def test_runs_every_configuration_with_documented_versions() -> None:
    harness = FakeHarness()
    result = UpgradeRunner(harness).run(_plan())
    comparison = result.comparison

    assert [run.config for run in comparison.runs] == list(RunConfig)
    old = comparison.run_for(RunConfig.OLD_MODEL_OLD_SKILL)
    assert old.model_id == "claude-prev"
    assert old.asset_version == "1.2.0"
    no_skill = comparison.run_for(RunConfig.NEW_NO_SKILL)
    assert no_skill.asset_version is None
    assert no_skill.workflow_version is None
    core_adapter = comparison.run_for(RunConfig.NEW_CORE_ADAPTER)
    assert core_adapter.asset_version == "1.2.0"
    workflow = comparison.run_for(RunConfig.NEW_OPTIMIZED_WORKFLOW)
    assert workflow.workflow_version == "2.0.0"
    assert workflow.asset_version is None
    assert all(
        run.task_set_id == "medical-qa-v3" and run.evaluator_id == "grader-v1"
        for run in comparison.runs
    )
    assert all(
        run.artifact_ref.startswith("traces/upgrade/") for run in comparison.runs
    )


def test_skill_lift_is_measured_against_no_skill_baseline() -> None:
    comparison = UpgradeRunner(FakeHarness()).run(_plan()).comparison

    assert comparison.skill_lift(RunConfig.NEW_OLD_SKILL) == pytest.approx(0.10)
    assert comparison.skill_lift(RunConfig.NEW_CORE_ONLY) == pytest.approx(0.20)
    assert comparison.skill_lift(RunConfig.NEW_CORE_ADAPTER) == pytest.approx(0.40)
    assert comparison.skill_lift(RunConfig.NEW_OPTIMIZED_WORKFLOW) == pytest.approx(
        0.30
    )


def test_each_configuration_replays_every_case() -> None:
    harness = FakeHarness()
    result = UpgradeRunner(harness).run(_plan())

    assert len(harness.requests) == 6 * 2
    assert len(result.traces[RunConfig.NEW_CORE_ADAPTER]) == 2
    assert all(
        trace.startswith("trace/claude-") for trace in result.traces[RunConfig.OLD_MODEL_OLD_SKILL]
    )


def test_requires_an_optimized_workflow() -> None:
    plan = _plan(workflow_version=None)
    plan = UpgradePlan(
        old_model=plan.old_model,
        new_model=plan.new_model,
        legacy_instructions=plan.legacy_instructions,
        skill=plan.skill,
        skill_version=plan.skill_version,
        task_set=plan.task_set,
        artifact_prefix=plan.artifact_prefix,
    )
    with pytest.raises(ExecutionError, match="require an optimized workflow"):
        UpgradeRunner(FakeHarness()).run(plan)


def test_workflow_and_version_must_be_paired() -> None:
    plan = _plan(workflow_version=None)
    with pytest.raises(ExecutionError, match="provided together"):
        UpgradeRunner(FakeHarness()).run(plan)


def test_identical_models_are_rejected() -> None:
    plan = _plan()
    same = UpgradePlan(
        old_model=plan.new_model,
        new_model=plan.new_model,
        legacy_instructions=plan.legacy_instructions,
        skill=plan.skill,
        skill_version=plan.skill_version,
        task_set=plan.task_set,
        artifact_prefix=plan.artifact_prefix,
        workflow=plan.workflow,
        workflow_version=plan.workflow_version,
    )
    with pytest.raises(ExecutionError, match="distinct models"):
        UpgradeRunner(FakeHarness()).run(same)


def test_missing_adapter_fails_under_require_policy() -> None:
    with pytest.raises(AdapterNotAvailableError):
        UpgradeRunner(FakeHarness()).run(_plan(skill=_skill(adapters=())))


def test_blank_legacy_instructions_are_rejected() -> None:
    plan = _plan()
    blank = UpgradePlan(
        old_model=plan.old_model,
        new_model=plan.new_model,
        legacy_instructions="  ",
        skill=plan.skill,
        skill_version=plan.skill_version,
        task_set=plan.task_set,
        artifact_prefix=plan.artifact_prefix,
        workflow=plan.workflow,
        workflow_version=plan.workflow_version,
    )
    with pytest.raises(ExecutionError, match="legacy_instructions"):
        UpgradeRunner(FakeHarness()).run(blank)


def test_harness_protocol_is_structural() -> None:
    harness: Harness = FakeHarness()
    assert harness.harness_id == "fake"


def test_trace_payloads_persist_for_every_configuration(tmp_path: Path) -> None:
    store = DirectoryTraceStore(tmp_path / "traces")
    result = UpgradeRunner(FakeHarness(), trace_store=store).run(_plan())

    refs = result.traces[RunConfig.NEW_CORE_ADAPTER]
    assert result.persisted_traces[RunConfig.NEW_CORE_ADAPTER] == refs
    assert store.load(refs[0]) == {
        "model": "claude-next",
        "task": "c1",
    }
    assert all(len(paths) == 2 for paths in result.persisted_traces.values())
