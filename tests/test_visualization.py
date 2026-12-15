"""Composite statistics dashboard generation."""

from __future__ import annotations

import json
import os
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from skill_lifecycle.cli import main
from skill_lifecycle.events import EventKind, EventLedger, hook_source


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
) -> None:
    assert (
        main(
            [
                "import",
                str(skill_dir),
                "--version",
                "0.1.0",
                "--repo",
                str(repo),
                "--database",
                str(database),
                "--approve",
                "--reviewer",
                "reviewer",
            ]
        )
        == 0
    )


def _last_json(capsys: pytest.CaptureFixture[str]) -> Any:
    return json.loads(capsys.readouterr().out)


def test_visualize_writes_composite_dashboard(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "skills"
    alpha = _write_skill(root, "alpha")
    repo = tmp_path / "repo"
    database = tmp_path / "registry.db"
    event_log = Path(os.environ["SKILL_LIFECYCLE_EVENTS"])
    _import_skill(alpha, repo=repo, database=database)
    capsys.readouterr()
    base = datetime(2026, 1, 10, tzinfo=UTC)
    ledger = EventLedger(event_log)
    ledger.append_event(
        EventKind.SKILL_READ,
        skill="alpha",
        device="dev-a",
        ts=base,
        data={},
    )
    ledger.append_event(
        EventKind.SKILL_READ,
        skill="alpha",
        device="dev-a",
        ts=base + timedelta(days=1),
        data={},
    )
    claude = tmp_path / "claude-skills"
    claude.mkdir()
    (claude / "alpha").symlink_to(root / "alpha", target_is_directory=True)
    monkeypatch.setenv(
        "SKILL_LIFECYCLE_AGENT_ROOTS",
        json.dumps({"claude": str(claude)}),
    )
    hook_target = Path(os.environ["SKILL_LIFECYCLE_HOOK_DST"])
    hook_target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(hook_source(), hook_target)
    output = tmp_path / "nested" / "dashboard.html"

    code = main(
        [
            "visualize",
            "--skills-root",
            str(root),
            "--database",
            str(database),
            "--repo",
            str(repo),
            "--event-log",
            str(event_log),
            "--output",
            str(output),
            "--json",
        ]
    )
    assert code == 0
    result = _last_json(capsys)
    assert result["output"] == str(output)
    assert result["status"] == "pass"
    assert result["managed"] == 1
    assert result["released"] == 1
    assert result["reads"] == 2
    assert result["devices"] == 1
    assert result["audit_errors"] == 0
    assert result["audit_warnings"] == 0

    html = output.read_text(encoding="utf-8")
    assert html.startswith("<!doctype html>")
    assert 'viewBox="0 0 1200 760"' in html
    assert html.count('class="panel"') == 6
    assert "Composite library overview" in html
    assert "Top skills by reads" in html
    assert "Read activity · 14 days" in html
    assert "Usage score &amp; search priority" in html
    assert "Agent roots" in html
    assert "Management state" in html
    assert "Discovery &amp; audit" in html
    assert "alpha" in html
    assert "<script" not in html
    assert "http://" not in html
    assert "https://" not in html


def test_visualize_writes_standalone_svg(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "skills"
    alpha = _write_skill(root, "alpha")
    repo = tmp_path / "repo"
    database = tmp_path / "registry.db"
    event_log = Path(os.environ["SKILL_LIFECYCLE_EVENTS"])
    _import_skill(alpha, repo=repo, database=database)
    capsys.readouterr()
    claude = tmp_path / "claude-skills"
    claude.mkdir()
    (claude / "alpha").symlink_to(root / "alpha", target_is_directory=True)
    monkeypatch.setenv(
        "SKILL_LIFECYCLE_AGENT_ROOTS",
        json.dumps({"claude": str(claude)}),
    )
    hook_target = Path(os.environ["SKILL_LIFECYCLE_HOOK_DST"])
    hook_target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(hook_source(), hook_target)
    output = tmp_path / "dashboard.svg"

    code = main(
        [
            "visualize",
            "--skills-root",
            str(root),
            "--database",
            str(database),
            "--repo",
            str(repo),
            "--event-log",
            str(event_log),
            "--output",
            str(output),
            "--format",
            "svg",
            "--json",
        ]
    )
    assert code == 0
    result = _last_json(capsys)
    assert result["output"] == str(output)
    assert output.is_file()
    svg = output.read_text(encoding="utf-8")
    assert svg.startswith("<svg ")
    assert 'xmlns="http://www.w3.org/2000/svg"' in svg
    assert 'viewBox="0 0 1200 760"' in svg
    assert svg.count('class="panel"') == 6
    assert "<style>" in svg
    assert "Top skills by reads" in svg
    assert "Discovery &amp; audit" in svg
    assert "<script" not in svg
    assert "<!doctype html>" not in svg


def test_visualize_text_summary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "skills"
    alpha = _write_skill(root, "alpha")
    repo = tmp_path / "repo"
    database = tmp_path / "registry.db"
    event_log = Path(os.environ["SKILL_LIFECYCLE_EVENTS"])
    _import_skill(alpha, repo=repo, database=database)
    capsys.readouterr()
    claude = tmp_path / "claude-skills"
    claude.mkdir()
    (claude / "alpha").symlink_to(root / "alpha", target_is_directory=True)
    monkeypatch.setenv(
        "SKILL_LIFECYCLE_AGENT_ROOTS",
        json.dumps({"claude": str(claude)}),
    )
    hook_target = Path(os.environ["SKILL_LIFECYCLE_HOOK_DST"])
    hook_target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(hook_source(), hook_target)
    output = tmp_path / "dashboard.html"

    code = main(
        [
            "dashboard",
            "--skills-root",
            str(root),
            "--database",
            str(database),
            "--repo",
            str(repo),
            "--event-log",
            str(event_log),
            "--output",
            str(output),
        ]
    )
    assert code == 0
    out = capsys.readouterr().out
    assert f"dashboard: {output}" in out
    assert "status=pass" in out
    assert output.is_file()
    assert "No read activity recorded." in output.read_text(encoding="utf-8")
