"""Read-only governance audit tests for MCP/ACP proposals and events."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from skill_registry.cli import main
from skill_registry.events import EventKind, EventLedger, create_event
from skill_registry.interop.governance import (
    GovernanceError,
    build_governance_report,
    governance_report_json,
)
from skill_registry.interop.tools import ToolContext, build_surface


def _write_skill(root: Path, name: str) -> Path:
    skill = root / name
    skill.mkdir(parents=True, exist_ok=True)
    (skill / "SKILL.md").write_text(
        "---\n"
        f"name: {name}\n"
        f"description: {name} governance skill.\n"
        "---\n"
        "# Governance\n",
        encoding="utf-8",
    )
    return skill


def _bundle(name: str) -> dict[str, str]:
    return {
        "SKILL.md": (
            "---\n"
            f"name: {name}\n"
            f"description: {name} proposed skill.\n"
            "---\n"
            "# Proposed\n"
        )
    }


def _seed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[ToolContext, Path]:
    root = tmp_path / "skills"
    _write_skill(root, "base")
    repo = tmp_path / "repo"
    database = tmp_path / "registry.db"
    event_log = tmp_path / "events.jsonl"
    monkeypatch.setenv("SKILL_REGISTRY_EVENTS", str(event_log))
    assert (
        main(
            [
                "import",
                str(root / "base"),
                "--version",
                "1.0.0",
                "--approve",
                "--reviewer",
                "reviewer-base",
                "--repo",
                str(repo),
                "--database",
                str(database),
            ]
        )
        == 0
    )
    return (
        ToolContext(
            skills_root=root,
            repo=repo,
            database=database,
            experiments_db=tmp_path / "experiments.db",
            event_log=event_log,
            enable_propose=True,
            client_name="audit-client",
        ),
        event_log,
    )


def test_governance_report_tracks_mcp_proposals_rejections_releases_and_events(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx, event_log = _seed(tmp_path, monkeypatch)
    surface = build_surface(ctx)
    for name, version in (
        ("pending-keep", "0.1.0"),
        ("rejected-skill", "0.1.0"),
        ("approved-skill", "0.1.0"),
    ):
        result = surface.call(
            "skill_propose_candidate",
            {
                "name": name,
                "version": version,
                "files": _bundle(name),
                "rationale": f"propose {name}",
            },
        )
        assert result.status == "pending"
    assert (
        main(
            [
                "approve",
                "rejected-skill",
                "0.1.0",
                "--reject",
                "--reviewer",
                "reviewer-reject",
                "--reason",
                "not useful",
                "--repo",
                str(ctx.repo),
                "--database",
                str(ctx.database),
            ]
        )
        == 0
    )
    assert (
        main(
            [
                "approve",
                "approved-skill",
                "0.1.0",
                "--reviewer",
                "reviewer-approve",
                "--repo",
                str(ctx.repo),
                "--database",
                str(ctx.database),
            ]
        )
        == 0
    )
    report = build_governance_report(
        skills_root=ctx.skills_root,
        database=ctx.database,
        event_log=event_log,
    )
    assert report.database == str(ctx.database)
    assert report.event_log == str(event_log)
    proposals = {(entry.name, entry.version): entry for entry in report.proposals}
    assert proposals[("pending-keep", "0.1.0")].status == "pending"
    assert proposals[("pending-keep", "0.1.0")].proposed_by == "mcp:audit-client"
    rejected = proposals[("rejected-skill", "0.1.0")]
    assert rejected.status == "rejected"
    assert rejected.reviewer == "reviewer-reject"
    assert rejected.reason
    assert rejected.decided_at is not None
    releases = {(entry.name, entry.version): entry for entry in report.releases}
    assert releases[("base", "1.0.0")].reviewer == "reviewer-base"
    assert releases[("base", "1.0.0")].current is True
    assert releases[("approved-skill", "0.1.0")].reviewer == "reviewer-approve"
    assert report.event_sources["mcp"] >= 3
    assert report.event_sources["cli"] >= 2
    assert report.mcp_event_counts["skill.imported"] >= 3
    assert report.governance_violations == ()

    payload = json.loads(governance_report_json(report))
    assert payload["proposals"]
    assert payload["governance_violations"] == []


def test_governance_report_flags_forbidden_mcp_publish_events_and_cli(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx, event_log = _seed(tmp_path, monkeypatch)
    ledger = EventLedger(event_log)
    ledger.append(
        create_event(
            EventKind.CANDIDATE_PROMOTED,
            skill="base",
            source="mcp",
            detail="forbidden",
            data={"reviewer": "mcp"},
        )
    )
    report = build_governance_report(
        skills_root=ctx.skills_root,
        database=ctx.database,
        event_log=event_log,
    )
    assert any("forbidden source" in item for item in report.governance_violations)
    output = tmp_path / "governance.json"
    assert (
        main(
            [
                "mcp",
                "governance-report",
                "--skills-root",
                str(ctx.skills_root),
                "--database",
                str(ctx.database),
                "--event-log",
                str(event_log),
                "--output",
                str(output),
            ]
        )
        == 0
    )
    payload = json.loads(output.read_text(encoding="utf-8"))
    assert payload["governance_violations"]
    capsys.readouterr()
    assert (
        main(
            [
                "mcp",
                "governance-report",
                "--skills-root",
                str(ctx.skills_root),
                "--database",
                str(ctx.database),
                "--event-log",
                str(event_log),
                "--output",
                "-",
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["skills_root"] == str(
        ctx.skills_root
    )


def test_governance_report_boundaries(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    missing_db = tmp_path / "missing.db"
    report = build_governance_report(
        skills_root=tmp_path / "missing-skills",
        database=missing_db,
        event_log=tmp_path / "missing-events.jsonl",
    )
    assert report.database is None
    assert report.proposals == ()
    assert report.releases == ()
    assert not missing_db.exists()
    corrupt = tmp_path / "corrupt.db"
    corrupt.write_bytes(b"not a database")
    with pytest.raises(GovernanceError, match="could not read registry"):
        build_governance_report(
            skills_root=tmp_path / "skills",
            database=corrupt,
            event_log=tmp_path / "events.jsonl",
        )
    assert (
        main(
            [
                "mcp",
                "governance-report",
                "--skills-root",
                str(tmp_path / "skills"),
                "--database",
                str(corrupt),
                "--event-log",
                str(tmp_path / "events.jsonl"),
            ]
        )
        == 1
    )
    assert "could not read registry" in capsys.readouterr().err
