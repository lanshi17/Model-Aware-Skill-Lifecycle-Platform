"""Global test isolation for default user-level lifecycle paths."""

from __future__ import annotations

from collections.abc import Iterator

import pytest


@pytest.fixture(autouse=True)
def _isolate_skill_lifecycle_user_paths(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> Iterator[None]:
    root = tmp_path_factory.mktemp("skill-lifecycle-env")
    monkeypatch.setenv("SKILL_LIFECYCLE_EVENTS", str(root / "events.jsonl"))
    monkeypatch.delenv("SKILL_LIFECYCLE_SHARED_LEDGER", raising=False)
    monkeypatch.setenv("SKILL_LIFECYCLE_SKILLS_ROOT", str(root / "skills"))
    monkeypatch.setenv("SKILL_LIFECYCLE_HOOK_DST", str(root / "hook.js"))
    monkeypatch.setenv("SKILL_LIFECYCLE_AUTOHOOK", "0")
    yield
