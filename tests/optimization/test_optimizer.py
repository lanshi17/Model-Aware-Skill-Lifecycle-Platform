"""External optimizer adapter and pending-candidate staging."""

from __future__ import annotations

import sys
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import pytest

from skill_lifecycle.domain.model import ModelProfile
from skill_lifecycle.domain.revision import (
    ApprovalDecision,
    AssetKind,
    RevisionOrigin,
    ValidationOutcome,
)
from skill_lifecycle.domain.workflow import WorkflowDefinition, WorkflowStep
from skill_lifecycle.execution.models import TaskCase, TaskSet
from skill_lifecycle.optimization import (
    OptimizationError,
    OptimizationProposal,
    OptimizationService,
    OptimizerRequest,
    SubprocessOptimizer,
)
from skill_lifecycle.service import SkillService
from skill_lifecycle.spec.workflow import parse_workflow_bundle, workflow_files
from skill_lifecycle.storage.git import GitContentStore
from skill_lifecycle.storage.memory import InMemoryMetadataRegistry
from skill_lifecycle.workflow_service import WorkflowService

_SKILL = "medical-literature"
_WORKFLOW = "review-pipeline"
_NOW = datetime(2026, 1, 1, tzinfo=UTC)


def _skill_text_files(body: str = "Use the protocol.") -> dict[str, str]:
    return {
        f"skills/{_SKILL}/SKILL.md": (
            "---\n"
            f"name: {_SKILL}\n"
            "description: Search and grade medical literature.\n"
            "---\n"
            "# Instructions\n"
            "\n"
            f"{body}\n"
        )
    }


def _skill_files(
    body: str = "Use the protocol.",
    extra: dict[str, str | bytes] | None = None,
) -> dict[str, str | bytes]:
    files: dict[str, str | bytes] = dict(_skill_text_files(body))
    if extra is not None:
        files.update(extra)
    return files


def _workflow_files() -> dict[str, str]:
    return workflow_files(
        WorkflowDefinition(
            name=_WORKFLOW,
            description="Grade evidence.",
            steps=(WorkflowStep(step_id="grade", prompt="Grade evidence."),),
        )
    )


def _approval(
    kind: AssetKind, name: str, version: str
) -> ApprovalDecision:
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
    skill_files: dict[str, str | bytes] | None = None,
) -> tuple[
    OptimizationService,
    GitContentStore,
    InMemoryMetadataRegistry,
    SkillService,
    WorkflowService,
]:
    store = GitContentStore(tmp_path / "repo")
    store.init()
    registry = InMemoryMetadataRegistry()
    clock = lambda: _NOW  # noqa: E731
    skills = SkillService(store, registry, clock=clock)
    workflows = WorkflowService(store, registry, clock=clock)
    optimization = OptimizationService(store, registry, clock=clock)
    skills.import_skill(
        skill_files if skill_files is not None else _skill_files(),
        version="1.0.0",
        approval=_approval(AssetKind.SKILL, _SKILL, "1.0.0"),
    )
    workflows.import_workflow(
        _workflow_files(),
        version="1.0.0",
        approval=_approval(AssetKind.WORKFLOW, _WORKFLOW, "1.0.0"),
    )
    return optimization, store, registry, skills, workflows


class FakeOptimizer:
    def __init__(
        self,
        factory: Callable[[OptimizerRequest], OptimizationProposal],
        optimizer_id: str = "fake-skillopt",
    ) -> None:
        self._factory = factory
        self._optimizer_id = optimizer_id
        self.requests: list[OptimizerRequest] = []

    @property
    def optimizer_id(self) -> str:
        return self._optimizer_id

    def propose(self, request: OptimizerRequest) -> OptimizationProposal:
        self.requests.append(request)
        return self._factory(request)


def _skill_proposal(
    request: OptimizerRequest,
    *,
    proposed_version: str | None = "1.1.0",
    asset_name: str | None = None,
    base_version: str | None = None,
    optimizer_id: str = "fake-skillopt",
) -> OptimizationProposal:
    files = dict(request.base_files)
    path = f"skills/{_SKILL}/SKILL.md"
    files[path] = files[path].replace("Use the protocol.", "Optimized rules.")
    return OptimizationProposal(
        asset_kind=request.asset_kind,
        asset_name=asset_name or request.asset_name,
        base_version=base_version or request.base_version,
        proposed_version=proposed_version,
        files=files,
        rationale="Raise quality on the task set.",
        optimizer_id=optimizer_id,
    )


