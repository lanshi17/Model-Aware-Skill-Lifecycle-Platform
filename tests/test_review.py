"""Asset revision diff rendering and CLI."""

from __future__ import annotations

from pathlib import Path

import pytest

from skill_lifecycle.cli import main
from skill_lifecycle.domain.revision import AssetKind
from skill_lifecycle.review import ChangeKind, diff_versions, render_diff
from skill_lifecycle.storage.git import GitContentStore

_NAME = "medical-literature"


def _store(tmp_path: Path) -> GitContentStore:
    store = GitContentStore(tmp_path / "repo")
    store.init()
    return store


def _commit(
    store: GitContentStore,
    version: str,
    files: dict[str, str | bytes],
) -> None:
    store.commit_revision(
        asset_kind=AssetKind.SKILL,
        asset_name=_NAME,
        version=version,
        files=files,
        message=f"release {version}",
    )


def _files(body: str, *, reference: str = "Old protocol.") -> dict[str, str | bytes]:
    return {
        f"skills/{_NAME}/SKILL.md": (
            "---\nname: medical-literature\n"
            "description: Search and grade medical literature.\n"
            "---\n"
            f"{body}\n"
        ),
        f"skills/{_NAME}/references/PROTOCOL.md": reference,
    }


def test_diff_versions_reports_added_removed_and_modified(tmp_path: Path) -> None:
    store = _store(tmp_path)
    old_files: dict[str, str | bytes] = _files("Use protocol.")
    old_files[f"skills/{_NAME}/references/REMOVED.md"] = "Old note.\n"
    _commit(store, "1.0.0", old_files)
    new_files: dict[str, str | bytes] = _files(
        "Use revised protocol.", reference="New protocol."
    )
    new_files[f"skills/{_NAME}/references/ADDED.md"] = "New note.\n"
    _commit(store, "1.1.0", new_files)

    diffs = diff_versions(
        store,
        asset_kind=AssetKind.SKILL,
        asset_name=_NAME,
        from_version="1.0.0",
        to_version="1.1.0",
    )

    by_path = {diff.path: diff for diff in diffs}
    assert set(by_path) == {
        f"skills/{_NAME}/SKILL.md",
        f"skills/{_NAME}/references/PROTOCOL.md",
        f"skills/{_NAME}/references/ADDED.md",
        f"skills/{_NAME}/references/REMOVED.md",
    }
    assert by_path[f"skills/{_NAME}/references/ADDED.md"].change is ChangeKind.ADDED
    assert by_path[f"skills/{_NAME}/references/REMOVED.md"].change is ChangeKind.REMOVED
    assert by_path[f"skills/{_NAME}/SKILL.md"].change is ChangeKind.MODIFIED

    rendered = render_diff(
        by_path[f"skills/{_NAME}/references/PROTOCOL.md"],
        from_label="1.0.0",
        to_label="1.1.0",
    )
    assert "modified:" in rendered
    assert "-Old protocol." in rendered
    assert "+New protocol." in rendered


def test_diff_versions_handles_unchanged_and_binary_files(tmp_path: Path) -> None:
    store = _store(tmp_path)
    old_files: dict[str, str | bytes] = _files("Same.")
    old_files[f"skills/{_NAME}/assets/logo.bin"] = b"\x00\x01"
    _commit(store, "1.0.0", old_files)
    new_files: dict[str, str | bytes] = _files("Same.")
    new_files[f"skills/{_NAME}/assets/logo.bin"] = b"\x00\x02"
    _commit(store, "1.1.0", new_files)

    diffs = diff_versions(
        store,
        asset_kind=AssetKind.SKILL,
        asset_name=_NAME,
        from_version="1.0.0",
        to_version="1.1.0",
    )

    assert [diff.path for diff in diffs] == [f"skills/{_NAME}/assets/logo.bin"]
    rendered = render_diff(diffs[0], from_label="1.0.0", to_label="1.1.0")
    assert rendered.startswith("binary:")


def test_diff_cli_prints_changes_and_reports_missing_version(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = tmp_path / "repo"
    database = tmp_path / "registry.db"
    skill_dir = tmp_path / _NAME
    skill_dir.mkdir()
    skill_md = skill_dir / "SKILL.md"

    skill_md.write_text(
        "---\nname: medical-literature\n"
        "description: Search and grade medical literature.\n"
        "---\nUse protocol.\n",
        encoding="utf-8",
    )
    assert (
        main(
            [
                "import",
                str(skill_dir),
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
    skill_md.write_text(
        "---\nname: medical-literature\n"
        "description: Search and grade medical literature.\n"
        "---\nUse revised protocol.\n",
        encoding="utf-8",
    )
    assert (
        main(
            [
                "import",
                str(skill_dir),
                "--version",
                "1.1.0",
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
                "diff",
                _NAME,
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
    output = capsys.readouterr().out
    assert "diff: skill/medical-literature 1.0.0 -> 1.1.0" in output
    assert "modified: skills/medical-literature/SKILL.md" in output
    assert "+Use revised protocol." in output

    assert (
        main(
            [
                "diff",
                _NAME,
                "--from",
                "1.0.0",
                "--to",
                "9.9.9",
                "--repo",
                str(repo),
            ]
        )
        == 1
    )
    assert "error:" in capsys.readouterr().err
