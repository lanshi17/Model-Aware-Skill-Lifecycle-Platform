"""Global test isolation for default user-level lifecycle paths."""

from __future__ import annotations

from collections.abc import Iterator

import pytest


@pytest.fixture(autouse=True)
def _isolate_agent_opt_user_paths(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> Iterator[None]:
    root = tmp_path_factory.mktemp("agent-opt-env")
    monkeypatch.setenv("AGENT_OPT_EVENTS", str(root / "events.jsonl"))
    monkeypatch.delenv("AGENT_OPT_SHARED_LEDGER", raising=False)
    monkeypatch.setenv("AGENT_OPT_SKILLS_ROOT", str(root / "skills"))
    monkeypatch.setenv("AGENT_OPT_HOOK_DST", str(root / "hook.js"))
    monkeypatch.setenv("AGENT_OPT_AUTOHOOK", "0")
    yield
