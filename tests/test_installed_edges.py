"""Edge cases for installed-skill scanning, versioning, and staged failures."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from skill_lifecycle.domain.revision import (
    AssetKind,
    CandidateRevision,
    ReleaseState,
)
from skill_lifecycle.domain.types import ContentRef
from skill_lifecycle.events import EventKind, EventLedger
from skill_lifecycle.installed import (
    InstalledSkillsError,
    inspect_skill_directory,
    next_version,
    scan_installed,
    sync_installed,
)
from skill_lifecycle.service import SkillServiceError
from skill_lifecycle.storage.git import GitContentStore
from skill_lifecycle.storage.records import SkillRecord
from skill_lifecycle.storage.sqlite import SqliteMetadataRegistry


def _write_skill(root: Path, name: str, body: str = "Use it.") -> Path:
    skill_dir = root / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(
        "---\n"
        f"name: {name}\n"
        f"description: {name} sample skill.\n"
        "---\n"
        f"{body}\n",
        encoding="utf-8",
    )
    return skill_dir


def test_scan_installed_reports_unreadable_skill_directory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "skills"
    skill_dir = _write_skill(root, "alpha")

    def fail_read(_: Path) -> dict[str, str | bytes]:
        raise OSError("permission denied")

    monkeypatch.setattr("skill_lifecycle.installed.load_skill_directory", fail_read)
    skill = inspect_skill_directory(skill_dir)
    assert skill.valid is False
    assert "could not read skill directory" in (skill.error or "")
    scanned = scan_installed(root)
    assert len(scanned) == 1
    assert scanned[0].valid is False


def test_next_version_bumps_major_minor_patch_and_rejects_bad_bump() -> None:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    empty = SkillRecord(
        name="alpha",
        description="alpha",
        release=ReleaseState(asset_kind=AssetKind.SKILL, asset_name="alpha"),
        created_at=now,
        updated_at=now,
    )
    assert next_version(None, initial="0.1.0", bump="major") == "0.1.0"
    assert next_version(empty, initial="0.1.0", bump="minor") == "0.1.0"
    with pytest.raises(InstalledSkillsError, match="unknown version bump"):
        next_version(empty, initial="0.1.0", bump="weird")

    candidate = CandidateRevision(
        asset_kind=AssetKind.SKILL,
        asset_name="alpha",
        version="1.0.0",
        content_ref=ContentRef(commit_sha="a" * 40, path="skills/alpha"),
        proposed_by="test",
        created_at=now,
    )
    with_candidate = SkillRecord(
        name="alpha",
        description="alpha",
        release=ReleaseState(asset_kind=AssetKind.SKILL, asset_name="alpha"),
        candidates=(candidate,),
        created_at=now,
        updated_at=now,
    )
    assert next_version(with_candidate, initial="0.1.0", bump="major") == "2.0.0"
    assert next_version(with_candidate, initial="0.1.0", bump="minor") == "1.1.0"
    assert next_version(with_candidate, initial="0.1.0", bump="patch") == "1.0.1"


def test_sync_installed_validates_options_and_apply_backend(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    _write_skill(root, "alpha")
    with pytest.raises(InstalledSkillsError, match="unknown version bump"):
        sync_installed(root, None, bump="weird")
    with pytest.raises(InstalledSkillsError):
        sync_installed(root, None, dry_run=True, initial_version="not-semver")
    with pytest.raises(InstalledSkillsError, match="requires a content store"):
        sync_installed(root, None, apply=True)


def test_sync_installed_records_import_failure_event(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "skills"
    _write_skill(root, "alpha")
    repo = tmp_path / "repo"
    database = tmp_path / "registry.db"
    store = GitContentStore(repo)
    store.init()

    def fail_import(self: object, *args: object, **kwargs: object) -> object:
        raise SkillServiceError("import exploded")

    monkeypatch.setattr(
        "skill_lifecycle.installed.SkillService.import_skill",
        fail_import,
    )
    with SqliteMetadataRegistry(database) as registry:
        result = sync_installed(
            root,
            EventLedger(tmp_path / "events.jsonl"),
            apply=True,
            content_store=store,
            registry=registry,
        )
    assert result.imported == ()
    assert result.errors == ("alpha: import exploded",)
    assert result.events[-1].event is EventKind.SKILL_IMPORT_FAILED
    assert result.events[-1].data["error"] == "import exploded"


def test_sync_installed_ignores_non_state_previous_events(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    _write_skill(root, "alpha")
    ledger = EventLedger(tmp_path / "events.jsonl")
    ledger.append_event(
        EventKind.SKILL_SEARCH,
        skill=None,
        device="dev",
        detail="query",
        data={},
    )
    ledger.append_event(
        EventKind.SKILL_IMPORTED,
        skill="alpha",
        device="dev",
        data={"note": "no state fields"},
    )
    result = sync_installed(root, ledger, dry_run=True)
    assert result.scanned == 1
    assert any(event.event is EventKind.SKILL_ADDED for event in result.events)
