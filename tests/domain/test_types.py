"""Validation rules for shared value types."""

from __future__ import annotations

import pytest
from pydantic import BaseModel, ValidationError

from skill_lifecycle.domain.types import ContentRef, SemVer, SkillName, version_key


class _NameModel(BaseModel):
    name: SkillName


class _VersionModel(BaseModel):
    version: SemVer


def test_skill_name_accepts_kebab_case() -> None:
    assert _NameModel(name="medical-literature").name == "medical-literature"


@pytest.mark.parametrize(
    "bad_name",
    ["Medical-Literature", "medical_literature", "medical--literature", "-medical", "medical-"],
)
def test_skill_name_rejects_non_kebab(bad_name: str) -> None:
    with pytest.raises(ValidationError):
        _NameModel(name=bad_name)


def test_skill_name_rejects_long_names() -> None:
    with pytest.raises(ValidationError):
        _NameModel(name="a" * 65)


@pytest.mark.parametrize("bad_version", ["1.2", "v1.2.3", "1.2.3.4", "01.2.3"])
def test_version_requires_three_numeric_parts(bad_version: str) -> None:
    with pytest.raises(ValidationError):
        _VersionModel(version=bad_version)


def test_version_key_orders_release_after_prerelease() -> None:
    assert version_key("1.0.0-rc.1") < version_key("1.0.0")
    assert version_key("1.9.0") < version_key("1.10.0")
    assert version_key("1.0.0-rc.2") < version_key("1.0.0-rc.10")


@pytest.mark.parametrize("bad_sha", ["abc", "A" * 12, "g" * 12])
def test_content_ref_requires_hex_commit_sha(bad_sha: str) -> None:
    with pytest.raises(ValidationError):
        ContentRef(commit_sha=bad_sha, path="skills/medical-literature")


def test_content_ref_normalizes_trailing_slash() -> None:
    ref = ContentRef(commit_sha="a" * 12, path="skills/medical-literature/")
    assert ref.path == "skills/medical-literature"
