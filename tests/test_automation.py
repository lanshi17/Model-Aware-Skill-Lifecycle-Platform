"""Event-driven SkillRegistry automation, materialization, and watcher tests."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from skill_registry.automation import (
    AutomationEngine,
    AutomationError,
    AutomationPolicy,
    AutomationReport,
    _run_candidate_evaluator,
    materialize_skill_release,
    run_watch_loop,
)
from skill_registry.cli import main
from skill_registry.domain.revision import (
    ApprovalDecision,
    AssetKind,
    ValidationOutcome,
)
from skill_registry.events import resolve_event_log
from skill_registry.optimization import (
    OptimizationProposal,
    OptimizerRequest,
)
from skill_registry.service import SkillService
from skill_registry.storage.git import GitContentStore
from skill_registry.storage.sqlite import SqliteMetadataRegistry
from skill_registry.timers import (
    AutomationServiceError,
    install_automation_service,
    render_automation_service,
)
from skill_registry.watcher import InotifyWatcher, WatcherError
from skill_registry.workflow_service import WorkflowService

_SKILL = "alpha-skill"
_NOW = datetime(2026, 1, 1, tzinfo=UTC)


def _write_skill(
    root: Path,
    name: str = _SKILL,
    body: str = "Use the protocol.",
    *,
    extra: tuple[str, str] | None = None,
) -> Path:
    directory = root / name
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "SKILL.md").write_text(
        "---\n"
        f"name: {name}\n"
        f"description: {name} sample skill.\n"
        "---\n"
        "# Instructions\n"
        "\n"
        f"{body}\n",
        encoding="utf-8",
    )
    if extra is not None:
        extra_path = directory / extra[0]
        extra_path.parent.mkdir(parents=True, exist_ok=True)
        extra_path.write_text(extra[1], encoding="utf-8")
    return directory


def _write_workflow(path: Path, name: str = "review-flow") -> Path:
    path.write_text(
        json.dumps(
            {
                "name": name,
                "description": "Grade evidence.",
                "steps": [{"step_id": "grade", "prompt": "Grade evidence."}],
            }
        ),
        encoding="utf-8",
    )
    return path


def _approval(kind: AssetKind, name: str, version: str) -> ApprovalDecision:
    return ApprovalDecision(
        asset_kind=kind,
        asset_name=name,
        version=version,
        replay=ValidationOutcome.PASSED,
        approval=ValidationOutcome.PASSED,
        reviewer="reviewer",
        decided_at=_NOW,
    )


def _setup_agent_roots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, Path]:
    claude = tmp_path / "claude-skills"
    codex = tmp_path / "codex-skills"
    claude.mkdir()
    codex.mkdir()
    monkeypatch.setenv(
        "SKILL_REGISTRY_AGENT_ROOTS",
        json.dumps({"claude": str(claude), "codex": str(codex)}),
    )
    return claude, codex


def _setup_ledger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Path:
    ledger = tmp_path / "events.jsonl"
    monkeypatch.setenv("SKILL_REGISTRY_EVENTS", str(ledger))
    return ledger


def _seed_released(
    tmp_path: Path,
    root: Path,
    *,
    name: str = _SKILL,
    body: str = "Use the protocol.",
) -> tuple[GitContentStore, SqliteMetadataRegistry, Path, Path]:
    repo = tmp_path / "repo"
    database = tmp_path / "registry.db"
    store = GitContentStore(repo)
    store.init()
    registry = SqliteMetadataRegistry(database)
    _write_skill(root, name=name, body=body)
    files = {
        f"skills/{name}/SKILL.md": (root / name / "SKILL.md").read_text(
            encoding="utf-8"
        )
    }
    SkillService(store, registry).import_skill(
        files,
        version="0.1.0",
        approval=_approval(AssetKind.SKILL, name, "0.1.0"),
    )
    return store, registry, repo, database


def _engine(
    root: Path,
    repo: Path,
    database: Path,
    **policy: Any,
) -> AutomationEngine:
    return AutomationEngine(
        root, repo, database, AutomationPolicy(**policy)
    )


def _events(ledger_path: Path) -> list[dict[str, Any]]:
    if not ledger_path.exists():
        return []
    return [
        json.loads(line)
        for line in ledger_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _script(tmp_path: Path, name: str, source: str) -> tuple[str, ...]:
    path = tmp_path / name
    path.write_text(source, encoding="utf-8")
    return (sys.executable, str(path))


class _FakeOptimizer:
    optimizer_id = "fake-optimizer"

    def __init__(self, version: str) -> None:
        self.version = version
        self.requests: list[OptimizerRequest] = []

    def propose(self, request: OptimizerRequest) -> OptimizationProposal:
        self.requests.append(request)
        files = dict(request.base_files)
        path = f"skills/{request.asset_name}/SKILL.md"
        files[path] = files[path].replace("Use the protocol.", "Optimized rules.")
        return OptimizationProposal(
            asset_kind=request.asset_kind,
            asset_name=request.asset_name,
            base_version=request.base_version,
            proposed_version=self.version,
            files=files,
            rationale="Automated optimizer proposal.",
            optimizer_id=self.optimizer_id,
        )


def test_materialize_release_updates_and_removes_extra_files(
    tmp_path: Path,
) -> None:
    root = tmp_path / "skills"
    store, registry, _repo, _database = _seed_released(tmp_path, root)
    try:
        target = root / _SKILL
        (target / "SKILL.md").write_text("old", encoding="utf-8")
        extra = target / "extra.txt"
        extra.write_text("remove me", encoding="utf-8")
        record = registry.get_skill(_SKILL)
        assert record is not None
        assert materialize_skill_release(store, record, root) is True
        assert "Use the protocol." in (target / "SKILL.md").read_text(
            encoding="utf-8"
        )
        assert not extra.exists()
        assert materialize_skill_release(store, record, root) is False
        (target / "nested").mkdir()
        (target / "nested" / "stale.bin").write_bytes(b"stale")
        assert materialize_skill_release(store, record, root) is True
        assert not (target / "nested").exists()

        retired = record.model_copy(
            update={
                "status": "retired",
                "retired_at": _NOW,
                "updated_at": _NOW,
            }
        )
        assert materialize_skill_release(store, retired, root) is False
        no_release = record.model_copy(
            update={
                "release": record.release.model_copy(
                    update={"current": None, "history": ()}
                )
            }
        )
        with pytest.raises(AutomationError, match="no released revision"):
            materialize_skill_release(store, no_release, root)
        file_root = tmp_path / "file-root"
        file_root.mkdir()
        (file_root / _SKILL).write_text("file", encoding="utf-8")
        with pytest.raises(AutomationError, match="not a directory"):
            materialize_skill_release(store, record, file_root)
        link_root = tmp_path / "link-root"
        link_root.mkdir()
        (link_root / _SKILL).symlink_to(target, target_is_directory=True)
        with pytest.raises(AutomationError, match="symlink"):
            materialize_skill_release(store, record, link_root)
    finally:
        registry.close()


def test_automation_cycle_adds_approves_links_and_is_idempotent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "skills"
    root.mkdir()
    claude, codex = _setup_agent_roots(tmp_path, monkeypatch)
    ledger = _setup_ledger(tmp_path, monkeypatch)
    _write_skill(root)
    engine = _engine(root, tmp_path / "repo", tmp_path / "registry.db")
    report = engine.run_cycle()
    assert report.scanned == 1
    assert report.valid == 1
    assert report.invalid == 0
    assert len(report.staged) == 1
    assert report.approved == (f"{_SKILL}@0.1.0",)
    assert report.retired == ()
    assert report.materialized == ()
    assert report.errors == ()
    assert report.agents is not None
    assert (claude / _SKILL).is_symlink()
    assert (codex / _SKILL).is_symlink()
    assert (claude / _SKILL).resolve() == (root / _SKILL).resolve()
    types = [event["event"] for event in _events(ledger)]
    assert "skill.added" in types
    assert "skill.imported" in types
    assert "candidate.promoted" in types

    second = engine.run_cycle()
    assert second.staged == ()
    assert second.approved == ()
    assert second.materialized == ()
    assert second.errors == ()

    _write_skill(root, body="Use the updated protocol.")
    third = engine.run_cycle()
    assert [item.version for item in third.staged] == ["0.1.1"]
    assert third.approved == (f"{_SKILL}@0.1.1",)
    assert third.errors == ()
    with SqliteMetadataRegistry(tmp_path / "registry.db") as registry:
        record = registry.get_skill(_SKILL)
        assert record is not None
        assert record.release.current is not None
        assert record.release.current.version == "0.1.1"


def test_automation_cycle_dry_run_and_no_auto_options(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "skills"
    root.mkdir()
    _setup_ledger(tmp_path, monkeypatch)
    _write_skill(root)
    repo = tmp_path / "repo"
    database = tmp_path / "registry.db"
    dry = _engine(root, repo, database, sync_agents=False).run_cycle(
        dry_run=True
    )
    assert dry.dry_run is True
    assert dry.staged == ()
    assert dry.approved == ()
    assert dry.agents is None
    assert not database.exists()

    no_approve = _engine(
        root,
        repo,
        database,
        auto_approve=False,
        auto_retire=False,
        materialize=False,
        sync_agents=False,
    )
    report = no_approve.run_cycle()
    assert len(report.staged) == 1
    assert report.approved == ()
    assert report.materialized == ()
    assert report.agents is None
    assert report.errors == ()
    with SqliteMetadataRegistry(database) as registry:
        record = registry.get_skill(_SKILL)
        assert record is not None
        assert record.release.current is None
        assert len(record.candidates) == 1


def test_automation_skips_invalid_materialization_and_retires_removed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "skills"
    root.mkdir()
    claude, _codex = _setup_agent_roots(tmp_path, monkeypatch)
    ledger = _setup_ledger(tmp_path, monkeypatch)
    _write_skill(root)
    engine = _engine(root, tmp_path / "repo", tmp_path / "registry.db")
    assert engine.run_cycle().errors == ()
    skill_file = root / _SKILL / "SKILL.md"
    skill_file.write_text("---\nname: [broken\n---\n", encoding="utf-8")
    invalid = engine.run_cycle()
    assert invalid.errors == ()
    assert invalid.valid == 0
    assert invalid.invalid == 1
    assert str(skill_file.read_text(encoding="utf-8")).startswith("---\nname: [broken")
    assert any(
        event["event"] == "skill.invalid" for event in _events(ledger)
    )
    assert (claude / _SKILL).is_symlink()

    # Restore a valid file, then remove the skill directory to test auto-retire.
    _write_skill(root)
    assert engine.run_cycle().errors == ()
    removed_dir = root / _SKILL
    for child in sorted(removed_dir.rglob("*"), reverse=True):
        if child.is_file() or child.is_symlink():
            child.unlink()
        else:
            child.rmdir()
    removed_dir.rmdir()
    removed = engine.run_cycle()
    assert removed.retired == (_SKILL,)
    assert removed.errors == ()
    assert not (root / _SKILL).exists()
    assert not (claude / _SKILL).exists()
    with SqliteMetadataRegistry(tmp_path / "registry.db") as registry:
        record = registry.get_skill(_SKILL)
        assert record is not None
        assert record.status.value == "retired"
    assert any(event["event"] == "skill.retired" for event in _events(ledger))


def test_automation_approves_workflow_and_materializes_optimizer_release(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "skills"
    root.mkdir()
    _setup_ledger(tmp_path, monkeypatch)
    repo = tmp_path / "repo"
    database = tmp_path / "registry.db"
    _write_skill(root)
    engine = _engine(root, repo, database, sync_agents=False)
    initial = engine.run_cycle()
    assert initial.errors == ()
    assert initial.approved == (f"{_SKILL}@0.1.0",)

    store = GitContentStore(repo)
    store.init()
    registry = SqliteMetadataRegistry(database)
    workflow_file = _write_workflow(tmp_path / "workflow.json")
    WorkflowService(store, registry).import_workflow(
        {"workflows/review-flow/workflow.json": workflow_file.read_text(
            encoding="utf-8"
        )},
        version="0.1.0",
    )
    from skill_registry.optimization import OptimizationService

    optimization = OptimizationService(store, registry)
    optimizer = _FakeOptimizer("0.1.1")
    outcome = optimization.optimize_skill(_SKILL, optimizer)
    assert outcome.import_result.candidate.version == "0.1.1"
    registry.close()

    report = engine.run_cycle()
    assert f"{_SKILL}@0.1.1" in report.approved
    assert "review-flow@0.1.0" in report.approved
    assert _SKILL in report.materialized
    assert "Optimized rules." in (root / _SKILL / "SKILL.md").read_text(
        encoding="utf-8"
    )
    assert report.errors == ()
    with SqliteMetadataRegistry(database) as check:
        record = check.get_skill(_SKILL)
        assert record is not None
        assert record.release.current is not None
        assert record.release.current.version == "0.1.1"
        workflow_record = check.get_workflow("review-flow")
        assert workflow_record is not None
        assert workflow_record.release.current is not None
        assert workflow_record.release.current.version == "0.1.0"
    ledger = resolve_event_log(None, skills_root=root)
    assert ledger is not None
    assert any(
        event["event"] == "skill.changed"
        and event.get("detail", "").startswith("materialized")
        for event in _events(ledger)
    )
    # Materialization updates ledger state so the next cycle does not restage it.
    follow_up = engine.run_cycle()
    assert follow_up.staged == ()
    assert follow_up.approved == ()
    assert follow_up.errors == ()


def test_automation_reports_materialize_and_agent_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "skills"
    root.mkdir()
    _setup_ledger(tmp_path, monkeypatch)
    repo = tmp_path / "repo"
    database = tmp_path / "registry.db"
    store, registry, _repo, _database = _seed_released(
        tmp_path, root, name="target-file"
    )
    # Replace the central directory with a regular file to trigger materialize error.
    target = root / "target-file"
    for child in sorted(target.rglob("*"), reverse=True):
        if child.is_file() or child.is_symlink():
            child.unlink()
        else:
            child.rmdir()
    target.rmdir()
    target.write_text("not a directory", encoding="utf-8")
    registry.close()
    monkeypatch.setenv("SKILL_REGISTRY_AGENT_ROOTS", "{not-json")
    report = _engine(root, repo, database).run_cycle()
    assert any("materialize target-file" in error for error in report.errors)
    assert any("agents sync" in error for error in report.errors)
    assert report.agents is None
    assert store is not None


def test_automation_candidate_evaluator_approves_and_rejects(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "skills"
    root.mkdir()
    _setup_ledger(tmp_path, monkeypatch)
    _write_skill(root)
    evaluator = _script(
        tmp_path,
        "approve.py",
        "import json, sys\n"
        "request = json.load(sys.stdin)\n"
        "assert request['asset_kind'] == 'skill'\n"
        "assert request['asset_name'] == 'alpha-skill'\n"
        "assert request['candidate_version'] == '0.1.0'\n"
        "assert request['base_version'] is None\n"
        "assert request['base_files'] == {}\n"
        "assert 'skills/alpha-skill/SKILL.md' in request['candidate_files']\n"
        "assert request['metadata'] == {'reviewer': 'auto'}\n"
        "print(json.dumps({'approved': True, 'reason': 'replay passed'}))\n",
    )
    repo = tmp_path / "repo"
    database = tmp_path / "registry.db"
    accepted = _engine(
        root,
        repo,
        database,
        reviewer="auto",
        sync_agents=False,
        evaluator_command=evaluator,
    ).run_cycle()
    assert accepted.errors == ()
    assert accepted.approved == (f"{_SKILL}@0.1.0",)
    assert accepted.rejected == ()

    root2 = tmp_path / "skills2"
    root2.mkdir()
    monkeypatch.setenv(
        "SKILL_REGISTRY_EVENTS", str(tmp_path / "events2.jsonl")
    )
    _write_skill(root2)
    rejecting = _script(
        tmp_path,
        "reject.py",
        "import json\n"
        "print(json.dumps({'approved': False, 'reason': 'quality below gate'}))\n",
    )
    rejected_engine = _engine(
        root2,
        tmp_path / "repo2",
        tmp_path / "registry2.db",
        reviewer="auto",
        sync_agents=False,
        evaluator_command=rejecting,
    )
    rejected = rejected_engine.run_cycle()
    assert rejected.errors == ()
    assert rejected.approved == ()
    assert rejected.rejected == (f"{_SKILL}@0.1.0",)
    with SqliteMetadataRegistry(tmp_path / "registry2.db") as registry:
        record = registry.get_skill(_SKILL)
        assert record is not None
        assert record.release.current is None
        assert [item.version for item in record.release.rejections] == [
            "0.1.0"
        ]
    again = rejected_engine.run_cycle()
    assert again.rejected == ()
    assert again.errors == ()


def test_candidate_evaluator_error_paths(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    request: dict[str, Any] = {"asset_name": "alpha-skill"}
    approved, reason = _run_candidate_evaluator(
        _script(
            tmp_path,
            "ok.py",
            "import json\nprint(json.dumps({'approved': True}))\n",
        ),
        request,
        timeout_seconds=5,
    )
    assert approved is True
    assert reason == ""
    for source, match in (
        ("import sys\nsys.exit(3)\n", "exited 3"),
        ("print(' ')\n", "printed nothing"),
        ("print('not json')\n", "not JSON"),
        ("print('[]')\n", "JSON object"),
        ("import json\nprint(json.dumps({'approved': 'yes'}))\n", "boolean"),
        (
            "import json\nprint(json.dumps({'approved': True, 'reason': 1}))\n",
            "reason",
        ),
    ):
        command = _script(tmp_path, f"{abs(hash(source))}.py", source)
        with pytest.raises(AutomationError, match=match):
            _run_candidate_evaluator(
                command, request, timeout_seconds=5
            )
    with pytest.raises(AutomationError, match="was not found"):
        _run_candidate_evaluator(
            ("definitely-not-a-command",), request, timeout_seconds=5
        )
    sleeping = _script(
        tmp_path, "sleep.py", "import time\ntime.sleep(2)\n"
    )
    with pytest.raises(AutomationError, match="exceeded"):
        _run_candidate_evaluator(
            sleeping, request, timeout_seconds=0.01
        )
    with pytest.raises(AutomationError, match="positive"):
        _run_candidate_evaluator(
            ("echo",), request, timeout_seconds=0
        )
    original_run = subprocess.run

    def raise_os(*args: object, **kwargs: object) -> object:
        raise OSError("exec failed")

    monkeypatch.setattr("subprocess.run", raise_os)
    with pytest.raises(AutomationError, match="exec failed"):
        _run_candidate_evaluator(("echo",), request, timeout_seconds=5)
    monkeypatch.setattr("subprocess.run", original_run)


def test_run_watch_loop_initial_and_filesystem_event(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "skills"
    root.mkdir()
    _setup_ledger(tmp_path, monkeypatch)
    engine = _engine(
        root,
        tmp_path / "repo",
        tmp_path / "registry.db",
        sync_agents=False,
    )
    reports: list[AutomationReport] = []

    def create_later() -> None:
        time.sleep(0.35)
        _write_skill(root)

    thread = threading.Thread(target=create_later)
    thread.start()
    try:
        run_watch_loop(
            engine,
            debounce_seconds=0.05,
            max_cycles=2,
            on_report=reports.append,
        )
    finally:
        thread.join(timeout=2)
    assert len(reports) == 2
    assert reports[0].scanned == 0
    assert len(reports[1].staged) == 1
    assert reports[1].approved == (f"{_SKILL}@0.1.0",)
    assert reports[1].errors == ()

    with pytest.raises(AutomationError, match="debounce"):
        run_watch_loop(engine, debounce_seconds=-1)
    with pytest.raises(AutomationError, match="max_cycles"):
        run_watch_loop(engine, max_cycles=0)


def test_inotify_watcher_recursive_events_and_errors(tmp_path: Path) -> None:
    root = tmp_path / "watched"
    root.mkdir()
    (root / ".git").mkdir()
    (root / ".archive").mkdir()
    with InotifyWatcher(root) as watcher:
        assert watcher.root == root.resolve()
        assert watcher.watch_count == 1
        nested = root / "nested"
        nested.mkdir()
        assert watcher.wait(timeout=2.0)
        target = nested / "file.txt"
        target.write_text("content", encoding="utf-8")
        events = watcher.wait(timeout=2.0)
        assert any(path.name in {"file.txt", "nested"} for path in events)
        target.unlink()
        nested.rmdir()
        assert watcher.wait(timeout=2.0)
    with pytest.raises(WatcherError, match="does not exist"):
        InotifyWatcher(tmp_path / "missing")
    with pytest.raises(WatcherError, match="closed"):
        watcher.wait()


def test_automation_cli_run_watch_and_install_service(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "skills"
    root.mkdir()
    _write_skill(root)
    _setup_agent_roots(tmp_path, monkeypatch)
    _setup_ledger(tmp_path, monkeypatch)
    repo = tmp_path / "repo"
    database = tmp_path / "registry.db"
    base = [
        "--skills-root",
        str(root),
        "--repo",
        str(repo),
        "--database",
        str(database),
        "--reviewer",
        "auto",
    ]
    assert main(["automation", "run", *base, "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["approved"] == [f"{_SKILL}@0.1.0"]
    assert payload["agents"]["dry_run"] is False

    assert main(["automation", "run", *base]) == 0
    assert "scanned=1" in capsys.readouterr().out

    # dry-run and no-auto flags
    root2 = tmp_path / "skills2"
    root2.mkdir()
    _write_skill(root2)
    assert (
        main(
            [
                "automation",
                "run",
                "--skills-root",
                str(root2),
                "--repo",
                str(tmp_path / "repo2"),
                "--database",
                str(tmp_path / "registry2.db"),
                "--dry-run",
                "--no-auto-approve",
                "--no-sync-agents",
                "--no-materialize",
                "--no-auto-retire",
                "--candidate-evaluator-command",
                "/bin/true",
                "--json",
            ]
        )
        == 0
    )
    dry = json.loads(capsys.readouterr().out)
    assert dry["dry_run"] is True
    assert dry["staged"] == []

    assert (
        main(
            [
                "automation",
                "watch",
                *base,
                "--max-cycles",
                "1",
                "--debounce",
                "0.01",
                "--json",
            ]
        )
        == 0
    )
    watched = json.loads(capsys.readouterr().out)
    assert watched["scanned"] == 1

    unit_dir = tmp_path / "units"
    assert (
        main(
            [
                "automation",
                "install-service",
                "--skills-root",
                str(root),
                "--repo",
                str(repo),
                "--database",
                str(database),
                "--reviewer",
                "auto",
                "--executable",
                "/usr/bin/skill-registry",
                "--candidate-evaluator-command",
                "python evaluator.py --strict",
                "--evaluator-timeout",
                "30",
                "--unit-dir",
                str(unit_dir),
                "--no-enable",
                "--json",
            ]
        )
        == 0
    )
    service_payload = json.loads(capsys.readouterr().out)
    assert service_payload["enabled"] is False
    text = Path(service_payload["service"]).read_text(encoding="utf-8")
    assert "automation watch --json" in text
    assert "--reviewer auto" in text
    assert "--candidate-evaluator-command" in text
    assert "--evaluator-timeout 30" in text


def test_install_automation_service_enable_and_failures(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    text = render_automation_service(
        "/usr/bin/skill-registry",
        skills_root=tmp_path / "skills",
        repo=tmp_path / "repo",
        database=tmp_path / "db",
        reviewer="auto",
    )
    assert "Restart=on-failure" in text
    assert "skill-registry automation watch" in text
    assert "WantedBy=default.target" in text

    report = install_automation_service(
        skills_root=tmp_path / "skills",
        repo=tmp_path / "repo",
        database=tmp_path / "db",
        reviewer="auto",
        executable="/usr/bin/skill-registry",
        unit_dir=tmp_path / "units",
        enable=False,
    )
    assert report.enabled is False
    assert Path(report.service).is_file()

    monkeypatch.setattr(
        "skill_registry.timers.shutil.which", lambda name: "/bin/systemctl"
    )
    monkeypatch.setattr(
        "skill_registry.timers.subprocess.run",
        lambda cmd, **kwargs: subprocess.CompletedProcess(cmd, 0, "", ""),
    )
    enabled = install_automation_service(
        skills_root=tmp_path / "skills",
        repo=tmp_path / "repo",
        database=tmp_path / "db",
        executable="/usr/bin/skill-registry",
        unit_dir=tmp_path / "units",
    )
    assert enabled.enabled is True

    monkeypatch.setattr("skill_registry.timers.shutil.which", lambda name: None)
    no_systemctl = install_automation_service(
        skills_root=tmp_path / "skills",
        repo=tmp_path / "repo",
        database=tmp_path / "db",
        executable="/usr/bin/skill-registry",
        unit_dir=tmp_path / "units",
    )
    assert no_systemctl.enabled is False
    assert no_systemctl.notes

    def fail_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 1, "", "denied")

    monkeypatch.setattr(
        "skill_registry.timers.shutil.which", lambda name: "/bin/systemctl"
    )
    monkeypatch.setattr("skill_registry.timers.subprocess.run", fail_run)
    failed = install_automation_service(
        skills_root=tmp_path / "skills",
        repo=tmp_path / "repo",
        database=tmp_path / "db",
        executable="/usr/bin/skill-registry",
        unit_dir=tmp_path / "units",
    )
    assert failed.enabled is False
    assert "denied" in failed.notes[0]

    def raise_os(*args: object, **kwargs: object) -> None:
        raise OSError("boom")

    monkeypatch.setattr("skill_registry.timers.subprocess.run", raise_os)
    os_failed = install_automation_service(
        skills_root=tmp_path / "skills",
        repo=tmp_path / "repo",
        database=tmp_path / "db",
        executable="/usr/bin/skill-registry",
        unit_dir=tmp_path / "units",
    )
    assert os_failed.enabled is False
    assert "boom" in os_failed.notes[0]

    file_unit_dir = tmp_path / "not-a-dir"
    file_unit_dir.write_text("file", encoding="utf-8")
    with pytest.raises(AutomationServiceError, match="could not write"):
        install_automation_service(
            skills_root=tmp_path / "skills",
            repo=tmp_path / "repo",
            database=tmp_path / "db",
            executable="/usr/bin/skill-registry",
            unit_dir=file_unit_dir,
            enable=False,
        )
