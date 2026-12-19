"""Metadata registry contract shared by the memory and SQLite backends."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from skill_registry.domain.model import Capability, ModelProfile
from skill_registry.domain.revision import (
    AssetKind,
    ReleaseRevision,
    ReleaseState,
)
from skill_registry.domain.types import ContentRef
from skill_registry.ports import MetadataRegistry
from skill_registry.storage.memory import InMemoryMetadataRegistry
from skill_registry.storage.records import PromptRecord, SkillRecord, WorkflowRecord
from skill_registry.storage.sqlite import SqliteMetadataRegistry

_NOW = datetime(2026, 1, 1, tzinfo=UTC)


def _release(
    kind: AssetKind, name: str, version: str = "1.0.0"
) -> ReleaseState:
    release = ReleaseRevision(
        asset_kind=kind,
        asset_name=name,
        version=version,
        content_ref=ContentRef(
            commit_sha="a" * 40, path=f"{kind.directory}/{name}"
        ),
        reviewer="reviewer",
        promoted_at=_NOW,
    )
    return ReleaseState(
        asset_kind=kind,
        asset_name=name,
        current=release,
        history=(release,),
    )


def _skill_record(
    name: str = "medical-literature",
    description: str = "Search and grade medical literature.",
) -> SkillRecord:
    return SkillRecord(
        name=name,
        description=description,
        release=_release(AssetKind.SKILL, name),
        created_at=_NOW,
        updated_at=_NOW,
    )


def _workflow_record(name: str = "review-pipeline") -> WorkflowRecord:
    return WorkflowRecord(
        name=name,
        description="Deterministic review workflow.",
        release=_release(AssetKind.WORKFLOW, name),
        created_at=_NOW,
        updated_at=_NOW,
    )


def _prompt_record(name: str = "persona") -> PromptRecord:
    return PromptRecord(
        name=name,
        release=_release(AssetKind.PROMPT, name),
        created_at=_NOW,
        updated_at=_NOW,
    )


def _profile(model_id: str = "gpt-5.1") -> ModelProfile:
    return ModelProfile(
        model_id=model_id,
        provider="openai",
        display_name=model_id,
        capabilities=frozenset({Capability.TOOL_USE}),
        context_window=200_000,
        max_output_tokens=8_192,
    )


@pytest.fixture(params=["memory", "sqlite"])
def registry(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[MetadataRegistry]:
    if request.param == "memory":
        yield InMemoryMetadataRegistry()
        return
    backend = SqliteMetadataRegistry(tmp_path / "registry.db")
    try:
        yield backend
    finally:
        backend.close()


def test_model_profile_crud(registry: MetadataRegistry) -> None:
    profile = _profile()
    assert registry.get_model_profile("gpt-5.1") is None
    assert registry.list_model_profiles() == ()

    registry.save_model_profile(profile)
    assert registry.get_model_profile("gpt-5.1") == profile

    other = _profile("claude-next")
    registry.save_model_profile(other)
    assert registry.list_model_profiles() == (other, profile)

    assert registry.delete_model_profile("gpt-5.1") is True
    assert registry.delete_model_profile("gpt-5.1") is False
    assert registry.get_model_profile("gpt-5.1") is None


def test_skill_crud(registry: MetadataRegistry) -> None:
    medical = _skill_record()
    pdf = _skill_record("pdf-processing", "Extract PDF text.")
    registry.save_skill(pdf)
    registry.save_skill(medical)

    assert registry.list_skills() == (medical, pdf)
    assert registry.get_skill("medical-literature") == medical

    updated = medical.model_copy(update={"description": "Updated description."})
    registry.save_skill(updated)
    assert registry.get_skill("medical-literature") == updated

    assert registry.delete_skill("medical-literature") is True
    assert registry.delete_skill("medical-literature") is False
    assert registry.get_skill("medical-literature") is None


def test_workflow_crud(registry: MetadataRegistry) -> None:
    first = _workflow_record()
    second = _workflow_record("triage-pipeline")
    registry.save_workflow(second)
    registry.save_workflow(first)

    assert registry.list_workflows() == (first, second)
    assert registry.get_workflow("review-pipeline") == first

    assert registry.delete_workflow("review-pipeline") is True
    assert registry.delete_workflow("review-pipeline") is False


def test_prompt_crud(registry: MetadataRegistry) -> None:
    first = _prompt_record()
    second = _prompt_record("claude-persona")
    registry.save_prompt(second)
    registry.save_prompt(first)

    assert registry.list_prompts() == (second, first)
    assert registry.get_prompt("persona") == first
    assert registry.delete_prompt("persona") is True
    assert registry.delete_prompt("persona") is False
    assert registry.get_prompt("persona") is None


def test_sqlite_persists_records_across_reopen(tmp_path: Path) -> None:
    path = tmp_path / "registry.db"
    record = _skill_record()
    profile = _profile()

    first = SqliteMetadataRegistry(path)
    first.save_skill(record)
    first.save_model_profile(profile)
    first.close()

    second = SqliteMetadataRegistry(path)
    try:
        assert second.get_skill("medical-literature") == record
        assert second.get_model_profile("gpt-5.1") == profile
    finally:
        second.close()


def test_sqlite_context_manager_closes(tmp_path: Path) -> None:
    path = tmp_path / "registry.db"
    with SqliteMetadataRegistry(path) as registry:
        registry.save_workflow(_workflow_record())

    with pytest.raises(sqlite3.ProgrammingError):
        registry.save_workflow(_workflow_record())
