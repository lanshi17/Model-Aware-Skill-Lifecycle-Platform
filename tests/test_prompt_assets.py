"""Prompt asset spec, registry records, and PromptService lifecycle."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import ValidationError

from skill_registry.domain.errors import DecisionMismatchError, RollbackError
from skill_registry.domain.prompt import PromptDefinition
from skill_registry.domain.revision import (
    ApprovalDecision,
    AssetKind,
    CandidateRevision,
    ReleaseRevision,
    ReleaseState,
    ValidationOutcome,
)
from skill_registry.domain.types import ContentRef
from skill_registry.prompt_service import (
    PromptCandidateNotFoundError,
    PromptConflictError,
    PromptNotFoundError,
    PromptService,
    PromptServiceError,
)
from skill_registry.spec.prompt import (
    PromptBundleError,
    parse_prompt_bundle,
    prompt_files,
)
from skill_registry.storage.git import GitContentStore
from skill_registry.storage.memory import InMemoryMetadataRegistry
from skill_registry.storage.records import PromptRecord

_NAME = "persona"
_NOW = datetime(2026, 1, 1, tzinfo=UTC)


def _files(content: str = "Be concise.\n") -> dict[str, str]:
    return prompt_files(PromptDefinition(name=_NAME, instructions=content))


def _approval(
    version: str, *, name: str = _NAME, kind: AssetKind = AssetKind.PROMPT
) -> ApprovalDecision:
    return ApprovalDecision(
        asset_kind=kind,
        asset_name=name,
        version=version,
        replay=ValidationOutcome.PASSED,
        approval=ValidationOutcome.PASSED,
        reviewer="reviewer",
        decided_at=_NOW,
    )


def _service(
    tmp_path: Path,
) -> tuple[PromptService, GitContentStore, InMemoryMetadataRegistry]:
    store = GitContentStore(tmp_path / "repo")
    store.init()
    registry = InMemoryMetadataRegistry()
    return PromptService(store, registry, clock=lambda: _NOW), store, registry


def test_prompt_spec_round_trips_and_allows_extra_files() -> None:
    definition = PromptDefinition(name=_NAME, instructions="Be concise.\n")
    files = prompt_files(definition)
    assert parse_prompt_bundle(files) == definition
    assert AssetKind.PROMPT.directory == "prompts"
    extra = dict(files)
    extra[f"prompts/{_NAME}/references/notes.md"] = "notes\n"
    assert parse_prompt_bundle(extra) == definition
    bytes_files = {key: value.encode("utf-8") for key, value in files.items()}
    assert parse_prompt_bundle(bytes_files) == definition


@pytest.mark.parametrize(
    ("files", "message"),
    [
        ({}, "expected prompts/<prompt-name>/PROMPT.md"),
        ({"other/persona/PROMPT.md": "x"}, "outside a prompts/<name>/ bundle"),
        ({"prompts/Bad/PROMPT.md": "x"}, "lowercase alphanumeric"),
        (
            {
                "prompts/one/PROMPT.md": "x",
                "prompts/two/PROMPT.md": "y",
            },
            "exactly one prompt",
        ),
        ({"prompts/persona/notes.md": "x"}, "expected prompts/persona/PROMPT.md"),
        ({"prompts/persona/PROMPT.md": "   \n"}, "instructions must not be blank"),
        ({"prompts/persona/PROMPT.md": b"\xff"}, "not valid UTF-8"),
        ({"prompts/persona/": "x"}, "invalid bundle path"),
        ({"prompts/persona/../x.md": "x"}, "invalid bundle path"),
    ],
)
def test_prompt_spec_rejects_invalid_bundles(
    files: dict[str, str | bytes], message: str
) -> None:
    with pytest.raises(PromptBundleError, match=message):
        parse_prompt_bundle(files)


def test_prompt_definition_validation() -> None:
    with pytest.raises(ValidationError):
        PromptDefinition(name="Bad", instructions="x")
    with pytest.raises(ValidationError, match="must not be blank"):
        PromptDefinition(name=_NAME, instructions="  ")


def test_prompt_record_validation_edges() -> None:
    revision = ReleaseRevision(
        asset_kind=AssetKind.PROMPT,
        asset_name=_NAME,
        version="1.0.0",
        content_ref=ContentRef(commit_sha="a" * 40, path=f"prompts/{_NAME}"),
        reviewer="reviewer",
        promoted_at=_NOW,
    )
    state = ReleaseState(
        asset_kind=AssetKind.PROMPT,
        asset_name=_NAME,
        current=revision,
        history=(revision,),
    )
    record = PromptRecord(
        name=_NAME, release=state, created_at=_NOW, updated_at=_NOW
    )
    assert record.name == _NAME
    with pytest.raises(ValidationError, match="release state must belong"):
        PromptRecord(
            name=_NAME,
            release=ReleaseState(asset_kind=AssetKind.SKILL, asset_name=_NAME),
            created_at=_NOW,
            updated_at=_NOW,
        )
    candidate = CandidateRevision(
        asset_kind=AssetKind.SKILL,
        asset_name=_NAME,
        version="1.1.0",
        content_ref=ContentRef(commit_sha="b" * 40, path=f"skills/{_NAME}"),
        proposed_by="human",
        created_at=_NOW,
    )
    with pytest.raises(ValidationError, match="candidates must belong"):
        PromptRecord(
            name=_NAME,
            release=state,
            candidates=(candidate,),
            created_at=_NOW,
            updated_at=_NOW,
        )
    with pytest.raises(ValidationError, match="updated_at"):
        PromptRecord(
            name=_NAME,
            release=state,
            created_at=_NOW,
            updated_at=_NOW.replace(year=2025),
        )


def test_import_pending_and_promoted_lifecycle(tmp_path: Path) -> None:
    service, store, _ = _service(tmp_path)
    pending = service.import_prompt(_files(), version="1.0.0")
    assert pending.status == "pending"
    assert pending.record.release.current is None
    assert [item.version for item in pending.record.candidates] == ["1.0.0"]
    assert store.list_versions(AssetKind.PROMPT, _NAME) == ("1.0.0",)

    promoted = service.import_prompt(
        _files("Updated.\n"),
        version="1.1.0",
        approval=_approval("1.1.0"),
        proposed_by="optimizer",
    )
    assert promoted.status == "promoted"
    assert promoted.record.release.current is not None
    assert promoted.record.release.current.version == "1.1.0"
    assert [item.version for item in promoted.record.candidates] == ["1.0.0"]
    assert service.list_prompts() == (promoted.record,)


def test_import_approval_mismatch_and_conflicts(tmp_path: Path) -> None:
    service, _, _ = _service(tmp_path)
    service.import_prompt(
        _files(), version="1.0.0", approval=_approval("1.0.0")
    )
    service.import_prompt(_files("Next.\n"), version="1.1.0")

    with pytest.raises(PromptConflictError, match="already released"):
        service.import_prompt(_files(), version="1.0.0")
    with pytest.raises(PromptConflictError, match="already pending"):
        service.import_prompt(_files("Other.\n"), version="1.1.0")
    with pytest.raises(PromptConflictError, match="greater than"):
        service.import_prompt(_files(), version="0.9.0")
    with pytest.raises(DecisionMismatchError):
        service.import_prompt(
            _files("Mismatch.\n"),
            version="1.2.0",
            approval=_approval("1.2.0", kind=AssetKind.SKILL),
        )
    with pytest.raises(PromptBundleError):
        service.import_prompt({"bad": "x"}, version="1.2.0")


def test_decide_promote_reject_and_missing_errors(tmp_path: Path) -> None:
    service, _, _ = _service(tmp_path)
    service.import_prompt(
        _files(), version="1.0.0", approval=_approval("1.0.0")
    )
    service.import_prompt(_files("Second.\n"), version="1.1.0")

    rejected = service.decide_prompt(
        _NAME, "1.1.0", reviewer="reviewer", approval=ValidationOutcome.FAILED
    )
    assert rejected.release.current is not None
    assert rejected.release.current.version == "1.0.0"
    assert [item.version for item in rejected.candidates] == ["1.1.0"]
    assert len(rejected.release.rejections) == 1

    promoted = service.decide_prompt(_NAME, "1.1.0", reviewer="reviewer")
    assert promoted.release.current is not None
    assert promoted.release.current.version == "1.1.0"
    assert promoted.candidates == ()

    with pytest.raises(PromptNotFoundError):
        service.get_prompt("missing-prompt")
    with pytest.raises(PromptCandidateNotFoundError):
        service.decide_prompt(_NAME, "9.9.9", reviewer="reviewer")


def test_decide_promoted_candidate_without_pending(tmp_path: Path) -> None:
    service, _, _ = _service(tmp_path)
    service.import_prompt(
        _files(), version="1.0.0", approval=_approval("1.0.0")
    )
    service.import_prompt(_files("Second.\n"), version="1.1.0")
    promoted = service.decide_prompt(_NAME, "1.1.0", reviewer="reviewer")
    assert promoted.release.current is not None
    assert promoted.release.current.version == "1.1.0"
    assert promoted.candidates == ()


def test_rollback_and_read_prompt_files(tmp_path: Path) -> None:
    service, _, _ = _service(tmp_path)
    service.import_prompt(
        _files("First.\n"), version="1.0.0", approval=_approval("1.0.0")
    )
    service.import_prompt(
        _files("Second.\n"), version="1.1.0", approval=_approval("1.1.0")
    )
    version, files = service.read_prompt_files(_NAME)
    assert version == "1.1.0"
    assert files == {"PROMPT.md": "Second.\n"}
    old_version, old_files = service.read_prompt_files(_NAME, "1.0.0")
    assert old_version == "1.0.0"
    assert old_files == {"PROMPT.md": "First.\n"}

    rolled = service.rollback_prompt(_NAME, "1.0.0", reviewer="on-call")
    assert rolled.release.current is not None
    assert rolled.release.current.version == "1.0.0"
    assert len(rolled.release.rollbacks) == 1
    with pytest.raises(RollbackError):
        service.rollback_prompt(_NAME, "1.0.0", reviewer="on-call")
    with pytest.raises(PromptServiceError, match="no released version"):
        service.read_prompt_files(_NAME, "9.9.9")
    pending_service, _, _ = _service(tmp_path / "pending")
    pending_service.import_prompt(_files(), version="1.0.0")
    with pytest.raises(PromptServiceError, match="no released version"):
        pending_service.read_prompt_files(_NAME)
    with pytest.raises(PromptServiceError, match="not valid UTF-8"):
        service2, _, _ = _service(tmp_path / "binary")
        service2.import_prompt(
            {
                **_files(),
                f"prompts/{_NAME}/bad.bin": b"\xff",
            },
            version="1.0.0",
            approval=_approval("1.0.0"),
        )
        service2.read_prompt_files(_NAME)
