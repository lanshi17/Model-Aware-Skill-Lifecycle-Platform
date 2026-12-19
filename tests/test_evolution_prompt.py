"""Prompt optimization, staged proposals, and prompt experiments."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import pytest

from skill_registry.agentopt import (
    AgentOptComponent,
    AgentOptError,
    UnsupportedAgentOptComponentError,
)
from skill_registry.domain.errors import LifecycleError
from skill_registry.domain.prompt import PromptDefinition
from skill_registry.domain.revision import (
    ApprovalDecision,
    AssetKind,
    ValidationOutcome,
)
from skill_registry.domain.workflow import WorkflowDefinition, WorkflowStep
from skill_registry.evolution import (
    EvolutionError,
    EvolutionOrchestrator,
    ExperimentStatus,
)
from skill_registry.optimization import (
    OptimizationError,
    OptimizationProposal,
    OptimizationService,
    OptimizerRequest,
)
from skill_registry.prompt_service import PromptService
from skill_registry.service import SkillService
from skill_registry.spec.prompt import prompt_files
from skill_registry.spec.workflow import workflow_files
from skill_registry.storage.experiments import InMemoryExperimentStore
from skill_registry.storage.git import GitContentStore
from skill_registry.storage.memory import InMemoryMetadataRegistry
from skill_registry.workflow_service import WorkflowService

_PROMPT = "persona"
_SKILL = "medical-literature"
_WORKFLOW = "review-pipeline"
_NOW = datetime(2026, 1, 1, tzinfo=UTC)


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


def _prompt_bundle(content: str = "Be concise.\n") -> dict[str, str]:
    return prompt_files(PromptDefinition(name=_PROMPT, instructions=content))


def _skill_bundle(body: str = "Use the protocol.") -> dict[str, str]:
    return {
        f"skills/{_SKILL}/SKILL.md": (
            "---\n"
            f"name: {_SKILL}\n"
            "description: Search and grade medical literature.\n"
            "---\n"
            "# Instructions\n\n"
            f"{body}\n"
        )
    }


def _workflow_bundle() -> dict[str, str]:
    return workflow_files(
        WorkflowDefinition(
            name=_WORKFLOW,
            description="Grade evidence.",
            steps=(WorkflowStep(step_id="grade", prompt="Grade evidence."),),
        )
    )


def _seed(
    tmp_path: Path,
) -> tuple[
    OptimizationService,
    EvolutionOrchestrator,
    GitContentStore,
    InMemoryMetadataRegistry,
    PromptService,
    SkillService,
]:
    store = GitContentStore(tmp_path / "repo")
    store.init()
    registry = InMemoryMetadataRegistry()
    clock = lambda: _NOW  # noqa: E731
    prompts = PromptService(store, registry, clock=clock)
    skills = SkillService(store, registry, clock=clock)
    workflows = WorkflowService(store, registry, clock=clock)
    prompts.import_prompt(
        _prompt_bundle(),
        version="1.0.0",
        approval=_approval(AssetKind.PROMPT, _PROMPT, "1.0.0"),
    )
    skills.import_skill(
        _skill_bundle(),
        version="1.0.0",
        approval=_approval(AssetKind.SKILL, _SKILL, "1.0.0"),
    )
    workflows.import_workflow(
        _workflow_bundle(),
        version="1.0.0",
        approval=_approval(AssetKind.WORKFLOW, _WORKFLOW, "1.0.0"),
    )
    experiments = InMemoryExperimentStore()
    counter = [0]

    def next_id() -> str:
        counter[0] += 1
        return f"exp-{counter[0]}"

    orchestrator = EvolutionOrchestrator(
        store, registry, experiments, clock=clock, id_factory=next_id
    )
    optimization = OptimizationService(store, registry, clock=clock)
    return optimization, orchestrator, store, registry, prompts, skills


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


def _prompt_proposal(request: OptimizerRequest) -> OptimizationProposal:
    files = dict(request.base_files)
    path = f"prompts/{_PROMPT}/PROMPT.md"
    files[path] = files[path].replace("Be concise.", "Be concise and verify.")
    return OptimizationProposal(
        asset_kind=request.asset_kind,
        asset_name=request.asset_name,
        base_version=request.base_version,
        proposed_version="1.1.0",
        files=files,
        rationale="Sharpen the prompt.",
        optimizer_id="skill-opt",
    )


def _prompt_optimizer(content: str) -> FakeOptimizer:
    def factory(request: OptimizerRequest) -> OptimizationProposal:
        payload = _prompt_proposal(request)
        files = dict(request.base_files)
        path = f"prompts/{_PROMPT}/PROMPT.md"
        files[path] = content
        return payload.model_copy(update={"files": files})

    return FakeOptimizer(factory)


def _proposal(
    kind: AssetKind,
    name: str,
    *,
    base_version: str = "1.0.0",
    proposed_version: str | None = "1.1.0",
    files: dict[str, str] | None = None,
    optimizer_id: str = "external-opt",
) -> OptimizationProposal:
    if files is None:
        if kind is AssetKind.SKILL:
            files = _skill_bundle("Changed body.")
        elif kind is AssetKind.WORKFLOW:
            files = workflow_files(
                WorkflowDefinition(
                    name=_WORKFLOW,
                    description="Grade evidence.",
                    steps=(WorkflowStep(step_id="grade", prompt="Grade carefully."),),
                )
            )
        else:
            files = prompt_files(
                PromptDefinition(name=_PROMPT, instructions="Changed.\n")
            )
    return OptimizationProposal(
        asset_kind=kind,
        asset_name=name,
        base_version=base_version,
        proposed_version=proposed_version,
        files=files,
        rationale="Proposed externally.",
        optimizer_id=optimizer_id,
    )


def test_optimize_prompt_and_orchestrator_paths(tmp_path: Path) -> None:
    optimization, orchestrator, store, registry, prompts, _ = _seed(tmp_path)
    optimizer = FakeOptimizer(_prompt_proposal)
    outcome = optimization.optimize_prompt(_PROMPT, optimizer)
    assert outcome.import_result.status == "pending"
    assert outcome.proposal.asset_kind is AssetKind.PROMPT
    record = prompts.get_prompt(_PROMPT)
    assert [item.version for item in record.candidates] == ["1.1.0"]
    assert record.candidates[0].origin.value == "optimizer"
    assert store.list_versions(AssetKind.PROMPT, _PROMPT) == ("1.0.0", "1.1.0")

    experiment = orchestrator.optimize_prompt(
        _PROMPT, _prompt_optimizer("Orchestrated.\n"), version="1.2.0"
    )
    assert experiment.status is ExperimentStatus.PENDING
    assert experiment.asset_kind is AssetKind.PROMPT
    assert experiment.candidate_version == "1.2.0"
    decided = orchestrator.decide_experiment(
        experiment.experiment_id, reviewer="reviewer"
    )
    assert decided.status is ExperimentStatus.APPROVED
    record = prompts.get_prompt(_PROMPT)
    assert record.release.current is not None
    assert record.release.current.version == "1.2.0"

    rejected_exp = orchestrator.optimize_prompt(
        _PROMPT, _prompt_optimizer("Rejected.\n"), version="1.3.0"
    )
    assert rejected_exp.status is ExperimentStatus.PENDING
    rejected = orchestrator.decide_experiment(
        rejected_exp.experiment_id,
        reviewer="reviewer",
        approval=ValidationOutcome.FAILED,
    )
    assert rejected.status is ExperimentStatus.REJECTED

    with pytest.raises(EvolutionError, match="no pending candidate"):
        orchestrator.decide_experiment(
            rejected_exp.experiment_id, reviewer="reviewer"
        )
    with pytest.raises(AgentOptError, match="not an optimizer"):
        orchestrator.optimize_prompt(
            _PROMPT, optimizer, component=AgentOptComponent.SKILL_LENS
        )
    with pytest.raises(UnsupportedAgentOptComponentError):
        orchestrator.optimize_prompt(
            _PROMPT, optimizer, component=AgentOptComponent.ENV_OPT
        )

    failing = FakeOptimizer(
        _prompt_proposal, error=OptimizationError("prompt optimizer failed")
    )
    failure = orchestrator.optimize_prompt(_PROMPT, failing)
    assert failure.status is ExperimentStatus.FAILED
    assert "prompt optimizer failed" in str(failure.details["error"])
    assert failure.base_version == "1.2.0"

    unknown = orchestrator.optimize_prompt("missing-prompt", optimizer)
    assert unknown.status is ExperimentStatus.FAILED
    assert unknown.base_version is None

    without_release = PromptService(store, registry, clock=lambda: _NOW)
    without_release.import_prompt(
        {"prompts/draft-prompt/PROMPT.md": "Pending.\n"}, version="0.1.0"
    )
    err_exp = orchestrator.optimize_prompt("draft-prompt", optimizer)
    assert err_exp.status is ExperimentStatus.FAILED
    assert orchestrator.released_version(AssetKind.PROMPT, _PROMPT) == "1.2.0"
    assert orchestrator.released_version(AssetKind.PROMPT, "missing-prompt") is None
    assert orchestrator.released_version(AssetKind.WORKFLOW, _WORKFLOW) == "1.0.0"
    assert orchestrator.released_version(AssetKind.SKILL, _SKILL) == "1.0.0"


def test_optimize_prompt_service_validation_edges(tmp_path: Path) -> None:
    optimization, _, _, registry, _, _ = _seed(tmp_path)
    optimizer = FakeOptimizer(_prompt_proposal)

    with pytest.raises(OptimizationError, match="not registered"):
        optimization.optimize_prompt("missing-prompt", optimizer)

    def wrong_name(request: OptimizerRequest) -> OptimizationProposal:
        payload = _prompt_proposal(request)
        return payload.model_copy(update={"asset_name": "other-prompt"})

    wrong_name_opt = FakeOptimizer(wrong_name)
    with pytest.raises(OptimizationError, match="expected"):
        optimization.optimize_prompt(_PROMPT, wrong_name_opt)

    def wrong_base(request: OptimizerRequest) -> OptimizationProposal:
        payload = _prompt_proposal(request)
        return payload.model_copy(update={"base_version": "0.9.0"})

    with pytest.raises(OptimizationError, match="expected"):
        optimization.optimize_prompt(_PROMPT, FakeOptimizer(wrong_base))

    def wrong_kind(request: OptimizerRequest) -> OptimizationProposal:
        payload = _prompt_proposal(request)
        return payload.model_copy(update={"asset_kind": AssetKind.SKILL})

    with pytest.raises(OptimizationError, match="expected"):
        optimization.optimize_prompt(_PROMPT, FakeOptimizer(wrong_kind, optimizer_id="x"))

    def no_version(request: OptimizerRequest) -> OptimizationProposal:
        payload = _prompt_proposal(request)
        return payload.model_copy(update={"proposed_version": None})

    with pytest.raises(OptimizationError, match="no candidate version"):
        optimization.optimize_prompt(_PROMPT, FakeOptimizer(no_version, optimizer_id="skill-opt"))

    def wrong_optimizer(request: OptimizerRequest) -> OptimizationProposal:
        return _prompt_proposal(request)

    with pytest.raises(OptimizationError, match="optimizer_id"):
        optimization.optimize_prompt(
            _PROMPT, FakeOptimizer(wrong_optimizer, optimizer_id="other-opt")
        )

    def invalid_files(request: OptimizerRequest) -> OptimizationProposal:
        payload = _prompt_proposal(request)
        return payload.model_copy(
            update={"files": {f"prompts/{_PROMPT}/notes.md": "bad"}}
        )

    with pytest.raises(LifecycleError, match="expected prompts"):
        optimization.optimize_prompt(
            _PROMPT, FakeOptimizer(invalid_files, optimizer_id="skill-opt")
        )

    # A prompt with no released revision rejects optimization.
    empty_registry = InMemoryMetadataRegistry()
    store = GitContentStore(tmp_path / "other-repo")
    store.init()
    pending_service = PromptService(store, empty_registry, clock=lambda: _NOW)
    pending_service.import_prompt(_prompt_bundle(), version="0.1.0")
    pending_opt = OptimizationService(store, empty_registry, clock=lambda: _NOW)
    with pytest.raises(OptimizationError, match="no released revision"):
        pending_opt.optimize_prompt(_PROMPT, optimizer)
    assert registry.get_prompt(_PROMPT) is not None


def test_stage_proposal_for_all_kinds_and_failures(tmp_path: Path) -> None:
    optimization, orchestrator, _, _, prompts, _ = _seed(tmp_path)
    skill_outcome = optimization.stage_proposal(
        _proposal(AssetKind.SKILL, _SKILL)
    )
    assert skill_outcome.import_result.status == "pending"
    prompt_outcome = optimization.stage_proposal(_proposal(AssetKind.PROMPT, _PROMPT))
    assert prompt_outcome.import_result.status == "pending"
    workflow_outcome = optimization.stage_proposal(
        _proposal(AssetKind.WORKFLOW, _WORKFLOW)
    )
    assert workflow_outcome.import_result.status == "pending"
    assert prompts.get_prompt(_PROMPT).candidates[0].version == "1.1.0"

    with pytest.raises(OptimizationError, match="not registered"):
        optimization.stage_proposal(_proposal(AssetKind.PROMPT, "missing-prompt"))
    with pytest.raises(OptimizationError, match="not registered"):
        optimization.stage_proposal(_proposal(AssetKind.WORKFLOW, "missing-workflow"))
    with pytest.raises(OptimizationError, match="not registered"):
        optimization.stage_proposal(_proposal(AssetKind.SKILL, "missing-skill"))
    with pytest.raises(OptimizationError, match="no candidate version"):
        optimization.stage_proposal(
            _proposal(AssetKind.PROMPT, _PROMPT, proposed_version=None)
        )
    with pytest.raises(OptimizationError, match="expected"):
        optimization.stage_proposal(
            _proposal(
                AssetKind.PROMPT,
                _PROMPT,
                files={"prompts/missing/PROMPT.md": "x"},
            )
        )

    recorded = orchestrator.stage_proposal(
        _proposal(
            AssetKind.PROMPT,
            _PROMPT,
            proposed_version="2.0.0",
            files=prompt_files(
                PromptDefinition(name=_PROMPT, instructions="Second staged.\n")
            ),
        ),
        metadata={"suite": "dsh-pi"},
    )
    assert recorded.status is ExperimentStatus.PENDING
    assert recorded.asset_kind is AssetKind.PROMPT
    assert recorded.details["optimizer_id"] == "external-opt"
    assert recorded.details["metadata"]["suite"] == "dsh-pi"
    assert orchestrator.decide_experiment(
        recorded.experiment_id, reviewer="reviewer"
    ).status is ExperimentStatus.APPROVED
    prompt_record = prompts.get_prompt(_PROMPT)
    assert prompt_record.release.current is not None
    assert prompt_record.release.current.version == "2.0.0"

    with pytest.raises(AgentOptError, match="not an optimizer"):
        orchestrator.stage_proposal(
            _proposal(AssetKind.SKILL, _SKILL),
            component=AgentOptComponent.SKILL_LENS,
        )
    with pytest.raises(UnsupportedAgentOptComponentError):
        orchestrator.stage_proposal(
            _proposal(AssetKind.SKILL, _SKILL),
            component=AgentOptComponent.ENV_OPT,
        )

    failed_stage = orchestrator.stage_proposal(
        _proposal(AssetKind.PROMPT, "missing-prompt")
    )
    assert failed_stage.status is ExperimentStatus.FAILED
    assert "proposal staging failed" in failed_stage.summary
    assert isinstance(failed_stage.asset_kind, type(None)) is False
