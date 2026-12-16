"""Global test isolation for default user-level lifecycle paths."""

from __future__ import annotations

from collections.abc import Iterator

import pytest


@pytest.fixture(autouse=True)
def _isolate_skill_registry_user_paths(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> Iterator[None]:
    root = tmp_path_factory.mktemp("skill-registry-env")
    monkeypatch.setenv("SKILL_REGISTRY_EVENTS", str(root / "events.jsonl"))
    monkeypatch.delenv("SKILL_REGISTRY_SHARED_LEDGER", raising=False)
    monkeypatch.setenv("SKILL_REGISTRY_SKILLS_ROOT", str(root / "skills"))
    monkeypatch.setenv("SKILL_REGISTRY_HOOK_DST", str(root / "hook.js"))
    monkeypatch.setenv("SKILL_REGISTRY_AUTOHOOK", "0")
    yield
