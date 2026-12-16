"""CLI extension tests: AgentOpt components, runtimes, and evolution experiments."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

from skill_registry.agents import configured_agent_roots
from skill_registry.cli import main

_SKILL = "medical-literature"
_WORKFLOW = "review-pipeline"


def _write_skill(root: Path, name: str = _SKILL) -> Path:
    skill_dir = root / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(
        "---\n"
        f"name: {name}\n"
        f"description: {name} sample skill.\n"
        "---\n"
        "# Instructions\n"
        "\n"
        "Use the protocol.\n",
        encoding="utf-8",
    )
    return skill_dir


def _write_workflow(path: Path) -> Path:
    path.write_text(
        json.dumps(
            {
                "name": _WORKFLOW,
                "description": "Grade evidence.",
                "steps": [{"step_id": "grade", "prompt": "Grade evidence."}],
            }
        ),
        encoding="utf-8",
    )
    return path


def _write_model(path: Path) -> Path:
    path.write_text(
        json.dumps(
            {
                "model_id": "claude-next",
                "provider": "test",
                "display_name": "Claude Next",
                "context_window": 1000,
                "max_output_tokens": 100,
            }
        ),
        encoding="utf-8",
    )
    return path


def _write_task_set(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    (path / "evaluator.json").write_text(
        '{"evaluator_id": "grader-v1"}', encoding="utf-8"
    )
    (path / "cases.json").write_text(
        json.dumps({"cases": [{"id": "c1", "prompt": "Summarize."}]}),
        encoding="utf-8",
    )
    return path


def _write_script(tmp_path: Path, name: str, source: str) -> str:
    path = tmp_path / name
    path.write_text(source, encoding="utf-8")
    return f"{sys.executable} {path}"


def _optimizer_command(tmp_path: Path, name: str = "optimizer.py") -> str:
    return _write_script(
        tmp_path,
        name,
        "import json, sys\n"
        "request = json.load(sys.stdin)\n"
        "files = dict(request['base_files'])\n"
        "if request['asset_kind'] == 'skill':\n"
        "    path = next(p for p in files if p.endswith('/SKILL.md'))\n"
        "    files[path] = files[path].replace('Use the protocol.', 'Optimized rules.')\n"
        "else:\n"
        "    path = next(p for p in files if p.endswith('/workflow.json'))\n"
        "    payload = json.loads(files[path])\n"
        "    payload['steps'][0]['prompt'] = 'Grade carefully.'\n"
        "    files[path] = json.dumps(payload)\n"
        "print(json.dumps({\n"
        "  'asset_kind': request['asset_kind'],\n"
        "  'asset_name': request['asset_name'],\n"
        "  'base_version': request['base_version'],\n"
        "  'proposed_version': '1.1.0',\n"
        "  'files': files,\n"
        "  'rationale': 'Improve quality.',\n"
        "}))\n",
    )


def _seed_skill(tmp_path: Path) -> tuple[Path, Path]:
    root = tmp_path / "skills"
    skill = _write_skill(root)
    repo = tmp_path / "repo"
    database = tmp_path / "registry.db"
    assert (
        main(
            [
                "import",
                str(skill),
                "--version",
                "1.0.0",
                "--approve",
                "--reviewer",
                "reviewer",
                "--repo",
                str(repo),
                "--database",
                str(database),
            ]
        )
        == 0
    )
    return repo, database


def _seed_workflow(tmp_path: Path) -> tuple[Path, Path]:
    workflow = _write_workflow(tmp_path / "workflow.json")
    repo = tmp_path / "repo"
    database = tmp_path / "registry.db"
    assert (
        main(
            [
                "workflow",
                "import",
                str(workflow),
                "--version",
                "1.0.0",
                "--approve",
                "--reviewer",
                "reviewer",
                "--repo",
                str(repo),
                "--database",
                str(database),
            ]
        )
        == 0
    )
    return repo, database


def _storage_args(repo: Path, database: Path, experiments: Path) -> list[str]:
    return [
        "--repo",
        str(repo),
        "--database",
        str(database),
        "--experiments-db",
        str(experiments),
    ]


def _last_json(capsys: pytest.CaptureFixture[str]) -> Any:
    return json.loads(capsys.readouterr().out)


def test_agentopt_list_and_runtime_profiles(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert main(["agentopt", "list"]) == 0
    text = capsys.readouterr().out
    assert "skill-lens\tmainline\tSkillLens\tskill analysis" in text
    assert "env-opt\tnot-connected\tEnvOpt" in text

    assert main(["agentopt", "components", "--json"]) == 0
    specs = _last_json(capsys)
    assert {item["component"] for item in specs} >= {
        "skill-lens",
        "skill-opt",
        "resource2skill",
        "eval-opt",
        "skillopt-sleep",
        "freehand",
        "env-opt",
    }

    monkeypatch.setenv("HOME", str(tmp_path))
    assert main(["runtimes", "list"]) == 0
    runtimes_text = capsys.readouterr().out
    assert "agentscope\tAgentScope" in runtimes_text
    assert main(["runtimes", "list", "--json"]) == 0
    profiles = _last_json(capsys)
    assert [profile["runtime_id"] for profile in profiles] == [
        "claude",
        "codex",
        "opencode",
        "agentscope",
    ]
    assert profiles[-1]["skills_root"] == str(tmp_path / ".agentscope" / "skills")

    assert main(["runtimes", "show", "agentscope"]) == 0
    assert "AgentScope" in capsys.readouterr().out
    assert main(["runtimes", "show", "agentscope", "--json"]) == 0
    assert _last_json(capsys)["runtime_id"] == "agentscope"
    assert main(["runtimes", "show", "missing"]) == 1
    captured = capsys.readouterr()
    assert "unknown runtime" in captured.err


def test_configured_roots_include_agentscope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("SKILL_REGISTRY_AGENT_ROOTS", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".agentscope" / "skills").mkdir(parents=True)
    specs = configured_agent_roots()
    assert [spec.name for spec in specs] == ["agentscope"]
    assert specs[0].path == tmp_path / ".agentscope" / "skills"


def test_evolution_optimize_skill_and_decide(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, database = _seed_skill(tmp_path)
    capsys.readouterr()
    experiments = tmp_path / "experiments.db"
    output = tmp_path / "experiment.json"
    optimizer = _optimizer_command(tmp_path)
    model = _write_model(tmp_path / "model.json")
    task_set = _write_task_set(tmp_path / "medical-qa-v3")
    feedback = tmp_path / "feedback.json"
    feedback.write_text('{"quality": 0.4}', encoding="utf-8")
    storage = _storage_args(repo, database, experiments)

    assert (
        main(
            [
                "evolution",
                "optimize",
                _SKILL,
                "--component",
                "skill-opt",
                "--optimizer-command",
                optimizer,
                "--optimizer-id",
                "skillopt-wrapper",
                "--target-model",
                str(model),
                "--task-set",
                str(task_set),
                "--feedback",
                str(feedback),
                "--metadata",
                "suite=cli",
                "--output",
                str(output),
                "--json",
                *storage,
            ]
        )
        == 0
    )
    experiment = _last_json(capsys)
    assert experiment["status"] == "pending"
    assert experiment["component"] == "skill-opt"
    assert experiment["candidate_version"] == "1.1.0"
    assert experiment["details"]["optimizer_id"] == "skillopt-wrapper"
    experiment_id = experiment["experiment_id"]
    assert json.loads(output.read_text(encoding="utf-8"))[
        "experiment_id"
    ] == experiment_id

    assert main(["evolution", "list", *storage]) == 0
    assert experiment_id in capsys.readouterr().out
    assert main(["evolution", "list", "--json", *storage]) == 0
    listed = _last_json(capsys)
    assert [item["experiment_id"] for item in listed] == [experiment_id]
    assert main(["evolution", "show", experiment_id, *storage]) == 0
    assert experiment_id in capsys.readouterr().out
    assert main(["evolution", "show", experiment_id, "--json", *storage]) == 0
    assert _last_json(capsys)["status"] == "pending"

    assert (
        main(
            [
                "evolution",
                "decide",
                experiment_id,
                "--reviewer",
                "reviewer",
                "--reason",
                "looks good",
                "--json",
                *storage,
            ]
        )
        == 0
    )
    decided = _last_json(capsys)
    assert decided["status"] == "approved"
    assert decided["reviewer"] == "reviewer"
    assert decided["rationale"] == "looks good"

    failing = _write_script(
        tmp_path, "fail.py", "import sys\nsys.exit(2)\n"
    )
    assert (
        main(
            [
                "evolution",
                "optimize",
                _SKILL,
                "--component",
                "skill-opt",
                "--optimizer-command",
                failing,
                "--no-usage",
                "--json",
                *storage,
            ]
        )
        == 1
    )
    failed = _last_json(capsys)
    assert failed["status"] == "failed"
    assert "error" in failed["details"]


def test_evolution_workflow_optimize_and_reject(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, database = _seed_workflow(tmp_path)
    capsys.readouterr()
    experiments = tmp_path / "experiments.db"
    optimizer = _optimizer_command(tmp_path, "workflow_optimizer.py")
    storage = _storage_args(repo, database, experiments)

    assert (
        main(
            [
                "evolution",
                "optimize",
                _WORKFLOW,
                "--kind",
                "workflow",
                "--component",
                "skillopt-sleep",
                "--optimizer-command",
                optimizer,
                "--json",
                *storage,
            ]
        )
        == 0
    )
    experiment = _last_json(capsys)
    assert experiment["status"] == "pending"
    assert experiment["component"] == "skillopt-sleep"
    assert experiment["asset_kind"] == "workflow"
    experiment_id = experiment["experiment_id"]

    assert (
        main(
            [
                "evolution",
                "decide",
                experiment_id,
                "--reviewer",
                "reviewer",
                "--reject",
                "--reason",
                "not ready",
                "--json",
                *storage,
            ]
        )
        == 0
    )
    assert _last_json(capsys)["status"] == "rejected"


def test_evolution_analyze_generate_and_evaluator(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, database = _seed_skill(tmp_path)
    capsys.readouterr()
    experiments = tmp_path / "experiments.db"
    storage = _storage_args(repo, database, experiments)
    model = _write_model(tmp_path / "model.json")
    task_set = _write_task_set(tmp_path / "medical-qa-v3")

    lens = _write_script(
        tmp_path,
        "lens.py",
        "import json, sys\n"
        "request = json.load(sys.stdin)\n"
        "print(json.dumps({\n"
        "  'analyzer_id': 'lens-wrapper',\n"
        "  'asset_name': request['asset_name'],\n"
        "  'base_version': request['base_version'],\n"
        "  'summary': 'Clear skill',\n"
        "  'findings': ['One finding'],\n"
        "  'recommendations': ['One recommendation'],\n"
        "  'metrics': {'clarity': 0.9},\n"
        "}))\n",
    )
    output = tmp_path / "analysis.json"
    assert (
        main(
            [
                "evolution",
                "analyze",
                _SKILL,
                "--lens-command",
                lens,
                "--analyzer-id",
                "lens-wrapper",
                "--version",
                "1.0.0",
                "--task-set",
                str(task_set),
                "--metadata",
                "suite=cli",
                "--output",
                str(output),
                "--json",
                *storage,
            ]
        )
        == 0
    )
    analysis = _last_json(capsys)
    assert analysis["status"] == "succeeded"
    assert analysis["component"] == "skill-lens"
    assert analysis["details"]["analyzer_id"] == "lens-wrapper"
    assert json.loads(output.read_text(encoding="utf-8"))["status"] == "succeeded"

    failing = _write_script(tmp_path, "fail.py", "import sys\nsys.exit(2)\n")
    assert (
        main(
            [
                "evolution",
                "analyze",
                _SKILL,
                "--lens-command",
                failing,
                "--json",
                *storage,
            ]
        )
        == 1
    )
    assert _last_json(capsys)["status"] == "failed"

    generator = _write_script(
        tmp_path,
        "generator.py",
        "import json, sys\n"
        "request = json.load(sys.stdin)\n"
        "name = request['skill_name']\n"
        "version = request.get('version') or '1.2.0'\n"
        "body = ('---\\nname: ' + name + '\\ndescription: Generated.\\n---\\n'\n"
        "        '# Instructions\\n\\nGenerated rules.\\n')\n"
        "print(json.dumps({\n"
        "  'skill_name': name,\n"
        "  'version': version,\n"
        "  'files': {'skills/' + name + '/SKILL.md': body},\n"
        "  'rationale': 'Distilled',\n"
        "  'generator_id': 'r2s-wrapper',\n"
        "}))\n",
    )
    resource = tmp_path / "notes.md"
    resource.write_text("Useful notes", encoding="utf-8")
    generated_output = tmp_path / "generate.json"
    assert (
        main(
            [
                "evolution",
                "generate",
                _SKILL,
                "--version",
                "1.3.0",
                "--generator-command",
                generator,
                "--generator-id",
                "r2s-wrapper",
                "--resource",
                str(resource),
                "--instructions",
                "Use concise style.",
                "--target-model",
                str(model),
                "--metadata",
                "suite=cli",
                "--output",
                str(generated_output),
                "--json",
                *storage,
            ]
        )
        == 0
    )
    generated = _last_json(capsys)
    assert generated["status"] == "pending"
    assert generated["component"] == "resource2skill"
    assert generated["candidate_version"] == "1.3.0"
    assert json.loads(
        generated_output.read_text(encoding="utf-8")
    )["experiment_id"] == generated["experiment_id"]

    duplicate_dir = tmp_path / "other"
    duplicate_dir.mkdir()
    duplicate = duplicate_dir / "notes.md"
    duplicate.write_text("more notes", encoding="utf-8")
    assert (
        main(
            [
                "evolution",
                "generate",
                "new-skill",
                "--version",
                "0.1.0",
                "--generator-command",
                generator,
                "--resource",
                str(resource),
                "--resource",
                str(duplicate),
                *storage,
            ]
        )
        == 1
    )
    assert "duplicate resource" in capsys.readouterr().err

    binary = tmp_path / "notes.bin"
    binary.write_bytes(b"\xff\xfe")
    assert (
        main(
            [
                "evolution",
                "generate",
                "new-skill",
                "--generator-command",
                generator,
                "--resource",
                str(binary),
                *storage,
            ]
        )
        == 1
    )
    assert "not UTF-8" in capsys.readouterr().err

    evaluator_spec = tmp_path / "evaluator-spec.json"
    evaluator_spec.write_text('{"kind": "rubric"}', encoding="utf-8")
    evaluator_feedback = tmp_path / "evaluator-feedback.json"
    evaluator_feedback.write_text('{"quality": 0.4}', encoding="utf-8")
    evalopt = _write_script(
        tmp_path,
        "evalopt.py",
        "import json, sys\n"
        "request = json.load(sys.stdin)\n"
        "print(json.dumps({\n"
        "  'task_set_id': request['task_set']['task_set_id'],\n"
        "  'evaluator_id': 'grader-v2',\n"
        "  'evaluator_spec': {'kind': 'rubric-v2'},\n"
        "  'rationale': 'Better rubric',\n"
        "  'optimizer_id': 'evalopt-wrapper',\n"
        "}))\n",
    )
    evaluator_output = tmp_path / "evaluator.json"
    assert (
        main(
            [
                "evolution",
                "optimize-evaluator",
                "--task-set",
                str(task_set),
                "--evaluator-spec",
                str(evaluator_spec),
                "--evalopt-command",
                evalopt,
                "--optimizer-id",
                "evalopt-wrapper",
                "--feedback",
                str(evaluator_feedback),
                "--metadata",
                "suite=cli",
                "--output",
                str(evaluator_output),
                "--json",
                *storage,
            ]
        )
        == 0
    )
    evaluator = _last_json(capsys)
    assert evaluator["status"] == "succeeded"
    assert evaluator["details"]["evaluator_id"] == "grader-v2"
    assert json.loads(evaluator_output.read_text(encoding="utf-8"))[
        "experiment_id"
    ] == evaluator["experiment_id"]

    bad_spec = tmp_path / "bad-spec.json"
    bad_spec.write_text("[]", encoding="utf-8")
    assert (
        main(
            [
                "evolution",
                "optimize-evaluator",
                "--task-set",
                str(task_set),
                "--evaluator-spec",
                str(bad_spec),
                "--evalopt-command",
                evalopt,
                *storage,
            ]
        )
        == 1
    )
    assert "must contain a JSON object" in capsys.readouterr().err


def test_evolution_list_errors_and_input_validation(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, database = _seed_skill(tmp_path)
    capsys.readouterr()
    storage = _storage_args(repo, database, tmp_path / "experiments.db")

    assert main(["evolution", "list", *storage]) == 0
    assert "no evolution experiments" in capsys.readouterr().out
    assert main(["evolution", "list", "--json", *storage]) == 0
    assert _last_json(capsys) == []
    assert main(["evolution", "show", "missing", *storage]) == 1
    assert "does not exist" in capsys.readouterr().err

    optimizer = _optimizer_command(tmp_path)
    assert (
        main(
            [
                "evolution",
                "optimize",
                _SKILL,
                "--optimizer-command",
                optimizer,
                "--metadata",
                "broken",
                *storage,
            ]
        )
        == 1
    )
    assert "NAME=VALUE" in capsys.readouterr().err

    bad_feedback = tmp_path / "bad-feedback.json"
    bad_feedback.write_text("{", encoding="utf-8")
    assert (
        main(
            [
                "evolution",
                "optimize",
                _SKILL,
                "--optimizer-command",
                optimizer,
                "--feedback",
                str(bad_feedback),
                *storage,
            ]
        )
        == 1
    )
    assert "not valid JSON" in capsys.readouterr().err

    assert (
        main(
            [
                "evolution",
                "decide",
                "missing",
                "--reviewer",
                "reviewer",
                *storage,
            ]
        )
        == 1
    )
    assert "does not exist" in capsys.readouterr().err
