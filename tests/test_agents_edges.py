"""Edge cases for agent skill-root configuration, planning, and sync errors."""

from __future__ import annotations

import os
import shutil
from pathlib import Path

import pytest

from skill_lifecycle.agents import (
    AgentLinkError,
    AgentRootSpec,
    configured_agent_roots,
    plan_agent_roots,
    sync_agent_roots,
)
from skill_lifecycle.cli import main


def _write_skill(root: Path, name: str) -> Path:
    skill_dir = root / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(
        "---\n"
        f"name: {name}\n"
        f"description: {name} sample skill.\n"
        "---\n"
        "# Instructions\n\nUse it.\n",
        encoding="utf-8",
    )
    return skill_dir


def _import_skill(
    skill_dir: Path,
    *,
    repo: Path,
    database: Path,
    approve: bool = False,
) -> None:
    args = [
        "import",
        str(skill_dir),
        "--version",
        "0.1.0",
        "--repo",
        str(repo),
        "--database",
        str(database),
    ]
    if approve:
        args.extend(["--approve", "--reviewer", "reviewer"])
    assert main(args) == 0


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        ("{", "not valid JSON"),
        ("[]", "must be a JSON object"),
        ('{"": "path"}', "blank root name"),
        ('{"claude": "   "}', "non-empty path"),
        ("{}", "at least one root"),
    ],
)
def test_configured_agent_roots_rejects_bad_overrides(
    raw: str,
    message: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SKILL_LIFECYCLE_AGENT_ROOTS", raw)
    with pytest.raises(AgentLinkError, match=message):
        configured_agent_roots()


def test_configured_agent_roots_discovers_builtin_paths(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("SKILL_LIFECYCLE_AGENT_ROOTS", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".claude" / "skills").mkdir(parents=True)
    (tmp_path / ".config" / "opencode").mkdir(parents=True)
    specs = configured_agent_roots()
    assert [spec.name for spec in specs] == ["claude", "opencode"]
    assert specs[0].path == tmp_path / ".claude" / "skills"


def test_plan_agent_roots_requires_registry_and_handles_target_kinds(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "skills"
    alpha = _write_skill(root, "alpha")
    pending = _write_skill(root, "pending")
    retired = _write_skill(root, "retired")
    ghost = _write_skill(root, "ghost")
    repo = tmp_path / "repo"
    database = tmp_path / "registry.db"
    with pytest.raises(AgentLinkError, match="does not exist"):
        plan_agent_roots(skills_root=root, database=database, roots=())

    _import_skill(alpha, repo=repo, database=database, approve=True)
    _import_skill(pending, repo=repo, database=database, approve=False)
    _import_skill(retired, repo=repo, database=database, approve=True)
    _import_skill(ghost, repo=repo, database=database, approve=True)
    assert (
        main(
            [
                "retire",
                "retired",
                "--reviewer",
                "reviewer",
                "--repo",
                str(repo),
                "--database",
                str(database),
                "--event-log",
                str(tmp_path / "events.jsonl"),
            ]
        )
        == 0
    )
    shutil.rmtree(ghost)

    claude = tmp_path / "claude"
    claude.mkdir()
    relative_target = os.path.relpath(root / "alpha", claude)
    os.symlink(relative_target, claude / "alpha", target_is_directory=True)
    (claude / "external").symlink_to(tmp_path / "outside", target_is_directory=True)
    (claude / "ghost").symlink_to(root / "ghost", target_is_directory=True)
    report = plan_agent_roots(
        skills_root=root,
        database=database,
        roots=(AgentRootSpec("claude", claude),),
    )
    assert report.desired == ("alpha",)
    assert report.missing_sources == ("ghost",)
    root_report = report.roots[0]
    assert root_report.linked == ("alpha",)
    assert root_report.unmanaged == ("external",)
    assert root_report.stale == ("ghost",)

    def fail_readlink(_: Path) -> str:
        raise OSError("readlink failed")

    monkeypatch.setattr("skill_lifecycle.agents.os.readlink", fail_readlink)
    failed = plan_agent_roots(
        skills_root=root,
        database=database,
        roots=(AgentRootSpec("claude", claude),),
    )
    assert "alpha" in failed.roots[0].unmanaged
    assert "external" in failed.roots[0].unmanaged


def test_sync_agent_roots_reports_create_and_root_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "skills"
    alpha = _write_skill(root, "alpha")
    repo = tmp_path / "repo"
    database = tmp_path / "registry.db"
    _import_skill(alpha, repo=repo, database=database, approve=True)
    claude = tmp_path / "claude"
    claude.mkdir()

    def fail_symlink(*_: object, **__: object) -> None:
        raise OSError("symlink failed")

    with monkeypatch.context() as scoped:
        scoped.setattr(Path, "symlink_to", fail_symlink)
        report = sync_agent_roots(
            skills_root=root,
            database=database,
            roots=(AgentRootSpec("claude", claude),),
        )
    assert report.roots[0].errors
    assert report.roots[0].created == ()
    assert not (claude / "alpha").is_symlink()

    not_a_directory = tmp_path / "claude-file"
    not_a_directory.write_text("file", encoding="utf-8")
    failed_root = sync_agent_roots(
        skills_root=root,
        database=database,
        roots=(AgentRootSpec("claude", not_a_directory),),
    )
    assert failed_root.roots[0].errors


def test_sync_agent_roots_reports_stale_replace_and_remove_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "skills"
    alpha = _write_skill(root, "alpha")
    repo = tmp_path / "repo"
    database = tmp_path / "registry.db"
    _import_skill(alpha, repo=repo, database=database, approve=True)
    claude = tmp_path / "claude"
    claude.mkdir()
    (claude / "alpha").symlink_to(root / "old", target_is_directory=True)

    def fail_symlink(*_: object, **__: object) -> None:
        raise OSError("replace failed")

    with monkeypatch.context() as scoped:
        scoped.setattr(Path, "symlink_to", fail_symlink)
        replaced = sync_agent_roots(
            skills_root=root,
            database=database,
            roots=(AgentRootSpec("claude", claude),),
        )
    assert replaced.roots[0].errors
    assert replaced.roots[0].replaced == ()

    (claude / "alpha").unlink(missing_ok=True)
    (claude / "ghost").symlink_to(root / "ghost", target_is_directory=True)
    original_unlink = Path.unlink

    def fail_ghost_unlink(self: Path, missing_ok: bool = False) -> None:
        if self.name == "ghost":
            raise OSError("unlink failed")
        original_unlink(self, missing_ok=missing_ok)

    with monkeypatch.context() as scoped:
        scoped.setattr(Path, "unlink", fail_ghost_unlink)
        removed = sync_agent_roots(
            skills_root=root,
            database=database,
            roots=(AgentRootSpec("claude", claude),),
        )
    assert removed.roots[0].errors
    assert removed.roots[0].removed == ()
    assert (claude / "ghost").is_symlink()
