"""CLI behaviour for prompt assets, evolution staging, and materialization."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from skill_registry.cli import main
from skill_registry.events import EventLedger

_NAME = "persona"
_SKILL = "medical-literature"


def _write_prompt(root: Path, content: str, name: str = _NAME) -> Path:
    directory = root / name
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "PROMPT.md").write_text(content, encoding="utf-8")
    return directory


def _write_skill(root: Path, body: str = "Use the protocol.") -> Path:
    directory = root / _SKILL
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "SKILL.md").write_text(
        "---\n"
        f"name: {_SKILL}\n"
        "description: Search and grade medical literature.\n"
        "---\n"
        "# Instructions\n\n"
        f"{body}\n",
        encoding="utf-8",
    )
    return directory


def _paths(tmp_path: Path) -> tuple[Path, Path, Path]:
    return tmp_path / "repo", tmp_path / "registry.db", tmp_path / "experiments.db"


def _storage(tmp_path: Path) -> list[str]:
    repo, database, experiments = _paths(tmp_path)
    return [
        "--repo",
        str(repo),
        "--database",
        str(database),
        "--experiments-db",
        str(experiments),
    ]


def test_prompt_cli_import_list_show_approve_files_rollback_and_diff(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, database, _ = _paths(tmp_path)
    source = _write_prompt(tmp_path / "source" / "v1", "First prompt.\n")
    storage = ["--repo", str(repo), "--database", str(database)]

    assert (
        main(
            [
                "prompt",
                "import",
                str(source),
                "--version",
                "1.0.0",
                "--approve",
                "--reviewer",
                "reviewer",
                *storage,
            ]
        )
        == 0
    )
    assert "promoted:" in capsys.readouterr().out
    source = _write_prompt(tmp_path / "source" / "v2", "Second prompt.\n")
    assert (
        main(
            [
                "prompt",
                "import",
                str(source),
                "--version",
                "1.1.0",
                *storage,
            ]
        )
        == 0
    )
    assert "pending:" in capsys.readouterr().out

    assert main(["prompt", "list", "--database", str(database)]) == 0
    listing = capsys.readouterr().out
    assert _NAME in listing
    assert "pending:1.1.0" in listing
    assert main(["prompt", "show", _NAME, "--database", str(database)]) == 0
    record = json.loads(capsys.readouterr().out)
    assert record["release"]["current"]["version"] == "1.0.0"

    assert (
        main(
            [
                "prompt",
                "approve",
                _NAME,
                "1.1.0",
                "--reviewer",
                "reviewer",
                *storage,
            ]
        )
        == 0
    )
    assert "promoted:" in capsys.readouterr().out
    assert (
        main(
            [
                "prompt",
                "files",
                _NAME,
                "--json",
                *storage,
            ]
        )
        == 0
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload["version"] == "1.1.0"
    assert payload["files"] == {"PROMPT.md": "Second prompt.\n"}
    assert (
        main(
            [
                "prompt",
                "files",
                _NAME,
                "--version",
                "1.0.0",
                *storage,
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["files"] == {
        "PROMPT.md": "First prompt.\n"
    }

    assert (
        main(
            [
                "diff",
                _NAME,
                "--kind",
                "prompt",
                "--from",
                "1.0.0",
                "--to",
                "1.1.0",
                "--repo",
                str(repo),
            ]
        )
        == 0
    )
    assert "diff: prompt/persona" in capsys.readouterr().out

    assert (
        main(
            [
                "prompt",
                "rollback",
                _NAME,
                "--to",
                "1.0.0",
                "--reviewer",
                "on-call",
                *storage,
            ]
        )
        == 0
    )
    assert "rolled back:" in capsys.readouterr().out
    assert (
        main(["prompt", "show", _NAME, "--database", str(database)]) == 0
    )
    assert json.loads(capsys.readouterr().out)["release"]["current"]["version"] == "1.0.0"

    source = _write_prompt(tmp_path / "source" / "v3", "Third.\n")
    assert (
        main(
            ["prompt", "import", str(source), "--version", "1.2.0", *storage]
        )
        == 0
    )
    capsys.readouterr()
    assert (
        main(
            [
                "prompt",
                "approve",
                _NAME,
                "1.2.0",
                "--reviewer",
                "reviewer",
                "--reject",
                *storage,
            ]
        )
        == 0
    )
    assert "rejected:" in capsys.readouterr().out


def test_prompt_cli_errors_are_nonzero(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, database, _ = _paths(tmp_path)
    storage = ["--repo", str(repo), "--database", str(database)]

    assert main(["prompt", "list", "--database", str(database)]) == 0
    assert "no prompts registered" in capsys.readouterr().out

    empty = tmp_path / "empty" / _NAME
    empty.mkdir(parents=True)
    assert (
        main(["prompt", "import", str(empty), "--version", "1.0.0", *storage])
        == 1
    )
    assert "expected prompts" in capsys.readouterr().err
    source = _write_prompt(tmp_path / "source" / _NAME, "Prompt.\n")
    assert (
        main(
            [
                "prompt",
                "import",
                str(source),
                "--version",
                "1.0.0",
                "--approve",
                *storage,
            ]
        )
        == 1
    )
    assert "--reviewer" in capsys.readouterr().err
    assert (
        main(["prompt", "import", str(source), "--version", "1.0.0", *storage])
        == 0
    )
    capsys.readouterr()
    assert main(["prompt", "show", "missing", "--database", str(database)]) == 1
    assert "not registered" in capsys.readouterr().err
    assert (
        main(["prompt", "files", _NAME, *storage]) == 1
    )
    assert "no released version" in capsys.readouterr().err


def test_evolution_stage_skill_and_prompt_with_decide(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, database, experiments = _paths(tmp_path)
    storage = ["--repo", str(repo), "--database", str(database)]
    evolution_storage = [
        "--repo",
        str(repo),
        "--database",
        str(database),
        "--experiments-db",
        str(experiments),
    ]
    skill_root = tmp_path / "skills"
    skill = _write_skill(skill_root)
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
                *storage,
            ]
        )
        == 0
    )
    capsys.readouterr()
    proposal_dir = _write_skill(tmp_path / "proposal", "Optimized rules.")
    (proposal_dir / "references").mkdir()
    (proposal_dir / "references" / "guide.md").write_text("guide\n", encoding="utf-8")
    assert (
        main(
            [
                "evolution",
                "stage",
                _SKILL,
                "--kind",
                "skill",
                "--files-dir",
                str(proposal_dir),
                "--rationale",
                "Sharper workflow.",
                "--optimizer-id",
                "dsh-pi-evolution",
                "--metadata",
                "source=dsh-pi",
                "--json",
                *evolution_storage,
            ]
        )
        == 0
    )
    staged = json.loads(capsys.readouterr().out)
    assert staged["status"] == "pending"
    assert staged["asset_kind"] == "skill"
    assert staged["candidate_version"] == "1.0.1"
    assert staged["details"]["optimizer_id"] == "dsh-pi-evolution"
    assert staged["details"]["metadata"]["source"] == "dsh-pi"
    assert (
        main(
            [
                "evolution",
                "decide",
                staged["experiment_id"],
                "--reviewer",
                "reviewer",
                "--json",
                *evolution_storage,
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["status"] == "approved"
    assert main(["show", _SKILL, "--database", str(database)]) == 0
    record = json.loads(capsys.readouterr().out)
    assert record["release"]["current"]["version"] == "1.0.1"
    assert record["candidates"] == []

    prompt_source = _write_prompt(tmp_path / "prompt-source" / _NAME, "Base prompt.\n")
    assert (
        main(
            [
                "prompt",
                "import",
                str(prompt_source),
                "--version",
                "1.0.0",
                "--approve",
                "--reviewer",
                "reviewer",
                *storage,
            ]
        )
        == 0
    )
    capsys.readouterr()
    prompt_proposal = _write_prompt(tmp_path / "prompt-proposal", "Better prompt.\n")
    assert (
        main(
            [
                "evolution",
                "stage",
                _NAME,
                "--kind",
                "prompt",
                "--files-dir",
                str(prompt_proposal),
                "--rationale",
                "Clearer instructions.",
                "--optimizer-id",
                "dsh-pi-evolution",
                "--proposed-version",
                "2.0.0",
                "--json",
                *evolution_storage,
            ]
        )
        == 0
    )
    prompt_exp = json.loads(capsys.readouterr().out)
    assert prompt_exp["asset_kind"] == "prompt"
    assert prompt_exp["candidate_version"] == "2.0.0"
    assert (
        main(
            [
                "evolution",
                "decide",
                prompt_exp["experiment_id"],
                "--reviewer",
                "reviewer",
                "--json",
                *evolution_storage,
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["status"] == "approved"
    assert (
        main(
            [
                "prompt",
                "files",
                _NAME,
                "--json",
                *storage,
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["files"] == {
        "PROMPT.md": "Better prompt.\n"
    }

    # The prompt optimizer command receives the released base files.
    optimizer = tmp_path / "prompt_optimizer.py"
    optimizer.write_text(
        "import json, sys\n"
        "request = json.load(sys.stdin)\n"
        "files = dict(request['base_files'])\n"
        "path = next(p for p in files if p.endswith('/PROMPT.md'))\n"
        "files[path] = files[path] + 'Add verification.\\n'\n"
        "print(json.dumps({\n"
        "  'asset_kind': 'prompt',\n"
        "  'asset_name': request['asset_name'],\n"
        "  'base_version': request['base_version'],\n"
        "  'proposed_version': '2.1.0',\n"
        "  'files': files,\n"
        "  'rationale': 'Add step.',\n"
        "  'optimizer_id': 'prompt-opt',\n"
        "}))\n",
        encoding="utf-8",
    )
    assert (
        main(
            [
                "evolution",
                "optimize",
                _NAME,
                "--kind",
                "prompt",
                "--component",
                "skillopt-sleep",
                "--optimizer-command",
                f"{sys.executable} {optimizer}",
                "--optimizer-id",
                "prompt-opt",
                "--json",
                "--experiments-db",
                str(experiments),
                "--repo",
                str(repo),
                "--database",
                str(database),
            ]
        )
        == 0
    )
    optimized = json.loads(capsys.readouterr().out)
    assert optimized["asset_kind"] == "prompt"
    assert optimized["candidate_version"] == "2.1.0"


def test_evolution_stage_failures_and_validation(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, database, experiments = _paths(tmp_path)
    evolution_storage = [
        "--repo",
        str(repo),
        "--database",
        str(database),
        "--experiments-db",
        str(experiments),
    ]
    sources = tmp_path / "sources"
    skill = _write_skill(sources)
    assert (
        main(
            [
                "import",
                str(skill),
                "--version",
                "1.0.0",
                "--repo",
                str(repo),
                "--database",
                str(database),
            ]
        )
        == 0
    )
    capsys.readouterr()
    proposal = _write_skill(tmp_path / "proposal", "Changed body.")
    assert (
        main(
            [
                "evolution",
                "stage",
                _SKILL,
                "--files-dir",
                str(proposal),
                "--rationale",
                "x",
                *evolution_storage,
            ]
        )
        == 1
    )
    assert "no released revision" in capsys.readouterr().err
    assert (
        main(
            [
                "approve",
                _SKILL,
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
    capsys.readouterr()
    assert (
        main(
            [
                "evolution",
                "stage",
                _SKILL,
                "--files-dir",
                str(proposal),
                "--rationale",
                "x",
                "--json",
                *evolution_storage,
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["status"] == "pending"
    assert (
        main(
            [
                "evolution",
                "stage",
                _SKILL,
                "--files-dir",
                str(proposal),
                "--rationale",
                "x",
                "--proposed-version",
                "1.0.1",
                "--json",
                *evolution_storage,
            ]
        )
        == 1
    )
    failed = json.loads(capsys.readouterr().out)
    assert failed["status"] == "failed"
    assert "already pending" in str(failed["details"]["error"])

    assert (
        main(
            [
                "evolution",
                "stage",
                _SKILL,
                "--files-dir",
                str(tmp_path / "missing"),
                "--rationale",
                "x",
                *evolution_storage,
            ]
        )
        == 1
    )
    assert "not found" in capsys.readouterr().err
    empty = tmp_path / "empty-proposal"
    empty.mkdir()
    assert (
        main(
            [
                "evolution",
                "stage",
                _SKILL,
                "--files-dir",
                str(empty),
                "--rationale",
                "x",
                *evolution_storage,
            ]
        )
        == 1
    )
    assert "contains no files" in capsys.readouterr().err
    binary = tmp_path / "binary-proposal"
    binary.mkdir()
    (binary / "bad.bin").write_bytes(b"\xff")
    assert (
        main(
            [
                "evolution",
                "stage",
                _SKILL,
                "--files-dir",
                str(binary),
                "--rationale",
                "x",
                *evolution_storage,
            ]
        )
        == 1
    )
    assert "not valid UTF-8" in capsys.readouterr().err

    assert (
        main(
            [
                "evolution",
                "stage",
                "missing-skill",
                "--files-dir",
                str(proposal),
                "--rationale",
                "x",
                *evolution_storage,
            ]
        )
        == 1
    )
    assert "no released revision" in capsys.readouterr().err


def test_materialize_writes_released_skills_and_records_events(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, database, _ = _paths(tmp_path)
    storage = ["--repo", str(repo), "--database", str(database)]
    source = _write_skill(tmp_path / "source")
    assert (
        main(
            [
                "import",
                str(source),
                "--version",
                "1.0.0",
                "--approve",
                "--reviewer",
                "reviewer",
                *storage,
            ]
        )
        == 0
    )
    capsys.readouterr()
    skills_root = tmp_path / "installed"
    event_log = tmp_path / "events.jsonl"
    args = [
        "materialize",
        "--skills-root",
        str(skills_root),
        "--event-log",
        str(event_log),
        "--json",
        *storage,
    ]
    assert main(args) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["materialized"] == [_SKILL]
    assert report["unchanged"] == []
    assert report["errors"] == []
    installed = skills_root / _SKILL / "SKILL.md"
    assert "Use the protocol." in installed.read_text(encoding="utf-8")
    events = EventLedger(event_log).read()
    assert len(events) == 1
    assert events[0].event.value == "skill.changed"

    assert main(args) == 0
    second = json.loads(capsys.readouterr().out)
    assert second["materialized"] == []
    assert second["unchanged"] == [_SKILL]
    assert len(EventLedger(event_log).read()) == 1

    installed.write_text("tampered\n", encoding="utf-8")
    assert main(args) == 0
    third = json.loads(capsys.readouterr().out)
    assert third["materialized"] == [_SKILL]
    assert "Use the protocol." in installed.read_text(encoding="utf-8")

    # Retired records are skipped; text output is human-readable.
    assert (
        main(
            [
                "retire",
                _SKILL,
                "--reviewer",
                "reviewer",
                *storage,
            ]
        )
        == 0
    )
    capsys.readouterr()
    assert main(args) == 0
    fourth = json.loads(capsys.readouterr().out)
    assert fourth["skipped"] == [_SKILL]
    assert (
        main(
            [
                "materialize",
                "--skills-root",
                str(skills_root),
                "--event-log",
                str(event_log),
                *storage,
            ]
        )
        == 0
    )
    assert "materialized=0" in capsys.readouterr().out
    assert (
        main(
            [
                "materialize",
                "missing",
                "--skills-root",
                str(skills_root),
                "--event-log",
                str(event_log),
                *storage,
            ]
        )
        == 1
    )
    assert "not registered" in capsys.readouterr().err


def test_materialize_reports_symlink_conflicts(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, database, _ = _paths(tmp_path)
    storage = ["--repo", str(repo), "--database", str(database)]
    source = _write_skill(tmp_path / "source")
    assert (
        main(
            [
                "import",
                str(source),
                "--version",
                "1.0.0",
                "--approve",
                "--reviewer",
                "reviewer",
                *storage,
            ]
        )
        == 0
    )
    capsys.readouterr()
    skills_root = tmp_path / "installed"
    skills_root.mkdir()
    target = tmp_path / "real-target"
    target.mkdir()
    (skills_root / _SKILL).symlink_to(target)
    assert (
        main(
            [
                "materialize",
                _SKILL,
                "--skills-root",
                str(skills_root),
                "--event-log",
                str(tmp_path / "events.jsonl"),
                "--json",
                *storage,
            ]
        )
        == 1
    )
    report = json.loads(capsys.readouterr().out)
    assert report["errors"]
    assert "symlink" in report["errors"][0]


def test_files_cli_exports_released_bundles_by_kind(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, database, _ = _paths(tmp_path)
    storage = ["--repo", str(repo), "--database", str(database)]
    source = _write_skill(tmp_path / "source")
    (source / "references").mkdir()
    (source / "references" / "guide.md").write_text("guide\n", encoding="utf-8")
    assert (
        main(
            [
                "import",
                str(source),
                "--version",
                "1.0.0",
                "--approve",
                "--reviewer",
                "reviewer",
                *storage,
            ]
        )
        == 0
    )
    capsys.readouterr()
    prompt_source = _write_prompt(tmp_path / "prompt-source" / _NAME, "Prompt.\n")
    assert (
        main(
            [
                "prompt",
                "import",
                str(prompt_source),
                "--version",
                "1.0.0",
                "--approve",
                "--reviewer",
                "reviewer",
                *storage,
            ]
        )
        == 0
    )
    workflow_file = tmp_path / "workflow.json"
    workflow_file.write_text(
        json.dumps(
            {
                "name": "review-pipeline",
                "description": "Grade.",
                "steps": [{"step_id": "grade", "prompt": "Grade."}],
            }
        ),
        encoding="utf-8",
    )
    assert (
        main(
            [
                "workflow",
                "import",
                str(workflow_file),
                "--version",
                "1.0.0",
                "--approve",
                "--reviewer",
                "reviewer",
                *storage,
            ]
        )
        == 0
    )
    capsys.readouterr()

    assert main(["files", _SKILL, "--json", *storage]) == 0
    skill_payload = json.loads(capsys.readouterr().out)
    assert skill_payload["asset_kind"] == "skill"
    assert skill_payload["version"] == "1.0.0"
    assert set(skill_payload["files"]) == {"SKILL.md", "references/guide.md"}

    assert main(["files", _NAME, "--kind", "prompt", *storage]) == 0
    assert json.loads(capsys.readouterr().out)["files"] == {
        "PROMPT.md": "Prompt.\n"
    }
    assert main(["files", "review-pipeline", "--kind", "workflow", *storage]) == 0
    workflow_payload = json.loads(capsys.readouterr().out)
    assert "workflow.json" in workflow_payload["files"]

    assert main(["files", "missing-skill", *storage]) == 1
    assert "not registered" in capsys.readouterr().err
    assert main(["files", "missing-workflow", "--kind", "workflow", *storage]) == 1
    assert "not registered" in capsys.readouterr().err
    assert main(["files", "missing-prompt", "--kind", "prompt", *storage]) == 1
    assert "not registered" in capsys.readouterr().err
    assert (
        main(["files", _SKILL, "--version", "9.9.9", *storage]) == 1
    )
    assert "no released version" in capsys.readouterr().err
