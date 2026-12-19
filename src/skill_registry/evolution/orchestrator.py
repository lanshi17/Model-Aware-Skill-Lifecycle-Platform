"""Unified Evolution Orchestrator over AgentOpt family adapters."""

from __future__ import annotations

import uuid
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any

from skill_registry.agentopt.adapters import (
    EvaluatorOptimizer,
    SkillAnalyzer,
    SkillGenerator,
)
from skill_registry.agentopt.errors import AgentOptError
from skill_registry.agentopt.models import AgentOptComponent
from skill_registry.agentopt.registry import require_connectable
from skill_registry.agentopt.service import AgentOptService
from skill_registry.domain.errors import LifecycleError
from skill_registry.domain.model import ModelProfile
from skill_registry.domain.revision import (
    AssetKind,
    ValidationOutcome,
)
from skill_registry.domain.types import SemVer, SkillName
from skill_registry.evolution.errors import EvolutionError
from skill_registry.evolution.models import (
    EvolutionExperiment,
    ExperimentStatus,
)
from skill_registry.execution.models import TaskSet
from skill_registry.optimization.adapter import Optimizer
from skill_registry.optimization.models import OptimizationProposal
from skill_registry.optimization.service import OptimizationService
from skill_registry.ports import (
    ContentStore,
    ExperimentStore,
    MetadataRegistry,
)
from skill_registry.prompt_service import PromptService
from skill_registry.service import SkillService
from skill_registry.storage.records import PromptRecord, SkillRecord, WorkflowRecord
from skill_registry.usage import SkillUsageStats
from skill_registry.workflow_service import WorkflowService

_OPTIMIZER_COMPONENTS = frozenset(
    {AgentOptComponent.SKILL_OPT, AgentOptComponent.SKILLOPT_SLEEP}
)


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _default_id() -> str:
    return f"exp-{uuid.uuid4().hex[:12]}"


def _merged_metadata(
    component: AgentOptComponent, metadata: Mapping[str, str] | None
) -> dict[str, str]:
    merged = {"agentopt_component": component.value}
    if metadata is not None:
        merged.update(metadata)
    return merged


