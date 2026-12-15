"""Edge cases for Git content store validation and failures."""

from __future__ import annotations

from pathlib import Path

import pytest

from skill_lifecycle.domain.revision import AssetKind
from skill_lifecycle.domain.types import ContentRef
from skill_lifecycle.storage.git import (
    GitContentStore,
    GitStoreError,
    RevisionNotFoundError,
)


def _store(tmp_path: Path) -> GitContentStore:
    store = GitContentStore(tmp_path / "repo")
    store.init()
    return store


def _files(name: str = "alpha") -> dict[str, str]:
    return {
        f"skills/{name}/SKILL.md": (
            f"---\nname: {name}\ndescription: x\n---\nBody.\n"
        )
    }


def _commit(store: GitContentStore, version: str = "1.0.0") -> ContentRef:
    return store.commit_revision(
        asset_kind=AssetKind.SKILL,
        asset_name="alpha",
        version=version,
        files=_files(),
        message="commit",
    )


def test_constructor_and_empty_files_validation(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="must not be blank"):
        GitContentStore(tmp_path / "repo", author_name=" ")
    store = _store(tmp_path)
    with pytest.raises(GitStoreError, match="at least one file"):
        store.commit_revision(
            asset_kind=AssetKind.SKILL,
            asset_name="alpha",
            version="1.0.0",
            files={},
            message="commit",
        )


def test_read_revision_rejects_other_store_and_missing_path(tmp_path: Path) -> None:
    store = _store(tmp_path)
    ref = _commit(store)
    with pytest.raises(GitStoreError, match="unsupported content store"):
        store.read_revision(
            ContentRef(store="s3", commit_sha=ref.commit_sha, path=ref.path)
        )
    with pytest.raises(RevisionNotFoundError, match="has no files"):
        store.read_revision(
            ContentRef(
                commit_sha=ref.commit_sha,
                path="skills/other-skill",
            )
        )


def test_commit_normalizes_leading_dot_slash(tmp_path: Path) -> None:
    store = _store(tmp_path)
    ref = store.commit_revision(
        asset_kind=AssetKind.SKILL,
        asset_name="alpha",
        version="1.0.0",
        files={"./skills/alpha/SKILL.md": _files()["skills/alpha/SKILL.md"]},
        message="commit",
    )
    assert ref.path == "skills/alpha"
    assert set(store.read_revision(ref)) == {"skills/alpha/SKILL.md"}


def test_commit_rejects_symlink_escape(tmp_path: Path) -> None:
    store = _store(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    link = store.repo_path / "skills" / "alpha"
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(outside, target_is_directory=True)
    with pytest.raises(GitStoreError, match="escapes the repository"):
        _commit(store)


def test_git_executable_failures_and_empty_failure_detail(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _store(tmp_path)
    ref = _commit(store)

    def missing_executable(*_: object, **__: object) -> object:
        raise FileNotFoundError("git")

    with monkeypatch.context() as scoped:
        scoped.setattr(
            "skill_lifecycle.storage.git.subprocess.run",
            missing_executable,
        )
        with pytest.raises(GitStoreError, match="git executable was not found"):
            store.commit_revision(
                asset_kind=AssetKind.SKILL,
                asset_name="alpha",
                version="1.1.0",
                files=_files(),
                message="commit",
            )
        with pytest.raises(GitStoreError, match="git executable was not found"):
            store._run_bytes("show", f"{ref.commit_sha}:skills/alpha/SKILL.md")

    with monkeypatch.context() as scoped:
        def fail_run(*_: object, **__: object) -> object:
            return type(
                "Result",
                (),
                {"returncode": 1, "stdout": b"", "stderr": b""},
            )()

        scoped.setattr(
            "skill_lifecycle.storage.git.subprocess.run",
            fail_run,
        )
        with pytest.raises(GitStoreError, match="unknown error"):
            store._run_bytes("show", "missing")
    assert store._failure(("commit",), "") == "git commit failed: unknown error"
