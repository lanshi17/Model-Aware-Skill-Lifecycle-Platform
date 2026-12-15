"""CLI behaviour for workflow import, list, show, approve, and rollback."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from skill_lifecycle.cli import main

_NAME = "review-pipeline"


def _write_workflow(
    path: Path, *, description: str = "Grade evidence.", prompt: str = "Grade evidence."
) -> Path:
    path.write_text(
        json.dumps(
            {
                "name": _NAME,
                "description": description,
                "steps": [{"step_id": "grade", "prompt": prompt}],
            }
        ),
        encoding="utf-8",
    )
    return path


def _paths(tmp_path: Path) -> tuple[Path, Path]:
    return tmp_path / "repo", tmp_path / "registry.db"


def _import_args(
    workflow: Path, repo: Path, database: Path, version: str
) -> list[str]:
    return [
        "workflow",
        "import",
        str(workflow),
        "--version",
        version,
        "--repo",
        str(repo),
        "--database",
        str(database),
    ]


def test_workflow_import_approve_list_show_and_rollback(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    workflow = _write_workflow(tmp_path / "workflow.json", description="First.")
    repo, database = _paths(tmp_path)

    argv = _import_args(workflow, repo, database, "1.0.0") + [
        "--approve",
        "--reviewer",
        "reviewer",
    ]
    assert main(argv) == 0
    assert "promoted:" in capsys.readouterr().out

    _write_workflow(
        tmp_path / "workflow.json", description="Second.", prompt="Grade carefully."
    )
    argv = _import_args(workflow, repo, database, "1.1.0") + [
        "--approve",
        "--reviewer",
        "reviewer",
    ]
    assert main(argv) == 0
    capsys.readouterr()

    assert main(["workflow", "list", "--database", str(database)]) == 0
    listing = capsys.readouterr().out
    assert _NAME in listing
    assert "1.1.0" in listing
    assert "Second." in listing

    assert (
        main(["workflow", "show", _NAME, "--database", str(database)]) == 0
    )
    record = json.loads(capsys.readouterr().out)
    assert record["release"]["current"]["version"] == "1.1.0"
    assert record["description"] == "Second."

    assert (
        main(
            [
                "workflow",
                "rollback",
                _NAME,
                "--to",
                "1.0.0",
                "--reviewer",
                "on-call",
                "--repo",
                str(repo),
                "--database",
                str(database),
            ]
        )
        == 0
    )
    assert "rolled back:" in capsys.readouterr().out
    assert (
        main(["workflow", "show", _NAME, "--database", str(database)]) == 0
    )
    record = json.loads(capsys.readouterr().out)
    assert record["release"]["current"]["version"] == "1.0.0"
    assert record["description"] == "First."
    assert len(record["release"]["rollbacks"]) == 1


def test_workflow_pending_then_approve(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    workflow = _write_workflow(tmp_path / "workflow.json")
    repo, database = _paths(tmp_path)

    assert main(_import_args(workflow, repo, database, "1.0.0")) == 0
    assert "pending:" in capsys.readouterr().out

    assert (
        main(
            [
                "workflow",
                "approve",
                _NAME,
                "1.0.0",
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


def test_workflow_import_approve_requires_reviewer(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    workflow = _write_workflow(tmp_path / "workflow.json")
    repo, database = _paths(tmp_path)

    argv = _import_args(workflow, repo, database, "1.0.0") + ["--approve"]
    assert main(argv) == 1
    assert "--reviewer" in capsys.readouterr().err


def test_workflow_invalid_file_exits_nonzero(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    workflow = tmp_path / "workflow.json"
    workflow.write_text("not json", encoding="utf-8")
    repo, database = _paths(tmp_path)

    assert main(_import_args(workflow, repo, database, "1.0.0")) == 1
    assert "error:" in capsys.readouterr().err


def test_workflow_list_empty_and_missing_show(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, database = _paths(tmp_path)
    assert repo is not None
    assert main(["workflow", "list", "--database", str(database)]) == 0
    assert "no workflows registered" in capsys.readouterr().out
    assert (
        main(["workflow", "show", _NAME, "--database", str(database)]) == 1
    )
    assert "not registered" in capsys.readouterr().err
