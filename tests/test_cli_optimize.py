"""CLI optimize: external proposals become pending candidates only."""

from __future__ import annotations

import json
import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from skill_lifecycle.cli import main
from skill_lifecycle.events import EventKind, EventLedger

_NAME = "medical-literature"
_WORKFLOW = "review-pipeline"


def _write_skill(root: Path, body: str = "Use the protocol.") -> Path:
    skill_dir = root / _NAME
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(
        "---\n"
        f"name: {_NAME}\n"
        "description: Search and grade medical literature.\n"
        "---\n"
        "# Instructions\n"
        "\n"
        f"{body}\n",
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


def _write_feedback(path: Path) -> Path:
    path.write_text('{"quality": 0.4}', encoding="utf-8")
    return path


def _write_skill_optimizer(path: Path) -> str:
    path.write_text(
        "import json, sys\n"
        "request = json.load(sys.stdin)\n"
        "assert request['metadata'] == {'suite': 'cli'}\n"
        "assert request['feedback'] == {'quality': 0.4}\n"
        "assert request['target_model']['model_id'] == 'claude-next'\n"
        "assert request['task_set']['task_set_id'] == 'medical-qa-v3'\n"
        "assert request['usage']['skill'] == 'medical-literature'\n"
        "assert request['usage']['calls'] == 2\n"
        "assert abs(request['usage']['search_bias'] - 0.5) < 1e-9\n"
        "assert request['usage']['search_hits'] == 1\n"
        "assert request['usage']['search_top_hits'] == 1\n"
        "files = dict(request['base_files'])\n"
        "path = next(path for path in files if path.endswith('/SKILL.md'))\n"
        "files[path] = files[path].replace('Use the protocol.', 'Optimized rules.')\n"
        "print(json.dumps({\n"
        "  'asset_kind': 'skill',\n"
        "  'asset_name': request['asset_name'],\n"
        "  'base_version': request['base_version'],\n"
        "  'proposed_version': '1.1.0',\n"
        "  'files': files,\n"
        "  'rationale': 'Raise quality.',\n"
        "  'optimizer_id': 'skillopt-wrapper',\n"
        "}))\n",
        encoding="utf-8",
    )
    return f"{sys.executable} {path}"


def _write_workflow_optimizer(path: Path) -> str:
    path.write_text(
        "import json, sys\n"
        "request = json.load(sys.stdin)\n"
        "files = dict(request['base_files'])\n"
        "path = next(path for path in files if path.endswith('/workflow.json'))\n"
        "workflow = json.loads(files[path])\n"
        "workflow['steps'][0]['prompt'] = 'Grade carefully.'\n"
        "files[path] = json.dumps(workflow)\n"
        "print(json.dumps({\n"
        "  'asset_kind': 'workflow',\n"
        "  'asset_name': request['asset_name'],\n"
        "  'base_version': request['base_version'],\n"
        "  'proposed_version': '1.1.0',\n"
        "  'files': files,\n"
        "  'rationale': 'Tighten grading.',\n"
        "  'optimizer_id': 'gepa-wrapper',\n"
        "}))\n",
        encoding="utf-8",
    )
    return f"{sys.executable} {path}"


def _seed_skill(tmp_path: Path) -> tuple[Path, Path, Path]:
    skill_dir = _write_skill(tmp_path)
    repo = tmp_path / "repo"
    database = tmp_path / "registry.db"
    assert (
        main(
            [
                "import",
                str(skill_dir),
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
    return skill_dir, repo, database


def test_optimize_skill_stages_pending_candidate_then_approval_promotes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _, repo, database = _seed_skill(tmp_path)
    capsys.readouterr()
    optimizer = _write_skill_optimizer(tmp_path / "optimizer.py")
    proposal_path = tmp_path / "proposal.json"
    model = _write_model(tmp_path / "model.json")
    task_set = _write_task_set(tmp_path / "medical-qa-v3")
    feedback = _write_feedback(tmp_path / "feedback.json")
    ledger = EventLedger(Path(os.environ["SKILL_LIFECYCLE_EVENTS"]))
    base = datetime(2026, 1, 1, tzinfo=UTC)
    ledger.append_event(
        EventKind.SKILL_READ,
        skill=_NAME,
        device="dev-a",
        ts=base,
        data={},
    )
    ledger.append_event(
        EventKind.SKILL_SEARCH,
        skill=None,
        device="dev-a",
        ts=base + timedelta(minutes=1),
        detail="medical literature",
        data={
            "query": "medical literature",
            "mode": "all",
            "top": 5,
            "hits": [
                {"name": _NAME, "score": 1.0, "rank": 1, "hidden": False}
            ],
        },
    )
    ledger.append_event(
        EventKind.SKILL_READ,
        skill=_NAME,
        device="dev-a",
        ts=base + timedelta(minutes=2),
        data={},
    )

    assert (
        main(
            [
                "optimize",
                _NAME,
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
                str(proposal_path),
                "--repo",
                str(repo),
                "--database",
                str(database),
            ]
        )
        == 0
    )
    stdout = capsys.readouterr().out
    assert "pending: medical-literature@1.1.0" in stdout
    assert "optimizer: skillopt-wrapper" in stdout
    assert "current: 1.0.0" in stdout
    assert json.loads(proposal_path.read_text(encoding="utf-8"))[
        "proposed_version"
    ] == "1.1.0"

    assert main(["show", _NAME, "--database", str(database)]) == 0
    record = json.loads(capsys.readouterr().out)
    assert record["release"]["current"]["version"] == "1.0.0"
    assert record["candidates"][0]["version"] == "1.1.0"
    assert record["candidates"][0]["origin"] == "optimizer"
    assert record["candidates"][0]["proposed_by"] == "skillopt-wrapper"

    assert (
        main(
            [
                "approve",
                _NAME,
                "1.1.0",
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
    assert "promoted:" in capsys.readouterr().out
    assert main(["show", _NAME, "--database", str(database)]) == 0
    record = json.loads(capsys.readouterr().out)
    assert record["release"]["current"]["version"] == "1.1.0"


def test_optimize_workflow_stages_pending_candidate(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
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
    capsys.readouterr()
    optimizer = _write_workflow_optimizer(tmp_path / "workflow_optimizer.py")

    assert (
        main(
            [
                "optimize",
                _WORKFLOW,
                "--kind",
                "workflow",
                "--optimizer-command",
                optimizer,
                "--optimizer-id",
                "gepa-wrapper",
                "--repo",
                str(repo),
                "--database",
                str(database),
            ]
        )
        == 0
    )
    stdout = capsys.readouterr().out
    assert "pending: review-pipeline@1.1.0" in stdout
    assert "current: 1.0.0" in stdout

    assert (
        main(["workflow", "show", _WORKFLOW, "--database", str(database)]) == 0
    )
    record = json.loads(capsys.readouterr().out)
    assert record["release"]["current"]["version"] == "1.0.0"
    assert record["candidates"][0]["origin"] == "optimizer"
    assert record["candidates"][0]["proposed_by"] == "gepa-wrapper"


def test_optimize_requires_version_or_proposed_version(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _, repo, database = _seed_skill(tmp_path)
    capsys.readouterr()
    script = tmp_path / "optimizer.py"
    script.write_text(
        "import json, sys\n"
        "request = json.load(sys.stdin)\n"
        "print(json.dumps({\n"
        "  'asset_kind': 'skill',\n"
        "  'asset_name': request['asset_name'],\n"
        "  'base_version': request['base_version'],\n"
        "  'files': request['base_files'],\n"
        "  'rationale': 'No version supplied.',\n"
        "  'optimizer_id': 'skillopt-wrapper',\n"
        "}))\n",
        encoding="utf-8",
    )

    assert (
        main(
            [
                "optimize",
                _NAME,
                "--optimizer-command",
                f"{sys.executable} {script}",
                "--optimizer-id",
                "skillopt-wrapper",
                "--repo",
                str(repo),
                "--database",
                str(database),
            ]
        )
        == 1
    )
    assert "no candidate version" in capsys.readouterr().err
