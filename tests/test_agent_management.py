"""Multi-agent symlink reconciliation and skill retirement."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from skill_lifecycle.cli import main
from skill_lifecycle.events import EventKind, EventLedger


def _write_skill(root: Path, name: str) -> Path:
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
    return skill_dir


def _import_skill(
    skill_dir: Path,
    *,
    repo: Path,
    database: Path,
    approve: bool = False,
) -> None:
    args = [
        "import",
        str(skill_dir),
        "--version",
        "0.1.0",
        "--repo",
        str(repo),
        "--database",
        str(database),
    ]
    if approve:
        args.extend(["--approve", "--reviewer", "reviewer"])
    assert main(args) == 0


def _last_json(capsys: pytest.CaptureFixture[str]) -> Any:
    return json.loads(capsys.readouterr().out)


def _agent_root_status(payload: dict[str, Any], name: str) -> dict[str, Any]:
    roots = payload["roots"]
    assert isinstance(roots, list)
    root = next(item for item in roots if item["name"] == name)
    assert isinstance(root, dict)
    return root


def test_agents_status_and_sync_reconcile_released_links(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "skills"
    alpha = _write_skill(root, "alpha")
    beta = _write_skill(root, "beta")
    pending = _write_skill(root, "pending")
    repo = tmp_path / "repo"
    database = tmp_path / "registry.db"
    _import_skill(alpha, repo=repo, database=database, approve=True)
    _import_skill(beta, repo=repo, database=database, approve=True)
    _import_skill(pending, repo=repo, database=database, approve=False)
    capsys.readouterr()

    claude = tmp_path / "claude-skills"
    codex = tmp_path / "codex-skills"
    claude.mkdir()
    (claude / "alpha").symlink_to(root / "pending", target_is_directory=True)
    (claude / "ghost").symlink_to(root / "ghost", target_is_directory=True)
    (claude / "keep").mkdir()
    monkeypatch.setenv(
        "SKILL_LIFECYCLE_AGENT_ROOTS",
        json.dumps({"claude": str(claude), "codex": str(codex)}),
    )

    common = [
        "--skills-root",
        str(root),
        "--database",
        str(database),
    ]
    assert main(["agents", "status", *common, "--json"]) == 0
    status = _last_json(capsys)
    assert status["desired"] == ["alpha", "beta"]
    claude_status = _agent_root_status(status, "claude")
    assert claude_status["linked"] == []
    assert claude_status["missing"] == ["beta"]
    assert claude_status["stale"] == ["alpha", "ghost"]
    assert claude_status["unmanaged"] == ["keep"]
    assert _agent_root_status(status, "codex")["exists"] is False
    assert _agent_root_status(status, "codex")["missing"] == ["alpha", "beta"]

    assert main(["agents", "sync", *common, "--dry-run", "--json"]) == 0
    preview = _last_json(capsys)
    assert preview["dry_run"] is True
    claude_preview = _agent_root_status(preview, "claude")
    assert claude_preview["created"] == ["beta"]
    assert claude_preview["replaced"] == ["alpha"]
    assert claude_preview["removed"] == ["ghost"]
    assert not (claude / "beta").exists()
    assert (claude / "alpha").resolve() == (root / "pending").resolve()

    assert main(["agents", "sync", *common, "--json"]) == 0
    synced = _last_json(capsys)
    assert synced["dry_run"] is False
    claude_synced = _agent_root_status(synced, "claude")
    assert claude_synced["linked"] == ["alpha", "beta"]
    assert claude_synced["missing"] == []
    assert claude_synced["stale"] == []
    assert claude_synced["unmanaged"] == ["keep"]
    assert (claude / "alpha").resolve() == (root / "alpha").resolve()
    assert (claude / "beta").resolve() == (root / "beta").resolve()
    assert not (claude / "ghost").is_symlink()
    assert not (claude / "pending").exists()
    assert (claude / "keep").is_dir()
    codex_synced = _agent_root_status(synced, "codex")
    assert codex_synced["exists"] is True
    assert codex_synced["linked"] == ["alpha", "beta"]

    assert main(["agents", "sync", *common, "--json"]) == 0
    steady = _last_json(capsys)
    assert _agent_root_status(steady, "claude")["created"] == []
    assert _agent_root_status(steady, "codex")["created"] == []


def test_agents_sync_reports_conflict_without_overwriting_directory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "skills"
    alpha = _write_skill(root, "alpha")
    repo = tmp_path / "repo"
    database = tmp_path / "registry.db"
    _import_skill(alpha, repo=repo, database=database, approve=True)
    capsys.readouterr()
    claude = tmp_path / "claude-skills"
    claude.mkdir()
    marker = claude / "alpha" / "marker.txt"
    marker.parent.mkdir()
    marker.write_text("keep", encoding="utf-8")
    monkeypatch.setenv(
        "SKILL_LIFECYCLE_AGENT_ROOTS",
        json.dumps({"claude": str(claude)}),
    )

    code = main(
        [
            "agents",
            "sync",
            "--skills-root",
            str(root),
            "--database",
            str(database),
            "--json",
        ]
    )
    assert code == 1
    payload = _last_json(capsys)
    status = _agent_root_status(payload, "claude")
    assert status["conflicts"] == ["alpha"]
    assert marker.read_text(encoding="utf-8") == "keep"
    assert not (claude / "alpha").is_symlink()


def test_retire_keeps_history_and_records_event(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "skills"
    alpha = _write_skill(root, "alpha")
    repo = tmp_path / "repo"
    database = tmp_path / "registry.db"
    event_log = tmp_path / "events.jsonl"
    _import_skill(alpha, repo=repo, database=database, approve=True)

    code = main(
        [
            "retire",
            "alpha",
            "--reviewer",
            "lanshi",
            "--reason",
            "superseded by unified platform",
            "--repo",
            str(repo),
            "--database",
            str(database),
            "--event-log",
            str(event_log),
        ]
    )
    assert code == 0
    assert "retired: alpha" in capsys.readouterr().out

    assert main(["show", "alpha", "--database", str(database)]) == 0
    record = _last_json(capsys)
    assert record["status"] == "retired"
    assert record["retired_at"] is not None
    assert record["superseded_by"] is None
    assert record["release"]["current"]["version"] == "0.1.0"

    assert main(["list", "--database", str(database)]) == 0
    assert "alpha" not in capsys.readouterr().out
    assert main(["list", "--all", "--database", str(database)]) == 0
    assert "alpha\t0.1.0\tpending:-\tretired" in capsys.readouterr().out

    events = EventLedger(event_log).read()
    retired = [event for event in events if event.event is EventKind.SKILL_RETIRED]
    assert len(retired) == 1
    assert retired[0].skill == "alpha"
    assert retired[0].data["reviewer"] == "lanshi"
    assert retired[0].data["version"] == "0.1.0"

    again = main(
        [
            "retire",
            "alpha",
            "--reviewer",
            "lanshi",
            "--repo",
            str(repo),
            "--database",
            str(database),
            "--event-log",
            str(event_log),
        ]
    )
    assert again == 1
