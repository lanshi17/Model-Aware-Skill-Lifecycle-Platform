"""AgentOpt family registry, contracts, adapters, and service."""

from __future__ import annotations

import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import ValidationError

from skill_registry.agentopt import (
    AgentOptComponent,
    AgentOptError,
    AgentOptService,
    ComponentStatus,
    EvalOptOptimizer,
    EvaluatorOptimizationProposal,
    EvaluatorOptimizationRequest,
    FreeHandHarness,
    Resource2SkillGenerator,
    SkillAnalysisReport,
    SkillAnalysisRequest,
    SkillGenerationProposal,
    SkillGenerationRequest,
    SkillLensAnalyzer,
    SkillOptOptimizer,
    SkillOptSleepOptimizer,
    UnsupportedAgentOptComponentError,
    component_specs,
    get_component_spec,
    require_connectable,
)
from skill_registry.domain.model import ModelProfile
from skill_registry.domain.revision import (
    ApprovalDecision,
    AssetKind,
    RevisionOrigin,
    ValidationOutcome,
)
from skill_registry.execution.models import TaskCase, TaskSet
from skill_registry.service import SkillService
from skill_registry.storage.git import GitContentStore
from skill_registry.storage.memory import InMemoryMetadataRegistry
from skill_registry.workflow_service import WorkflowService

_SKILL = "medical-literature"
_NOW = datetime(2026, 1, 1, tzinfo=UTC)


def _skill_files(body: str = "Use the protocol.") -> dict[str, str | bytes]:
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
    approve: bool = True,
    extra: dict[str, str | bytes] | None = None,
) -> tuple[GitContentStore, SkillService, WorkflowService, AgentOptService]:
    store = GitContentStore(tmp_path / "repo")
    store.init()
    registry = InMemoryMetadataRegistry()
    clock = lambda: _NOW  # noqa: E731
    skills = SkillService(store, registry, clock=clock)
    workflows = WorkflowService(store, registry, clock=clock)
    files = _skill_files()
    if extra is not None:
        files.update(extra)
    skills.import_skill(
        files,
        version="1.0.0",
        approval=_approval(AssetKind.SKILL, _SKILL, "1.0.0") if approve else None,
    )
    service = AgentOptService(store, registry, clock=clock)
    return store, skills, workflows, service


def _task_set() -> TaskSet:
    return TaskSet(
        task_set_id="medical-qa-v3",
        evaluator_id="grader-v1",
        cases=(TaskCase(id="c1", prompt="Summarize."),),
    )


def _analysis_request() -> SkillAnalysisRequest:
    return SkillAnalysisRequest(
        asset_name=_SKILL,
        base_version="1.0.0",
        files={f"skills/{_SKILL}/SKILL.md": "body"},
    )


def _generation_request(
    *, version: str | None = None
) -> SkillGenerationRequest:
    return SkillGenerationRequest(
        skill_name=_SKILL,
        version=version,
        resources={"notes.md": "some resource"},
    )


def _eval_request() -> EvaluatorOptimizationRequest:
    return EvaluatorOptimizationRequest(
        task_set=_task_set(),
        evaluator_spec={"kind": "rubric"},
    )


def _write_script(tmp_path: Path, name: str, source: str) -> str:
    path = tmp_path / name
    path.write_text(source, encoding="utf-8")
    return f"{sys.executable} {path}"


def test_component_registry_and_status_gating() -> None:
    specs = component_specs()
    by_component = {spec.component: spec for spec in specs}
    assert by_component[AgentOptComponent.SKILL_LENS].status is ComponentStatus.MAINLINE
    assert by_component[AgentOptComponent.SKILL_OPT].display_name == "SkillOpt"
    assert by_component[AgentOptComponent.RESOURCE2SKILL].role == "skill generation"
    assert by_component[AgentOptComponent.EVAL_OPT].status is ComponentStatus.MAINLINE
    assert (
        by_component[AgentOptComponent.SKILLOPT_SLEEP].status
        is ComponentStatus.AUXILIARY
    )
    assert by_component[AgentOptComponent.FREEHAND].role == "harness comparison"
    assert by_component[AgentOptComponent.ENV_OPT].status is ComponentStatus.NOT_CONNECTED

    assert get_component_spec("skill-opt").component is AgentOptComponent.SKILL_OPT
    assert require_connectable(AgentOptComponent.SKILL_LENS).display_name == "SkillLens"
    with pytest.raises(AgentOptError, match="unknown"):
        get_component_spec("not-a-component")
    with pytest.raises(UnsupportedAgentOptComponentError, match="not connected"):
        require_connectable(AgentOptComponent.ENV_OPT)


