"""SKILL.md frontmatter validation."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from skill_lifecycle.spec.skill_md import (
    SkillDocument,
    SkillFrontmatter,
    parse_skill_markdown,
)


def _document(frontmatter: str, body: str = "Instructions.") -> SkillDocument:
    return parse_skill_markdown(
        f"---\n{frontmatter}\n---\n{body}",
        path="skills/pdf-processing/SKILL.md",
    )


def test_minimal_frontmatter_parses() -> None:
    document = _document("name: pdf-processing\ndescription: Extract text from PDFs.")
    assert document.frontmatter.name == "pdf-processing"
    assert document.frontmatter.description == "Extract text from PDFs."
    assert document.frontmatter.allowed_tools == ()
    assert document.frontmatter.metadata == {}
    assert document.body == "Instructions."


def test_optional_fields_parse() -> None:
    frontmatter = "\n".join(
        [
            "name: pdf-processing",
            "description: Extract text from PDFs.",
            "license: Apache-2.0",
            "compatibility: Requires Python 3.14+ and uv",
            "allowed-tools: Bash(git:*) Read",
            "metadata:",
            "  author: example-org",
            '  version: "1.0"',
        ]
    )
    document = _document(frontmatter)
    assert document.frontmatter.license == "Apache-2.0"
    assert document.frontmatter.compatibility == "Requires Python 3.14+ and uv"
    assert document.frontmatter.allowed_tools == ("Bash(git:*)", "Read")
    assert document.frontmatter.metadata["version"] == "1.0"


@pytest.mark.parametrize(
    "frontmatter",
    [
        "name: PDF-Processing\ndescription: x",
        'name: pdf-processing\ndescription: ""',
        "name: pdf-processing",
        "name: pdf-processing\ndescription: x\nallowed-tools:\n  - Read",
        "name: pdf-processing\ndescription: x\nmetadata:\n  version: 1.0",
        "name: pdf-processing\ndescription: x\nunknown-field: y",
    ],
)
def test_invalid_frontmatter_is_rejected(frontmatter: str) -> None:
    with pytest.raises(ValidationError):
        _document(frontmatter)


def test_description_length_limit() -> None:
    accepted = SkillFrontmatter(name="pdf-processing", description="a" * 1024)
    assert len(accepted.description) == 1024
    with pytest.raises(ValidationError):
        SkillFrontmatter(name="pdf-processing", description="a" * 1025)


def test_compatibility_length_limit() -> None:
    with pytest.raises(ValidationError):
        SkillFrontmatter(
            name="pdf-processing",
            description="x",
            compatibility="a" * 501,
        )


def test_whitespace_only_description_is_rejected() -> None:
    with pytest.raises(ValidationError):
        SkillFrontmatter(name="pdf-processing", description="   ")


def test_extension_frontmatter_requires_compatibility_mode() -> None:
    text = (
        "---\n"
        "name: pdf-processing\n"
        "description: Extract text from PDFs.\n"
        "hide: true\n"
        "dependencies:\n"
        "  - other-skill@latest\n"
        "metadata:\n"
        "  version: 1.0\n"
        "  requires:\n"
        "    bins: [pdftotext]\n"
        "---\n"
        "Instructions.\n"
    )
    with pytest.raises(ValidationError):
        parse_skill_markdown(text)

    document = parse_skill_markdown(text, allow_extensions=True)
    assert document.frontmatter.metadata["version"] == "1.0"
    assert document.frontmatter.metadata["requires"] == '{"bins":["pdftotext"]}'
    assert document.frontmatter.model_extra == {
        "hide": True,
        "dependencies": ["other-skill@latest"],
    }


def test_allowed_tools_accepts_snake_case_alias() -> None:
    frontmatter = SkillFrontmatter.model_validate(
        {
            "name": "pdf-processing",
            "description": "x",
            "allowed_tools": "Read Write",
        }
    )
    assert frontmatter.allowed_tools == ("Read", "Write")


def test_body_is_preserved_verbatim() -> None:
    document = parse_skill_markdown(
        "---\nname: pdf-processing\ndescription: x\n---\n## Steps\n\n1. Run.\n"
    )
    assert document.body == "## Steps\n\n1. Run.\n"
