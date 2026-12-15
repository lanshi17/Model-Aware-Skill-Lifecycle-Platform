"""Edge cases for lifecycle event parsing, storage, and hook installation."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError

from skill_lifecycle.events import (
    EventKind,
    EventLedger,
    EventLedgerError,
    LifecycleEvent,
    create_event,
    default_hook_destination,
    ensure_hook,
    hook_source,
    install_hook,
    parse_since,
    resolve_event_log,
    resolve_shared_ledger,
    summarize_events,
)


def test_parse_since_supports_durations_and_iso_timestamps() -> None:
    now = datetime.now(UTC)
    for text, delta in (
        ("2d", timedelta(days=2)),
        ("3h", timedelta(hours=3)),
        ("5m", timedelta(minutes=5)),
    ):
        parsed = parse_since(text)
        assert parsed is not None
        assert abs((now - delta - parsed).total_seconds()) < 2

    assert parse_since(None) is None
    assert parse_since("2026-01-02T03:04:05") == datetime(
        2026, 1, 2, 3, 4, 5, tzinfo=UTC
    )
    assert parse_since("2026-01-02T03:04:05Z") == datetime(
        2026, 1, 2, 3, 4, 5, tzinfo=UTC
    )
    with pytest.raises(EventLedgerError, match="invalid --since"):
        parse_since("not-a-time")


def test_resolve_shared_ledger_auto_detects_skills_root_library_dir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("SKILL_LIFECYCLE_SHARED_LEDGER", raising=False)
    root = tmp_path / "skills"
    assert resolve_shared_ledger(skills_root=root) is None
    shared = root / ".skill-lifecycle-shared"
    shared.mkdir(parents=True)
    assert resolve_shared_ledger(skills_root=root) == shared
    monkeypatch.setenv("SKILL_LIFECYCLE_SHARED_LEDGER", "off")
    assert resolve_shared_ledger(skills_root=root) is None


def test_resolve_event_log_precedence_and_disabled_values(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("SKILL_LIFECYCLE_EVENTS", raising=False)
    root = tmp_path / "skills"
    assert resolve_event_log(skills_root=root) == root / ".skill-lifecycle.jsonl"

    monkeypatch.setenv("SKILL_LIFECYCLE_EVENTS", "off")
    assert resolve_event_log() is None

    explicit = tmp_path / "explicit.jsonl"
    monkeypatch.setenv("SKILL_LIFECYCLE_EVENTS", "false")
    assert resolve_event_log(explicit) == explicit


def test_lifecycle_event_rejects_blank_skill_and_non_json_data() -> None:
    ts = datetime(2026, 1, 1, tzinfo=UTC)
    with pytest.raises(ValidationError):
        LifecycleEvent(
            ts=ts,
            event=EventKind.SKILL_READ,
            skill="   ",
            device="dev",
            data={},
        )
    with pytest.raises(ValidationError):
        LifecycleEvent(
            ts=ts,
            event=EventKind.SKILL_READ,
            skill="alpha",
            device="dev",
            data={"bad": float("nan")},
        )


def test_event_ledger_skips_malformed_lines_and_filters_since(
    tmp_path: Path,
) -> None:
    path = tmp_path / "events.jsonl"
    ledger = EventLedger(path)
    base = datetime(2026, 1, 1, tzinfo=UTC)
    first = create_event(
        EventKind.SKILL_READ,
        skill="alpha",
        device="dev",
        ts=base,
        data={},
    )
    second = create_event(
        EventKind.SKILL_READ,
        skill="alpha",
        device="dev",
        ts=base + timedelta(hours=1),
        data={},
    )
    path.write_text(
        "\n"
        "not json\n"
        "[]\n"
        '{"event":"skill.read"}\n'
        + first.model_dump_json()
        + "\n"
        + second.model_dump_json()
        + "\n",
        encoding="utf-8",
    )
    assert ledger.read() == (first, second)
    assert ledger.read(since=base + timedelta(hours=1)) == (second,)


def test_event_ledger_raises_clear_errors_for_directory_paths(
    tmp_path: Path,
) -> None:
    event = create_event(EventKind.SKILL_READ, skill="alpha", device="dev", data={})
    with pytest.raises(EventLedgerError, match="could not write event ledger"):
        EventLedger(tmp_path).append(event)
    with pytest.raises(EventLedgerError, match="could not read event ledger"):
        EventLedger(tmp_path).read()


def test_summarize_events_without_skill_and_hook_destination(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    summary = summarize_events(
        [
            create_event(
                EventKind.SKILL_SEARCH,
                skill=None,
                device="dev",
                detail="query",
                data={"hits": []},
            )
        ]
    )
    assert summary.total == 1
    assert summary.distinct_skills == 0
    assert summary.skills == ()

    monkeypatch.delenv("SKILL_LIFECYCLE_HOOK_DST", raising=False)
    assert default_hook_destination() == (
        Path.home() / ".omp" / "agent" / "hooks" / "post" / "skill-lifecycle.js"
    )
    destination = tmp_path / "custom" / "hook.js"
    monkeypatch.setenv("SKILL_LIFECYCLE_HOOK_DST", str(destination))
    assert default_hook_destination() == destination
    assert install_hook() == destination
    assert destination.read_bytes() == hook_source().read_bytes()
    assert install_hook(destination) == destination


def test_install_hook_missing_template_and_error_paths(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    missing = tmp_path / "missing.js"
    with monkeypatch.context() as scoped:
        scoped.setattr("skill_lifecycle.events.hook_source", lambda: missing)
        with pytest.raises(EventLedgerError, match="hook template"):
            install_hook(destination=tmp_path / "hook.js")

    directory_target = tmp_path / "hook-dir"
    directory_target.mkdir()
    monkeypatch.setenv("SKILL_LIFECYCLE_HOOK_DST", str(directory_target))
    monkeypatch.setenv("SKILL_LIFECYCLE_AUTOHOOK", "1")
    with pytest.raises(EventLedgerError, match="could not install hook"):
        install_hook(destination=directory_target)
    assert ensure_hook() is None