def _workflow_proposal(request: OptimizerRequest) -> OptimizationProposal:
    files = workflow_files(
        WorkflowDefinition(
            name=_WORKFLOW,
            description="Optimized workflow.",
            steps=(WorkflowStep(step_id="grade", prompt="Grade carefully."),),
        )
    )
    return OptimizationProposal(
        asset_kind=AssetKind.WORKFLOW,
        asset_name=request.asset_name,
        base_version=request.base_version,
        proposed_version="1.1.0",
        files=files,
        rationale="Tighten the grading step.",
        optimizer_id="fake-gepa",
    )


def test_optimize_skill_stages_pending_candidate_with_request_context(
    tmp_path: Path,
) -> None:
    service, store, _, skills, _ = _seed(tmp_path)
    optimizer = FakeOptimizer(_skill_proposal)
    model = ModelProfile(
        model_id="claude-next",
        provider="test",
        display_name="Claude Next",
        context_window=1000,
        max_output_tokens=100,
    )
    task_set = TaskSet(
        task_set_id="medical-qa-v3",
        evaluator_id="grader-v1",
        cases=(TaskCase(id="c1", prompt="Summarize."),),
    )

    outcome = service.optimize_skill(
        _SKILL,
        optimizer,
        target_model=model,
        task_set=task_set,
        feedback={"quality": 0.4},
        metadata={"run": "x"},
    )

    assert outcome.import_result.status == "pending"
    record = skills.get_skill(_SKILL)
    assert record.release.current is not None
    assert record.release.current.version == "1.0.0"
    assert [item.version for item in record.candidates] == ["1.1.0"]
    candidate = record.candidates[0]
    assert candidate.origin is RevisionOrigin.OPTIMIZER
    assert candidate.proposed_by == "fake-skillopt"
    request = optimizer.requests[0]
    assert request.asset_kind is AssetKind.SKILL
    assert request.base_version == "1.0.0"
    assert "Use the protocol." in request.base_files[f"skills/{_SKILL}/SKILL.md"]
    assert request.target_model == model
    assert request.task_set == task_set
    assert request.feedback == {"quality": 0.4}
    assert request.metadata == {"run": "x"}
    ref = store.resolve_version(AssetKind.SKILL, _SKILL, "1.1.0")
    content = store.read_revision(ref)[f"skills/{_SKILL}/SKILL.md"]
    assert b"Optimized rules." in content


def test_explicit_version_overrides_proposal_version(tmp_path: Path) -> None:
    service, _, _, skills, _ = _seed(tmp_path)
    optimizer = FakeOptimizer(_skill_proposal)

    outcome = service.optimize_skill(_SKILL, optimizer, version="1.2.0")

    assert outcome.import_result.candidate.version == "1.2.0"
    assert [item.version for item in skills.get_skill(_SKILL).candidates] == [
        "1.2.0"
    ]


def test_proposal_identity_mismatches_are_rejected_before_commit(
    tmp_path: Path,
) -> None:
    service, store, _, _, _ = _seed(tmp_path)
    cases = [
        (
            lambda request: _skill_proposal(request, asset_name="other-skill"),
            "expected",
        ),
        (
            lambda request: _skill_proposal(request, base_version="2.0.0"),
            "expected",
        ),
        (
            lambda request: _skill_proposal(
                request, optimizer_id="other-optimizer"
            ),
            "does not match",
        ),
    ]
    for factory, match in cases:
        with pytest.raises(OptimizationError, match=match):
            service.optimize_skill(_SKILL, FakeOptimizer(factory))
    assert store.list_versions(AssetKind.SKILL, _SKILL) == ("1.0.0",)


def test_missing_version_is_rejected(tmp_path: Path) -> None:
    service, store, _, _, _ = _seed(tmp_path)
    optimizer = FakeOptimizer(lambda request: _skill_proposal(request, proposed_version=None))

    with pytest.raises(OptimizationError, match="no candidate version"):
        service.optimize_skill(_SKILL, optimizer)
    assert store.list_versions(AssetKind.SKILL, _SKILL) == ("1.0.0",)


def test_workflow_optimization_stages_pending_candidate(tmp_path: Path) -> None:
    service, store, _, _, workflows = _seed(tmp_path)
    optimizer = FakeOptimizer(_workflow_proposal, optimizer_id="fake-gepa")

    outcome = service.optimize_workflow(_WORKFLOW, optimizer)

    assert outcome.import_result.status == "pending"
    record = workflows.get_workflow(_WORKFLOW)
    assert record.release.current is not None
    assert record.release.current.version == "1.0.0"
    assert [item.version for item in record.candidates] == ["1.1.0"]
    candidate = record.candidates[0]
    assert candidate.origin is RevisionOrigin.OPTIMIZER
    assert candidate.proposed_by == "fake-gepa"
    request = optimizer.requests[0]
    assert request.asset_kind is AssetKind.WORKFLOW
    assert parse_workflow_bundle(
        store.read_revision(store.resolve_version(AssetKind.WORKFLOW, _WORKFLOW, "1.1.0"))
    ).steps[0].prompt == "Grade carefully."