def test_model_validation_edges() -> None:
    with pytest.raises(ValidationError, match="keys must not be blank"):
        SkillAnalysisRequest(
            asset_name=_SKILL, base_version="1.0.0", files={" ": "x"}
        )
    with pytest.raises(ValidationError, match="component skill-lens"):
        SkillAnalysisReport(
            component=AgentOptComponent.SKILL_OPT,
            analyzer_id="lens",
            asset_name=_SKILL,
            base_version="1.0.0",
            summary="ok",
        )
    with pytest.raises(ValidationError, match="summary must not be blank"):
        SkillAnalysisReport(
            analyzer_id="lens",
            asset_name=_SKILL,
            base_version="1.0.0",
            summary=" ",
        )
    with pytest.raises(ValidationError, match="entries must not be blank"):
        SkillAnalysisReport(
            analyzer_id="lens",
            asset_name=_SKILL,
            base_version="1.0.0",
            summary="ok",
            findings=(" ",),
        )
    with pytest.raises(ValidationError, match="metrics values must be finite"):
        SkillAnalysisReport(
            analyzer_id="lens",
            asset_name=_SKILL,
            base_version="1.0.0",
            summary="ok",
            metrics={"quality": float("nan")},
        )
    with pytest.raises(ValidationError, match="keys must not be blank"):
        SkillGenerationRequest(
            skill_name=_SKILL, resources={" ": "notes"}
        )
    with pytest.raises(ValidationError, match="instructions must be non-blank"):
        SkillGenerationRequest(
            skill_name=_SKILL,
            resources={"notes.md": "notes"},
            instructions=" ",
        )
    with pytest.raises(ValidationError, match="keys must not be blank"):
        SkillGenerationProposal(
            skill_name=_SKILL,
            files={" ": "content"},
            rationale="why",
            generator_id="resource2skill",
        )
    with pytest.raises(ValidationError, match="value must not be blank"):
        SkillGenerationProposal(
            skill_name=_SKILL,
            files={"SKILL.md": "content"},
            rationale="why",
            generator_id=" ",
        )
    with pytest.raises(ValidationError, match="JSON-serializable"):
        EvaluatorOptimizationRequest(
            task_set=_task_set(),
            evaluator_spec={"bad": object()},
        )
    with pytest.raises(ValidationError, match="JSON-serializable"):
        EvaluatorOptimizationRequest(
            task_set=_task_set(),
            evaluator_spec={"kind": "rubric"},
            feedback={"bad": object()},
        )
    with pytest.raises(ValidationError, match="JSON-serializable"):
        EvaluatorOptimizationProposal(
            task_set_id="medical-qa-v3",
            evaluator_id="grader-v2",
            evaluator_spec={"bad": object()},
            rationale="why",
            optimizer_id="evalopt",
        )
    with pytest.raises(ValidationError, match="value must not be blank"):
        EvaluatorOptimizationProposal(
            task_set_id="medical-qa-v3",
            evaluator_id="grader-v2",
            evaluator_spec={"kind": "rubric"},
            rationale="why",
            optimizer_id=" ",
        )


