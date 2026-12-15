"""Edge cases for library auditing and audit finding classification."""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

import pytest

from skill_lifecycle.agents import AgentRootReport, AgentSyncReport
from skill_lifecycle.audit import AuditReport, build_audit_report
from skill_lifecycle.cli import main
from skill_lifecycle.discovery import DiscoveryReport
from skill_lifecycle.domain.errors import LifecycleError
from skill_lifecycle.events import hook_source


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


def _write_invalid_skill(root: Path, name: str) -> Path:
    skill_dir = root / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text("not frontmatter\n", encoding="utf-8")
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


def _codes(report: AuditReport) -> set[str]:
    return {finding.code for finding in report.findings}


def test_audit_reports_missing_root_registry_store_hook_and_event_log(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "missing-skills"
    database = tmp_path / "missing.db"
    repo = tmp_path / "missing-repo"
    event_log = tmp_path / "missing-events.jsonl"
    monkeypatch.setenv(
        "SKILL_LIFECYCLE_AGENT_ROOTS",
        json.dumps({"claude": str(tmp_path / "claude")}),
    )
    report = build_audit_report(
        skills_root=root,
        database=database,
        repo=repo,
        event_log=event_log,
    )
    assert report.status == "fail"
    assert {
        "skills_root_missing",
        "registry_missing",
        "content_store_missing",
        "hook_missing",
        "event_ledger_missing",
        "agent_roots_unavailable",
    } <= _codes(report)
    assert report.event_log == str(event_log)


def test_audit_reports_invalid_skill_and_truncates_unreadable_root_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "skills"
    root.mkdir()
    database = tmp_path / "missing.db"
    repo = tmp_path / "missing-repo"
    monkeypatch.setenv(
        "SKILL_LIFECYCLE_AGENT_ROOTS",
        json.dumps({"claude": str(tmp_path / "claude")}),
    )
    _write_invalid_skill(root, "broken")
    report = build_audit_report(
        skills_root=root,
        database=database,
        repo=repo,
        event_log=tmp_path / "missing-events.jsonl",
    )
    invalid = next(finding for finding in report.findings if finding.code == "invalid_skill")
    assert invalid.asset == "broken"
    assert invalid.severity == "error"

    def explode(_: Path) -> tuple[object, ...]:
        raise LifecycleError("x" * 300)

    monkeypatch.setattr("skill_lifecycle.audit.scan_installed", explode)
    unreadable = build_audit_report(
        skills_root=root,
        database=database,
        repo=repo,
        event_log=tmp_path / "missing-events.jsonl",
    )
    finding = next(
        item for item in unreadable.findings if item.code == "skills_root_unreadable"
    )
    assert finding.message.endswith("...")
    assert len(finding.message) <= 240

    def discovery_fails(**_: object) -> object:
        from skill_lifecycle.discovery import DiscoveryError

        raise DiscoveryError("discovery failed")

    monkeypatch.setattr("skill_lifecycle.audit.scan_installed", lambda _: ())
    monkeypatch.setattr("skill_lifecycle.audit.discover_skills", discovery_fails)
    failed_discovery = build_audit_report(
        skills_root=root,
        database=database,
        repo=repo,
        event_log=tmp_path / "missing-events.jsonl",
    )
    assert "discovery_unavailable" in _codes(failed_discovery)


def test_audit_classifies_pending_retired_unregistered_and_missing_source(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "skills"
    repo = tmp_path / "repo"
    database = tmp_path / "registry.db"
    alpha = _write_skill(root, "alpha")
    pending = _write_skill(root, "pending")
    retired = _write_skill(root, "retired")
    ghost = _write_skill(root, "ghost")
    _write_skill(root, "orphan")
    _import_skill(alpha, repo=repo, database=database, approve=True)
    _import_skill(pending, repo=repo, database=database, approve=False)
    _import_skill(retired, repo=repo, database=database, approve=True)
    _import_skill(ghost, repo=repo, database=database, approve=True)
    assert (
        main(
            [
                "retire",
                "retired",
                "--reviewer",
                "reviewer",
                "--repo",
                str(repo),
                "--database",
                str(database),
                "--event-log",
                str(tmp_path / "retire-events.jsonl"),
            ]
        )
        == 0
    )
    shutil.rmtree(ghost)
    monkeypatch.setenv(
        "SKILL_LIFECYCLE_AGENT_ROOTS",
        json.dumps({"claude": str(tmp_path / "claude")}),
    )
    report = build_audit_report(
        skills_root=root,
        database=database,
        repo=repo,
        event_log=tmp_path / "events.jsonl",
    )
    assert {
        "pending_candidates",
        "unreleased_skill",
        "pending_skill",
        "retired_skill_present",
        "unregistered_skill",
        "missing_source",
    } <= _codes(report)
    assert report.status == "fail"


def test_audit_reports_hook_stale_unreadable_and_ledger_disabled_or_unreadable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "skills"
    root.mkdir()
    database = tmp_path / "missing.db"
    repo = tmp_path / "missing-repo"
    monkeypatch.setenv(
        "SKILL_LIFECYCLE_AGENT_ROOTS",
        json.dumps({"claude": str(tmp_path / "claude")}),
    )
    hook = tmp_path / "hook.js"
    hook.write_text("stale hook\n", encoding="utf-8")
    monkeypatch.setenv("SKILL_LIFECYCLE_HOOK_DST", str(hook))
    ledger_dir = tmp_path / "ledger-dir"
    ledger_dir.mkdir()
    report = build_audit_report(
        skills_root=root,
        database=database,
        repo=repo,
        event_log=ledger_dir,
    )
    assert {"hook_stale", "event_ledger_unreadable"} <= _codes(report)

    hook.unlink()
    hook.mkdir()
    monkeypatch.setenv("SKILL_LIFECYCLE_EVENTS", "off")
    disabled = build_audit_report(
        skills_root=root,
        database=database,
        repo=repo,
        event_log=None,
    )
    assert {"hook_unreadable", "event_ledger_disabled"} <= _codes(disabled)
    assert disabled.event_log is None


def test_audit_reports_external_unmanaged_details_and_agent_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "skills"
    alpha = _write_skill(root, "alpha")
    repo = tmp_path / "repo"
    database = tmp_path / "registry.db"
    _import_skill(alpha, repo=repo, database=database, approve=True)

    outside = tmp_path / "outside"
    external_skill = _write_skill(outside, "external")
    claude = tmp_path / "claude"
    claude.mkdir()
    (claude / "external").symlink_to(external_skill, target_is_directory=True)
    _write_invalid_skill(claude, "bad")
    (claude / "alpha").mkdir()
    monkeypatch.setenv(
        "SKILL_LIFECYCLE_AGENT_ROOTS",
        json.dumps({"claude": str(claude)}),
    )
    hook = Path(os.environ["SKILL_LIFECYCLE_HOOK_DST"])
    hook.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(hook_source(), hook)
    report = build_audit_report(
        skills_root=root,
        database=database,
        repo=repo,
        event_log=Path(os.environ["SKILL_LIFECYCLE_EVENTS"]),
    )
    unmanaged = [
        finding for finding in report.findings if finding.code == "unmanaged_skill"
    ]
    assert {"external", "bad"} <= {finding.asset for finding in unmanaged}
    assert any("external skill discovered in claude" in finding.message for finding in unmanaged)
    assert any(
        finding.asset == "bad" and "frontmatter" in finding.message
        for finding in unmanaged
    )
    assert any(
        finding.code == "agent_conflicts" and finding.severity == "error"
        for finding in report.findings
    )

    def fake_plan(**_: object) -> AgentSyncReport:
        return AgentSyncReport(
            skills_root=str(root),
            database=str(database),
            desired=(),
            missing_sources=(),
            dry_run=True,
            roots=(
                AgentRootReport(
                    name="claude",
                    path=str(claude),
                    exists=True,
                    linked=(),
                    missing=(),
                    stale=(),
                    conflicts=(),
                    unmanaged=(),
                    errors=("sync failed",),
                ),
            ),
        )

    monkeypatch.setattr("skill_lifecycle.audit.plan_agent_roots", fake_plan)
    monkeypatch.setattr(
        "skill_lifecycle.audit.discover_skills",
        lambda **_: DiscoveryReport(
            skills_root=str(root),
            database=None,
            roots=(),
            skills=(),
            duplicate_names=(),
            counts={},
        ),
    )
    errors_report = build_audit_report(
        skills_root=root,
        database=database,
        repo=repo,
        event_log=Path(os.environ["SKILL_LIFECYCLE_EVENTS"]),
    )
    assert "agent_sync_errors" in _codes(errors_report)
