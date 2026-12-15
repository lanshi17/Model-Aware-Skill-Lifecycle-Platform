"""CLI edge cases: text output, validation errors, and analytics handlers."""

from __future__ import annotations

import json
import shutil
from datetime import UTC, datetime
from pathlib import Path

import pytest

from skill_lifecycle.analytics.store import AnalysisStore
from skill_lifecycle.cli import main
from skill_lifecycle.domain.operation import SplitPlan
from skill_lifecycle.events import EventKind, EventLedger


def _write_skill(
    root: Path,
    name: str,
    *,
    description: str | None = None,
    hidden: bool = False,
) -> Path:
    skill_dir = root / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    description_text = description or f"{name} sample skill."
    hide_line = "hide: true\n" if hidden else ""
    (skill_dir / "SKILL.md").write_text(
        "---\n"
        f"name: {name}\n"
        f"description: {description_text}\n"
        f"{hide_line}"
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
    version: str = "1.0.0",
    approve: bool = False,
) -> None:
    args = [
        "import",
        str(skill_dir),
        "--version",
        version,
        "--repo",
        str(repo),
        "--database",
        str(database),
    ]
    if approve:
        args.extend(["--approve", "--reviewer", "reviewer"])
    assert main(args) == 0


def _events_seed(path: Path, *, skill: str = "alpha") -> None:
    ledger = EventLedger(path)
    base = datetime(2026, 1, 1, tzinfo=UTC)
    ledger.append_event(
        EventKind.SKILL_READ,
        skill=skill,
        device="dev",
        ts=base,
        data={},
    )


