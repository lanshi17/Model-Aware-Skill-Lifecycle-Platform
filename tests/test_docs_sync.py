"""Tests for automatic README usage stats and dashboard SVG refresh."""

from __future__ import annotations

import os
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest

from skill_lifecycle.docs_sync import (
    USAGE_END,
    USAGE_START,
    refresh_repo_docs,
)
from skill_lifecycle.events import EventKind, EventLedger
from skill_lifecycle.library_repo import sync_shared_ledger_repo
from skill_lifecycle.storage.sqlite import SqliteMetadataRegistry


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
        env={
            **os.environ,
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_SYSTEM": os.devnull,
        },
    )
    return result.stdout.strip()


def _make_database(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    SqliteMetadataRegistry(path).close()
    return path


def _write_skill(root: Path, name: str) -> None:
    skill = root / name
    skill.mkdir(parents=True, exist_ok=True)
    (skill / "SKILL.md").write_text(
        "---\n"
        f"name: {name}\n"
        f"description: {name} sample.\n"
        "---\n\n# Body\n",
        encoding="utf-8",
    )


def _write_event(path: Path, skill: str, device: str = "dev-a") -> None:
    EventLedger(path).append_event(
        EventKind.SKILL_READ,
        skill=skill,
        device=device,
        ts=datetime(2026, 2, 3, tzinfo=UTC),
    )


def _marked_readme() -> str:
    return (
        "# Library\n\n"
        f"{USAGE_START}\n"
        "## 使用统计\n\nstale\n"
        f"{USAGE_END}\n\n"
        "## Other\n\nkeep\n"
    )


def _init_repo(repo: Path, *, with_remote: bool = False) -> Path | None:
    repo.mkdir(parents=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "tester@example.com")
    _git(repo, "config", "user.name", "Tester")
    _write_skill(repo, "alpha")
    (repo / "README.md").write_text(_marked_readme(), encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial")
    if not with_remote:
        return None
    remote = repo.parent / f"{repo.name}-remote.git"
    subprocess.run(
        ["git", "init", "--bare", "-b", "main", str(remote)],
        check=True,
        capture_output=True,
        env={
            **os.environ,
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_SYSTEM": os.devnull,
        },
    )
    _git(repo, "remote", "add", "origin", str(remote))
    _git(repo, "push", "-u", "origin", "main")
    return remote


def test_refresh_repo_docs_updates_readme_and_svg_idempotently(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SKILL_LIFECYCLE_DEVICE", "dev-a")
    root = tmp_path / "skills"
    _write_skill(root, "alpha")
    event_log = root / ".skill-lifecycle.jsonl"
    _write_event(event_log, "alpha")
    (root / "README.md").write_text(_marked_readme(), encoding="utf-8")
    shared = root / ".skill-lifecycle-shared"
    shared.mkdir()
    monkeypatch.setenv("SKILL_LIFECYCLE_PLATFORM_DIR", str(tmp_path / "platform"))

    database = _make_database(tmp_path / "registry.db")
    runtime_repo = tmp_path / "runtime-repo"
    runtime_repo.mkdir()
    first = refresh_repo_docs(
        root,
        event_log=event_log,
        shared_ledger=shared,
        database=database,
        repo=runtime_repo,
    )

    assert first.readme_changed is True
    assert first.svg_changed is True
    text = (root / "README.md").read_text(encoding="utf-8")
    assert "## 使用统计" in text
    assert "总计 **1** 次读取" in text
    assert "**1** 个曾被读取的技能" in text
    assert "**1** 台设备" in text
    assert "| [`alpha`](alpha/SKILL.md) | 1 | 1 | 2026-02-03 |" in text
    assert "## Other\n\nkeep" in text
    assert (root / "assets" / "dashboard.svg").read_text(encoding="utf-8").startswith(
        "<svg"
    )

    second = refresh_repo_docs(
        root,
        event_log=event_log,
        shared_ledger=shared,
        database=database,
        repo=runtime_repo,
    )

    assert second.readme_changed is False
    assert second.svg_changed is False


def test_refresh_repo_docs_skips_missing_markers_and_readme(
    tmp_path: Path,
) -> None:
    root = tmp_path / "skills"
    root.mkdir()
    missing = refresh_repo_docs(root)
    assert missing.readme_changed is False
    assert missing.svg_changed is False
    assert "README.md is missing" in missing.notes[0]

    (root / "README.md").write_text("# Library\n", encoding="utf-8")
    unmarked = refresh_repo_docs(root)
    assert unmarked.readme_changed is False
    assert unmarked.svg_changed is False
    assert "markers are missing" in unmarked.notes[0]
    assert not (root / "assets" / "dashboard.svg").exists()


def _make_runtime(tmp_path: Path) -> None:
    runtime = tmp_path / "platform" / ".skill-lifecycle"
    _make_database(runtime / "registry.db")
    (runtime / "repo").mkdir(parents=True)


def test_sync_shared_ledger_repo_refreshes_and_pushes_docs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", os.devnull)
    monkeypatch.setenv("SKILL_LIFECYCLE_DEVICE", "dev-a")
    monkeypatch.delenv("SKILL_LIFECYCLE_EVENTS", raising=False)
    monkeypatch.setenv("SKILL_LIFECYCLE_PLATFORM_DIR", str(tmp_path / "platform"))
    _make_runtime(tmp_path)
    repo = tmp_path / "skills"
    remote = _init_repo(repo, with_remote=True)
    assert remote is not None
    shared = repo / ".skill-lifecycle-shared"
    shared.mkdir()
    _write_event(repo / ".skill-lifecycle.jsonl", "alpha")

    report = sync_shared_ledger_repo(repo, shared)

    assert report.docs is not None
    assert report.docs.readme_changed is True
    assert report.docs.svg_changed is True
    assert report.docs_commit is not None
    assert report.pushed is True
    assert "| [`alpha`](alpha/SKILL.md) | 1 | 1 | 2026-02-03 |" in (
        repo / "README.md"
    ).read_text(encoding="utf-8")
    tracked = _git(remote, "ls-tree", "-r", "--name-only", "main").splitlines()
    assert "assets/dashboard.svg" in tracked
    assert _git(remote, "log", "-1", "--format=%s", "main") == (
        "docs(readme): refresh usage stats and dashboard"
    )

    second = sync_shared_ledger_repo(repo, shared)
    assert second.docs is not None
    assert second.docs.readme_changed is False
    assert second.docs.svg_changed is False
    assert second.docs_commit is None
    assert second.pushed is False
    assert second.notes == ()


def test_sync_shared_ledger_repo_skips_dirty_docs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", os.devnull)
    monkeypatch.setenv("SKILL_LIFECYCLE_DEVICE", "dev-a")
    monkeypatch.delenv("SKILL_LIFECYCLE_EVENTS", raising=False)
    monkeypatch.setenv("SKILL_LIFECYCLE_PLATFORM_DIR", str(tmp_path / "platform"))
    _make_runtime(tmp_path)
    repo = tmp_path / "skills"
    _init_repo(repo, with_remote=True)
    shared = repo / ".skill-lifecycle-shared"
    shared.mkdir()
    _write_event(repo / ".skill-lifecycle.jsonl", "alpha")
    readme = repo / "README.md"
    readme.write_text(readme.read_text(encoding="utf-8") + "\nmanual note\n", encoding="utf-8")

    report = sync_shared_ledger_repo(repo, shared)

    assert report.docs is None
    assert any("uncommitted changes" in note for note in report.notes)
    assert readme.read_text(encoding="utf-8").endswith("\nmanual note\n")
    assert report.committed is True
    assert report.pushed is True
