"""Run the six documented model-upgrade configurations."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from skill_registry.domain.errors import LifecycleError
from skill_registry.domain.evaluation import (
    EvaluationRun,
    RunConfig,
    UpgradeComparison,
)
from skill_registry.domain.model import ModelProfile
from skill_registry.domain.resolver import (
    AdapterPolicy,
    ResolvedSkill,
    resolve_skill,
)
from skill_registry.domain.skill import SkillDefinition
from skill_registry.domain.types import SemVer
from skill_registry.domain.workflow import WorkflowDefinition, WorkflowStep
from skill_registry.execution.harness import Harness
from skill_registry.execution.models import TaskSet
from skill_registry.execution.records import EvaluationCaseRecord
from skill_registry.execution.replay import ReplayResult, replay
from skill_registry.ports import TraceStore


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
    persisted_traces: Mapping[RunConfig, tuple[str, ...]] = field(
        default_factory=dict
    )


@dataclass(frozen=True)
class _Variant:
    config: RunConfig
    model_id: str
    asset_version: SemVer | None
    workflow_version: SemVer | None
    instructions: str | None


def _upgrade_variants(
    plan: UpgradePlan,
    resolved: ResolvedSkill,
    workflow_instructions: str,
) -> tuple[_Variant, ...]:
    return (
        _Variant(
            RunConfig.OLD_MODEL_OLD_SKILL,
            plan.old_model.model_id,
            plan.skill_version,
            None,
            plan.legacy_instructions,
        ),
        _Variant(
            RunConfig.NEW_NO_SKILL,
            plan.new_model.model_id,
            None,
            None,
            None,
        ),
        _Variant(
            RunConfig.NEW_OLD_SKILL,
            plan.new_model.model_id,
            plan.skill_version,
            None,
            plan.legacy_instructions,
        ),
        _Variant(
            RunConfig.NEW_CORE_ONLY,
            plan.new_model.model_id,
            plan.skill_version,
            None,
            plan.skill.core.instructions,
        ),
        _Variant(
            RunConfig.NEW_CORE_ADAPTER,
            plan.new_model.model_id,
            plan.skill_version,
            None,
            resolved.instructions,
        ),
        _Variant(
            RunConfig.NEW_OPTIMIZED_WORKFLOW,
            plan.new_model.model_id,
            None,
            plan.workflow_version,
            workflow_instructions,
        ),
    )


def _upgrade_artifact_ref(plan: UpgradePlan, config: RunConfig) -> str:
    return f"{plan.artifact_prefix.rstrip('/')}/{config.value}"


def _run_upgrade_variant(
    harness: Harness,
    trace_store: TraceStore | None,
    plan: UpgradePlan,
    variant: _Variant,
) -> tuple[EvaluationRun, ReplayResult, str]:
    scope = getattr(harness, "variant_scope", None)
    with _variant_scope(scope, variant.config.value):
        replay_result = replay(
            harness,
            plan.task_set,
            model_id=variant.model_id,
            instructions=variant.instructions,
            workdir=None if plan.workdir is None else str(plan.workdir),
            trace_store=trace_store,
        )
    artifact_ref = _upgrade_artifact_ref(plan, variant.config)
    run = EvaluationRun(
        config=variant.config,
        model_id=variant.model_id,
        asset_version=variant.asset_version,
        workflow_version=variant.workflow_version,
        task_set_id=plan.task_set.task_set_id,
        evaluator_id=plan.task_set.evaluator_id,
        metrics=replay_result.metrics,
        artifact_ref=artifact_ref,
    )
    return run, replay_result, artifact_ref


@contextmanager
def _variant_scope(scope: object, variant: str) -> Iterator[None]:
    if callable(scope):
        with scope(variant):
            yield
        return
    yield


def _case_records_for_variant(
    plan: UpgradePlan,
    variant: _Variant,
    replay_result: ReplayResult,
    *,
    artifact_ref: str,
    run_id: str,
    comparison_id: str,
) -> tuple[EvaluationCaseRecord, ...]:
    records: list[EvaluationCaseRecord] = []
    for case in replay_result.cases:
        records.append(
            EvaluationCaseRecord(
                task_set_id=plan.task_set.task_set_id,
                evaluator_id=plan.task_set.evaluator_id,
                model_id=variant.model_id,
                config=variant.config,
                asset_version=variant.asset_version,
                workflow_version=variant.workflow_version,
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
        )
    return tuple(records)


class UpgradeRunner:
    """Executes all six configurations against one task set and evaluator."""

    def __init__(
        self, harness: Harness, *, trace_store: TraceStore | None = None
    ) -> None:
        self._harness = harness
        self._trace_store = trace_store

    def run(self, plan: UpgradePlan) -> UpgradeResult:
        self._check(plan)
        if plan.workflow is None or plan.workflow_version is None:
            raise ExecutionError("upgrade comparisons require an optimized workflow")
        resolved = resolve_skill(plan.skill, plan.new_model, policy=plan.policy)
        workflow_instructions = _workflow_instructions(plan.workflow)
        variants = _upgrade_variants(plan, resolved, workflow_instructions)
        runs: list[EvaluationRun] = []
        traces: dict[RunConfig, tuple[str, ...]] = {}
        persisted_traces: dict[RunConfig, tuple[str, ...]] = {}
        case_records: dict[RunConfig, tuple[EvaluationCaseRecord, ...]] = {}
        run_id = plan.run_id or plan.artifact_prefix
        comparison_id = f"{plan.old_model.model_id}->{plan.new_model.model_id}"
        for variant in variants:
            run, replay_result, artifact_ref = _run_upgrade_variant(
                self._harness, self._trace_store, plan, variant
            )
            runs.append(run)
            traces[variant.config] = replay_result.trace_refs
            persisted_traces[variant.config] = replay_result.persisted_traces
            case_records[variant.config] = _case_records_for_variant(
                plan,
                variant,
                replay_result,
                artifact_ref=artifact_ref,
                run_id=run_id,
                comparison_id=comparison_id,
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
            persisted_traces=persisted_traces,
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


def _release_ready_dependents(
    step: WorkflowStep,
    workflow: WorkflowDefinition,
    indegree: dict[str, int],
    ready: list[WorkflowStep],
) -> None:
    for candidate in workflow.steps:
        if step.step_id not in candidate.depends_on:
            continue
        indegree[candidate.step_id] -= 1
        if indegree[candidate.step_id] == 0:
            ready.append(candidate)


def _ordered_workflow_steps(
    workflow: WorkflowDefinition,
) -> list[WorkflowStep]:
    indegree = {step.step_id: len(step.depends_on) for step in workflow.steps}
    ready = [step for step in workflow.steps if indegree[step.step_id] == 0]
    ordered: list[WorkflowStep] = []
    while ready:
        step = ready.pop(0)
        ordered.append(step)
        _release_ready_dependents(step, workflow, indegree, ready)
    if len(ordered) != len(workflow.steps):
        raise ExecutionError(f"workflow {workflow.name!r} is not acyclic")
    return ordered


def _workflow_instructions(workflow: WorkflowDefinition) -> str:
    """Render the DAG as ordered prompt sections for replay."""
    return "\n\n".join(
        f"### {step.step_id}\n{step.prompt.strip()}"
        for step in _ordered_workflow_steps(workflow)
    )
