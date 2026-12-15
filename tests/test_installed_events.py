"""Default installed-skills root, event ledger, and read hook."""

from __future__ import annotations

import json
import os
import shutil
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from skill_lifecycle.cli import main
from skill_lifecycle.events import (
    EventKind,
    EventLedger,
    LifecycleEvent,
    default_skills_root,
    summarize_events,
)
from skill_lifecycle.installed import content_hash, sync_installed

_ROOT = Path(__file__).resolve().parents[1]


def _write_skill(
    root: Path,
    name: str,
    *,
    body: str = "Use the protocol.",
) -> Path:
    skill_dir = root / name
    (skill_dir / "references").mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(
        "---\n"
        f"name: {name}\n"
        f"description: {name} sample skill.\n"
        "---\n"
        "# Instructions\n\n"
        f"{body}\n",
        encoding="utf-8",
    )
    (skill_dir / "references" / "NOTES.md").write_text(
        "# Notes\n", encoding="utf-8"
    )
    return skill_dir


def _last_json(capsys: pytest.CaptureFixture[str]) -> Any:
    return json.loads(capsys.readouterr().out)


def test_default_skills_root_prefers_env_then_home(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("SKILL_LIFECYCLE_SKILLS_ROOT", raising=False)
    assert default_skills_root() == Path.home() / ".agents" / "skills"

    custom = Path("/tmp/custom-agents-skills")
    monkeypatch.setenv("SKILL_LIFECYCLE_SKILLS_ROOT", str(custom))
    assert default_skills_root() == custom


def test_scan_ignores_cache_noise_in_content_hash(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    skill_dir = _write_skill(root, "alpha")
    first = content_hash(
        {
            "skills/alpha/SKILL.md": (
                skill_dir / "SKILL.md"
            ).read_bytes()
        }
    )
    (skill_dir / "__pycache__").mkdir()
    (skill_dir / "__pycache__" / "module.cpython-311.pyc").write_bytes(b"\x00")
    (skill_dir / ".DS_Store").write_bytes(b"\x00")
    files = {
        "skills/alpha/SKILL.md": (skill_dir / "SKILL.md").read_bytes(),
    }
    assert content_hash(files) == first


def test_sync_emits_added_changed_removed_and_invalid_events(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "skills"
    ledger_path = tmp_path / ".skill-lifecycle.jsonl"
    alpha = _write_skill(root, "alpha")
    _write_skill(root, "beta")

    base_args = [
        "sync",
        "--skills-root",
        str(root),
        "--event-log",
        str(ledger_path),
        "--json",
    ]
    assert main(base_args) == 0
    first = _last_json(capsys)
    assert first["scanned"] == 2
    assert first["valid"] == 2
    assert len(first["events"]) == 2
    events = EventLedger(ledger_path).read()
    assert [event.skill for event in events] == ["alpha", "beta"]
    assert all(event.event is EventKind.SKILL_ADDED for event in events)
    assert all(event.data["content_hash"] for event in events)
    original_hash = events[0].data["content_hash"]

    assert main(base_args) == 0
    second = _last_json(capsys)
    assert second["events"] == []

    skill_md = alpha / "SKILL.md"
    skill_md.write_text(
        skill_md.read_text(encoding="utf-8") + "\nUpdated.\n",
        encoding="utf-8",
    )
    assert main(base_args) == 0
    changed = _last_json(capsys)
    changed_events = changed["events"]
    assert isinstance(changed_events, list) and len(changed_events) == 1
    changed_event = changed_events[0]
    assert isinstance(changed_event, dict)
    assert changed_event["event"] == "skill.changed"
    assert changed_event["skill"] == "alpha"
    assert changed_event["data"]["content_hash"] != original_hash
    assert changed_event["data"]["previous_hash"] == original_hash

    shutil.rmtree(root / "beta")
    assert main(base_args) == 0
    removed = _last_json(capsys)
    removed_events = removed["events"]
    assert isinstance(removed_events, list) and len(removed_events) == 1
    assert removed_events[0]["event"] == "skill.removed"
    assert removed_events[0]["skill"] == "beta"

    invalid = root / "broken"
    invalid.mkdir()
    (invalid / "SKILL.md").write_text("not frontmatter", encoding="utf-8")
    assert main(base_args) == 0
    invalid_result = _last_json(capsys)
    assert invalid_result["valid"] == 1
    assert invalid_result["invalid"] == 1
    invalid_events = invalid_result["events"]
    assert isinstance(invalid_events, list) and len(invalid_events) == 1
    assert invalid_events[0]["event"] == "skill.invalid"
    assert invalid_events[0]["data"]["status"] == "invalid"

    ledger_events = EventLedger(ledger_path).read()
    assert [event.event.value for event in ledger_events] == [
        "skill.added",
        "skill.added",
        "skill.changed",
        "skill.removed",
        "skill.invalid",
    ]


def test_sync_dry_run_previews_without_writing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "skills"
    ledger_path = tmp_path / ".skill-lifecycle.jsonl"
    _write_skill(root, "alpha")

    assert (
        main(
            [
                "sync",
                "--skills-root",
                str(root),
                "--event-log",
                str(ledger_path),
                "--dry-run",
                "--json",
            ]
        )
        == 0
    )
    payload = _last_json(capsys)
    assert payload["dry_run"] is True
    events = payload["events"]
    assert isinstance(events, list) and len(events) == 1
    assert not ledger_path.exists()


def test_sync_apply_stages_pending_candidates_with_version_bump(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "skills"
    ledger_path = tmp_path / ".skill-lifecycle.jsonl"
    repo = tmp_path / "repo"
    database = tmp_path / "registry.db"
    alpha = _write_skill(root, "alpha")
    args = [
        "sync",
        "--skills-root",
        str(root),
        "--event-log",
        str(ledger_path),
        "--repo",
        str(repo),
        "--database",
        str(database),
        "--apply",
        "--json",
    ]

    assert main(args) == 0
    first = _last_json(capsys)
    imported = first["imported"]
    assert isinstance(imported, list) and len(imported) == 1
    assert imported[0]["version"] == "0.1.0"
    assert imported[0]["status"] == "pending"
    assert main(["show", "alpha", "--database", str(database)]) == 0
    record = _last_json(capsys)
    assert record["release"]["current"] is None
    assert [item["version"] for item in record["candidates"]] == ["0.1.0"]
    assert record["candidates"][0]["proposed_by"] == "installed-sync"

    assert main(args) == 0
    second = _last_json(capsys)
    assert second["imported"] == []

    skill_md = alpha / "SKILL.md"
    skill_md.write_text(
        skill_md.read_text(encoding="utf-8") + "\nChanged.\n",
        encoding="utf-8",
    )
    assert main(args) == 0
    third = _last_json(capsys)
    imported_third = third["imported"]
    assert isinstance(imported_third, list) and len(imported_third) == 1
    assert imported_third[0]["version"] == "0.1.1"
    assert main(["show", "alpha", "--database", str(database)]) == 0
    record = _last_json(capsys)
    assert [item["version"] for item in record["candidates"]] == [
        "0.1.0",
        "0.1.1",
    ]
    kinds = [event.event for event in EventLedger(ledger_path).read()]
    assert kinds.count(EventKind.SKILL_IMPORTED) == 2
    assert EventKind.SKILL_CHANGED in kinds


def test_sync_uses_env_default_root_and_sample_skill(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "installed-skills"
    root.mkdir()
    shutil.copytree(_ROOT / "skills" / "medical-literature", root / "medical-literature")
    ledger_path = tmp_path / "env-events.jsonl"
    monkeypatch.setenv("SKILL_LIFECYCLE_SKILLS_ROOT", str(root))
    monkeypatch.setenv("SKILL_LIFECYCLE_EVENTS", str(ledger_path))

    assert main(["sync", "--json"]) == 0
    payload = _last_json(capsys)
    assert payload["skills_root"] == str(root)
    assert payload["scanned"] == 1
    assert payload["valid"] == 1


def test_sync_handles_installed_pack_frontmatter_extensions(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "skills"
    skill_dir = root / "extended-skill"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\n"
        "hide: true\n"
        "name: extended-skill\n"
        "description: Installed pack skill with extension fields.\n"
        "dependencies:\n"
        "  - other-skill@latest\n"
        "metadata:\n"
        "  version: 2.0\n"
        "  requires:\n"
        "    bins: [typst]\n"
        "---\n"
        "Use the installed pack conventions.\n",
        encoding="utf-8",
    )
    ledger_path = tmp_path / "events.jsonl"
    repo = tmp_path / "repo"
    database = tmp_path / "registry.db"

    assert (
        main(
            [
                "sync",
                "--skills-root",
                str(root),
                "--event-log",
                str(ledger_path),
                "--repo",
                str(repo),
                "--database",
                str(database),
                "--apply",
                "--json",
            ]
        )
        == 0
    )
    payload = _last_json(capsys)
    assert payload["valid"] == 1
    assert payload["imported"][0]["version"] == "0.1.0"
    assert main(["show", "extended-skill", "--database", str(database)]) == 0
    record = _last_json(capsys)
    assert record["metadata"]["version"] == "2.0"
    assert record["metadata"]["requires"] == '{"bins":["typst"]}'


def test_events_summary_and_list_with_filters_and_dedupe(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ledger_path = tmp_path / "events.jsonl"
    ledger = EventLedger(ledger_path)
    fixed = datetime(2026, 1, 1, tzinfo=UTC)
    read_event = LifecycleEvent(
        ts=fixed,
        event=EventKind.SKILL_READ,
        skill="alpha",
        source="hook",
        device="dev-a",
        cwd="/tmp",
        detail="skill://alpha",
        data={},
    )
    ledger.append(read_event)
    ledger.append(read_event)
    ledger.append_event(
        EventKind.SKILL_ADDED,
        skill="beta",
        source="installed-sync",
        device="dev-b",
        data={"content_hash": "abc", "status": "valid"},
    )

    summary = summarize_events(ledger.read())
    assert summary.total == 2
    assert summary.distinct_skills == 2
    assert summary.devices == ("dev-a", "dev-b")
    assert summary.by_event == {"skill.added": 1, "skill.read": 1}

    assert (
        main(
            [
                "events",
                "summary",
                "--event-log",
                str(ledger_path),
                "--json",
            ]
        )
        == 0
    )
    payload = _last_json(capsys)
    assert payload["summary"]["total"] == 2
    assert payload["summary"]["distinct_skills"] == 2

    assert (
        main(
            [
                "events",
                "list",
                "--event-log",
                str(ledger_path),
                "--skill",
                "alpha",
                "--event",
                "skill.read",
                "--limit",
                "1",
                "--json",
            ]
        )
        == 0
    )
    listed = _last_json(capsys)
    assert listed["matching_events"] == 2
    assert listed["returned"] == 1
    events = listed["events"]
    assert isinstance(events, list) and len(events) == 1
    assert events[0]["skill"] == "alpha"
    assert events[0]["event"] == "skill.read"

    assert (
        main(
            [
                "events",
                "list",
                "--event-log",
                str(ledger_path),
                "--since",
                "1d",
                "--json",
            ]
        )
        == 0
    )
    recent = _last_json(capsys)
    assert recent["matching_events"] == 1


def test_cli_lifecycle_mutations_emit_events(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ledger_path = Path(os.environ["SKILL_LIFECYCLE_EVENTS"])
    root = tmp_path / "skills"
    skill_dir = _write_skill(root, "alpha")
    repo = tmp_path / "repo"
    database = tmp_path / "registry.db"
    base = ["--repo", str(repo), "--database", str(database)]

    assert (
        main(
            [
                "import",
                str(skill_dir),
                "--version",
                "1.0.0",
                *base,
            ]
        )
        == 0
    )
    capsys.readouterr()
    assert (
        main(
            [
                "approve",
                "alpha",
                "1.0.0",
                "--reviewer",
                "reviewer",
                *base,
            ]
        )
        == 0
    )
    capsys.readouterr()
    (skill_dir / "SKILL.md").write_text(
        (skill_dir / "SKILL.md").read_text(encoding="utf-8") + "\nSecond.\n",
        encoding="utf-8",
    )
    assert (
        main(
            [
                "import",
                str(skill_dir),
                "--version",
                "1.1.0",
                "--approve",
                "--reviewer",
                "reviewer",
                *base,
            ]
        )
        == 0
    )
    capsys.readouterr()
    assert (
        main(
            [
                "rollback",
                "alpha",
                "--to",
                "1.0.0",
                "--reviewer",
                "on-call",
                *base,
            ]
        )
        == 0
    )
    capsys.readouterr()

    events = EventLedger(ledger_path).read()
    kinds = [event.event for event in events]
    assert kinds.count(EventKind.SKILL_IMPORTED) == 2
    assert kinds.count(EventKind.CANDIDATE_PROMOTED) == 2
    assert kinds.count(EventKind.RELEASE_ROLLED_BACK) == 1
    assert all(event.skill == "alpha" for event in events)
    assert all(event.source == "cli" for event in events)
    rollback = next(
        event for event in events if event.event is EventKind.RELEASE_ROLLED_BACK
    )
    assert rollback.data["asset_kind"] == "skill"
    assert rollback.data["version"] == "1.0.0"


def test_events_install_hook_copies_bundled_script(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    destination = tmp_path / "hooks" / "skill-lifecycle.js"

    assert (
        main(
            [
                "events",
                "install-hook",
                "--hook-dest",
                str(destination),
                "--json",
            ]
        )
        == 0
    )
    payload = _last_json(capsys)
    assert payload["hook"] == str(destination)
    content = destination.read_text(encoding="utf-8")
    assert "tool_result" in content
    assert "skill.read" in content
    assert "SKILL_LIFECYCLE_EVENTS" in content
    assert "appendFileSync" in content


def test_sync_installed_api_reports_invalid_root(tmp_path: Path) -> None:
    ledger = EventLedger(tmp_path / "events.jsonl")
    with pytest.raises(Exception, match="does not exist"):
        sync_installed(tmp_path / "missing", ledger)
