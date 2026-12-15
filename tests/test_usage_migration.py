"""Legacy skill-usage migration into the lifecycle event ledger."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import pytest

from skill_lifecycle.cli import main
from skill_lifecycle.events import EventKind, EventLedger
from skill_lifecycle.usage import build_usage_report


def _write_skill(root: Path, name: str) -> None:
    skill_dir = root / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(
        "---\n"
        f"name: {name}\n"
        f"description: {name} skill.\n"
        "---\n"
        "Instructions.\n",
        encoding="utf-8",
    )


def _line(path: Path, payload: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(payload) + "\n")


def _last_json(capsys: pytest.CaptureFixture[str]) -> Any:
    return json.loads(capsys.readouterr().out)


def _seed_legacy_sources(root: Path) -> None:
    _write_skill(root, "alpha")
    _write_skill(root, "beta")
    _write_skill(root, "gamma")
    _write_skill(root, "delta")
    _line(
        root / ".skill-usage.jsonl",
        {
            "ts": "2026-01-01T10:00:00+00:00",
            "skill": "alpha",
            "source": "read",
        },
    )
    _line(
        root / ".skill-usage.jsonl",
        {
            "ts": "2026-01-01T10:05:00+00:00",
            "skill": "gamma",
            "source": "read",
        },
    )
    _line(
        root / "skill-usage" / "usage" / "dev-local.jsonl",
        {
            "ts": "2026-01-01T10:00:00+00:00",
            "skill": "alpha",
            "source": "read",
        },
    )
    _line(
        root / "skill-usage" / "usage" / "dev-local.jsonl",
        {
            "ts": "2026-01-01T10:10:00+00:00",
            "skill": "beta",
            "source": "read",
        },
    )
    _line(
        root / "skill-usage" / "usage" / "dev-remote.jsonl",
        {
            "ts": "2026-01-01T10:15:00+00:00",
            "skill": "delta",
            "source": "read",
        },
    )
    _line(
        root / ".skill-usage-remote" / "usage" / "dev-cache.jsonl",
        {
            "ts": "2026-01-01T10:20:00+00:00",
            "skill": "alpha",
            "source": "read",
        },
    )


def test_usage_migrate_folds_legacy_sources_into_events(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "skills"
    event_log = tmp_path / "events.jsonl"
    _seed_legacy_sources(root)
    monkeypatch.setenv("SKILL_LIFECYCLE_DEVICE", "dev-local")

    base_args = [
        "usage",
        "migrate",
        "--skills-root",
        str(root),
        "--event-log",
        str(event_log),
        "--json",
    ]
    assert main([*base_args, "--dry-run"]) == 0
    preview = _last_json(capsys)
    assert preview["legacy_reads"] == 5
    assert preview["migrated_reads"] == 5
    assert preview["skipped_reads"] == 0
    assert preview["dry_run"] is True
    assert not event_log.exists()

    assert main(base_args) == 0
    migrated = _last_json(capsys)
    assert migrated["migrated_reads"] == 5
    assert len(EventLedger(event_log).read()) == 5

    assert main(base_args) == 0
    second = _last_json(capsys)
    assert second["migrated_reads"] == 0
    assert second["skipped_reads"] == 5
    events = EventLedger(event_log).read()
    assert all(event.event is EventKind.SKILL_READ for event in events)
    assert all(event.source == "legacy-import" for event in events)
    assert {event.device for event in events} == {
        "dev-local",
        "dev-remote",
        "dev-cache",
    }

    shutil.rmtree(root / "skill-usage")
    shutil.rmtree(root / ".skill-usage-remote")
    (root / ".skill-usage.jsonl").unlink()
    report = build_usage_report(
        skills_root=root,
        event_log=event_log,
    )
    assert report.total_calls == 5
    assert report.distinct_skills == 4
    assert set(report.devices) == {"dev-local", "dev-remote", "dev-cache"}
    assert report.sources == (str(event_log),)
    assert report.skills[0].skill == "alpha"
    assert report.skills[0].calls == 2
