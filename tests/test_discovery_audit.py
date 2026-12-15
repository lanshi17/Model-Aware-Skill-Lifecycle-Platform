"""Automatic discovery and skill-library auditing."""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from typing import Any

import pytest

from skill_lifecycle.cli import main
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


def _last_json(capsys: pytest.CaptureFixture[str]) -> Any:
    return json.loads(capsys.readouterr().out)


def _find_skill(
    payload: dict[str, Any],
    name: str,
    location: str,
) -> dict[str, Any]:
    skills = payload["skills"]
    assert isinstance(skills, list)
    skill = next(
        item
        for item in skills
        if item["name"] == name and item["location"] == location
    )
    assert isinstance(skill, dict)
    return skill


def _install_hook() -> Path:
    target = Path(os.environ["SKILL_LIFECYCLE_HOOK_DST"])
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(hook_source(), target)
    return target


def test_discover_reports_managed_linked_unmanaged_and_duplicates(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "skills"
    alpha = _write_skill(root, "alpha")
    beta = _write_skill(root, "beta")
    _write_invalid_skill(root, "broken")
    repo = tmp_path / "repo"
    database = tmp_path / "registry.db"
    _import_skill(alpha, repo=repo, database=database, approve=True)
    _import_skill(beta, repo=repo, database=database, approve=False)
    capsys.readouterr()

    claude = tmp_path / "claude-skills"
    codex = tmp_path / "codex-skills"
    claude.mkdir()
    codex.mkdir()
    (claude / "alpha").symlink_to(root / "alpha", target_is_directory=True)
    (claude / "ghost").symlink_to(root / "ghost", target_is_directory=True)
    _write_skill(claude, "extra")
    _write_skill(codex, "extra")
    monkeypatch.setenv(
        "SKILL_LIFECYCLE_AGENT_ROOTS",
        json.dumps({"claude": str(claude), "codex": str(codex)}),
    )

    assert (
        main(
            [
                "discover",
                "--skills-root",
                str(root),
                "--database",
                str(database),
                "--json",
            ]
        )
        == 0
    )
    payload = _last_json(capsys)
    alpha_managed = _find_skill(payload, "alpha", "central")
    assert alpha_managed["kind"] == "managed"
    assert alpha_managed["management"] == "released"
    assert alpha_managed["released_version"] == "0.1.0"
    beta_managed = _find_skill(payload, "beta", "central")
    assert beta_managed["management"] == "pending"
    assert beta_managed["pending_versions"] == ["0.1.0"]
    assert _find_skill(payload, "broken", "central")["valid"] is False
    linked = _find_skill(payload, "alpha", "claude")
    assert linked["kind"] == "linked"
    assert linked["valid"] is True
    assert _find_skill(payload, "extra", "claude")["kind"] == "unmanaged"
    assert _find_skill(payload, "extra", "codex")["kind"] == "unmanaged"
    assert _find_skill(payload, "ghost", "claude")["kind"] == "broken_link"
    assert "extra" in payload["duplicate_names"]
    assert payload["counts"]["managed"] == 3
    assert payload["counts"]["linked"] == 1
    assert payload["counts"]["unmanaged"] == 2
    assert payload["counts"]["broken_link"] == 1


def test_audit_clean_library_passes_strict(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "skills"
    alpha = _write_skill(root, "alpha")
    repo = tmp_path / "repo"
    database = tmp_path / "registry.db"
    event_log = Path(os.environ["SKILL_LIFECYCLE_EVENTS"])
    _import_skill(alpha, repo=repo, database=database, approve=True)
    capsys.readouterr()
    claude = tmp_path / "claude-skills"
    claude.mkdir()
    (claude / "alpha").symlink_to(root / "alpha", target_is_directory=True)
    monkeypatch.setenv(
        "SKILL_LIFECYCLE_AGENT_ROOTS",
        json.dumps({"claude": str(claude)}),
    )
    _install_hook()

    code = main(
        [
            "audit",
            "--skills-root",
            str(root),
            "--database",
            str(database),
            "--repo",
            str(repo),
            "--event-log",
            str(event_log),
            "--strict",
            "--json",
        ]
    )
    assert code == 0
    payload = _last_json(capsys)
    assert payload["status"] == "pass"
    assert payload["errors"] == 0
    assert payload["warnings"] == 0
    assert payload["findings"] == []
    assert payload["managed"] == 1
    assert payload["discovered"] == 2


def test_audit_reports_drift_links_unmanaged_and_ledger_issues(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "skills"
    alpha = _write_skill(root, "alpha")
    _write_skill(root, "orphan")
    repo = tmp_path / "repo"
    database = tmp_path / "registry.db"
    event_log = tmp_path / "bad-events.jsonl"
    _import_skill(alpha, repo=repo, database=database, approve=True)
    capsys.readouterr()
    (alpha / "SKILL.md").write_text(
        (alpha / "SKILL.md").read_text(encoding="utf-8") + "\nChanged.\n",
        encoding="utf-8",
    )
    claude = tmp_path / "claude-skills"
    claude.mkdir()
    (claude / "ghost").symlink_to(root / "ghost", target_is_directory=True)
    _write_skill(claude, "extra")
    monkeypatch.setenv(
        "SKILL_LIFECYCLE_AGENT_ROOTS",
        json.dumps({"claude": str(claude)}),
    )
    hook_target = Path(os.environ["SKILL_LIFECYCLE_HOOK_DST"])
    hook_target.unlink(missing_ok=True)
    (root / ".skill-usage.jsonl").write_text("{}\n", encoding="utf-8")
    event_log.write_text("not json\n", encoding="utf-8")

    code = main(
        [
            "audit",
            "--skills-root",
            str(root),
            "--database",
            str(database),
            "--repo",
            str(repo),
            "--event-log",
            str(event_log),
            "--strict",
            "--json",
        ]
    )
    assert code == 1
    payload = _last_json(capsys)
    assert payload["status"] == "fail"
    codes = {finding["code"] for finding in payload["findings"]}
    assert {
        "content_drift",
        "unregistered_skill",
        "agent_missing_links",
        "agent_stale_links",
        "unmanaged_skill",
        "hook_missing",
        "event_ledger_malformed",
        "legacy_artifact",
    } <= codes
    assert payload["errors"] >= 2
    assert payload["warnings"] >= 4