def test_adapters_success_paths(tmp_path: Path) -> None:
    lens_command = _write_script(
        tmp_path,
        "lens.py",
        "import json, sys\n"
        "request = json.load(sys.stdin)\n"
        "print(json.dumps({\n"
        "  'analyzer_id': 'lens-wrapper',\n"
        "  'asset_name': request['asset_name'],\n"
        "  'base_version': request['base_version'],\n"
        "  'summary': 'Looks clear',\n"
        "  'findings': ['One issue'],\n"
        "  'recommendations': ['Clarify'],\n"
        "  'metrics': {'clarity': 0.8},\n"
        "}))\n",
    )
    analyzer = SkillLensAnalyzer(
        lens_command.split(), analyzer_id="lens-wrapper"
    )
    report = analyzer.analyze(_analysis_request())
    assert analyzer.analyzer_id == "lens-wrapper"
    assert report.summary == "Looks clear"
    assert report.metrics["clarity"] == 0.8

    generator_command = _write_script(
        tmp_path,
        "resource2skill.py",
        "import json, sys\n"
        "request = json.load(sys.stdin)\n"
        "print(json.dumps({\n"
        "  'skill_name': request['skill_name'],\n"
        "  'version': request.get('version'),\n"
        "  'files': {'skills/' + request['skill_name'] + '/SKILL.md': "
        "'---\\nname: ' + request['skill_name'] + '\\ndescription: d\\n---\\nbody\\n'},\n"
        "  'rationale': 'generated',\n"
        "  'generator_id': 'r2s-wrapper',\n"
        "}))\n",
    )
    generator = Resource2SkillGenerator(
        generator_command.split(), generator_id="r2s-wrapper"
    )
    proposal = generator.generate(_generation_request(version="1.0.0"))
    assert generator.generator_id == "r2s-wrapper"
    assert proposal.skill_name == _SKILL

    evalopt_command = _write_script(
        tmp_path,
        "evalopt.py",
        "import json, sys\n"
        "request = json.load(sys.stdin)\n"
        "print(json.dumps({\n"
        "  'task_set_id': request['task_set']['task_set_id'],\n"
        "  'evaluator_id': 'grader-v2',\n"
        "  'evaluator_spec': {'kind': 'rubric-v2'},\n"
        "  'rationale': 'better rubric',\n"
        "  'optimizer_id': 'evalopt-wrapper',\n"
        "}))\n",
    )
    evalopt = EvalOptOptimizer(
        evalopt_command.split(), optimizer_id="evalopt-wrapper"
    )
    eval_report = evalopt.optimize(_eval_request())
    assert evalopt.optimizer_id == "evalopt-wrapper"
    assert eval_report.evaluator_id == "grader-v2"

    assert SkillOptOptimizer(["skillopt"], optimizer_id="opt").optimizer_id == "opt"
    assert SkillOptSleepOptimizer(["sleep"]).optimizer_id == "skillopt-sleep"
    assert FreeHandHarness(["freehand"]).harness_id == "freehand"

    with pytest.raises(ValueError, match="non-empty"):
        SkillLensAnalyzer([])
    with pytest.raises(ValueError, match="positive"):
        Resource2SkillGenerator(["x"], timeout_seconds=0)


