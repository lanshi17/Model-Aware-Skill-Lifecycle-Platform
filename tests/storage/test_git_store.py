"""Git content store behaviour."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from skill_lifecycle.domain.revision import AssetKind
from skill_lifecycle.domain.types import ContentRef
from skill_lifecycle.storage.git import (
    GitContentStore,
    GitStoreError,
    NothingToCommitError,
    RevisionNotFoundError,
    VersionAlreadyExistsError,
)

_NAME = "medical-literature"


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout


def _store(tmp_path: Path) -> GitContentStore:
    store = GitContentStore(tmp_path / "repo")
    store.init()
    return store


def _files(body: str = "Body.") -> dict[str, str]:
    return {
        f"skills/{_NAME}/SKILL.md": (
            f"---\nname: {_NAME}\ndescription: x\n---\n{body}\n"
        ),
        f"skills/{_NAME}/references/PROTOCOL.md": "# Protocol\n",
    }


def _commit(
    store: GitContentStore,
    version: str = "1.0.0",
    body: str = "Body.",
) -> ContentRef:
    return store.commit_revision(
        asset_kind=AssetKind.SKILL,
        asset_name=_NAME,
        version=version,
        files=_files(body),
        message=f"skill {_NAME} {version}",
    )


def test_commit_writes_tagged_revision(tmp_path: Path) -> None:
    store = _store(tmp_path)
    ref = _commit(store)

    assert ref.path == f"skills/{_NAME}"
    assert len(ref.commit_sha) == 40
    assert ref.commit_sha == _git(store.repo_path, "rev-parse", "HEAD").strip()
    assert f"skills/{_NAME}/v1.0.0" in _git(store.repo_path, "tag", "--list")


def test_read_revision_round_trips_files(tmp_path: Path) -> None:
    store = _store(tmp_path)
    ref = _commit(store)

    files = store.read_revision(ref)
    assert files[f"skills/{_NAME}/SKILL.md"].decode() == _files()[
        f"skills/{_NAME}/SKILL.md"
    ]
    assert files[f"skills/{_NAME}/references/PROTOCOL.md"] == b"# Protocol\n"


def test_binary_files_round_trip(tmp_path: Path) -> None:
    store = _store(tmp_path)
    files: dict[str, str | bytes] = dict(_files())
    files[f"skills/{_NAME}/assets/logo.png"] = b"\x89PNG\r\n\x1a\n"
    ref = store.commit_revision(
        asset_kind=AssetKind.SKILL,
        asset_name=_NAME,
        version="1.0.0",
        files=files,
        message="skill import",
    )

    assert store.read_revision(ref)[f"skills/{_NAME}/assets/logo.png"] == (
        b"\x89PNG\r\n\x1a\n"
    )


def test_versions_are_listed_in_semantic_order(tmp_path: Path) -> None:
    store = _store(tmp_path)
    _commit(store, "1.0.0", "One.")
    _commit(store, "1.10.0", "Two.")
    _commit(store, "2.0.0", "Three.")

    assert store.list_versions(AssetKind.SKILL, _NAME) == ("1.0.0", "1.10.0", "2.0.0")


def test_resolve_version_returns_tagged_commit(tmp_path: Path) -> None:
    store = _store(tmp_path)
    first = _commit(store, "1.0.0", "One.")
    _commit(store, "1.1.0", "Two.")

    resolved = store.resolve_version(AssetKind.SKILL, _NAME, "1.0.0")
    assert resolved.commit_sha == first.commit_sha
    assert resolved.path == first.path


def test_duplicate_version_is_rejected_before_writing(tmp_path: Path) -> None:
    store = _store(tmp_path)
    _commit(store)
    head = _git(store.repo_path, "rev-parse", "HEAD").strip()

    with pytest.raises(VersionAlreadyExistsError):
        _commit(store, "1.0.0", "Different body.")

    assert _git(store.repo_path, "rev-parse", "HEAD").strip() == head
    assert store.list_versions(AssetKind.SKILL, _NAME) == ("1.0.0",)


def test_removed_files_do_not_survive_in_next_revision(tmp_path: Path) -> None:
    store = _store(tmp_path)
    first = store.commit_revision(
        asset_kind=AssetKind.SKILL,
        asset_name=_NAME,
        version="1.0.0",
        files=_files(),
        message="v1",
    )
    second = store.commit_revision(
        asset_kind=AssetKind.SKILL,
        asset_name=_NAME,
        version="1.1.0",
        files={f"skills/{_NAME}/SKILL.md": "Body v2.\n"},
        message="v2",
    )

    assert f"skills/{_NAME}/references/PROTOCOL.md" in store.read_revision(first)
    assert set(store.read_revision(second)) == {f"skills/{_NAME}/SKILL.md"}
    assert not (store.repo_path / "skills" / _NAME / "references" / "PROTOCOL.md").exists()


def test_unchanged_content_is_not_committed(tmp_path: Path) -> None:
    store = _store(tmp_path)
    _commit(store, "1.0.0")
    head = _git(store.repo_path, "rev-parse", "HEAD").strip()

    with pytest.raises(NothingToCommitError):
        _commit(store, "1.1.0")

    assert _git(store.repo_path, "rev-parse", "HEAD").strip() == head
    assert store.list_versions(AssetKind.SKILL, _NAME) == ("1.0.0",)


def test_files_outside_asset_directory_are_rejected(tmp_path: Path) -> None:
    store = _store(tmp_path)
    with pytest.raises(GitStoreError):
        store.commit_revision(
            asset_kind=AssetKind.SKILL,
            asset_name=_NAME,
            version="1.0.0",
            files={"skills/other-skill/SKILL.md": "x"},
            message="import",
        )
    assert not (store.repo_path / "skills").exists()


def test_path_traversal_is_rejected(tmp_path: Path) -> None:
    store = _store(tmp_path)
    with pytest.raises(GitStoreError):
        store.commit_revision(
            asset_kind=AssetKind.SKILL,
            asset_name=_NAME,
            version="1.0.0",
            files={f"skills/{_NAME}/../../evil.txt": "x"},
            message="import",
        )
    assert not (store.repo_path.parent / "evil.txt").exists()


def test_blank_commit_message_is_rejected(tmp_path: Path) -> None:
    store = _store(tmp_path)
    with pytest.raises(GitStoreError):
        store.commit_revision(
            asset_kind=AssetKind.SKILL,
            asset_name=_NAME,
            version="1.0.0",
            files=_files(),
            message="   ",
        )


def test_unrelated_worktree_files_are_not_committed(tmp_path: Path) -> None:
    store = _store(tmp_path)
    (store.repo_path / "notes.txt").write_text("local\n", encoding="utf-8")
    _commit(store)

    committed = _git(
        store.repo_path, "show", "--name-only", "--format=", "HEAD"
    ).split()
    assert "notes.txt" not in committed
    assert (store.repo_path / "notes.txt").exists()


def test_unknown_commit_is_reported(tmp_path: Path) -> None:
    store = _store(tmp_path)
    _commit(store)
    with pytest.raises(RevisionNotFoundError):
        store.read_revision(
            ContentRef(commit_sha="0" * 40, path=f"skills/{_NAME}")
        )


def test_unknown_version_is_reported(tmp_path: Path) -> None:
    store = _store(tmp_path)
    _commit(store)
    with pytest.raises(RevisionNotFoundError):
        store.resolve_version(AssetKind.SKILL, _NAME, "9.9.9")


def test_malformed_version_tag_is_reported(tmp_path: Path) -> None:
    store = _store(tmp_path)
    _commit(store)
    _git(
        store.repo_path,
        "-c",
        "tag.gpgSign=false",
        "tag",
        f"skills/{_NAME}/vbad",
        "HEAD",
    )

    with pytest.raises(GitStoreError):
        store.list_versions(AssetKind.SKILL, _NAME)


def test_init_is_idempotent(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.init()
    _commit(store)
    assert store.list_versions(AssetKind.SKILL, _NAME) == ("1.0.0",)