def test_sync_cli_text_quiet_errors_and_event_emit_paths(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "skills"
    _write_skill(root, "alpha")
    ledger = tmp_path / "events.jsonl"
    repo = tmp_path / "repo"
    database = tmp_path / "registry.db"
    base = [
        "sync",
        "--skills-root",
        str(root),
        "--event-log",
        str(ledger),
        "--repo",
        str(repo),
        "--database",
        str(database),
        "--apply",
    ]
    assert main(base) == 0
    text = capsys.readouterr().out
    assert "skills_root:" in text
    assert "skill.added\talpha" in text
    assert "staged: alpha@" in text

    _write_skill(root, "beta")
    assert main([*base, "--quiet"]) == 0
    assert capsys.readouterr().out == ""

    missing = main(["sync", "--skills-root", str(tmp_path / "missing")])
    assert missing == 1
    assert "does not exist" in capsys.readouterr().err

    monkeypatch.setenv("SKILL_LIFECYCLE_EVENTS", "off")
    assert (
        main(
            [
                "approve",
                "beta",
                "0.1.0",
                "--reviewer",
                "reviewer",
                "--repo",
                str(repo),
                "--database",
                str(database),
            ]
        )
        == 0
    )
    capsys.readouterr()
    events_dir = tmp_path / "events-dir"
    events_dir.mkdir()
    monkeypatch.setenv("SKILL_LIFECYCLE_EVENTS", str(events_dir))
    assert (
        main(
            [
                "approve",
                "alpha",
                "0.1.0",
                "--reviewer",
                "reviewer",
                "--repo",
                str(repo),
                "--database",
                str(database),
            ]
        )
        == 0
    )
    capsys.readouterr()


def test_events_cli_text_empty_summary_and_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "skills"
    root.mkdir()
    ledger = tmp_path / "events.jsonl"
    ledger.write_text("", encoding="utf-8")
    assert (
        main(
            [
                "events",
                "list",
                "--skills-root",
                str(root),
                "--event-log",
                str(ledger),
                "--limit",
                "0",
            ]
        )
        == 0
    )
    empty_list = capsys.readouterr().out
    assert "matching_events=0 returned=0" in empty_list
    assert "no matching events" in empty_list

    _events_seed(ledger, skill="alpha")
    assert (
        main(
            [
                "events",
                "list",
                "--skills-root",
                str(root),
                "--event-log",
                str(ledger),
            ]
        )
        == 0
    )
    listed = capsys.readouterr().out
    assert "skill.read\talpha" in listed

    assert (
        main(
            [
                "events",
                "summary",
                "--skills-root",
                str(root),
                "--event-log",
                str(ledger),
            ]
        )
        == 0
    )
    summary = capsys.readouterr().out
    assert "devices=dev" in summary
    assert "\talpha" in summary

    empty_ledger = tmp_path / "no-events.jsonl"
    empty_ledger.write_text("", encoding="utf-8")
    assert (
        main(
            [
                "events",
                "summary",
                "--skills-root",
                str(root),
                "--event-log",
                str(empty_ledger),
            ]
        )
        == 0
    )
    empty_summary = capsys.readouterr().out
    assert "devices=-" in empty_summary
    assert "no skill events" in empty_summary

    assert (
        main(
            [
                "events",
                "list",
                "--skills-root",
                str(root),
                "--event-log",
                str(ledger),
                "--limit",
                "-1",
            ]
        )
        == 1
    )
    assert "--limit must be non-negative" in capsys.readouterr().err

    monkeypatch.setenv("SKILL_LIFECYCLE_EVENTS", "off")
    assert main(["events", "list", "--skills-root", str(root)]) == 1
    assert "disabled" in capsys.readouterr().err

    hook = tmp_path / "hook.js"
    assert main(["events", "install-hook", "--hook-dest", str(hook)]) == 0
    assert "hook installed:" in capsys.readouterr().out


def test_search_cli_text_hidden_usage_and_validation(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "skills"
    _write_skill(root, "hidden-skill", description="alpha hidden skill", hidden=True)
    ledger = tmp_path / "events.jsonl"
    _events_seed(ledger, skill="hidden-skill")
    assert (
        main(
            [
                "search",
                "alpha",
                "--skills-root",
                str(root),
                "--hidden",
                "--usage-aware",
                "--event-log",
                str(ledger),
                "--no-event",
            ]
        )
        == 0
    )
    output = capsys.readouterr().out
    assert "[hidden]" in output
    assert "usage=" in output

    assert (
        main(
            [
                "search",
                " ",
                "--skills-root",
                str(root),
                "--no-event",
            ]
        )
        == 1
    )
    assert "must not be blank" in capsys.readouterr().err

    assert (
        main(
            [
                "search",
                "alpha",
                "--top",
                "-1",
                "--skills-root",
                str(root),
                "--no-event",
            ]
        )
        == 1
    )
    assert "--top must be non-negative" in capsys.readouterr().err


def test_usage_cli_text_sort_migrate_and_errors(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "skills"
    root.mkdir()
    missing_log = tmp_path / "missing.jsonl"
    assert (
        main(
            [
                "usage",
                "report",
                "--skills-root",
                str(root),
                "--event-log",
                str(missing_log),
            ]
        )
        == 0
    )
    assert "no usage events" in capsys.readouterr().out

    ledger = tmp_path / "events.jsonl"
    _events_seed(ledger, skill="beta")
    _events_seed(ledger, skill="alpha")
    assert (
        main(
            [
                "usage",
                "report",
                "--skills-root",
                str(root),
                "--event-log",
                str(ledger),
                "--sort",
                "name",
            ]
        )
        == 0
    )
    by_name = capsys.readouterr().out
    assert by_name.index("alpha") < by_name.index("beta")
    assert (
        main(
            [
                "usage",
                "report",
                "--skills-root",
                str(root),
                "--event-log",
                str(ledger),
                "--sort",
                "search_priority",
            ]
        )
        == 0
    )
    capsys.readouterr()

    assert (
        main(
            [
                "usage",
                "report",
                "--top",
                "-1",
                "--skills-root",
                str(root),
            ]
        )
        == 1
    )
    assert "--top must be non-negative" in capsys.readouterr().err
    assert (
        main(
            [
                "usage",
                "report",
                "--search-window-seconds",
                "-1",
                "--skills-root",
                str(root),
            ]
        )
        == 1
    )
    assert "--search-window-seconds must be non-negative" in capsys.readouterr().err

    migrate_log = tmp_path / "migrate.jsonl"
    assert (
        main(
            [
                "usage",
                "migrate",
                "--skills-root",
                str(root),
                "--event-log",
                str(migrate_log),
                "--dry-run",
            ]
        )
        == 0
    )
    assert "legacy_reads=" in capsys.readouterr().out


def test_agents_cli_text_and_missing_source_exit(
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
    claude = tmp_path / "claude"
    claude.mkdir()
    monkeypatch.setenv(
        "SKILL_LIFECYCLE_AGENT_ROOTS",
        json.dumps({"claude": str(claude)}),
    )
    assert (
        main(
            [
                "agents",
                "status",
                "--skills-root",
                str(root),
                "--database",
                str(database),
            ]
        )
        == 0
    )
    text = capsys.readouterr().out
    assert "desired=1" in text
    assert "claude\t" in text

    shutil.rmtree(alpha)
    assert (
        main(
            [
                "agents",
                "sync",
                "--skills-root",
                str(root),
                "--database",
                str(database),
            ]
        )
        == 1
    )
    assert "missing_sources=1" in capsys.readouterr().out


def test_discover_and_audit_cli_text_outputs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "skills"
    alpha = _write_skill(root, "alpha")
    _write_skill(root, "extra")
    claude = tmp_path / "claude"
    claude.mkdir()
    (claude / "alpha").symlink_to(alpha, target_is_directory=True)
    _write_skill(claude, "extra")
    monkeypatch.setenv(
        "SKILL_LIFECYCLE_AGENT_ROOTS",
        json.dumps({"claude": str(claude)}),
    )
    database = tmp_path / "missing.db"
    assert (
        main(
            [
                "discover",
                "--skills-root",
                str(root),
                "--database",
                str(database),
            ]
        )
        == 0
    )
    discovered = capsys.readouterr().out
    assert "discovered=" in discovered
    assert "duplicates=extra" in discovered

    assert (
        main(
            [
                "audit",
                "--skills-root",
                str(root),
                "--database",
                str(database),
                "--repo",
                str(tmp_path / "missing-repo"),
                "--event-log",
                str(tmp_path / "missing-events.jsonl"),
            ]
        )
        == 1
    )
    audited = capsys.readouterr().out
    assert "registry_missing" in audited
    assert "status=fail" in audited


def test_show_missing_diff_identical_and_split_errors(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert (
        main(["show", "missing", "--database", str(tmp_path / "registry.db")])
        == 1
    )
    assert "not registered" in capsys.readouterr().err

    root = tmp_path / "skills"
    alpha = _write_skill(root, "alpha")
    repo = tmp_path / "repo"
    database = tmp_path / "registry.db"
    _import_skill(alpha, repo=repo, database=database, version="1.0.0", approve=True)
    capsys.readouterr()
    assert (
        main(
            [
                "diff",
                "alpha",
                "--from",
                "1.0.0",
                "--to",
                "1.0.0",
                "--repo",
                str(repo),
            ]
        )
        == 0
    )
    assert "no differences" in capsys.readouterr().out

    plan = SplitPlan(
        source="literature-review",
        results=("literature-search", "evidence-grading"),
        task_sets=("medical-qa-v3", "grading-qa-v2"),
        rollback_version="1.0.0",
    )
    plan_path = tmp_path / "split.json"
    plan_path.write_text(plan.model_dump_json(), encoding="utf-8")
    assert (
        main(
            [
                "split",
                "--plan",
                str(plan_path),
                "--result",
                "bad",
            ]
        )
        == 1
    )
    assert "expects NAME=VALUE" in capsys.readouterr().err

    split_dir = _write_skill(tmp_path / "split", "literature-search")
    assert (
        main(
            [
                "split",
                "--plan",
                str(plan_path),
                "--result",
                f"literature-search={split_dir}",
                "--result",
                f"literature-search={split_dir}",
            ]
        )
        == 1
    )
    assert "repeats" in capsys.readouterr().err

    assert (
        main(
            [
                "split",
                "--plan",
                str(plan_path),
                "--result",
                f"literature-search={split_dir}",
                "--result",
                f"evidence-grading={split_dir}",
                "--version",
                "literature-search=1.0.0",
                "--version",
                "evidence-grading=1.0.0",
                "--approve",
            ]
        )
        == 1
    )
    assert "--approve requires --reviewer" in capsys.readouterr().err


def test_list_json_empty_registry_returns_empty_array(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = tmp_path / "empty.db"
    monkeypatch.setenv("SKILL_LIFECYCLE_EVENTS", "off")

    assert main(["list", "--json", "--database", str(database)]) == 0
    assert json.loads(capsys.readouterr().out) == []


def test_analytics_cli_text_migration_quarantine_and_report_errors(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    database = tmp_path / "analysis.db"
    with AnalysisStore(database):
        pass
    assert main(["migrate", "--database", str(database), "--dry-run"]) == 0
    migration_text = capsys.readouterr().out
    assert "database:" in migration_text
    assert "dry-run: no schema changes written" in migration_text
    assert main(["report", "--database", str(database), "--dry-run"]) == 0
    assert "dry-run: no schema changes written" in capsys.readouterr().out

    input_dir = tmp_path / "dirty"
    input_dir.mkdir()
    (input_dir / "bad.jsonl").write_text("not json\n", encoding="utf-8")
    assert main(["ingest", str(input_dir), "--database", str(database)]) == 0
    capsys.readouterr()
    assert (
        main(["quarantine", "list", "--database", str(database)])
        == 0
    )
    quarantine_text = capsys.readouterr().out
    assert "matching_rows=1" in quarantine_text
    assert "bad.jsonl:1" in quarantine_text
    assert (
        main(
            [
                "quarantine",
                "list",
                "--database",
                str(database),
                "--limit",
                "-1",
            ]
        )
        == 1
    )
    assert "--limit must be non-negative" in capsys.readouterr().err

    assert main(["ingest", "--database", str(database)]) == 1
    assert "requires an input directory" in capsys.readouterr().err
    assert main(["ingest", "--dry-run", "--database", str(database)]) == 0
    assert "dry-run: no schema changes written" in capsys.readouterr().out

    missing = tmp_path / "missing.db"
    assert main(["report", "--database", str(missing)]) == 1
    assert "does not exist" in capsys.readouterr().err
    assert main(["report", "--database", str(database), "--bootstrap", "0"]) == 1
    assert "--bootstrap must be a positive integer" in capsys.readouterr().err
    assert (
        main(
            [
                "report",
                "--database",
                str(database),
                "--cost-threshold-pct",
                "-1",
            ]
        )
        == 1
    )
    assert "--cost-threshold-pct must be non-negative" in capsys.readouterr().err

    bad_feedback = tmp_path / "bad-feedback.json"
    bad_feedback.write_text("{", encoding="utf-8")
    assert (
        main(
            [
                "optimize",
                "alpha",
                "--kind",
                "skill",
                "--optimizer-command",
                "true",
                "--feedback",
                str(bad_feedback),
                "--repo",
                str(tmp_path / "repo"),
                "--database",
                str(tmp_path / "registry.db"),
            ]
        )
        == 1
    )
    assert "not valid JSON" in capsys.readouterr().err
    bad_feedback.write_text("[]", encoding="utf-8")
    assert (
        main(
            [
                "optimize",
                "alpha",
                "--kind",
                "skill",
                "--optimizer-command",
                "true",
                "--feedback",
                str(bad_feedback),
                "--repo",
                str(tmp_path / "repo"),
                "--database",
                str(tmp_path / "registry.db"),
            ]
        )
        == 1
    )
    assert "must contain a JSON object" in capsys.readouterr().err
