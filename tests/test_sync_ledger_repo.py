"""Tests for scheduled shared-ledger git sync and timer installation."""

from __future__ import annotations

import json
import os
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from skill_registry.cli import main
from skill_registry.events import EventKind, EventLedger
from skill_registry.library_repo import sync_shared_ledger_repo
from skill_registry.timers import (
    SyncTimerError,
    ensure_sync_timer,
    install_sync_timer,
    render_service,
    render_timer,
)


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


def _init_repo(repo: Path, *, with_remote: bool = False) -> Path | None:
    repo.mkdir(parents=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "tester@example.com")
    _git(repo, "config", "user.name", "Tester")
    (repo / "README.md").write_text("library\n", encoding="utf-8")
    _git(repo, "add", "README.md")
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


def _isolated_git_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", os.devnull)
    monkeypatch.setenv("SKILL_REGISTRY_DEVICE", "dev-a")
    monkeypatch.delenv("SKILL_REGISTRY_EVENTS", raising=False)


def _write_event(root: Path, skill: str = "alpha") -> None:
    EventLedger(root / ".skill-registry.jsonl").append_event(
        EventKind.SKILL_READ,
        skill=skill,
        device="dev-a",
        ts=datetime(2026, 1, 2, tzinfo=UTC),
    )


def test_sync_shared_ledger_commits_pulls_and_pushes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolated_git_env(monkeypatch)
    repo = tmp_path / "skills"
    remote = _init_repo(repo, with_remote=True)
    assert remote is not None
    shared = repo / ".skill-registry-shared"
    _write_event(repo)

    # Another device pushes its shard before this device syncs.
    other = tmp_path / "other"
    subprocess.run(
        ["git", "clone", str(remote), str(other)],
        check=True,
        capture_output=True,
        env={**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull},
    )
    _git(other, "config", "user.email", "tester@example.com")
    _git(other, "config", "user.name", "Tester")
    (other / ".skill-registry-shared").mkdir()
    (other / ".skill-registry-shared" / "dev-b.jsonl").write_text(
        '{"event":"skill.read","skill":"beta","device":"dev-b"}\n',
        encoding="utf-8",
    )
    _git(other, "add", ".skill-registry-shared/dev-b.jsonl")
    _git(other, "commit", "-m", "other device ledger")
    _git(other, "push")

    # Unrelated local edits must survive the autostash during rebase.
    (repo / "README.md").write_text("local edit\n", encoding="utf-8")

    report = sync_shared_ledger_repo(repo, shared)

    assert report.is_git is True
    assert report.added_events == 1
    assert report.committed is True
    assert report.pulled is True
    assert report.pushed is True
    assert any("skipped doc refresh" in note for note in report.notes)
    assert (repo / "README.md").read_text(encoding="utf-8") == "local edit\n"
    assert (shared / "dev-a.jsonl").is_file()
    tracked = _git(remote, "ls-tree", "-r", "--name-only", "main").splitlines()
    assert ".skill-registry-shared/dev-a.jsonl" in tracked
    assert ".skill-registry-shared/dev-b.jsonl" in tracked
    assert _git(remote, "log", "-1", "--format=%s", "main") == (
        "chore(ledger): sync shared lifecycle ledger"
    )

    (repo / "README.md").write_text("library\n", encoding="utf-8")
    second = sync_shared_ledger_repo(repo, shared)

    assert second.added_events == 0
    assert second.committed is False
    assert second.pulled is True
    assert second.pushed is False


