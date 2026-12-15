"""CLI behaviour for validate, import, list, show, approve, and rollback."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from skill_lifecycle.cli import main

_NAME = "medical-literature"


def _write_skill(
    root: Path,
    description: str = "Search and grade medical literature.",
    body: str = "Use the protocol.",
) -> Path:
    skill_dir = root / _NAME
    (skill_dir / "references").mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(
        "---\n"
        f"name: {_NAME}\n"
        f"description: {description}\n"
        "---\n"
        "# Instructions\n"
        "\n"
        f"{body}\n",
        encoding="utf-8",
    )
    (skill_dir / "references" / "PROTOCOL.md").write_text(
        "# Protocol\n", encoding="utf-8"
    )
    return skill_dir


def _paths(tmp_path: Path) -> tuple[Path, Path]:
    return tmp_path / "repo", tmp_path / "registry.db"


def _import_args(
    skill_dir: Path, repo: Path, database: Path, version: str
) -> list[str]:
    return [
        "import",
        str(skill_dir),
        "--version",
        version,
        "--repo",
        str(repo),
        "--database",
        str(database),
    ]


def test_validate_accepts_valid_skill(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    skill_dir = _write_skill(tmp_path)
    assert main(["validate", str(skill_dir)]) == 0
    assert "valid:" in capsys.readouterr().out


def test_validate_rejects_invalid_skill(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    skill_dir = tmp_path / _NAME
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text(
        f"---\nname: {_NAME}\n---\nBody.\n", encoding="utf-8"
    )

    assert main(["validate", str(skill_dir)]) == 1
    assert "invalid-frontmatter-field" in capsys.readouterr().err


def test_import_approve_list_and_show(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    skill_dir = _write_skill(tmp_path)
    repo, database = _paths(tmp_path)

    argv = _import_args(skill_dir, repo, database, "1.0.0") + [
        "--approve",
        "--reviewer",
        "reviewer",
    ]
    assert main(argv) == 0
    assert "promoted:" in capsys.readouterr().out

    assert main(["list", "--database", str(database)]) == 0
    listing = capsys.readouterr().out
    assert _NAME in listing
    assert "1.0.0" in listing

    assert main(["list", "--json", "--database", str(database)]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert [record["name"] for record in payload] == [_NAME]
    assert payload[0]["status"] == "active"
    assert payload[0]["release"]["current"]["version"] == "1.0.0"

    assert main(["show", _NAME, "--database", str(database)]) == 0
    record = json.loads(capsys.readouterr().out)
    assert record["release"]["current"]["version"] == "1.0.0"
    assert record["description"] == "Search and grade medical literature."


def test_import_pending_then_approve(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    skill_dir = _write_skill(tmp_path)
    repo, database = _paths(tmp_path)

    assert main(_import_args(skill_dir, repo, database, "1.0.0")) == 0
    assert "pending:" in capsys.readouterr().out

    assert (
        main(
            [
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


def test_approve_reject_keeps_candidate(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    skill_dir = _write_skill(tmp_path)
    repo, database = _paths(tmp_path)
    main(_import_args(skill_dir, repo, database, "1.0.0"))
    capsys.readouterr()

    assert (
        main(
            [
                "approve",
                _NAME,
                "1.0.0",
                "--reject",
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
    assert "rejected:" in capsys.readouterr().out

    assert main(["show", _NAME, "--database", str(database)]) == 0
    record = json.loads(capsys.readouterr().out)
    assert record["release"]["current"] is None
    assert [item["version"] for item in record["candidates"]] == ["1.0.0"]
    assert len(record["release"]["rejections"]) == 1


def test_rollback_moves_pointer_and_rejects_repeat(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    skill_dir = _write_skill(tmp_path)
    repo, database = _paths(tmp_path)

    for version, description in (("1.0.0", "Version one."), ("1.1.0", "Version two.")):
        _write_skill(tmp_path, description=description)
        argv = _import_args(skill_dir, repo, database, version) + [
            "--approve",
            "--reviewer",
            "reviewer",
        ]
        assert main(argv) == 0
        capsys.readouterr()

    rollback_args = [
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
    assert main(rollback_args) == 0
    assert "rolled back:" in capsys.readouterr().out

    assert main(["show", _NAME, "--database", str(database)]) == 0
    record = json.loads(capsys.readouterr().out)
    assert record["release"]["current"]["version"] == "1.0.0"
    assert len(record["release"]["rollbacks"]) == 1
    assert record["description"] == "Version one."

    assert main(rollback_args) == 1
    assert "error:" in capsys.readouterr().err


def test_import_invalid_bundle_exits_nonzero(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    skill_dir = tmp_path / _NAME
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text(
        f"---\nname: {_NAME}\n---\nBody.\n", encoding="utf-8"
    )
    repo, database = _paths(tmp_path)

    assert main(_import_args(skill_dir, repo, database, "1.0.0")) == 1
    assert "error:" in capsys.readouterr().err


def test_import_approve_requires_reviewer(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    skill_dir = _write_skill(tmp_path)
    repo, database = _paths(tmp_path)

    argv = _import_args(skill_dir, repo, database, "1.0.0") + ["--approve"]
    assert main(argv) == 1
    assert "--reviewer" in capsys.readouterr().err