def test_binary_asset_content_cannot_be_sent_to_optimizer(tmp_path: Path) -> None:
    service, _, _, _, _ = _seed(
        tmp_path,
        skill_files=_skill_files(
            extra={f"skills/{_SKILL}/assets/logo.bin": b"\xff\xfe"}
        ),
    )

    with pytest.raises(OptimizationError, match="UTF-8"):
        service.optimize_skill(_SKILL, FakeOptimizer(_skill_proposal))


def test_unknown_or_unreleased_assets_are_rejected(tmp_path: Path) -> None:
    store = GitContentStore(tmp_path / "repo")
    store.init()
    registry = InMemoryMetadataRegistry()
    service = OptimizationService(store, registry, clock=lambda: _NOW)
    optimizer = FakeOptimizer(_skill_proposal)

    with pytest.raises(OptimizationError, match="not registered"):
        service.optimize_skill(_SKILL, optimizer)
    with pytest.raises(OptimizationError, match="not registered"):
        service.optimize_workflow(_WORKFLOW, optimizer)


def _subprocess_optimizer(
    script: Path,
    *,
    optimizer_id: str | None = None,
    timeout_seconds: float = 600,
) -> SubprocessOptimizer:
    return SubprocessOptimizer(
        [sys.executable, str(script)],
        optimizer_id=optimizer_id,
        timeout_seconds=timeout_seconds,
    )


def _request() -> OptimizerRequest:
    return OptimizerRequest(
        asset_kind=AssetKind.SKILL,
        asset_name=_SKILL,
        base_version="1.0.0",
        base_files=_skill_text_files(),
    )


def test_subprocess_optimizer_parses_proposal_and_injects_id(
    tmp_path: Path,
) -> None:
    script = tmp_path / "optimizer.py"
    script.write_text(
        "import json, sys\n"
        "request = json.load(sys.stdin)\n"
        "files = dict(request['base_files'])\n"
        "path = next(path for path in files if path.endswith('/SKILL.md'))\n"
        "files[path] = files[path] + '\\nOptimized.\\n'\n"
        "print(json.dumps({\n"
        "  'asset_kind': request['asset_kind'],\n"
        "  'asset_name': request['asset_name'],\n"
        "  'base_version': request['base_version'],\n"
        "  'proposed_version': '1.1.0',\n"
        "  'files': files,\n"
        "  'rationale': 'Raise quality.',\n"
        "}))\n",
        encoding="utf-8",
    )
    optimizer = _subprocess_optimizer(script, optimizer_id="skillopt-wrapper")

    proposal = optimizer.propose(_request())

    assert optimizer.optimizer_id == "skillopt-wrapper"
    assert proposal.optimizer_id == "skillopt-wrapper"
    assert proposal.proposed_version == "1.1.0"
    assert "Optimized." in next(iter(proposal.files.values()))


def test_subprocess_optimizer_failure_modes(tmp_path: Path) -> None:
    exit_script = tmp_path / "exit.py"
    exit_script.write_text(
        "import sys\nsys.stderr.write('boom')\nsys.exit(3)\n", encoding="utf-8"
    )
    with pytest.raises(OptimizationError, match="exited 3"):
        _subprocess_optimizer(exit_script).propose(_request())

    json_script = tmp_path / "notjson.py"
    json_script.write_text("print('not json')\n", encoding="utf-8")
    with pytest.raises(OptimizationError, match="not JSON"):
        _subprocess_optimizer(json_script).propose(_request())

    invalid_script = tmp_path / "invalid.py"
    invalid_script.write_text(
        "import json\nprint(json.dumps({'asset_kind': 'skill'}))\n",
        encoding="utf-8",
    )
    with pytest.raises(OptimizationError, match="invalid"):
        _subprocess_optimizer(invalid_script).propose(_request())

    missing = SubprocessOptimizer(["definitely-not-a-real-optimizer"])
    with pytest.raises(OptimizationError, match="was not found"):
        missing.propose(_request())

    with pytest.raises(ValueError, match="non-empty"):
        SubprocessOptimizer([])
    with pytest.raises(ValueError, match="positive"):
        SubprocessOptimizer(["optimizer"], timeout_seconds=0)