def test_subprocess_adapter_error_paths(tmp_path: Path) -> None:
    with pytest.raises(AgentOptError, match="was not found"):
        SkillLensAnalyzer(["definitely-not-a-real-command"]).analyze(
            _analysis_request()
        )

    timeout_script = tmp_path / "timeout.py"
    timeout_script.write_text("import time; time.sleep(5)\n", encoding="utf-8")
    with pytest.raises(AgentOptError, match="exceeded"):
        SkillLensAnalyzer(
            [sys.executable, str(timeout_script)], timeout_seconds=0.01
        ).analyze(_analysis_request())

    exit_script = _write_script(
        tmp_path,
        "exit.py",
        "import sys\nsys.stderr.write('boom')\nsys.exit(3)\n",
    )
    with pytest.raises(AgentOptError, match="exited 3: boom"):
        SkillLensAnalyzer(exit_script.split()).analyze(_analysis_request())

    silent_exit = _write_script(
        tmp_path, "silent_exit.py", "import sys\nsys.exit(2)\n"
    )
    with pytest.raises(AgentOptError, match="exited 2: no output"):
        SkillLensAnalyzer(silent_exit.split()).analyze(_analysis_request())

    blank = _write_script(tmp_path, "blank.py", "pass\n")
    with pytest.raises(AgentOptError, match="printed nothing"):
        SkillLensAnalyzer(blank.split()).analyze(_analysis_request())

    not_json = _write_script(tmp_path, "not_json.py", "print('oops')\n")
    with pytest.raises(AgentOptError, match="not JSON"):
        SkillLensAnalyzer(not_json.split()).analyze(_analysis_request())

    not_object = _write_script(tmp_path, "not_object.py", "print('[]')\n")
    with pytest.raises(AgentOptError, match="must be a JSON object"):
        SkillLensAnalyzer(not_object.split()).analyze(_analysis_request())

    invalid_report = _write_script(
        tmp_path, "invalid_report.py", "import json\nprint(json.dumps({'x': 1}))\n"
    )
    with pytest.raises(AgentOptError, match="report is invalid"):
        SkillLensAnalyzer(invalid_report.split()).analyze(_analysis_request())

    mismatch_report = _write_script(
        tmp_path,
        "mismatch_report.py",
        "import json, sys\n"
        "request = json.load(sys.stdin)\n"
        "print(json.dumps({\n"
        "  'analyzer_id': 'lens',\n"
        "  'asset_name': 'other-skill',\n"
        "  'base_version': request['base_version'],\n"
        "  'summary': 'ok',\n"
        "}))\n",
    )
    with pytest.raises(AgentOptError, match="does not match"):
        SkillLensAnalyzer(mismatch_report.split()).analyze(_analysis_request())

    invalid_generation = _write_script(
        tmp_path, "invalid_generation.py", "print('{}')\n"
    )
    with pytest.raises(AgentOptError, match="proposal is invalid"):
        Resource2SkillGenerator(invalid_generation.split()).generate(
            _generation_request()
        )

    mismatch_generation = _write_script(
        tmp_path,
        "mismatch_generation.py",
        "import json, sys\n"
        "request = json.load(sys.stdin)\n"
        "print(json.dumps({\n"
        "  'skill_name': 'other-skill',\n"
        "  'files': {'SKILL.md': 'x'},\n"
        "  'rationale': 'r',\n"
        "  'generator_id': 'g',\n"
        "}))\n",
    )
    with pytest.raises(AgentOptError, match="skill_name"):
        Resource2SkillGenerator(mismatch_generation.split()).generate(
            _generation_request()
        )

    version_mismatch_generation = _write_script(
        tmp_path,
        "version_mismatch_generation.py",
        "import json, sys\n"
        "request = json.load(sys.stdin)\n"
        "print(json.dumps({\n"
        "  'skill_name': request['skill_name'],\n"
        "  'version': '2.0.0',\n"
        "  'files': {'SKILL.md': 'x'},\n"
        "  'rationale': 'r',\n"
        "  'generator_id': 'g',\n"
        "}))\n",
    )
    with pytest.raises(AgentOptError, match="version"):
        Resource2SkillGenerator(version_mismatch_generation.split()).generate(
            _generation_request(version="1.0.0")
        )

    invalid_evalopt = _write_script(
        tmp_path, "invalid_evalopt.py", "print('{}')\n"
    )
    with pytest.raises(AgentOptError, match="proposal is invalid"):
        EvalOptOptimizer(invalid_evalopt.split()).optimize(_eval_request())

    mismatch_evalopt = _write_script(
        tmp_path,
        "mismatch_evalopt.py",
        "import json\n"
        "print(json.dumps({\n"
        "  'task_set_id': 'other-task',\n"
        "  'evaluator_id': 'g2',\n"
        "  'evaluator_spec': {'kind': 'r'},\n"
        "  'rationale': 'why',\n"
        "  'optimizer_id': 'e',\n"
        "}))\n",
    )
    with pytest.raises(AgentOptError, match="task_set_id"):
        EvalOptOptimizer(mismatch_evalopt.split()).optimize(_eval_request())

    with pytest.raises(AgentOptError, match="exceeded"):
        SkillLensAnalyzer(
            [sys.executable, str(timeout_script)], timeout_seconds=0.01
        ).analyze(_analysis_request())

    original_run = subprocess.run

    def fake_timeout(*_: object, **__: object) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired("skill-lens", 1)

    subprocess.run = fake_timeout  # type: ignore[assignment]
    try:
        with pytest.raises(AgentOptError, match="exceeded 1s"):
            SkillLensAnalyzer(["lens"], timeout_seconds=1).analyze(
                _analysis_request()
            )
    finally:
        subprocess.run = original_run


