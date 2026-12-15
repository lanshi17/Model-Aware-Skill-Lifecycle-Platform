"""Edge cases for skill frontmatter validation and automatic discovery."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from skill_lifecycle.agents import AgentRootSpec
from skill_lifecycle.discovery import DiscoveryError, discover_skills
from skill_lifecycle.spec.skill_md import SkillFrontmatter


def test_skill_frontmatter_metadata_and_allowed_tools_edges() -> None:
    with pytest.raises(ValidationError, match="string keys"):
        SkillFrontmatter.model_validate(
            {
                "name": "alpha",
                "description": "alpha",
                "metadata": {1: "value"},
            }
        )
    with pytest.raises(ValidationError, match="string keys"):
        SkillFrontmatter.model_validate(
            {
                "name": "alpha",
                "description": "alpha",
                "metadata": {"key": 1},
            }
        )
    with pytest.raises(ValidationError, match="not serializable"):
        SkillFrontmatter.model_validate(
            {
                "name": "alpha",
                "description": "alpha",
                "metadata": {"key": object()},
            },
            context={"allow_extensions": True},
        )
    with pytest.raises(ValidationError, match="must be a map"):
        SkillFrontmatter.model_validate(
            {
                "name": "alpha",
                "description": "alpha",
                "metadata": "not-a-map",
            }
        )
    frontmatter = SkillFrontmatter.model_validate(
        {"name": "alpha", "description": "alpha", "metadata": None}
    )
    assert frontmatter.metadata == {}
    with pytest.raises(ValidationError, match="space-separated string"):
        SkillFrontmatter.model_validate(
            {
                "name": "alpha",
                "description": "alpha",
                "allowed-tools": ["Read"],
            }
        )
    assert SkillFrontmatter.model_validate(
        {"name": "alpha", "description": "alpha", "allowed-tools": None}
    ).allowed_tools == ()


def _write_skill(root: Path, name: str) -> Path:
    directory = root / name
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "SKILL.md").write_text(
        "---\n"
        f"name: {name}\n"
        f"description: {name} skill.\n"
        "---\n"
        "Body.\n",
        encoding="utf-8",
    )
    return directory


def test_discover_skips_noise_and_handles_missing_database(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "skills"
    _write_skill(root, "alpha")
    with pytest.raises(DiscoveryError, match="does not exist"):
        discover_skills(skills_root=tmp_path / "missing")
    report = discover_skills(skills_root=root, database=None, roots=())
    assert report.database is None
    assert report.skills[0].management == "unregistered"

    claude = tmp_path / "claude"
    claude.mkdir()
    (claude / ".hidden").mkdir()
    (claude / "notes.txt").write_text("note", encoding="utf-8")
    (claude / "empty").mkdir()
    not_skill = root / "not-skill"
    not_skill.mkdir()
    (claude / "inside-no-skill").symlink_to(not_skill, target_is_directory=True)
    (claude / "broken").symlink_to(root / "ghost", target_is_directory=True)
    (claude / "alpha").symlink_to(root / "alpha", target_is_directory=True)
    report = discover_skills(
        skills_root=root,
        database=tmp_path / "missing.db",
        roots=(AgentRootSpec("claude", claude),),
    )
    kinds = {(skill.name, skill.location): skill.kind for skill in report.skills}
    assert ("alpha", "claude") in kinds
    assert ("broken", "claude") in kinds
    assert ("empty", "claude") not in kinds
    assert ("notes.txt", "claude") not in kinds
    assert (".hidden", "claude") not in kinds

    def fail_readlink(_: Path) -> str:
        raise OSError("readlink failed")

    monkeypatch.setattr("skill_lifecycle.agents.os.readlink", fail_readlink)
    failed = discover_skills(
        skills_root=root,
        database=None,
        roots=(AgentRootSpec("claude", claude),),
    )
    assert all(skill.kind != "linked" for skill in failed.skills)
