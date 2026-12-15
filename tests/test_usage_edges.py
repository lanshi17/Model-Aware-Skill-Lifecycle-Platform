"""Edge cases for legacy usage parsing, search hits, and transcript backfill."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from skill_lifecycle.events import EventKind, EventLedger, device_id
from skill_lifecycle.usage import (
    UsageError,
    build_usage_report,
    migrate_legacy_usage,
)


def _write_lines(path: Path, lines: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_legacy_usage_skips_malformed_and_normalizes_records(
    tmp_path: Path,
) -> None:
    root = tmp_path / "skills"
    root.mkdir()
    legacy = root / ".skill-usage.jsonl"
    _write_lines(
        legacy,
        [
            "",
            "not json",
            "[]",
            json.dumps({"ts": "bad", "skill": "alpha", "source": "read"}),
            json.dumps({"ts": "   ", "skill": "alpha", "source": "read"}),
            json.dumps({"ts": "2026-01-01T00:00:00Z", "skill": "alpha", "source": "search"}),
            json.dumps({"ts": "2026-01-01T00:00:00Z", "skill": "   ", "source": "read"}),
            json.dumps({"ts": "2025-12-01T00:00:00Z", "skill": "alpha", "source": "read"}),
            json.dumps(
                {
                    "ts": "2026-01-01T00:00:00",
                    "skill": "alpha",
                    "source": "read",
                    "device": 123,
                    "session": 123,
                }
            ),
        ],
    )
    since = datetime(2025, 12, 31, tzinfo=UTC)
    report = build_usage_report(
        skills_root=root,
        event_log=tmp_path / "missing-events.jsonl",
        since=since,
    )
    assert report.total_calls == 1
    assert report.distinct_skills == 1
    assert report.skills[0].skill == "alpha"
    assert report.skills[0].calls == 1
    assert report.skills[0].devices == (device_id(),)


def test_usage_report_rejects_bad_arguments_and_unreadable_legacy_ledger(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "skills"
    root.mkdir()
    with pytest.raises(UsageError, match="non-negative"):
        build_usage_report(skills_root=root, search_window_seconds=-1)

    legacy = root / ".skill-usage.jsonl"
    legacy.mkdir()
    with pytest.raises(UsageError, match="could not read usage ledger"):
        build_usage_report(
            skills_root=root,
            event_log=tmp_path / "missing-events.jsonl",
        )

    monkeypatch.setenv("SKILL_LIFECYCLE_EVENTS", "off")
    with pytest.raises(UsageError, match="event ledger is disabled"):
        migrate_legacy_usage(skills_root=root)


def test_migrate_legacy_usage_without_sources_is_noop(tmp_path: Path) -> None:
    root = tmp_path / "empty-skills"
    result = migrate_legacy_usage(
        skills_root=root,
        event_log=tmp_path / "events.jsonl",
        dry_run=True,
    )
    assert result.legacy_reads == 0
    assert result.migrated_reads == 0
    assert result.skipped_reads == 0
    assert result.legacy_sources == ()


def test_platform_search_events_ignore_bad_hits_and_read_without_skill(
    tmp_path: Path,
) -> None:
    root = tmp_path / "skills"
    root.mkdir()
    ledger_path = tmp_path / "events.jsonl"
    ledger = EventLedger(ledger_path)
    base = datetime(2026, 1, 1, tzinfo=UTC)
    ledger.append_event(
        EventKind.SKILL_READ,
        skill=None,
        device="dev",
        ts=base,
        data={},
    )
    ledger.append_event(
        EventKind.SKILL_SEARCH,
        device="dev",
        ts=base,
        detail="bad hits",
        data={"hits": "not-a-list"},
    )
    ledger.append_event(
        EventKind.SKILL_SEARCH,
        device="dev",
        ts=base,
        detail="mixed hits",
        data={
            "hits": [
                None,
                {"name": "   "},
                {"name": "alpha", "rank": 0},
                {"name": "beta", "rank": "first"},
            ]
        },
    )
    report = build_usage_report(skills_root=root, event_log=ledger_path)
    assert report.total_calls == 0
    assert report.search_queries == 2
    by_name = {item.skill: item for item in report.skills}
    assert by_name["alpha"].search_hits == 1
    assert by_name["alpha"].search_top_hits == 0
    assert by_name["alpha"].search_priority == pytest.approx(1 / 3)
    assert by_name["beta"].search_hits == 1
    assert by_name["beta"].search_top_hits == 0
    assert by_name["beta"].search_priority == pytest.approx(1 / 4)
    assert report.skills[0].calls == 0
    assert report.skills[0].usage_score == pytest.approx(
        by_name["alpha"].usage_score
    )


def test_transcript_backfill_handles_invalid_lines_and_missing_sessions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "skills"
    root.mkdir()
    sessions = tmp_path / "sessions"
    session_dir = sessions / "session-abc"
    session_dir.mkdir(parents=True)
    marker = "[Skill file: /tmp/skills/alpha/SKILL.md]"
    lines = [
        "hello",
        "not json",
        json.dumps([marker]),
        json.dumps({"timestamp": "2026-01-01T00:00:00Z", "message": "bad", "content": marker}),
        json.dumps(
            {
                "timestamp": "2026-01-01T00:00:00Z",
                "message": {
                    "role": "user",
                    "content": [{"type": "text", "text": marker}],
                },
            }
        ),
        json.dumps(
            {
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": marker}],
                }
            }
        ),
        json.dumps(
            {
                "timestamp": "bad",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": marker}],
                },
            }
        ),
        json.dumps(
            {
                "timestamp": "2026-01-01T00:00:00Z",
                "message": {"role": "assistant", "content": f"prefix {marker}"},
            }
        ),
        json.dumps(
            {
                "timestamp": "2026-01-01T00:00:00Z",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "image"}, {"type": "text", "text": "no marker"}],
                },
            }
        ),
        json.dumps(
            {
                "timestamp": "2026-01-01T00:10:00Z",
                "message": {
                    "role": "assistant",
                    "content": [
                        {"type": "image"},
                        {"type": "text", "text": marker},
                    ],
                },
            }
        ),
    ]
    _write_lines(session_dir / "transcript.jsonl", lines)
    (sessions / "directory.jsonl").mkdir()

    report = build_usage_report(
        skills_root=root,
        event_log=tmp_path / "missing-events.jsonl",
        backfill=True,
        sessions_dir=sessions,
    )
    assert report.total_calls == 1
    assert report.skills[0].skill == "alpha"
    assert report.skills[0].devices == (device_id(),)

    missing = build_usage_report(
        skills_root=root,
        event_log=tmp_path / "missing-events.jsonl",
        backfill=True,
        sessions_dir=tmp_path / "does-not-exist",
    )
    assert missing.total_calls == 0

    monkeypatch.setenv("SKILL_USAGE_SESSIONS", str(sessions))
    env_report = build_usage_report(
        skills_root=root,
        event_log=tmp_path / "missing-events.jsonl",
        backfill=True,
    )
    assert env_report.total_calls == 1


def test_usage_report_platform_log_missing_from_default_sources(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "skills"
    root.mkdir()
    monkeypatch.setenv("SKILL_LIFECYCLE_EVENTS", str(tmp_path / "unused.jsonl"))
    report = build_usage_report(skills_root=root)
    assert report.total_calls == 0
    assert report.search_bias is None
    assert report.sources == ()