def test_sync_shared_ledger_non_git_outside_and_no_upstream(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolated_git_env(monkeypatch)
    plain = tmp_path / "plain"
    plain.mkdir()
    _write_event(plain)
    report = sync_shared_ledger_repo(plain, plain / ".skill-registry-shared")
    assert report.is_git is False
    assert report.added_events == 1
    assert "not a git repository" in report.notes[0]

    repo = tmp_path / "skills"
    _init_repo(repo)
    _write_event(repo)
    report = sync_shared_ledger_repo(repo, repo / ".skill-registry-shared")
    assert report.committed is True
    assert report.pushed is False
    assert "no upstream branch" in report.notes[0]

    outside = tmp_path / "elsewhere"
    report = sync_shared_ledger_repo(repo, outside)
    assert report.is_git is True
    assert report.committed is False
    assert "outside the library repository" in report.notes[0]


def test_sync_shared_ledger_skips_commit_without_identity_or_on_push_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolated_git_env(monkeypatch)
    repo = tmp_path / "skills"
    remote = _init_repo(repo, with_remote=True)
    assert remote is not None
    _git(repo, "config", "--unset", "user.email")
    _git(repo, "config", "--unset", "user.name")
    _write_event(repo)

    report = sync_shared_ledger_repo(repo, repo / ".skill-registry-shared")
    assert report.committed is False
    assert any("git user identity is not configured" in note for note in report.notes)

    _git(repo, "config", "user.email", "tester@example.com")
    _git(repo, "config", "user.name", "Tester")
    _git(repo, "remote", "set-url", "origin", str(tmp_path / "missing.git"))
    report = sync_shared_ledger_repo(repo, repo / ".skill-registry-shared")
    assert report.committed is True
    assert report.pulled is False
    assert report.pushed is False
    assert any("could not pull shared ledger" in note for note in report.notes)


def test_events_sync_cli_json_and_text(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _isolated_git_env(monkeypatch)
    repo = tmp_path / "skills"
    _init_repo(repo, with_remote=True)
    (repo / ".skill-registry-shared").mkdir()
    _write_event(repo)

    assert (
        main(
            [
                "events",
                "sync",
                "--skills-root",
                str(repo),
                "--json",
                "--no-push",
            ]
        )
        == 0
    )
    payload: dict[str, Any] = json.loads(capsys.readouterr().out)
    assert payload["is_git"] is True
    assert payload["committed"] is True
    assert payload["pushed"] is False

    _write_event(repo, skill="gamma")
    assert main(["events", "sync", "--skills-root", str(repo), "--no-pull", "--no-push"]) == 0
    out = capsys.readouterr().out
    assert "added=1" in out
    assert "git=True" in out


def test_events_sync_cli_requires_shared_ledger(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv("SKILL_REGISTRY_SHARED_LEDGER", raising=False)
    root = tmp_path / "skills"
    root.mkdir()
    assert (
        main(
            [
                "events",
                "sync",
                "--skills-root",
                str(root),
                "--event-log",
                str(tmp_path / "e.jsonl"),
            ]
        )
        == 1
    )
    assert "shared ledger is not configured" in capsys.readouterr().err


def test_install_sync_timer_writes_units_without_enabling(tmp_path: Path) -> None:
    report = install_sync_timer(
        interval_seconds=120,
        unit_dir=tmp_path / "units",
        executable="/usr/bin/skill-registry",
        enable=False,
    )

    service = Path(report.service)
    timer = Path(report.timer)
    assert report.enabled is False
    assert service.read_text(encoding="utf-8") == render_service("/usr/bin/skill-registry")
    assert timer.read_text(encoding="utf-8") == render_timer(120)
    assert "ExecStart=/usr/bin/skill-registry events sync --json" in service.read_text(
        encoding="utf-8"
    )
    assert "TimeoutStartSec=180" in service.read_text(encoding="utf-8")
    assert "OnUnitActiveSec=120s" in timer.read_text(encoding="utf-8")

    with pytest.raises(SyncTimerError, match="at least 60"):
        install_sync_timer(interval_seconds=10, unit_dir=tmp_path / "units", enable=False)


def test_install_sync_timer_enable_paths(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("skill_registry.timers.shutil.which", lambda name: None)
    report = install_sync_timer(
        unit_dir=tmp_path / "units",
        executable="/usr/bin/skill-registry",
    )
    assert report.enabled is False
    assert "systemctl is unavailable" in report.notes[0]

    calls: list[list[str]] = []

    class _Result:
        returncode = 0
        stdout = ""
        stderr = ""

    def _run(cmd: list[str], **kwargs: Any) -> _Result:
        calls.append(cmd)
        return _Result()

    monkeypatch.setattr("skill_registry.timers.shutil.which", lambda name: "/usr/bin/systemctl")
    monkeypatch.setattr("skill_registry.timers.subprocess.run", _run)
    report = install_sync_timer(
        unit_dir=tmp_path / "units",
        executable="/usr/bin/skill-registry",
    )
    assert report.enabled is True
    assert calls == [
        ["/usr/bin/systemctl", "--user", "daemon-reload"],
        ["/usr/bin/systemctl", "--user", "enable", "--now", "skill-registry-sync.timer"],
    ]

    class _Fail(_Result):
        returncode = 1
        stderr = "denied"

    monkeypatch.setattr("skill_registry.timers.subprocess.run", lambda cmd, **kw: _Fail())
    report = install_sync_timer(
        unit_dir=tmp_path / "units",
        executable="/usr/bin/skill-registry",
    )
    assert report.enabled is False
    assert "denied" in report.notes[0]


def test_ensure_sync_timer_guards(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "skills"
    shared = root / ".skill-registry-shared"
    shared.mkdir(parents=True)
    monkeypatch.delenv("SKILL_REGISTRY_SHARED_LEDGER", raising=False)
    monkeypatch.setenv("SKILL_REGISTRY_SKILLS_ROOT", str(root))

    monkeypatch.setenv("SKILL_REGISTRY_SYNC_TIMER", "0")
    assert ensure_sync_timer() is None
    monkeypatch.delenv("SKILL_REGISTRY_SYNC_TIMER")

    monkeypatch.setattr("skill_registry.timers.shutil.which", lambda name: None)
    assert ensure_sync_timer() is None

    (tmp_path / "no-shared").mkdir()
    assert ensure_sync_timer(skills_root=tmp_path / "no-shared") is None

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))

    def _which(name: str) -> str | None:
        if name == "systemctl":
            return "/usr/bin/systemctl"
        if name == "skill-registry":
            return "/usr/bin/skill-registry"
        return None

    monkeypatch.setattr("skill_registry.timers.shutil.which", _which)
    monkeypatch.setattr(
        "skill_registry.timers.subprocess.run",
        lambda cmd, **kwargs: subprocess.CompletedProcess(cmd, 0, "", ""),
    )
    report = ensure_sync_timer()
    assert report is not None
    assert report.enabled is True
    assert Path(report.timer).is_file()
    assert str(tmp_path / "xdg") in report.timer
    assert "OnUnitActiveSec=300s" in Path(report.timer).read_text(encoding="utf-8")

    report = ensure_sync_timer(interval_seconds=43200)
    assert report is not None
    assert "OnUnitActiveSec=43200s" in Path(report.timer).read_text(
        encoding="utf-8"
    )


def test_events_install_hook_auto_installs_timer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "skills"
    (root / ".skill-registry-shared").mkdir(parents=True)
    hook = tmp_path / "hook.js"
    monkeypatch.setenv("SKILL_REGISTRY_SKILLS_ROOT", str(root))
    monkeypatch.setenv("SKILL_REGISTRY_HOOK_DST", str(hook))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.delenv("SKILL_REGISTRY_SHARED_LEDGER", raising=False)
    monkeypatch.delenv("SKILL_REGISTRY_SYNC_TIMER", raising=False)

    def _which(name: str) -> str | None:
        if name == "systemctl":
            return "/usr/bin/systemctl"
        if name == "skill-registry":
            return "/usr/bin/skill-registry"
        return None

    monkeypatch.setattr("skill_registry.timers.shutil.which", _which)
    monkeypatch.setattr(
        "skill_registry.timers.subprocess.run",
        lambda cmd, **kwargs: subprocess.CompletedProcess(cmd, 0, "", ""),
    )

    assert (
        main(
            [
                "events",
                "install-hook",
                "--sync-interval-seconds",
                "43200",
                "--json",
            ]
        )
        == 0
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload["hook"] == str(hook)
    assert payload["timer"]["enabled"] is True
    assert "OnUnitActiveSec=43200s" in Path(payload["timer"]["timer"]).read_text(
        encoding="utf-8"
    )


def test_events_install_timer_cli(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert (
        main(
            [
                "events",
                "install-timer",
                "--unit-dir",
                str(tmp_path / "units"),
                "--executable",
                "/usr/bin/skill-registry",
                "--no-enable",
                "--json",
            ]
        )
        == 0
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload["enabled"] is False
    assert Path(payload["timer"]).is_file()
