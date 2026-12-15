"""Run the six documented model-upgrade configurations."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from skill_lifecycle.domain.errors import LifecycleError
from skill_lifecycle.domain.evaluation import (
    EvaluationRun,
    RunConfig,
    UpgradeComparison,
)
from skill_lifecycle.domain.model import ModelProfile
from skill_lifecycle.domain.resolver import AdapterPolicy, resolve_skill
from skill_lifecycle.domain.skill import SkillDefinition
from skill_lifecycle.domain.types import SemVer
from skill_lifecycle.domain.workflow import WorkflowDefinition
from skill_lifecycle.execution.harness import Harness
from skill_lifecycle.execution.models import TaskSet
from skill_lifecycle.execution.records import EvaluationCaseRecord
from skill_lifecycle.execution.replay import replay


class ExecutionError(LifecycleError):
    """The upgrade comparison cannot be executed as configured."""


@dataclass(frozen=True)
class UpgradePlan:
    """Inputs for one model upgrade comparison.

    ``legacy_instructions`` is the monolithic old skill content; ``skill`` is
    the split core/adapter asset, so old-skill and core/adapter runs differ.
    """

    old_model: ModelProfile
    new_model: ModelProfile
    legacy_instructions: str
    skill: SkillDefinition
    skill_version: SemVer
    task_set: TaskSet
    artifact_prefix: str
    workflow: WorkflowDefinition | None = None
    workflow_version: SemVer | None = None
    policy: AdapterPolicy = AdapterPolicy.REQUIRE
    workdir: Path | None = None
    run_id: str | None = None


@dataclass(frozen=True)
class UpgradeResult:
    """The comparison, trace references, and case records for each run."""

    comparison: UpgradeComparison
    traces: Mapping[RunConfig, tuple[str, ...]]
    case_records: Mapping[RunConfig, tuple[EvaluationCaseRecord, ...]] = field(
        default_factory=dict
    )


class UpgradeRunner:
    """Executes all six configurations against one task set and evaluator."""

    def __init__(self, harness: Harness) -> None:
        self._harness = harness

    def run(self, plan: UpgradePlan) -> UpgradeResult:
        self._check(plan)
        if plan.workflow is None or plan.workflow_version is None:
            raise ExecutionError("upgrade comparisons require an optimized workflow")

        resolved = resolve_skill(plan.skill, plan.new_model, policy=plan.policy)
        workflow_instructions = _workflow_instructions(plan.workflow)
        variants: tuple[
            tuple[RunConfig, str, str | None, str | None, str | None], ...
        ] = (
            (
                RunConfig.OLD_MODEL_OLD_SKILL,
                plan.old_model.model_id,
                plan.skill_version,
                None,
                plan.legacy_instructions,
            ),
            (RunConfig.NEW_NO_SKILL, plan.new_model.model_id, None, None, None),
            (
                RunConfig.NEW_OLD_SKILL,
                plan.new_model.model_id,
                plan.skill_version,
                None,
                plan.legacy_instructions,
            ),
            (
                RunConfig.NEW_CORE_ONLY,
                plan.new_model.model_id,
                plan.skill_version,
                None,
                plan.skill.core.instructions,
            ),
            (
                RunConfig.NEW_CORE_ADAPTER,
                plan.new_model.model_id,
                plan.skill_version,
                None,
                resolved.instructions,
            ),
            (
                RunConfig.NEW_OPTIMIZED_WORKFLOW,
                plan.new_model.model_id,
                None,
                plan.workflow_version,
                workflow_instructions,
            ),
        )

        runs: list[EvaluationRun] = []
        traces: dict[RunConfig, tuple[str, ...]] = {}
        case_records: dict[RunConfig, tuple[EvaluationCaseRecord, ...]] = {}
        run_id = plan.run_id or plan.artifact_prefix
        comparison_id = f"{plan.old_model.model_id}->{plan.new_model.model_id}"
        for config, model_id, asset_version, workflow_version, instructions in variants:
            replay_result = replay(
                self._harness,
                plan.task_set,
                model_id=model_id,
                instructions=instructions,
                workdir=None if plan.workdir is None else str(plan.workdir),
            )
            artifact_ref = f"{plan.artifact_prefix.rstrip('/')}/{config.value}"
            runs.append(
                EvaluationRun(
                    config=config,
                    model_id=model_id,
                    asset_version=asset_version,
                    workflow_version=workflow_version,
                    task_set_id=plan.task_set.task_set_id,
                    evaluator_id=plan.task_set.evaluator_id,
                    metrics=replay_result.metrics,
                    artifact_ref=artifact_ref,
                )
            )
            traces[config] = replay_result.trace_refs
            case_records[config] = tuple(
                EvaluationCaseRecord(
                    task_set_id=plan.task_set.task_set_id,
                    evaluator_id=plan.task_set.evaluator_id,
                    model_id=model_id,
                    config=config,
                    asset_version=asset_version,
                    workflow_version=workflow_version,
                    case_id=case.case_id,
                    success=case.outcome.success,
                    quality=case.outcome.quality,
                    cost_usd=case.outcome.cost_usd,
                    latency_ms=case.outcome.latency_ms,
                    tool_calls=case.outcome.tool_calls,
                    human_interventions=case.outcome.human_interventions,
                    regression=case.outcome.regression,
                    safety_violation=case.outcome.safety_violation,
                    trace_ref=case.outcome.trace_ref,
                    artifact_ref=artifact_ref,
                    run_id=run_id,
                    comparison_id=comparison_id,
                    old_model_id=plan.old_model.model_id,
                    new_model_id=plan.new_model.model_id,
                )
                for case in replay_result.cases
            )
        comparison = UpgradeComparison(
            old_model_id=plan.old_model.model_id,
            new_model_id=plan.new_model.model_id,
            runs=tuple(runs),
        )
        return UpgradeResult(
            comparison=comparison,
            traces=traces,
            case_records=case_records,
        )

    def _check(self, plan: UpgradePlan) -> None:
        if not plan.legacy_instructions.strip():
            raise ExecutionError("legacy_instructions must not be blank")
        if not plan.artifact_prefix.strip():
            raise ExecutionError("artifact_prefix must not be blank")
        if (plan.workflow is None) != (plan.workflow_version is None):
            raise ExecutionError(
                "workflow and workflow_version must be provided together"
            )
        if plan.old_model.model_id == plan.new_model.model_id:
            raise ExecutionError("an upgrade comparison needs two distinct models")


def _workflow_instructions(workflow: WorkflowDefinition) -> str:
    """Render the DAG as ordered prompt sections for replay."""
    indegree = {step.step_id: len(step.depends_on) for step in workflow.steps}
    ordered: list[str] = []
    ready = [step for step in workflow.steps if indegree[step.step_id] == 0]
    while ready:
        step = ready.pop(0)
        ordered.append(f"### {step.step_id}\n{step.prompt.strip()}")
        for candidate in workflow.steps:
            if step.step_id not in candidate.depends_on:
                continue
            indegree[candidate.step_id] -= 1
            if indegree[candidate.step_id] == 0:
                ready.append(candidate)
    if len(ordered) != len(workflow.steps):
        raise ExecutionError(f"workflow {workflow.name!r} is not acyclic")
    return "\n\n".join(ordered)
