"""Multi-device shared lifecycle ledger and usage merging."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from skill_lifecycle.cli import main
from skill_lifecycle.events import (
    EventKind,
    EventLedger,
    EventLedgerError,
    append_shared_event,
    device_id,
    hook_source,
    read_ledger_events,
    resolve_shared_ledger,
    share_events_with_shared_ledger,
    shared_ledger_paths,
    shared_ledger_shard,
)
from skill_lifecycle.usage import build_usage_report, migrate_legacy_usage


def _last_json(capsys: pytest.CaptureFixture[str]) -> Any:
    return json.loads(capsys.readouterr().out)


def _write_skill(root: Path, name: str) -> None:
    skill_dir = root / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(
        "---\n"
        f"name: {name}\n"
        f"description: {name} sample skill.\n"
        "---\n"
        "# Instructions\n\nUse it.\n",
        encoding="utf-8",
    )


def test_resolve_shared_ledger_precedence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("SKILL_LIFECYCLE_SHARED_LEDGER", raising=False)
    assert resolve_shared_ledger() is None
    env_path = tmp_path / "shared-env"
    monkeypatch.setenv("SKILL_LIFECYCLE_SHARED_LEDGER", str(env_path))
    assert resolve_shared_ledger() == env_path
    explicit = tmp_path / "explicit"
    assert resolve_shared_ledger(explicit) == explicit
    monkeypatch.setenv("SKILL_LIFECYCLE_SHARED_LEDGER", "off")
    assert resolve_shared_ledger() is None
    assert resolve_shared_ledger(explicit) == explicit


def test_read_ledger_events_merges_dedupes_and_filters(tmp_path: Path) -> None:
    local = tmp_path / "local.jsonl"
    shared = tmp_path / "shared"
    base = datetime(2026, 1, 1, tzinfo=UTC)
    local_ledger = EventLedger(local)
    first = local_ledger.append_event(
        EventKind.SKILL_READ,
        skill="alpha",
        device="dev-a",
        ts=base,
        data={},
    )
    local_ledger.append_event(
        EventKind.SKILL_ADDED,
        skill="alpha",
        device="dev-a",
        ts=base + timedelta(hours=1),
        data={"content_hash": "a"},
    )
    shared.mkdir()
    other = shared_ledger_shard(shared, device="dev b")
    assert other == shared / "dev-b.jsonl"
    other_ledger = EventLedger(other)
    other_ledger.append(first)
    other_ledger.append_event(
        EventKind.SKILL_READ,
        skill="beta",
        device="dev-b",
        ts=base + timedelta(minutes=30),
        data={},
    )
    (shared / "README.txt").write_text("ignore", encoding="utf-8")
    (shared / "nested").mkdir()
    (shared / "nested" / "nested.jsonl").write_text("", encoding="utf-8")
    (shared / "fake.jsonl").mkdir()
    assert shared_ledger_paths(shared) == (other,)
    assert shared_ledger_paths(tmp_path / "missing") == ()

    combined = read_ledger_events(local, shared)
    assert [(item.skill, item.event) for item in combined] == [
        ("alpha", EventKind.SKILL_READ),
        ("beta", EventKind.SKILL_READ),
        ("alpha", EventKind.SKILL_ADDED),
    ]
    assert len(read_ledger_events(None, shared)) == 2
    assert read_ledger_events(local, tmp_path / "missing") == EventLedger(local).read()
    assert read_ledger_events(None, tmp_path / "missing") == ()
    filtered = read_ledger_events(
        local,
        shared,
        skill="alpha",
        event=EventKind.SKILL_READ,
        since=base,
    )
    assert filtered == (first,)


def test_shared_ledger_non_directory_and_append_without_config(
    tmp_path: Path,
) -> None:
    shared_file = tmp_path / "shared-file"
    shared_file.write_text("not a directory", encoding="utf-8")
    with pytest.raises(EventLedgerError, match="not a directory"):
        shared_ledger_paths(shared_file)
    with pytest.raises(EventLedgerError, match="not a directory"):
        read_ledger_events(None, shared_file)

    event = EventLedger(tmp_path / "local.jsonl").append_event(
        EventKind.SKILL_READ,
        skill="alpha",
        device="dev-a",
        data={},
    )
    assert append_shared_event(event) is None
    shard = append_shared_event(event, tmp_path / "shared")
    assert shard is not None
    assert shard == tmp_path / "shared" / f"{device_id()}.jsonl"
    assert EventLedger(shard).read() == (event,)


def test_share_events_backfills_shard_without_duplicates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SKILL_LIFECYCLE_DEVICE", "laptop")
    local = tmp_path / "events.jsonl"
    shared = tmp_path / "shared"
    ledger = EventLedger(local)
    base = datetime(2026, 1, 1, tzinfo=UTC)
    ledger.append_event(
        EventKind.SKILL_READ,
        skill="alpha",
        device="laptop",
        ts=base,
        data={},
    )
    ledger.append_event(
        EventKind.SKILL_ADDED,
        skill="beta",
        device="laptop",
        ts=base + timedelta(minutes=1),
        data={"content_hash": "x"},
    )
    first = share_events_with_shared_ledger(local, shared)
    assert first.device == "laptop"
    assert first.event_log == str(local)
    assert first.shared_ledger == str(shared)
    assert Path(first.shard) == shared / "laptop.jsonl"
    assert (first.local_events, first.added_events, first.skipped_events) == (
        2,
        2,
        0,
    )
    assert len(EventLedger(first.shard).read()) == 2

    second = share_events_with_shared_ledger(local, shared)
    assert (second.added_events, second.skipped_events) == (0, 2)

    ledger.append_event(
        EventKind.SKILL_READ,
        skill="beta",
        device="laptop",
        ts=base + timedelta(minutes=2),
        data={},
    )
    third = share_events_with_shared_ledger(local, shared)
    assert (third.local_events, third.added_events, third.skipped_events) == (
        3,
        1,
        2,
    )


def test_share_events_requires_ledger_and_shared_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    local = tmp_path / "events.jsonl"
    EventLedger(local).append_event(
        EventKind.SKILL_READ,
        skill="alpha",
        device="dev-a",
        data={},
    )
    monkeypatch.delenv("SKILL_LIFECYCLE_SHARED_LEDGER", raising=False)
    with pytest.raises(EventLedgerError, match="not configured"):
        share_events_with_shared_ledger(local)
    monkeypatch.setenv("SKILL_LIFECYCLE_EVENTS", "off")
    with pytest.raises(EventLedgerError, match="disabled"):
        share_events_with_shared_ledger(None, tmp_path / "shared")


def test_events_cli_share_and_read_shared_ledger(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "skills"
    root.mkdir()
    local = tmp_path / "local.jsonl"
    shared = tmp_path / "shared"
    base = datetime(2026, 1, 1, tzinfo=UTC)
    local_ledger = EventLedger(local)
    local_ledger.append_event(
        EventKind.SKILL_READ,
        skill="alpha",
        device="dev-a",
        ts=base,
        data={},
    )
    local_ledger.append_event(
        EventKind.SKILL_ADDED,
        skill="beta",
        device="dev-a",
        ts=base + timedelta(minutes=1),
        data={"content_hash": "x"},
    )
    assert (
        main(
            [
                "events",
                "share",
                "--skills-root",
                str(root),
                "--event-log",
                str(local),
                "--shared-ledger",
                str(shared),
                "--json",
            ]
        )
        == 0
    )
    payload = _last_json(capsys)
    assert payload["added_events"] == 2
    assert payload["shard"] == str(shared / f"{device_id()}.jsonl")

    EventLedger(shared / "dev-b.jsonl").append_event(
        EventKind.SKILL_READ,
        skill="alpha",
        device="dev-b",
        ts=base + timedelta(minutes=2),
        data={},
    )
    assert (
        main(
            [
                "events",
                "summary",
                "--skills-root",
                str(root),
                "--event-log",
                str(local),
                "--shared-ledger",
                str(shared),
                "--json",
            ]
        )
        == 0
    )
    summary = _last_json(capsys)
    assert summary["shared_ledger"] == str(shared)
    assert summary["summary"]["total"] == 3
    assert summary["summary"]["devices"] == ["dev-a", "dev-b"]

    monkeypatch.setenv("SKILL_LIFECYCLE_SHARED_LEDGER", str(shared))
    assert (
        main(
            [
                "events",
                "list",
                "--skills-root",
                str(root),
                "--event-log",
                str(local),
                "--event",
                "skill.read",
                "--json",
            ]
        )
        == 0
    )
    listed = _last_json(capsys)
    assert listed["matching_events"] == 2
    assert listed["shared_ledger"] == str(shared)

    assert (
        main(
            [
                "events",
                "share",
                "--skills-root",
                str(root),
                "--event-log",
                str(local),
                "--shared-ledger",
                str(shared),
            ]
        )
        == 0
    )
    assert "added=0" in capsys.readouterr().out


def test_shared_ledger_auto_detected_from_skills_root_library_dir(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "skills"
    _write_skill(root, "alpha")
    shared = root / ".skill-lifecycle-shared"
    shared.mkdir(parents=True)
    local = Path(os.environ["SKILL_LIFECYCLE_EVENTS"])
    base = datetime(2026, 1, 1, tzinfo=UTC)
    EventLedger(local).append_event(
        EventKind.SKILL_READ,
        skill="alpha",
        device="dev-a",
        ts=base,
        data={},
    )
    EventLedger(shared / "dev-b.jsonl").append_event(
        EventKind.SKILL_READ,
        skill="alpha",
        device="dev-b",
        ts=base + timedelta(minutes=1),
        data={},
    )

    report = build_usage_report(skills_root=root, event_log=local)
    assert report.total_calls == 2
    assert report.devices == ("dev-a", "dev-b")
    local_report = build_usage_report(
        skills_root=root,
        event_log=local,
        local_only=True,
    )
    assert local_report.total_calls == 1

    assert (
        main(
            [
                "events",
                "summary",
                "--skills-root",
                str(root),
                "--event-log",
                str(local),
                "--json",
            ]
        )
        == 0
    )
    payload = _last_json(capsys)
    assert payload["shared_ledger"] == str(shared)
    assert payload["summary"]["total"] == 2


def test_usage_report_merges_shared_ledger_and_honors_local_only(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "skills"
    _write_skill(root, "alpha")
    _write_skill(root, "beta")
    local = tmp_path / "events.jsonl"
    shared = tmp_path / "shared"
    shared.mkdir()
    base = datetime(2026, 1, 1, tzinfo=UTC)
    local_ledger = EventLedger(local)
    duplicate = local_ledger.append_event(
        EventKind.SKILL_READ,
        skill="alpha",
        device="dev-a",
        ts=base,
        data={},
    )
    local_ledger.append_event(
        EventKind.SKILL_READ,
        skill="beta",
        device="dev-a",
        ts=base + timedelta(minutes=1),
        data={},
    )
    shard_a = shared_ledger_shard(shared, device="dev-a")
    EventLedger(shard_a).append(duplicate)
    shard_b = shared / "dev-b.jsonl"
    EventLedger(shard_b).append_event(
        EventKind.SKILL_READ,
        skill="alpha",
        device="dev-b",
        ts=base + timedelta(minutes=2),
        data={},
    )
    report = build_usage_report(
        skills_root=root,
        event_log=local,
        shared_ledger=shared,
    )
    assert report.total_calls == 3
    assert report.devices == ("dev-a", "dev-b")
    assert report.sources == tuple(
        sorted({str(local), str(shard_a), str(shard_b)})
    )

    local_report = build_usage_report(
        skills_root=root,
        event_log=local,
        shared_ledger=shared,
        local_only=True,
    )
    assert local_report.total_calls == 2
    assert local_report.devices == ("dev-a",)
    assert local_report.sources == (str(local),)

    monkeypatch.setenv("SKILL_LIFECYCLE_SHARED_LEDGER", str(shared))
    env_report = build_usage_report(skills_root=root, event_log=local)
    assert env_report.total_calls == 3

    assert (
        main(
            [
                "usage",
                "report",
                "--skills-root",
                str(root),
                "--event-log",
                str(local),
                "--shared-ledger",
                str(shared),
                "--json",
            ]
        )
        == 0
    )
    assert _last_json(capsys)["total_calls"] == 3


def test_migrate_legacy_usage_mirrors_shared_and_skips_existing(
    tmp_path: Path,
) -> None:
    root = tmp_path / "skills"
    root.mkdir()
    legacy = root / ".skill-usage.jsonl"
    legacy.write_text(
        json.dumps(
            {
                "ts": "2026-01-01T00:00:00Z",
                "skill": "alpha",
                "source": "read",
                "device": "dev-x",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    local = tmp_path / "events.jsonl"
    shared = tmp_path / "shared"
    result = migrate_legacy_usage(
        skills_root=root,
        event_log=local,
        shared_ledger=shared,
    )
    assert result.migrated_reads == 1
    assert len(EventLedger(local).read()) == 1
    shard = shared / f"{device_id()}.jsonl"
    assert len(EventLedger(shard).read()) == 1

    again = migrate_legacy_usage(
        skills_root=root,
        event_log=local,
        shared_ledger=shared,
    )
    assert again.migrated_reads == 0
    assert again.skipped_reads == 1


def test_sync_and_search_mirror_events_to_shared_ledger(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "skills"
    _write_skill(root, "alpha")
    shared = tmp_path / "shared"
    monkeypatch.setenv("SKILL_LIFECYCLE_SHARED_LEDGER", str(shared))
    local = Path(os.environ["SKILL_LIFECYCLE_EVENTS"])
    shard = shared / f"{device_id()}.jsonl"

    assert (
        main(
            [
                "sync",
                "--skills-root",
                str(root),
                "--event-log",
                str(local),
                "--json",
            ]
        )
        == 0
    )
    capsys.readouterr()
    events = EventLedger(shard).read()
    assert [item.event for item in events] == [EventKind.SKILL_ADDED]

    assert (
        main(
            [
                "search",
                "alpha",
                "--skills-root",
                str(root),
                "--shared-ledger",
                str(shared),
                "--json",
            ]
        )
        == 0
    )
    capsys.readouterr()
    assert EventKind.SKILL_SEARCH in [
        item.event for item in EventLedger(shard).read()
    ]

    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory", encoding="utf-8")
    monkeypatch.setenv("SKILL_LIFECYCLE_SHARED_LEDGER", str(blocker))
    _write_skill(root, "beta")
    assert (
        main(
            [
                "sync",
                "--skills-root",
                str(root),
                "--event-log",
                str(local),
                "--json",
            ]
        )
        == 0
    )
    capsys.readouterr()
    assert "beta" in [item.skill for item in EventLedger(local).read()]


def test_hook_template_supports_shared_ledger() -> None:
    content = hook_source().read_text(encoding="utf-8")
    assert "SKILL_LIFECYCLE_SHARED_LEDGER" in content
    assert ".skill-lifecycle-shared" in content
    assert "existsSync" in content
    assert "ledgerPaths" in content
    assert "SKILL_LIFECYCLE_EVENTS" in content
