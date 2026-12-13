"""Validated value types shared across the domain models."""

from __future__ import annotations

import re
from typing import Annotated

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, field_validator

_KEBAB_PATTERN = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_MAX_KEBAB_LENGTH = 64
_SEMVER_PATTERN = re.compile(
    r"^(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)"
    r"(?:-[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?"
    r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?$"
)
_COMMIT_SHA_PATTERN = re.compile(r"^[0-9a-f]{7,40}$")


def _require_kebab(value: str, label: str) -> str:
    if len(value) > _MAX_KEBAB_LENGTH:
        raise ValueError(f"{label} must be at most {_MAX_KEBAB_LENGTH} characters")
    if not _KEBAB_PATTERN.fullmatch(value):
        raise ValueError(f"{label} must be lowercase alphanumeric words joined by single hyphens")
    return value


def _validate_skill_name(value: str) -> str:
    return _require_kebab(value, "skill name")


def _validate_adapter_key(value: str) -> str:
    return _require_kebab(value, "adapter key")


def _validate_step_id(value: str) -> str:
    return _require_kebab(value, "step id")


def _validate_semver(value: str) -> str:
    if not _SEMVER_PATTERN.fullmatch(value):
        raise ValueError("version must be a semantic version such as 1.2.3 or 2.0.0-rc.1")
    return value


def _validate_commit_sha(value: str) -> str:
    if not _COMMIT_SHA_PATTERN.fullmatch(value):
        raise ValueError("commit sha must be 7 to 40 lowercase hexadecimal characters")
    return value


SkillName = Annotated[str, AfterValidator(_validate_skill_name)]
AdapterKey = Annotated[str, AfterValidator(_validate_adapter_key)]
StepId = Annotated[str, AfterValidator(_validate_step_id)]
SemVer = Annotated[str, AfterValidator(_validate_semver)]
CommitSha = Annotated[str, AfterValidator(_validate_commit_sha)]


def version_key(version: str) -> tuple[int, int, int, int, tuple[tuple[int, int, str], ...]]:
    """Return an ordering key where a release sorts after its prereleases."""
    _validate_semver(version)
    core, _, _build = version.partition("+")
    core, _, prerelease = core.partition("-")
    major, minor, patch = core.split(".")
    if not prerelease:
        return (int(major), int(minor), int(patch), 1, ())
    parts = tuple(_prerelease_key(part) for part in prerelease.split("."))
    return (int(major), int(minor), int(patch), 0, parts)


def _prerelease_key(part: str) -> tuple[int, int, str]:
    if part.isdigit():
        return (0, int(part), "")
    return (1, 0, part)


class ContentRef(BaseModel):
    """Location of one immutable asset revision in the content store."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    store: str = Field(default="git", min_length=1)
    commit_sha: CommitSha
    path: str = Field(min_length=1)

    @field_validator("path")
    @classmethod
    def _strip_trailing_slash(cls, value: str) -> str:
        normalized = value.rstrip("/")
        if not normalized:
            raise ValueError("path must not be empty")
        return normalized