class FakeAnalyzer:
    def __init__(
        self,
        result: SkillAnalysisReport | None = None,
        *,
        error: Exception | None = None,
    ) -> None:
        self._result = result
        self._error = error
        self.requests: list[SkillAnalysisRequest] = []

    @property
    def analyzer_id(self) -> str:
        return "fake-lens"

    def analyze(self, request: SkillAnalysisRequest) -> SkillAnalysisReport:
        self.requests.append(request)
        if self._error is not None:
            raise self._error
        assert self._result is not None
        return self._result


class FakeGenerator:
    def __init__(
        self,
        proposal: SkillGenerationProposal,
        *,
        error: Exception | None = None,
    ) -> None:
        self._proposal = proposal
        self._error = error
        self.requests: list[SkillGenerationRequest] = []

    @property
    def generator_id(self) -> str:
        return "fake-r2s"

    def generate(
        self, request: SkillGenerationRequest
    ) -> SkillGenerationProposal:
        self.requests.append(request)
        if self._error is not None:
            raise self._error
        return self._proposal


class FakeEvaluatorOptimizer:
    def __init__(
        self,
        proposal: EvaluatorOptimizationProposal,
        *,
        error: Exception | None = None,
    ) -> None:
        self._proposal = proposal
        self._error = error
        self.requests: list[EvaluatorOptimizationRequest] = []

    @property
    def optimizer_id(self) -> str:
        return "fake-evalopt"

    def optimize(
        self, request: EvaluatorOptimizationRequest
    ) -> EvaluatorOptimizationProposal:
        self.requests.append(request)
        if self._error is not None:
            raise self._error
        return self._proposal


def _report(
    *,
    asset_name: str = _SKILL,
    base_version: str = "1.0.0",
) -> SkillAnalysisReport:
    return SkillAnalysisReport(
        analyzer_id="fake-lens",
        asset_name=asset_name,
        base_version=base_version,
        summary="Clear skill",
        findings=("One finding",),
        recommendations=("One recommendation",),
        metrics={"clarity": 0.9},
    )


def _generated_proposal(
    *,
    skill_name: str = _SKILL,
    version: str | None = "1.1.0",
) -> SkillGenerationProposal:
    return SkillGenerationProposal(
        skill_name=skill_name,
        version=version,
        files={
            f"skills/{skill_name}/SKILL.md": (
                "---\n"
                f"name: {skill_name}\n"
                "description: Generated skill.\n"
                "---\n"
                "# Instructions\n"
                "\n"
                "Use generated rules.\n"
            )
        },
        rationale="Distilled from notes.",
        generator_id="fake-r2s",
    )


def _evaluator_proposal() -> EvaluatorOptimizationProposal:
    return EvaluatorOptimizationProposal(
        task_set_id="medical-qa-v3",
        evaluator_id="grader-v2",
        evaluator_spec={"kind": "rubric-v2"},
        rationale="Improved rubric",
        optimizer_id="fake-evalopt",
    )


def test_agentopt_service_analysis_paths(tmp_path: Path) -> None:
    _, skills, _, service = _seed(tmp_path)
    analyzer = FakeAnalyzer(_report())
    task_set = _task_set()
    report = service.analyze_skill(
        _SKILL,
        analyzer,
        task_set=task_set,
        metadata={"suite": "cli"},
    )
    assert report.summary == "Clear skill"
    assert analyzer.requests[0].base_version == "1.0.0"
    assert analyzer.requests[0].task_set == task_set
    assert analyzer.requests[0].metadata == {"suite": "cli"}
    assert service.analyze_skill(_SKILL, analyzer, version="1.0.0").summary
    with pytest.raises(AgentOptError, match="no released version"):
        service.analyze_skill(_SKILL, analyzer, version="9.9.9")

    _, _, _, pending_service = _seed(
        tmp_path / "pending", approve=False
    )
    with pytest.raises(AgentOptError, match="no released revision"):
        pending_service.analyze_skill(_SKILL, analyzer)

    _, _, _, binary_service = _seed(
        tmp_path / "binary",
        extra={f"skills/{_SKILL}/assets/blob.bin": b"\xff\xfe"},
    )
    with pytest.raises(AgentOptError, match="not UTF-8"):
        binary_service.analyze_skill(_SKILL, analyzer)

    assert skills.get_skill(_SKILL).name == _SKILL