class EvolutionOrchestrator:
    """Invokes AgentOpt components and tracks experiments, approval, and release."""

    def __init__(
        self,
        content_store: ContentStore,
        registry: MetadataRegistry,
        experiments: ExperimentStore,
        *,
        clock: Callable[[], datetime] | None = None,
        id_factory: Callable[[], str] | None = None,
    ) -> None:
        self._registry = registry
        self._experiments = experiments
        self._clock = clock or _utc_now
        self._id_factory = id_factory or _default_id
        self._skills = SkillService(content_store, registry, clock=clock)
        self._workflows = WorkflowService(content_store, registry, clock=clock)
        self._prompts = PromptService(content_store, registry, clock=clock)
        self._optimization = OptimizationService(
            content_store, registry, clock=clock
        )
        self._agentopt = AgentOptService(
            content_store, registry, clock=clock
        )

    def optimize_skill(
        self,
        name: SkillName,
        optimizer: Optimizer,
        *,
        component: AgentOptComponent = AgentOptComponent.SKILL_OPT,
        version: SemVer | None = None,
        target_model: ModelProfile | None = None,
        task_set: TaskSet | None = None,
        usage: SkillUsageStats | None = None,
        feedback: Mapping[str, Any] | None = None,
        metadata: Mapping[str, str] | None = None,
    ) -> EvolutionExperiment:
        """Run a skill optimization experiment and track its pending candidate."""
        spec = require_connectable(component)
        if component not in _OPTIMIZER_COMPONENTS:
            raise AgentOptError(
                f"{spec.display_name} is not an optimizer component"
            )
        try:
            outcome = self._optimization.optimize_skill(
                name,
                optimizer,
                version=version,
                target_model=target_model,
                task_set=task_set,
                usage=usage,
                feedback=feedback,
                metadata=_merged_metadata(component, metadata),
            )
        except LifecycleError as exc:
            return self._record_failure(
                component=component,
                asset_kind=AssetKind.SKILL,
                asset_name=name,
                base_version=version
                or self._release_version(AssetKind.SKILL, name),
                summary=f"{spec.display_name} skill optimization failed",
                exc=exc,
            )
        return self._record_candidate(
            component=component,
            spec_name=spec.display_name,
            asset_kind=AssetKind.SKILL,
            asset_name=name,
            base_version=outcome.proposal.base_version,
            candidate_version=outcome.import_result.candidate.version,
            optimizer_id=outcome.proposal.optimizer_id,
            rationale=outcome.proposal.rationale,
            metadata=outcome.proposal.metadata,
        )

    def optimize_workflow(
        self,
        name: SkillName,
        optimizer: Optimizer,
        *,
        component: AgentOptComponent = AgentOptComponent.SKILL_OPT,
        version: SemVer | None = None,
        target_model: ModelProfile | None = None,
        task_set: TaskSet | None = None,
        feedback: Mapping[str, Any] | None = None,
        metadata: Mapping[str, str] | None = None,
    ) -> EvolutionExperiment:
        """Run a workflow optimization experiment and track its candidate."""
        spec = require_connectable(component)
        if component not in _OPTIMIZER_COMPONENTS:
            raise AgentOptError(
                f"{spec.display_name} is not an optimizer component"
            )
        try:
            outcome = self._optimization.optimize_workflow(
                name,
                optimizer,
                version=version,
                target_model=target_model,
                task_set=task_set,
                feedback=feedback,
                metadata=_merged_metadata(component, metadata),
            )
        except LifecycleError as exc:
            return self._record_failure(
                component=component,
                asset_kind=AssetKind.WORKFLOW,
                asset_name=name,
                base_version=version
                or self._release_version(AssetKind.WORKFLOW, name),
                summary=f"{spec.display_name} workflow optimization failed",
                exc=exc,
            )
        return self._record_candidate(
            component=component,
            spec_name=spec.display_name,
            asset_kind=AssetKind.WORKFLOW,
            asset_name=name,
            base_version=outcome.proposal.base_version,
            candidate_version=outcome.import_result.candidate.version,
            optimizer_id=outcome.proposal.optimizer_id,
            rationale=outcome.proposal.rationale,
            metadata=outcome.proposal.metadata,
        )

    def optimize_prompt(
        self,
        name: SkillName,
        optimizer: Optimizer,
        *,
        component: AgentOptComponent = AgentOptComponent.SKILL_OPT,
        version: SemVer | None = None,
        target_model: ModelProfile | None = None,
        task_set: TaskSet | None = None,
        feedback: Mapping[str, Any] | None = None,
        metadata: Mapping[str, str] | None = None,
    ) -> EvolutionExperiment:
        """Run a prompt optimization experiment and track its pending candidate."""
        spec = require_connectable(component)
        if component not in _OPTIMIZER_COMPONENTS:
            raise AgentOptError(
                f"{spec.display_name} is not an optimizer component"
            )
        try:
            outcome = self._optimization.optimize_prompt(
                name,
                optimizer,
                version=version,
                target_model=target_model,
                task_set=task_set,
                feedback=feedback,
                metadata=_merged_metadata(component, metadata),
            )
        except LifecycleError as exc:
            return self._record_failure(
                component=component,
                asset_kind=AssetKind.PROMPT,
                asset_name=name,
                base_version=version
                or self._release_version(AssetKind.PROMPT, name),
                summary=f"{spec.display_name} prompt optimization failed",
                exc=exc,
            )
        return self._record_candidate(
            component=component,
            spec_name=spec.display_name,
            asset_kind=AssetKind.PROMPT,
            asset_name=name,
            base_version=outcome.proposal.base_version,
            candidate_version=outcome.import_result.candidate.version,
            optimizer_id=outcome.proposal.optimizer_id,
            rationale=outcome.proposal.rationale,
            metadata=outcome.proposal.metadata,
        )

    def stage_proposal(
        self,
        proposal: OptimizationProposal,
        *,
        component: AgentOptComponent = AgentOptComponent.SKILL_OPT,
        metadata: Mapping[str, str] | None = None,
    ) -> EvolutionExperiment:
        """Stage an externally produced proposal and record its experiment."""
        spec = require_connectable(component)
        if component not in _OPTIMIZER_COMPONENTS:
            raise AgentOptError(
                f"{spec.display_name} is not an optimizer component"
            )
        try:
            outcome = self._optimization.stage_proposal(proposal)
        except LifecycleError as exc:
            return self._record_failure(
                component=component,
                asset_kind=proposal.asset_kind,
                asset_name=proposal.asset_name,
                base_version=proposal.base_version,
                summary=f"{spec.display_name} proposal staging failed",
                exc=exc,
            )
        merged = dict(proposal.metadata)
        if metadata is not None:
            merged.update(metadata)
        return self._record_candidate(
            component=component,
            spec_name=spec.display_name,
            asset_kind=proposal.asset_kind,
            asset_name=proposal.asset_name,
            base_version=proposal.base_version,
            candidate_version=outcome.import_result.candidate.version,
            optimizer_id=proposal.optimizer_id,
            rationale=proposal.rationale,
            metadata=_merged_metadata(component, merged),
        )

    def analyze_skill(
        self,
        name: SkillName,
        analyzer: SkillAnalyzer,
        *,
        version: SemVer | None = None,
        task_set: TaskSet | None = None,
        metadata: Mapping[str, str] | None = None,
    ) -> EvolutionExperiment:
        """Run a SkillLens analysis experiment and store its report."""
        component = AgentOptComponent.SKILL_LENS
        spec = require_connectable(component)
        try:
            report = self._agentopt.analyze_skill(
                name,
                analyzer,
                version=version,
                task_set=task_set,
                metadata=metadata,
            )
        except LifecycleError as exc:
            return self._record_failure(
                component=component,
                asset_kind=AssetKind.SKILL,
                asset_name=name,
                base_version=version,
                summary=f"{spec.display_name} skill analysis failed",
                exc=exc,
            )
        now = self._clock()
        experiment = EvolutionExperiment(
            experiment_id=self._next_id(),
            component=component,
            status=ExperimentStatus.SUCCEEDED,
            asset_kind=AssetKind.SKILL,
            asset_name=name,
            base_version=report.base_version,
            summary=report.summary,
            details={
                "analyzer_id": report.analyzer_id,
                "findings": list(report.findings),
                "recommendations": list(report.recommendations),
                "metrics": dict(report.metrics),
                "metadata": dict(report.metadata),
            },
            created_at=now,
            updated_at=now,
        )
        self._experiments.save_experiment(experiment)
        return experiment

    def generate_skill(
        self,
        name: SkillName,
        generator: SkillGenerator,
        *,
        resources: Mapping[str, str],
        version: SemVer | None = None,
        instructions: str | None = None,
        target_model: ModelProfile | None = None,
        metadata: Mapping[str, str] | None = None,
    ) -> EvolutionExperiment:
        """Run a Resource2Skill generation experiment and stage its candidate."""
        component = AgentOptComponent.RESOURCE2SKILL
        spec = require_connectable(component)
        try:
            outcome = self._agentopt.generate_skill(
                name,
                generator,
                resources=resources,
                version=version,
                instructions=instructions,
                target_model=target_model,
                metadata=metadata,
            )
        except LifecycleError as exc:
            return self._record_failure(
                component=component,
                asset_kind=AssetKind.SKILL,
                asset_name=name,
                base_version=version,
                summary=f"{spec.display_name} skill generation failed",
                exc=exc,
            )
        now = self._clock()
        proposal = outcome.proposal
        candidate = outcome.import_result.candidate
        experiment = EvolutionExperiment(
            experiment_id=self._next_id(),
            component=component,
            status=ExperimentStatus.PENDING,
            asset_kind=AssetKind.SKILL,
            asset_name=proposal.skill_name,
            candidate_version=candidate.version,
            summary=(
                f"{spec.display_name} generated candidate "
                f"{proposal.skill_name}@{candidate.version}"
            ),
            details={
                "generator_id": proposal.generator_id,
                "rationale": proposal.rationale,
                "metadata": dict(proposal.metadata),
            },
            created_at=now,
            updated_at=now,
        )
        self._experiments.save_experiment(experiment)
        return experiment

    def optimize_evaluator(
        self,
        optimizer: EvaluatorOptimizer,
        task_set: TaskSet,
        evaluator_spec: Mapping[str, Any],
        *,
        feedback: Mapping[str, Any] | None = None,
        metadata: Mapping[str, str] | None = None,
    ) -> EvolutionExperiment:
        """Run an EvalOpt experiment and record the proposed evaluator spec."""
        component = AgentOptComponent.EVAL_OPT
        spec = require_connectable(component)
        try:
            proposal = self._agentopt.optimize_evaluator(
                optimizer,
                task_set,
                evaluator_spec,
                feedback=feedback,
                metadata=metadata,
            )
        except LifecycleError as exc:
            return self._record_failure(
                component=component,
                asset_kind=None,
                asset_name=None,
                base_version=None,
                summary=f"{spec.display_name} evaluator optimization failed",
                exc=exc,
            )
        now = self._clock()
        experiment = EvolutionExperiment(
            experiment_id=self._next_id(),
            component=component,
            status=ExperimentStatus.SUCCEEDED,
            summary=(
                f"{spec.display_name} proposed evaluator {proposal.evaluator_id}"
            ),
            details={
                "task_set_id": proposal.task_set_id,
                "evaluator_id": proposal.evaluator_id,
                "evaluator_spec": dict(proposal.evaluator_spec),
                "rationale": proposal.rationale,
                "optimizer_id": proposal.optimizer_id,
                "metadata": dict(proposal.metadata),
            },
            created_at=now,
            updated_at=now,
        )
        self._experiments.save_experiment(experiment)
        return experiment

    def decide_experiment(
        self,
        experiment_id: str,
        *,
        reviewer: str,
        replay: ValidationOutcome = ValidationOutcome.PASSED,
        approval: ValidationOutcome = ValidationOutcome.PASSED,
        rationale: str | None = None,
    ) -> EvolutionExperiment:
        """Apply the independent approval gate to a staged candidate experiment."""
        experiment = self.get_experiment(experiment_id)
        if (
            experiment.status is not ExperimentStatus.PENDING
            or experiment.asset_kind is None
            or experiment.asset_name is None
            or experiment.candidate_version is None
        ):
            raise EvolutionError(
                f"experiment {experiment_id!r} has no pending candidate to decide"
            )
        if experiment.asset_kind is AssetKind.SKILL:
            record: SkillRecord | WorkflowRecord | PromptRecord = (
                self._skills.decide_skill(
                    experiment.asset_name,
                    experiment.candidate_version,
                    reviewer=reviewer,
                    replay=replay,
                    approval=approval,
                    rationale=rationale,
                )
            )
        elif experiment.asset_kind is AssetKind.WORKFLOW:
            record = self._workflows.decide_workflow(
                experiment.asset_name,
                experiment.candidate_version,
                reviewer=reviewer,
                replay=replay,
                approval=approval,
                rationale=rationale,
            )
        else:
            record = self._prompts.decide_prompt(
                experiment.asset_name,
                experiment.candidate_version,
                reviewer=reviewer,
                replay=replay,
                approval=approval,
                rationale=rationale,
            )
        promoted = (
            record.release.current is not None
            and record.release.current.version == experiment.candidate_version
        )
        now = self._clock()
        updated = experiment.model_copy(
            update={
                "status": (
                    ExperimentStatus.APPROVED
                    if promoted
                    else ExperimentStatus.REJECTED
                ),
                "reviewer": reviewer,
                "decided_at": now,
                "updated_at": now,
                "rationale": rationale,
                "summary": (
                    f"{experiment.summary} -> "
                    f"{'approved' if promoted else 'rejected'}"
                ),
            }
        )
        self._experiments.save_experiment(updated)
        return updated

    def released_version(
        self, kind: AssetKind, name: SkillName
    ) -> SemVer | None:
        """Return the current released version for one asset, when present."""
        return self._release_version(kind, name)

    def get_experiment(self, experiment_id: str) -> EvolutionExperiment:
        experiment = self._experiments.get_experiment(experiment_id)
        if experiment is None:
            raise EvolutionError(
                f"experiment {experiment_id!r} does not exist"
            )
        return experiment

    def list_experiments(self) -> tuple[EvolutionExperiment, ...]:
        return self._experiments.list_experiments()

    def _next_id(self) -> str:
        experiment_id = self._id_factory()
        if not experiment_id.strip():
            raise EvolutionError("experiment id factory returned a blank id")
        if self._experiments.get_experiment(experiment_id) is not None:
            raise EvolutionError(
                f"experiment id {experiment_id!r} already exists"
            )
        return experiment_id

    def _record_candidate(
        self,
        *,
        component: AgentOptComponent,
        spec_name: str,
        asset_kind: AssetKind,
        asset_name: SkillName,
        base_version: SemVer,
        candidate_version: SemVer,
        optimizer_id: str,
        rationale: str,
        metadata: Mapping[str, str],
    ) -> EvolutionExperiment:
        now = self._clock()
        experiment = EvolutionExperiment(
            experiment_id=self._next_id(),
            component=component,
            status=ExperimentStatus.PENDING,
            asset_kind=asset_kind,
            asset_name=asset_name,
            base_version=base_version,
            candidate_version=candidate_version,
            summary=(
                f"{spec_name} proposed candidate "
                f"{asset_name}@{candidate_version}"
            ),
            details={
                "optimizer_id": optimizer_id,
                "rationale": rationale,
                "metadata": dict(metadata),
            },
            created_at=now,
            updated_at=now,
        )
        self._experiments.save_experiment(experiment)
        return experiment

    def _record_failure(
        self,
        *,
        component: AgentOptComponent,
        asset_kind: AssetKind | None,
        asset_name: SkillName | None,
        base_version: SemVer | None,
        summary: str,
        exc: LifecycleError,
    ) -> EvolutionExperiment:
        now = self._clock()
        experiment = EvolutionExperiment(
            experiment_id=self._next_id(),
            component=component,
            status=ExperimentStatus.FAILED,
            asset_kind=asset_kind,
            asset_name=asset_name,
            base_version=base_version,
            summary=summary,
            details={
                "error_type": type(exc).__name__,
                "error": str(exc),
            },
            created_at=now,
            updated_at=now,
        )
        self._experiments.save_experiment(experiment)
        return experiment

    def _release_version(
        self, kind: AssetKind, name: SkillName
    ) -> SemVer | None:
        if kind is AssetKind.SKILL:
            record: SkillRecord | WorkflowRecord | PromptRecord | None = (
                self._registry.get_skill(name)
            )
        elif kind is AssetKind.WORKFLOW:
            record = self._registry.get_workflow(name)
        else:
            record = self._registry.get_prompt(name)
        if record is None or record.release.current is None:
            return None
        return record.release.current.version
