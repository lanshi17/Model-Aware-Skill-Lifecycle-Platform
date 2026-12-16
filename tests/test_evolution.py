"""Evolution Orchestrator, experiment models, and experiment stores."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError

from skill_registry.agentopt import (
    AgentOptComponent,
    AgentOptError,
    EvaluatorOptimizationProposal,
    EvaluatorOptimizationRequest,
    SkillAnalysisReport,
    SkillAnalysisRequest,
    SkillGenerationProposal,
    SkillGenerationRequest,
    UnsupportedAgentOptComponentError,
)
from skill_registry.domain.errors import LifecycleError
from skill_registry.domain.revision import (
    ApprovalDecision,
    AssetKind,
    ValidationOutcome,
)
from skill_registry.domain.types import SemVer
from skill_registry.domain.workflow import WorkflowDefinition, WorkflowStep
from skill_registry.evolution import (
    EvolutionError,
    EvolutionExperiment,
    EvolutionOrchestrator,
    ExperimentStatus,
)
from skill_registry.execution.models import TaskCase, TaskSet
from skill_registry.optimization import (
    OptimizationError,
    OptimizationProposal,
    OptimizerRequest,
)
from skill_registry.service import SkillService
from skill_registry.spec.workflow import workflow_files
from skill_registry.storage.experiments import (
    InMemoryExperimentStore,
    SqliteExperimentStore,
)
from skill_registry.storage.git import GitContentStore
from skill_registry.storage.memory import InMemoryMetadataRegistry
from skill_registry.workflow_service import WorkflowService

_SKILL = "medical-literature"
_WORKFLOW = "review-pipeline"
_NOW = datetime(2026, 1, 1, tzinfo=UTC)


def _skill_files() -> dict[str, str | bytes]:
    return {
        f"skills/{_SKILL}/SKILL.md": (
            "---\n"
            f"name: {_SKILL}\n"
            "description: Search and grade medical literature.\n"
            "---\n"
            "# Instructions\n"
            "\n"
            "Use the protocol.\n"
        )
    }


def _workflow_files() -> dict[str, str]:
    return workflow_files(
        WorkflowDefinition(
            name=_WORKFLOW,
            description="Grade evidence.",
            steps=(WorkflowStep(step_id="grade", prompt="Grade evidence."),),
        )
    )


def _approval(kind: AssetKind, name: str, version: str) -> ApprovalDecision:
    return ApprovalDecision(
        asset_kind=kind,
        asset_name=name,
        version=version,
        replay=ValidationOutcome.PASSED,
        approval=ValidationOutcome.PASSED,
        reviewer="reviewer",
        decided_at=_NOW,
    )


def _seed(
    tmp_path: Path,
    *,
    clock: Callable[[], datetime] | None = None,
    id_factory: Callable[[], str] | None = None,
) -> tuple[
    GitContentStore,
    SkillService,
    WorkflowService,
    EvolutionOrchestrator,
    InMemoryExperimentStore,
]:
    store = GitContentStore(tmp_path / "repo")
    store.init()
    registry = InMemoryMetadataRegistry()
    fixed_clock = clock or (lambda: _NOW)
    skills = SkillService(store, registry, clock=fixed_clock)
    workflows = WorkflowService(store, registry, clock=fixed_clock)
    skills.import_skill(
        _skill_files(),
        version="1.0.0",
        approval=_approval(AssetKind.SKILL, _SKILL, "1.0.0"),
    )
    workflows.import_workflow(
        _workflow_files(),
        version="1.0.0",
        approval=_approval(AssetKind.WORKFLOW, _WORKFLOW, "1.0.0"),
    )
    experiments = InMemoryExperimentStore()
    orchestrator = EvolutionOrchestrator(
        store,
        registry,
        experiments,
        clock=fixed_clock,
        id_factory=id_factory,
    )
    return store, skills, workflows, orchestrator, experiments


def _task_set() -> TaskSet:
    return TaskSet(
        task_set_id="medical-qa-v3",
        evaluator_id="grader-v1",
        cases=(TaskCase(id="c1", prompt="Summarize."),),
    )


class FakeOptimizer:
    def __init__(
        self,
        factory: Callable[[OptimizerRequest], OptimizationProposal],
        *,
        optimizer_id: str = "skill-opt",
        error: Exception | None = None,
    ) -> None:
        self._factory = factory
        self._optimizer_id = optimizer_id
        self._error = error
        self.requests: list[OptimizerRequest] = []

    @property
    def optimizer_id(self) -> str:
        return self._optimizer_id

    def propose(self, request: OptimizerRequest) -> OptimizationProposal:
        self.requests.append(request)
        if self._error is not None:
            raise self._error
        return self._factory(request)


def _skill_proposal(request: OptimizerRequest) -> OptimizationProposal:
    files = dict(request.base_files)
    path = f"skills/{_SKILL}/SKILL.md"
    files[path] = files[path].replace("Use the protocol.", "Optimized rules.")
    return OptimizationProposal(
        asset_kind=request.asset_kind,
        asset_name=request.asset_name,
        base_version=request.base_version,
        proposed_version="1.1.0",
        files=files,
        rationale="Raise quality.",
        optimizer_id="skill-opt",
    )


def _workflow_proposal(request: OptimizerRequest) -> OptimizationProposal:
    files = dict(request.base_files)
    path = next(path for path in files if path.endswith("/workflow.json"))
    workflow = json.loads(files[path])
    workflow["steps"][0]["prompt"] = "Grade carefully."
    files[path] = json.dumps(workflow)
    return OptimizationProposal(
        asset_kind=request.asset_kind,
        asset_name=request.asset_name,
        base_version=request.base_version,
        proposed_version="1.1.0",
        files=files,
        rationale="Tighten grading.",
        optimizer_id="skill-opt",
    )


class FakeAnalyzer:
    def __init__(self, *, error: Exception | None = None) -> None:
        self._error = error

    @property
    def analyzer_id(self) -> str:
        return "fake-lens"

    def analyze(self, request: SkillAnalysisRequest) -> SkillAnalysisReport:
        if self._error is not None:
            raise self._error
        return SkillAnalysisReport(
            analyzer_id="fake-lens",
            asset_name=request.asset_name,
            base_version=request.base_version,
            summary="Skill is clear",
            findings=("One finding",),
            recommendations=("One recommendation",),
            metrics={"clarity": 0.9},
        )


class FakeGenerator:
    def __init__(self, *, error: Exception | None = None) -> None:
        self._error = error

    @property
    def generator_id(self) -> str:
        return "fake-r2s"

    def generate(
        self, request: SkillGenerationRequest
    ) -> SkillGenerationProposal:
        if self._error is not None:
            raise self._error
        return SkillGenerationProposal(
            skill_name=request.skill_name,
            version=request.version or "1.1.0",
            files={
                f"skills/{request.skill_name}/SKILL.md": (
                    "---\n"
                    f"name: {request.skill_name}\n"
                    "description: Generated skill.\n"
                    "---\n"
                    "# Instructions\n"
                    "\n"
                    "Use generated rules.\n"
                )
            },
            rationale="Distilled from resources.",
            generator_id="fake-r2s",
        )


class FakeEvaluatorOptimizer:
    def __init__(self, *, error: Exception | None = None) -> None:
        self._error = error

    @property
    def optimizer_id(self) -> str:
        return "fake-evalopt"

    def optimize(
        self, request: EvaluatorOptimizationRequest
    ) -> EvaluatorOptimizationProposal:
        if self._error is not None:
            raise self._error
        return EvaluatorOptimizationProposal(
            task_set_id=request.task_set.task_set_id,
            evaluator_id="grader-v2",
            evaluator_spec={"kind": "rubric-v2"},
            rationale="Better rubric",
            optimizer_id="fake-evalopt",
        )


def _experiment(**overrides: object) -> EvolutionExperiment:
    payload: dict[str, object] = {
        "experiment_id": "exp-1",
        "component": AgentOptComponent.SKILL_OPT,
        "status": ExperimentStatus.PENDING,
        "asset_kind": AssetKind.SKILL,
        "asset_name": _SKILL,
        "base_version": "1.0.0",
        "candidate_version": "1.1.0",
        "summary": "Proposed candidate",
        "created_at": _NOW,
        "updated_at": _NOW,
    }
    payload.update(overrides)
    return EvolutionExperiment(**payload)  # type: ignore[arg-type]


def test_experiment_model_validation_edges() -> None:
    assert _experiment().candidate_version == "1.1.0"
    with pytest.raises(ValidationError, match="must not be blank"):
        _experiment(experiment_id=" ")
    with pytest.raises(ValidationError, match="must not be blank"):
        _experiment(summary=" ")
    with pytest.raises(ValidationError, match="must not be blank"):
        _experiment(rationale=" ")
    with pytest.raises(ValidationError, match="JSON-serializable"):
        _experiment(details={"bad": object()})
    with pytest.raises(ValidationError, match="updated_at"):
        _experiment(updated_at=_NOW - timedelta(seconds=1))
    with pytest.raises(ValidationError, match="provided together"):
        _experiment(asset_kind=None)
    with pytest.raises(ValidationError, match="requires an asset"):
        _experiment(
            asset_kind=None,
            asset_name=None,
        )
    with pytest.raises(ValidationError, match="require an asset candidate"):
        _experiment(candidate_version=None)
    with pytest.raises(ValidationError, match="decided experiments"):
        _experiment(status=ExperimentStatus.APPROVED)
    with pytest.raises(ValidationError, match="only decided experiments"):
        _experiment(reviewer="reviewer")
    with pytest.raises(ValidationError, match="only decided experiments"):
        _experiment(decided_at=_NOW)

    succeeded = _experiment(
        status=ExperimentStatus.SUCCEEDED,
        candidate_version=None,
    )
    assert succeeded.status is ExperimentStatus.SUCCEEDED
    failed = _experiment(
        status=ExperimentStatus.FAILED,
        candidate_version=None,
        asset_kind=None,
        asset_name=None,
    )
    assert failed.asset_kind is None


def test_experiment_stores_round_trip_and_ordering(tmp_path: Path) -> None:
    memory = InMemoryExperimentStore()
    first = _experiment(experiment_id="exp-b")
    second = _experiment(experiment_id="exp-a")
    memory.save_experiment(first)
    memory.save_experiment(second)
    assert memory.get_experiment("exp-a") == second
    assert memory.list_experiments() == (second, first)
    assert memory.get_experiment("missing") is None
    updated = first.model_copy(update={"summary": "Updated"})
    memory.save_experiment(updated)
    assert memory.get_experiment("exp-b") == updated

    database = tmp_path / "experiments.db"
    with SqliteExperimentStore(database) as store:
        store.save_experiment(first)
        store.save_experiment(second)
        assert store.get_experiment("exp-b") == first
        assert store.list_experiments() == (second, first)
        assert store.get_experiment("missing") is None
        store.save_experiment(updated)
    with SqliteExperimentStore(database) as reopened:
        assert reopened.get_experiment("exp-b") == updated


def test_orchestrator_optimize_skill_and_approve(tmp_path: Path) -> None:
    _, skills, _, orchestrator, experiments = _seed(tmp_path)
    optimizer = FakeOptimizer(_skill_proposal)
    experiment = orchestrator.optimize_skill(
        _SKILL,
        optimizer,
        target_model=None,
        task_set=_task_set(),
        feedback={"quality": 0.4},
        metadata={"suite": "test"},
    )
    assert experiment.status is ExperimentStatus.PENDING
    assert experiment.component is AgentOptComponent.SKILL_OPT
    assert experiment.candidate_version == "1.1.0"
    assert experiment.details["optimizer_id"] == "skill-opt"
    assert optimizer.requests[0].metadata["agentopt_component"] == "skill-opt"
    assert optimizer.requests[0].metadata["suite"] == "test"
    assert experiments.list_experiments() == (experiment,)
    assert orchestrator.get_experiment(experiment.experiment_id) == experiment

    decided = orchestrator.decide_experiment(
        experiment.experiment_id,
        reviewer="reviewer",
        rationale="looks good",
    )
    assert decided.status is ExperimentStatus.APPROVED
    assert decided.reviewer == "reviewer"
    assert decided.rationale == "looks good"
    record = skills.get_skill(_SKILL)
    assert record.release.current is not None
    assert record.release.current.version == "1.1.0"
    with pytest.raises(EvolutionError, match="no pending candidate"):
        orchestrator.decide_experiment(decided.experiment_id, reviewer="reviewer")


def test_orchestrator_rejects_candidate_and_records_failures(tmp_path: Path) -> None:
    _, skills, _, orchestrator, _ = _seed(tmp_path)
    optimizer = FakeOptimizer(_skill_proposal)
    experiment = orchestrator.optimize_skill(
        _SKILL,
        optimizer,
        component=AgentOptComponent.SKILLOPT_SLEEP,
    )
    rejected = orchestrator.decide_experiment(
        experiment.experiment_id,
        reviewer="reviewer",
        approval=ValidationOutcome.FAILED,
        rationale="not safe",
    )
    assert rejected.status is ExperimentStatus.REJECTED
    record = skills.get_skill(_SKILL)
    assert record.release.current is not None
    assert record.release.current.version == "1.0.0"
    assert record.candidates[0].version == "1.1.0"

    failing = FakeOptimizer(
        _skill_proposal,
        error=OptimizationError("optimizer exploded"),
    )
    failure = orchestrator.optimize_skill(_SKILL, failing)
    assert failure.status is ExperimentStatus.FAILED
    assert failure.base_version == "1.0.0"
    assert "optimizer exploded" in str(failure.details["error"])
    assert len(orchestrator.list_experiments()) == 2

    missing_skill = FakeOptimizer(_skill_proposal)
    unknown = orchestrator.optimize_skill("missing-skill", missing_skill)
    assert unknown.status is ExperimentStatus.FAILED
    assert unknown.base_version is None

    with pytest.raises(AgentOptError, match="not an optimizer"):
        orchestrator.optimize_skill(
            _SKILL,
            optimizer,
            component=AgentOptComponent.SKILL_LENS,
        )
    with pytest.raises(UnsupportedAgentOptComponentError):
        orchestrator.optimize_skill(
            _SKILL,
            optimizer,
            component=AgentOptComponent.ENV_OPT,
        )


def test_orchestrator_optimize_workflow_paths(tmp_path: Path) -> None:
    _, _, workflows, orchestrator, _ = _seed(tmp_path)
    optimizer = FakeOptimizer(_workflow_proposal)
    experiment = orchestrator.optimize_workflow(
        _WORKFLOW,
        optimizer,
        component=AgentOptComponent.SKILLOPT_SLEEP,
    )
    assert experiment.status is ExperimentStatus.PENDING
    assert experiment.asset_kind is AssetKind.WORKFLOW
    assert experiment.candidate_version == "1.1.0"
    assert optimizer.requests[0].metadata["agentopt_component"] == "skillopt-sleep"
    decided = orchestrator.decide_experiment(
        experiment.experiment_id, reviewer="reviewer"
    )
    assert decided.status is ExperimentStatus.APPROVED
    record = workflows.get_workflow(_WORKFLOW)
    assert record.release.current is not None
    assert record.release.current.version == "1.1.0"

    failing = FakeOptimizer(
        _workflow_proposal,
        error=OptimizationError("workflow failed"),
    )
    failure = orchestrator.optimize_workflow(_WORKFLOW, failing)
    assert failure.status is ExperimentStatus.FAILED
    assert failure.base_version == "1.1.0"
    with pytest.raises(AgentOptError, match="not an optimizer"):
        orchestrator.optimize_workflow(
            _WORKFLOW,
            optimizer,
            component=AgentOptComponent.EVAL_OPT,
        )
    with pytest.raises(UnsupportedAgentOptComponentError):
        orchestrator.optimize_workflow(
            _WORKFLOW,
            optimizer,
            component=AgentOptComponent.ENV_OPT,
        )


def test_orchestrator_analyze_generate_and_evaluator(tmp_path: Path) -> None:
    _, skills, _, orchestrator, _ = _seed(tmp_path)
    analyzed = orchestrator.analyze_skill(
        _SKILL, FakeAnalyzer(), metadata={"suite": "test"}
    )
    assert analyzed.status is ExperimentStatus.SUCCEEDED
    assert analyzed.component is AgentOptComponent.SKILL_LENS
    assert analyzed.details["analyzer_id"] == "fake-lens"
    assert analyzed.details["metrics"] == {"clarity": 0.9}

    failed_analysis = orchestrator.analyze_skill(
        _SKILL, FakeAnalyzer(error=AgentOptError("lens failed"))
    )
    assert failed_analysis.status is ExperimentStatus.FAILED
    assert "lens failed" in str(failed_analysis.details["error"])

    generated = orchestrator.generate_skill(
        _SKILL,
        FakeGenerator(),
        resources={"notes.md": "notes"},
        metadata={"suite": "test"},
    )
    assert generated.status is ExperimentStatus.PENDING
    assert generated.component is AgentOptComponent.RESOURCE2SKILL
    assert generated.candidate_version == "1.1.0"
    assert generated.details["generator_id"] == "fake-r2s"
    assert skills.get_skill(_SKILL).candidates[0].origin.value == "optimizer"

    failed_generation = orchestrator.generate_skill(
        "other-skill",
        FakeGenerator(error=AgentOptError("generation failed")),
        resources={"notes.md": "notes"},
        version="0.1.0",
    )
    assert failed_generation.status is ExperimentStatus.FAILED
    assert failed_generation.base_version == "0.1.0"

    evaluator = orchestrator.optimize_evaluator(
        FakeEvaluatorOptimizer(),
        _task_set(),
        {"kind": "rubric"},
        feedback={"quality": 0.4},
        metadata={"suite": "test"},
    )
    assert evaluator.status is ExperimentStatus.SUCCEEDED
    assert evaluator.component is AgentOptComponent.EVAL_OPT
    assert evaluator.details["evaluator_id"] == "grader-v2"
    assert evaluator.details["evaluator_spec"] == {"kind": "rubric-v2"}

    failed_evaluator = orchestrator.optimize_evaluator(
        FakeEvaluatorOptimizer(error=AgentOptError("evalopt failed")),
        _task_set(),
        {"kind": "rubric"},
    )
    assert failed_evaluator.status is ExperimentStatus.FAILED
    assert failed_evaluator.asset_kind is None


def test_orchestrator_ids_and_missing_experiment(tmp_path: Path) -> None:
    _, _, _, orchestrator, _ = _seed(tmp_path)
    with pytest.raises(EvolutionError, match="does not exist"):
        orchestrator.get_experiment("missing")
    with pytest.raises(EvolutionError, match="does not exist"):
        orchestrator.decide_experiment("missing", reviewer="reviewer")

    _, _, _, blank_orchestrator, _ = _seed(
        tmp_path / "blank",
        id_factory=lambda: " ",
    )
    with pytest.raises(EvolutionError, match="blank"):
        blank_orchestrator.analyze_skill(_SKILL, FakeAnalyzer())

    _, _, _, duplicate_orchestrator, _ = _seed(
        tmp_path / "duplicate",
        id_factory=lambda: "exp-fixed",
    )
    duplicate_orchestrator.analyze_skill(_SKILL, FakeAnalyzer())
    with pytest.raises(EvolutionError, match="already exists"):
        duplicate_orchestrator.analyze_skill(_SKILL, FakeAnalyzer())

    analyzed = duplicate_orchestrator.list_experiments()[0]
    with pytest.raises(EvolutionError, match="no pending candidate"):
        duplicate_orchestrator.decide_experiment(
            analyzed.experiment_id, reviewer="reviewer"
        )


def test_orchestrator_workflow_failure_does_not_require_released_version(
    tmp_path: Path,
) -> None:
    store = GitContentStore(tmp_path / "repo")
    store.init()
    registry = InMemoryMetadataRegistry()
    orchestrator = EvolutionOrchestrator(
        store,
        registry,
        InMemoryExperimentStore(),
        clock=lambda: _NOW,
    )
    optimizer = FakeOptimizer(_workflow_proposal)
    failure = orchestrator.optimize_workflow(_WORKFLOW, optimizer)
    assert failure.status is ExperimentStatus.FAILED
    assert failure.base_version is None


def test_evolution_service_error_helper_inherits_lifecycle_error() -> None:
    assert issubclass(EvolutionError, LifecycleError)


def test_semver_alias_is_usable() -> None:
    value: SemVer = "1.0.0"
    assert value == "1.0.0"
