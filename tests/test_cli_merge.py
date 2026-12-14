"""CLI behaviour for merge and split plans."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from skill_lifecycle.cli import main
from skill_lifecycle.domain.operation import MergePlan, OperationKind, SplitPlan

_DESCRIPTION = "Search and grade medical literature."


def _write_skill(
    root: Path,
    name: str,
    *,
    body: str = "Use the protocol.",
    task_sets: tuple[str, ...] = ("medical-qa-v3",),
) -> Path:
    skill_dir = root / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(
        "---\n"
        f"name: {name}\n"
        f"description: {_DESCRIPTION}\n"
        "---\n"
        "# Instructions\n"
        "\n"
        f"{body}\n",
        encoding="utf-8",
    )
    for task_set in task_sets:
        cases = skill_dir / "evaluations" / task_set
        cases.mkdir(parents=True, exist_ok=True)
        (cases / "cases.json").write_text('{"cases": []}', encoding="utf-8")
    return skill_dir


def _paths(tmp_path: Path) -> tuple[Path, Path]:
    return tmp_path / "repo", tmp_path / "registry.db"


def _import_approved(
    skill_dir: Path, repo: Path, database: Path, version: str
) -> int:
    return main(
        [
            "import",
            str(skill_dir),
            "--version",
            version,
            "--repo",
            str(repo),
            "--database",
            str(database),
            "--approve",
            "--reviewer",
            "reviewer",
        ]
    )


def _write_plan(path: Path, plan: MergePlan | SplitPlan) -> Path:
    path.write_text(plan.model_dump_json(), encoding="utf-8")
    return path


def test_merge_deduplicate_retires_duplicate(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, database = _paths(tmp_path)
    assert (
        _import_approved(
            _write_skill(tmp_path, "literature-search"), repo, database, "1.0.0"
        )
        == 0
    )
    assert _import_approved(
        _write_skill(tmp_path, "literature-search-v2"), repo, database, "1.0.0"
    ) == 0
    capsys.readouterr()

    plan = MergePlan(
        operation=OperationKind.DEDUPLICATE,
        sources=("literature-search", "literature-search-v2"),
        result_name="literature-search",
        task_sets=("medical-qa-v3",),
        rollback_version="1.0.0",
    )
    plan_path = _write_plan(tmp_path / "plan.json", plan)

    assert (
        main(
            [
                "merge",
                "--plan",
                str(plan_path),
                "--approve",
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
    output = capsys.readouterr().out
    assert "deduplicated: deduplicate -> literature-search" in output
    assert "retired: literature-search-v2" in output

    assert main(["list", "--database", str(database)]) == 0
    active = capsys.readouterr().out
    assert "literature-search-v2" not in active
    assert "literature-search\t1.0.0" in active

    assert main(["list", "--all", "--database", str(database)]) == 0
    everything = capsys.readouterr().out
    assert "literature-search-v2" in everything
    assert "retired" in everything


def test_merge_compose_promotes_and_keeps_sources(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, database = _paths(tmp_path)
    assert _import_approved(
        _write_skill(tmp_path, "literature-search"), repo, database, "1.0.0"
    ) == 0
    assert _import_approved(
        _write_skill(
            tmp_path, "evidence-grading", task_sets=("grading-qa-v2",)
        ),
        repo,
        database,
        "1.0.0",
    ) == 0
    capsys.readouterr()

    plan = MergePlan(
        operation=OperationKind.COMPOSE,
        sources=("literature-search", "evidence-grading"),
        result_name="literature-review",
        task_sets=("medical-qa-v3", "grading-qa-v2"),
        rollback_version="1.0.0",
        dependencies=("literature-search", "evidence-grading"),
    )
    plan_path = _write_plan(tmp_path / "plan.json", plan)
    result_dir = _write_skill(
        tmp_path,
        "literature-review",
        body="Compose the component skills.",
        task_sets=("medical-qa-v3", "grading-qa-v2"),
    )

    assert (
        main(
            [
                "merge",
                "--plan",
                str(plan_path),
                "--result-dir",
                str(result_dir),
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
    output = capsys.readouterr().out
    assert "promoted: compose -> literature-review" in output
    assert "current: 1.0.0" in output

    assert main(["list", "--all", "--database", str(database)]) == 0
    listing = capsys.readouterr().out
    assert "literature-review" in listing
    assert "literature-search" in listing
    assert "evidence-grading" in listing

    assert main(["show", "literature-review", "--database", str(database)]) == 0
    record = json.loads(capsys.readouterr().out)
    assert record["provenance"]["operation"] == "compose"
    assert record["provenance"]["source_skills"] == [
        "literature-search",
        "evidence-grading",
    ]
    assert record["status"] == "active"


def test_merge_requires_approval(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, database = _paths(tmp_path)
    assert _import_approved(
        _write_skill(tmp_path, "literature-search"), repo, database, "1.0.0"
    ) == 0
    assert _import_approved(
        _write_skill(tmp_path, "evidence-grading"), repo, database, "1.0.0"
    ) == 0
    capsys.readouterr()

    plan = MergePlan(
        operation=OperationKind.CONSOLIDATE,
        sources=("literature-search", "evidence-grading"),
        result_name="literature-review",
        task_sets=("medical-qa-v3",),
        rollback_version="1.0.0",
    )
    plan_path = _write_plan(tmp_path / "plan.json", plan)
    result_dir = _write_skill(tmp_path, "literature-review")

    assert (
        main(
            [
                "merge",
                "--plan",
                str(plan_path),
                "--result-dir",
                str(result_dir),
                "--version",
                "1.0.0",
                "--repo",
                str(repo),
                "--database",
                str(database),
            ]
        )
        == 1
    )
    assert "requires --result-dir, --version, --approve, and --reviewer" in (
        capsys.readouterr().err
    )


def test_split_publishes_children(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, database = _paths(tmp_path)
    source_dir = _write_skill(
        tmp_path,
        "literature-review",
        task_sets=("medical-qa-v3", "grading-qa-v2"),
    )
    assert _import_approved(source_dir, repo, database, "1.0.0") == 0
    capsys.readouterr()

    plan = SplitPlan(
        source="literature-review",
        results=("literature-search", "evidence-grading"),
        task_sets=("medical-qa-v3", "grading-qa-v2"),
        rollback_version="1.0.0",
    )
    plan_path = _write_plan(tmp_path / "split.json", plan)
    search_dir = _write_skill(tmp_path / "split", "literature-search")
    grading_dir = _write_skill(
        tmp_path / "split", "evidence-grading", task_sets=("grading-qa-v2",)
    )

    assert (
        main(
            [
                "split",
                "--plan",
                str(plan_path),
                "--result",
                f"literature-search={search_dir}",
                "--result",
                f"evidence-grading={grading_dir}",
                "--version",
                "literature-search=1.0.0",
                "--version",
                "evidence-grading=1.0.0",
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
    output = capsys.readouterr().out
    assert "promoted: literature-search@1.0.0" in output
    assert "promoted: evidence-grading@1.0.0" in output

    assert main(["list", "--database", str(database)]) == 0
    listing = capsys.readouterr().out
    assert "literature-review" in listing
    assert "literature-search" in listing
    assert "evidence-grading" in listing

    assert main(["show", "evidence-grading", "--database", str(database)]) == 0
    record = json.loads(capsys.readouterr().out)
    assert record["provenance"]["operation"] == "split"
    assert record["provenance"]["source_skills"] == ["literature-review"]
