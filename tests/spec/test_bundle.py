"""Bundle-level layout validation and domain conversion."""

from __future__ import annotations

import pytest

from skill_lifecycle.domain.model import ModelProfile
from skill_lifecycle.domain.resolver import resolve_skill
from skill_lifecycle.spec.bundle import (
    SkillBundleResult,
    build_skill_definition,
    parse_skill_bundle,
)
from skill_lifecycle.spec.report import IssueCode, SkillValidationError

_SKILL_MD = (
    "---\n"
    "name: medical-literature\n"
    "description: Search and grade medical literature.\n"
    "---\n"
    "# Instructions\n"
    "\n"
    "Use the search protocol.\n"
)

_ADAPTER_MD = (
    "---\n"
    "name: gpt-5\n"
    "description: GPT-5 overlay.\n"
    "---\n"
    "Prefer parallel tool calls.\n"
)


def _bundle() -> dict[str, str | bytes]:
    return {
        "skills/medical-literature/SKILL.md": _SKILL_MD,
        "skills/medical-literature/references/PROTOCOL.md": "# Protocol\n",
        "skills/medical-literature/scripts/search.py": "print('search')\n",
    }


def _codes(result: SkillBundleResult) -> set[IssueCode]:
    return {issue.code for issue in result.report.issues}


def test_valid_bundle_parses_and_builds_definition() -> None:
    result = parse_skill_bundle(_bundle())
    assert result.report.is_valid
    skill = result.require_skill()
    assert skill.name == "medical-literature"
    assert skill.references == ("references/PROTOCOL.md",)
    assert skill.scripts == ("scripts/search.py",)
    assert skill.assets == ()
    assert skill.adapters == ()

    definition = build_skill_definition(skill)
    assert definition.name == "medical-literature"
    assert definition.core.instructions == skill.document.body
    assert definition.core.references == ("references/PROTOCOL.md",)


def test_missing_skill_md_is_reported() -> None:
    result = parse_skill_bundle({"README.md": "# Repo\n"})
    assert result.skill is None
    assert _codes(result) == {IssueCode.MISSING_SKILL_MD}
    with pytest.raises(SkillValidationError):
        result.require_skill()


def test_multiple_skills_are_rejected() -> None:
    files = _bundle()
    files["skills/other-skill/SKILL.md"] = _SKILL_MD.replace(
        "medical-literature", "other-skill"
    )
    result = parse_skill_bundle(files)
    assert result.skill is None
    assert IssueCode.MULTIPLE_SKILLS in _codes(result)


def test_frontmatter_name_must_match_directory() -> None:
    files = _bundle()
    files["skills/medical-literature/SKILL.md"] = _SKILL_MD.replace(
        "name: medical-literature", "name: other-skill"
    )
    result = parse_skill_bundle(files)
    assert result.skill is None
    assert _codes(result) == {IssueCode.NAME_DIRECTORY_MISMATCH}


def test_invalid_skill_directory_is_rejected() -> None:
    files = {
        "skills/Medical-Literature/SKILL.md": _SKILL_MD,
    }
    result = parse_skill_bundle(files)
    assert result.skill is None
    assert _codes(result) == {IssueCode.INVALID_SKILL_DIRECTORY}


def test_empty_body_is_rejected() -> None:
    files = _bundle()
    files["skills/medical-literature/SKILL.md"] = (
        "---\nname: medical-literature\ndescription: x\n---\n\n"
    )
    result = parse_skill_bundle(files)
    assert result.skill is None
    assert IssueCode.EMPTY_BODY in _codes(result)


def test_invalid_frontmatter_field_is_reported() -> None:
    files = _bundle()
    files["skills/medical-literature/SKILL.md"] = (
        "---\nname: medical-literature\n---\nBody.\n"
    )
    result = parse_skill_bundle(files)
    assert result.skill is None
    assert _codes(result) == {IssueCode.INVALID_FRONTMATTER_FIELD}


def test_invalid_yaml_is_reported() -> None:
    files = _bundle()
    files["skills/medical-literature/SKILL.md"] = "---\nname: [\n---\nBody.\n"
    result = parse_skill_bundle(files)
    assert result.skill is None
    assert _codes(result) == {IssueCode.INVALID_FRONTMATTER_YAML}


def test_binary_assets_are_listed_without_decoding() -> None:
    files = _bundle()
    files["skills/medical-literature/assets/logo.png"] = b"\x89PNG\r\n"
    result = parse_skill_bundle(files)
    assert result.report.is_valid
    assert result.require_skill().assets == ("assets/logo.png",)


def test_invalid_utf8_skill_md_is_reported() -> None:
    files = _bundle()
    files["skills/medical-literature/SKILL.md"] = b"\xff\xfe---"
    result = parse_skill_bundle(files)
    assert result.skill is None
    assert _codes(result) == {IssueCode.INVALID_TEXT_ENCODING}


def test_valid_adapter_is_parsed_and_resolved() -> None:
    files = _bundle()
    files["skills/medical-literature/adapters/gpt-5/SKILL.md"] = _ADAPTER_MD
    result = parse_skill_bundle(files)
    assert result.report.is_valid
    skill = result.require_skill()
    assert [adapter.adapter_key for adapter in skill.adapters] == ["gpt-5"]

    definition = build_skill_definition(skill)
    profile = ModelProfile(
        model_id="gpt-5.1",
        provider="openai",
        display_name="GPT-5.1",
        context_window=200_000,
        max_output_tokens=8_192,
        adapter_key="gpt-5",
    )
    resolved = resolve_skill(definition, profile)
    assert resolved.adapter_key == "gpt-5"
    assert resolved.instructions.endswith("Use the search protocol.\n\nPrefer parallel tool calls.")


def test_adapter_requires_skill_md() -> None:
    files = _bundle()
    files["skills/medical-literature/adapters/gpt-5/notes.md"] = "notes\n"
    result = parse_skill_bundle(files)
    assert result.skill is None
    assert IssueCode.MISSING_ADAPTER_SKILL_MD in _codes(result)


def test_adapter_key_must_be_kebab_case() -> None:
    files = _bundle()
    files["skills/medical-literature/adapters/GPT-5/SKILL.md"] = _ADAPTER_MD
    result = parse_skill_bundle(files)
    assert result.skill is None
    assert IssueCode.INVALID_ADAPTER_KEY in _codes(result)


def test_adapter_name_must_match_key() -> None:
    files = _bundle()
    files["skills/medical-literature/adapters/gpt-5/SKILL.md"] = _ADAPTER_MD.replace(
        "name: gpt-5", "name: claude"
    )
    result = parse_skill_bundle(files)
    assert result.skill is None
    assert IssueCode.ADAPTER_NAME_MISMATCH in _codes(result)


def test_file_directly_under_adapters_is_rejected() -> None:
    files = _bundle()
    files["skills/medical-literature/adapters/README.md"] = "# Adapters\n"
    result = parse_skill_bundle(files)
    assert result.skill is None
    assert IssueCode.INVALID_ADAPTER_LAYOUT in _codes(result)


def test_extra_skill_files_are_allowed() -> None:
    files = _bundle()
    files["skills/medical-literature/README.md"] = "# Extra\n"
    result = parse_skill_bundle(files)
    assert result.report.is_valid
