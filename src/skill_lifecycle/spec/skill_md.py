"""Parse and validate the SKILL.md document for one skill."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationInfo,
    field_validator,
    model_validator,
)

from skill_lifecycle.domain.types import SkillName
from skill_lifecycle.spec.frontmatter import split_frontmatter

_KNOWN_FRONTMATTER_FIELDS = frozenset(
    {
        "name",
        "description",
        "license",
        "compatibility",
        "metadata",
        "allowed_tools",
        "allowed-tools",
    }
)


def _allow_extensions(info: ValidationInfo) -> bool:
    context = info.context
    return isinstance(context, Mapping) and bool(context.get("allow_extensions"))


def _metadata_entry(
    key: object, entry: object, *, allow_extensions: bool
) -> tuple[str, str]:
    if not isinstance(key, str):
        raise ValueError("metadata must be a map of string keys to string values")
    if isinstance(entry, str):
        return key, entry
    if not allow_extensions:
        raise ValueError("metadata must be a map of string keys to string values")
    try:
        value = json.dumps(
            entry,
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
        )
    except (TypeError, ValueError) as exc:
        raise ValueError(f"metadata field {key!r} is not serializable") from exc
    return key, value


class SkillFrontmatter(BaseModel):
    """The Agent Skills frontmatter fields, with spec constraints enforced."""

    model_config = ConfigDict(frozen=True, extra="allow", populate_by_name=True)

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

    @model_validator(mode="before")
    @classmethod
    def _strict_fields(cls, value: object, info: ValidationInfo) -> object:
        if isinstance(value, Mapping) and not _allow_extensions(info):
            unknown = sorted(
                str(key)
                for key in value
                if key not in _KNOWN_FRONTMATTER_FIELDS
            )
            if unknown:
                raise ValueError(
                    "unknown frontmatter fields: " + ", ".join(unknown)
                )
        return value

    @field_validator("metadata", mode="before")
    @classmethod
    def _string_map(cls, value: object, info: ValidationInfo) -> object:
        if value is None:
            return {}
        if not isinstance(value, Mapping):
            raise ValueError("metadata must be a map of string keys to string values")
        entries: dict[str, str] = {}
        allow_extensions = _allow_extensions(info)
        for key, entry in value.items():
            resolved_key, resolved_value = _metadata_entry(
                key, entry, allow_extensions=allow_extensions
            )
            entries[resolved_key] = resolved_value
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


def parse_skill_markdown(
    text: str, *, path: str = "SKILL.md", allow_extensions: bool = False
) -> SkillDocument:
    """Parse one SKILL.md text, raising on malformed frontmatter."""
    block = split_frontmatter(text)
    frontmatter = SkillFrontmatter.model_validate(
        block.data, context={"allow_extensions": allow_extensions}
    )
    return SkillDocument(frontmatter=frontmatter, body=block.body, path=path)
