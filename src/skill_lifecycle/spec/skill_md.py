"""Parse and validate the SKILL.md document for one skill."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from pydantic import BaseModel, ConfigDict, Field, field_validator

from skill_lifecycle.domain.types import SkillName
from skill_lifecycle.spec.frontmatter import split_frontmatter


class SkillFrontmatter(BaseModel):
    """The Agent Skills frontmatter fields, with spec constraints enforced."""

    model_config = ConfigDict(frozen=True, extra="forbid", populate_by_name=True)

    name: SkillName
    description: str = Field(min_length=1, max_length=1024)
    license: str | None = Field(default=None, min_length=1)
    compatibility: str | None = Field(default=None, min_length=1, max_length=500)
    metadata: Mapping[str, str] = Field(default_factory=dict)
    allowed_tools: tuple[str, ...] = Field(default=(), alias="allowed-tools")

    @field_validator("description", "license", "compatibility")
    @classmethod
    def _not_blank(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("must not be blank")
        return value

    @field_validator("metadata", mode="before")
    @classmethod
    def _string_map(cls, value: object) -> object:
        if value is None:
            return {}
        if not isinstance(value, Mapping):
            raise ValueError("metadata must be a map of string keys to string values")
        entries = dict(value)
        for key, entry in entries.items():
            if not isinstance(key, str) or not isinstance(entry, str):
                raise ValueError(
                    "metadata must be a map of string keys to string values"
                )
        return entries

    @field_validator("allowed_tools", mode="before")
    @classmethod
    def _split_allowed_tools(cls, value: object) -> object:
        if value is None:
            return ()
        if not isinstance(value, str):
            raise ValueError("allowed-tools must be a space-separated string")
        return tuple(value.split())


@dataclass(frozen=True)
class SkillDocument:
    """A parsed SKILL.md: validated frontmatter plus the instruction body."""

    frontmatter: SkillFrontmatter
    body: str
    path: str


def parse_skill_markdown(text: str, *, path: str = "SKILL.md") -> SkillDocument:
    """Parse one SKILL.md text, raising on malformed frontmatter."""
    block = split_frontmatter(text)
    frontmatter = SkillFrontmatter.model_validate(block.data)
    return SkillDocument(frontmatter=frontmatter, body=block.body, path=path)
