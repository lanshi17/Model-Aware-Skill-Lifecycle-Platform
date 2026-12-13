"""End-to-end seam: parsed bundle to Git revision to registry record."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from skill_lifecycle.domain.revision import (
    AssetKind,
    ReleaseRevision,
    ReleaseState,
)
from skill_lifecycle.spec.bundle import build_skill_definition, parse_skill_bundle
from skill_lifecycle.storage.git import GitContentStore
from skill_lifecycle.storage.records import SkillRecord
from skill_lifecycle.storage.sqlite import SqliteMetadataRegistry

_NOW = datetime(2026, 1, 1, tzinfo=UTC)
_NAME = "medical-literature"


def _files() -> dict[str, str]:
    return {
        f"skills/{_NAME}/SKILL.md": (
            "---\n"
            f"name: {_NAME}\n"
            "description: Search and grade medical literature.\n"
            "---\n"
            "# Instructions\n"
            "\n"
            "Use the search protocol.\n"
        ),
        f"skills/{_NAME}/references/PROTOCOL.md": "# Protocol\n",
    }


def test_bundle_round_trips_through_git_and_registry(tmp_path: Path) -> None:
    parsed = parse_skill_bundle(_files()).require_skill()
    definition = build_skill_definition(parsed)

    store = GitContentStore(tmp_path / "repo")
    store.init()
    ref = store.commit_revision(
        asset_kind=AssetKind.SKILL,
        asset_name=definition.name,
        version="1.0.0",
        files=_files(),
        message="import medical-literature 1.0.0",
    )
    assert store.list_versions(AssetKind.SKILL, definition.name) == ("1.0.0",)
    assert store.resolve_version(AssetKind.SKILL, definition.name, "1.0.0") == ref

    reparsed = parse_skill_bundle(store.read_revision(ref)).require_skill()
    assert reparsed.document.body == parsed.document.body
    assert reparsed.references == ("references/PROTOCOL.md",)
    assert build_skill_definition(reparsed).core.instructions == (
        definition.core.instructions
    )

    release = ReleaseRevision(
        asset_kind=AssetKind.SKILL,
        asset_name=definition.name,
        version="1.0.0",
        content_ref=ref,
        reviewer="reviewer",
        promoted_at=_NOW,
    )
    record = SkillRecord(
        name=definition.name,
        description=parsed.document.frontmatter.description,
        release=ReleaseState(
            asset_kind=AssetKind.SKILL,
            asset_name=definition.name,
            current=release,
            history=(release,),
        ),
        created_at=_NOW,
        updated_at=_NOW,
    )

    database = tmp_path / "registry.db"
    with SqliteMetadataRegistry(database) as registry:
        registry.save_skill(record)

    with SqliteMetadataRegistry(database) as registry:
        loaded = registry.get_skill(definition.name)
    assert loaded == record
    assert loaded is not None
    assert loaded.release.current is not None
    assert loaded.release.current.content_ref == ref