def test_agentopt_service_generation_paths(tmp_path: Path) -> None:
    store, skills, _, service = _seed(tmp_path)
    generator = FakeGenerator(_generated_proposal(version="1.1.0"))
    outcome = service.generate_skill(
        _SKILL,
        generator,
        resources={"notes.md": "notes"},
        instructions="Use concise style.",
        target_model=ModelProfile(
            model_id="claude-next",
            provider="test",
            display_name="Claude Next",
            context_window=1000,
            max_output_tokens=100,
        ),
        metadata={"suite": "cli"},
    )
    assert outcome.import_result.status == "pending"
    assert outcome.import_result.candidate.origin is RevisionOrigin.OPTIMIZER
    assert outcome.import_result.candidate.version == "1.1.0"
    assert store.list_versions(AssetKind.SKILL, _SKILL) == ("1.0.0", "1.1.0")
    request = generator.requests[0]
    assert request.instructions == "Use concise style."
    assert request.metadata == {"suite": "cli"}

    explicit = FakeGenerator(
        _generated_proposal(skill_name="new-skill", version=None)
    )
    outcome2 = service.generate_skill(
        "new-skill",
        explicit,
        resources={"notes.md": "notes"},
        version="0.1.0",
    )
    assert outcome2.import_result.candidate.version == "0.1.0"

    mismatch = FakeGenerator(
        _generated_proposal(skill_name="another-skill", version="2.0.0")
    )
    with pytest.raises(AgentOptError, match="version does not match"):
        service.generate_skill(
            "another-skill",
            mismatch,
            resources={"notes.md": "notes"},
            version="1.0.0",
        )

    missing = FakeGenerator(
        _generated_proposal(skill_name="missing-version", version=None)
    )
    with pytest.raises(AgentOptError, match="no skill version"):
        service.generate_skill(
            "missing-version", missing, resources={"notes.md": "notes"}
        )

    wrong_name = FakeGenerator(
        _generated_proposal(skill_name="unexpected-skill", version="1.0.0")
    )
    with pytest.raises(AgentOptError, match="skill_name"):
        service.generate_skill(
            "expected-skill", wrong_name, resources={"notes.md": "notes"}
        )

    assert skills.get_skill(_SKILL) is not None
    assert store.resolve_version(AssetKind.SKILL, _SKILL, "1.1.0").path == (
        f"skills/{_SKILL}"
    )


def test_agentopt_service_optimize_evaluator(tmp_path: Path) -> None:
    _, _, _, service = _seed(tmp_path)
    optimizer = FakeEvaluatorOptimizer(_evaluator_proposal())
    proposal = service.optimize_evaluator(
        optimizer,
        _task_set(),
        {"kind": "rubric"},
        feedback={"quality": 0.4},
        metadata={"suite": "cli"},
    )
    assert proposal.evaluator_id == "grader-v2"
    assert optimizer.requests[0].feedback == {"quality": 0.4}
    assert optimizer.requests[0].metadata == {"suite": "cli"}
    assert isinstance(proposal, EvaluatorOptimizationProposal)


def test_agentopt_service_ignores_non_object_helpers_coverage(
    tmp_path: Path,
) -> None:
    _, _, _, service = _seed(tmp_path)
    analyzer = FakeAnalyzer(_report())
    report = service.analyze_skill(_SKILL, analyzer, metadata=None)
    assert report.asset_name == _SKILL
    assert analyzer.requests[0].task_set is None
