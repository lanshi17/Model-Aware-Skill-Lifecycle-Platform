"""Tests for pulling, committing, and pushing the managed library repo."""

from __future__ import annotations

import json
import os
import stat
import subprocess
from pathlib import Path

import pytest

from skill_lifecycle.cli import main
from skill_lifecycle.library_bootstrap import library_bootstrap_source
from skill_lifecycle.library_repo import (
    LibraryRepoError,
    install_library_bootstrap_in_repo,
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


def test_install_bootstrap_in_non_git_root(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolated_git_env(monkeypatch)
    root = tmp_path / "skills"

    destination, report = install_library_bootstrap_in_repo(skills_root=root)

    assert destination == root / "bootstrap.sh"
    assert destination.is_file()
    assert report.is_git is False
    assert report.committed is False
    assert report.notes == ("not a git repository; launcher installed only",)


def test_install_bootstrap_commits_only_launcher_and_pushes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolated_git_env(monkeypatch)
    repo = tmp_path / "skills"
    remote = _init_repo(repo, with_remote=True)
    assert remote is not None
    (repo / "local-only.txt").write_text("keep me\n", encoding="utf-8")

    destination, report = install_library_bootstrap_in_repo(skills_root=repo)

    assert destination.read_bytes() == library_bootstrap_source().read_bytes()
    assert report.is_git is True
    assert report.branch == "main"
    assert report.upstream == "origin/main"
    assert report.changed is True
    assert report.committed is True
    assert report.pushed is True
    assert report.commit is not None
    assert "skipped pull: library repository has uncommitted changes" in report.notes
    assert _git(repo, "show", "--name-only", "--format=", "HEAD") == "bootstrap.sh"
    assert (repo / "local-only.txt").is_file()
    assert _git(remote, "log", "-1", "--format=%s") == (
        "chore(bootstrap): refresh launcher from platform template"
    )


def test_install_bootstrap_installs_and_refreshes_post_merge_hook(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolated_git_env(monkeypatch)
    repo = tmp_path / "skills"
    _init_repo(repo)
    install_library_bootstrap_in_repo(skills_root=repo)
    hook = repo / ".git" / "hooks" / "post-merge"
    assert hook.is_file()
    assert hook.stat().st_mode & stat.S_IXUSR
    text = hook.read_text(encoding="utf-8")
    assert "# skill-lifecycle managed post-merge hook" in text
    assert "--no-repo-sync --no-approve" in text

    inode = hook.stat().st_ino
    install_library_bootstrap_in_repo(skills_root=repo)
    assert hook.stat().st_ino == inode

    hook.write_text("stale managed hook\n# skill-lifecycle managed post-merge hook\n")
    install_library_bootstrap_in_repo(skills_root=repo)
    assert hook.read_text(encoding="utf-8") == text

    bootstrap = repo / "bootstrap.sh"
    bootstrap.write_text(
        '#!/bin/sh\nprintf "%s" "$*" > "$PWD/calls.txt"\n',
        encoding="utf-8",
    )
    bootstrap.chmod(0o755)
    subprocess.run(["sh", str(hook)], cwd=repo, check=True)
    assert (repo / "calls.txt").read_text(encoding="utf-8") == (
        "--no-repo-sync --no-approve"
    )


def test_install_bootstrap_preserves_custom_post_merge_hook(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolated_git_env(monkeypatch)
    repo = tmp_path / "skills"
    _init_repo(repo)
    hook = repo / ".git" / "hooks" / "post-merge"
    hook.parent.mkdir(parents=True, exist_ok=True)
    hook.write_text("#!/bin/sh\necho custom\n", encoding="utf-8")

    install_library_bootstrap_in_repo(skills_root=repo)

    assert hook.read_text(encoding="utf-8") == "#!/bin/sh\necho custom\n"


def test_install_bootstrap_pulls_when_clean(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolated_git_env(monkeypatch)
    source = tmp_path / "source"
    remote = _init_repo(source, with_remote=True)
    assert remote is not None
    repo = tmp_path / "clone"
    subprocess.run(
        ["git", "clone", str(remote), str(repo)],
        check=True,
        capture_output=True,
        env={
            **os.environ,
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_SYSTEM": os.devnull,
        },
    )
    _git(repo, "config", "user.email", "tester@example.com")
    _git(repo, "config", "user.name", "Tester")
    (source / "README.md").write_text("updated\n", encoding="utf-8")
    _git(source, "add", "README.md")
    _git(source, "commit", "-m", "update readme")
    _git(source, "push")

    _, report = install_library_bootstrap_in_repo(skills_root=repo)

    assert (repo / "README.md").read_text(encoding="utf-8") == "updated\n"
    assert report.committed is True
    assert report.pushed is True


def test_install_bootstrap_without_identity_or_upstream(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolated_git_env(monkeypatch)
    repo = tmp_path / "skills"
    _init_repo(repo)
    _git(repo, "config", "--unset", "user.email")
    _git(repo, "config", "--unset", "user.name")

    _, report = install_library_bootstrap_in_repo(skills_root=repo)

    assert report.changed is True
    assert report.committed is False
    assert report.pushed is False
    assert any("git user identity is not configured" in note for note in report.notes)

    _git(repo, "config", "user.email", "tester@example.com")
    _git(repo, "config", "user.name", "Tester")
    _, report = install_library_bootstrap_in_repo(skills_root=repo)
    assert report.committed is True
    assert report.pushed is False
    assert "launcher committed; push skipped: no upstream branch" in report.notes


def test_install_bootstrap_outside_repository_and_push_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolated_git_env(monkeypatch)
    repo = tmp_path / "skills"
    remote = _init_repo(repo, with_remote=True)
    assert remote is not None

    outside = tmp_path / "elsewhere" / "bootstrap.sh"
    destination, report = install_library_bootstrap_in_repo(
        skills_root=repo,
        destination=outside,
    )
    assert destination == outside
    assert report.changed is False
    assert report.notes == ("launcher is outside the library repository; skipped commit",)

    remote_removed = subprocess.run(
        ["git", "-C", str(repo), "remote", "set-url", "origin", str(tmp_path / "missing.git")],
        check=True,
        capture_output=True,
        env={
            **os.environ,
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_SYSTEM": os.devnull,
        },
    )
    assert remote_removed.returncode == 0
    _, report = install_library_bootstrap_in_repo(skills_root=repo)
    assert report.committed is True
    assert report.pushed is False
    assert any("could not push launcher commit" in note for note in report.notes)


def test_library_repo_git_unavailable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "skills"
    repo.mkdir()

    def explode(*args: object, **kwargs: object) -> object:
        raise OSError("git missing")

    monkeypatch.setattr("skill_lifecycle.library_repo.subprocess.run", explode)
    with pytest.raises(LibraryRepoError, match="git is unavailable"):
        install_library_bootstrap_in_repo(skills_root=repo)


def test_library_install_bootstrap_cli_sync_repo_json_and_text(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolated_git_env(monkeypatch)
    repo = tmp_path / "skills"
    _init_repo(repo)

    assert (
        main(
            [
                "library",
                "install-bootstrap",
                "--skills-root",
                str(repo),
                "--sync-repo",
                "--json",
            ]
        )
        == 0
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload["bootstrap"] == str(repo / "bootstrap.sh")
    assert payload["repo"]["is_git"] is True
    assert payload["repo"]["committed"] is True
    assert payload["repo"]["pushed"] is False
    assert "launcher committed; push skipped: no upstream branch" in payload["repo"]["notes"]

    (repo / "bootstrap.sh").write_text("stale\n", encoding="utf-8")
    assert (
        main(
            [
                "library",
                "install-bootstrap",
                "--skills-root",
                str(repo),
                "--sync-repo",
            ]
        )
        == 0
    )
    captured = capsys.readouterr()
    assert f"bootstrap installed: {repo / 'bootstrap.sh'}" in captured.out
    assert captured.err == ""
    assert (repo / "bootstrap.sh").read_bytes() == library_bootstrap_source().read_bytes()

    repo2 = tmp_path / "skills2"
    _init_repo(repo2)
    assert (
        main(
            [
                "library",
                "install-bootstrap",
                "--skills-root",
                str(repo2),
                "--sync-repo",
            ]
        )
        == 0
    )
    captured = capsys.readouterr()
    assert f"bootstrap installed: {repo2 / 'bootstrap.sh'}" in captured.out
    assert "repo: launcher committed; push skipped: no upstream branch" in captured.err
