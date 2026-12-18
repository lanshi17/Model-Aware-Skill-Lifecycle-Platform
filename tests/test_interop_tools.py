"""Unit tests for the protocol-agnostic interop tool surface."""

from __future__ import annotations

import json
import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError

from skill_registry.cli import main
from skill_registry.events import EventKind, EventLedger
from skill_registry.interop.limits import FileBoundaryError, read_utf8_bounded
from skill_registry.interop.tools import (
    SkillEventsListInput,
    SkillOptimizeInput,
    SkillProposeCandidateInput,
    SkillReadInput,
    SkillReadOutput,
    SkillSearchInput,
    SkillSearchOutput,
    ToolContext,
    ToolError,
    ToolSurface,
    build_surface,
    skill_events_list,
    skill_optimize,
    skill_read,
    skill_search,
)
from skill_registry.storage.experiments import SqliteExperimentStore

_REPO = "repo"
_DB = "registry.db"


def _write_skill(
    root: Path,
    name: str,
    *,
    body: str = "# Instructions\n\nUse alpha carefully.\n",
) -> Path:
    skill = root / name
    skill.mkdir(parents=True, exist_ok=True)
    (skill / "SKILL.md").write_text(
        "---\n"
        f"name: {name}\n"
        f"description: {name} sample skill.\n"
        "---\n"
        f"{body}",
        encoding="utf-8",
    )
    return skill


def _bundle_files(name: str, body: str = "# Body\n") -> dict[str, str]:
    return {
        f"skills/{name}/SKILL.md": (
            "---\n"
            f"name: {name}\n"
            f"description: {name} proposed skill.\n"
            "---\n"
            f"{body}"
        )
    }


def _seed_skill(
    tmp_path: Path,
    name: str = "alpha",
    *,
    approve: bool = True,
    version: str = "1.0.0",
) -> ToolContext:
    root = tmp_path / "skills"
    skill = _write_skill(root, name)
    args = [
        "import",
        str(skill),
        "--version",
        version,
        "--repo",
        str(tmp_path / _REPO),
        "--database",
        str(tmp_path / _DB),
    ]
    if approve:
        args += ["--approve", "--reviewer", "tester"]
    assert main(args) == 0
    return ToolContext(
        skills_root=root,
        repo=tmp_path / _REPO,
        database=tmp_path / _DB,
        experiments_db=tmp_path / "experiments.db",
        event_log=tmp_path / "events.jsonl",
    )


def _write_workflow(path: Path, name: str = "review-pipeline") -> Path:
    path.write_text(
        json.dumps(
            {
                "name": name,
                "steps": [{"step_id": "grade", "prompt": "Grade evidence."}],
            }
        ),
        encoding="utf-8",
    )
    return path


def _write_script(tmp_path: Path, name: str, source: str) -> tuple[str, ...]:
    path = tmp_path / name
    path.write_text(source, encoding="utf-8")
    return (sys.executable, str(path))


def _optimizer_source(
    succeed: bool = True, *, proposed_version: str = "1.1.0"
) -> str:
    if not succeed:
        return "import sys\nsys.stderr.write('boom')\nsys.exit(2)\n"
    return (
        "import json, sys\n"
        "request = json.load(sys.stdin)\n"
        "files = dict(request['base_files'])\n"
        "if request['asset_kind'] == 'skill':\n"
        "    path = next(p for p in files if p.endswith('/SKILL.md'))\n"
        "    files[path] = files[path].replace('Use alpha carefully.', 'Optimized rules.')\n"
        "else:\n"
        "    path = next(p for p in files if p.endswith('/workflow.json'))\n"
        "    payload = json.loads(files[path])\n"
        "    payload['steps'][0]['prompt'] = 'Grade carefully.'\n"
        "    files[path] = json.dumps(payload)\n"
        "print(json.dumps({\n"
        "  'asset_kind': request['asset_kind'],\n"
        "  'asset_name': request['asset_name'],\n"
        "  'base_version': request['base_version'],\n"
        f"  'proposed_version': '{proposed_version}',\n"
        "  'files': files,\n"
        "  'rationale': 'Improve quality.',\n"
        "}))\n"
    )


def _task_set(root: Path, name: str = "task-one") -> Path:
    path = root / "evals" / name
    path.mkdir(parents=True, exist_ok=True)
    (path / "evaluator.json").write_text(
        '{"evaluator_id": "grader-v1"}', encoding="utf-8"
    )
    (path / "cases.json").write_text(
        json.dumps({"cases": [{"id": "c1", "prompt": "Summarize."}]}),
        encoding="utf-8",
    )
    return path


def test_readonly_surface_hides_write_tools_by_default(tmp_path: Path) -> None:
    ctx = _seed_skill(tmp_path)
    surface = build_surface(ctx)
    names = [definition.name for definition in surface.definitions()]
    assert len(names) == 10
    assert "skill_propose_candidate" not in names
    assert "skill_pending_list" not in names
    assert "skill_optimize" not in names
    assert surface.get("skill_propose_candidate") is None
    with pytest.raises(KeyError):
        surface.call("skill_propose_candidate", {})
    search = surface.call("skill_search", {"query": "alpha"})
    assert isinstance(search, SkillSearchOutput)


def test_skill_search_event_matches_cli_data(tmp_path: Path) -> None:
    ctx = _seed_skill(tmp_path)
    surface = build_surface(ctx)
    result = surface.call(
        "skill_search",
        {
            "query": "alpha",
            "top": 3,
            "mode": "all",
            "usage_weight": 0.5,
        },
    )
    assert isinstance(result, SkillSearchOutput)
    assert [hit.name for hit in result.hits] == ["alpha"]
    tool_events = EventLedger(ctx.event_log or tmp_path / "events.jsonl").read(
        event=EventKind.SKILL_SEARCH
    )
    assert len(tool_events) == 1
    assert tool_events[0].source == "mcp"
    assert tool_events[0].detail == "alpha"

    cli_log = tmp_path / "cli-events.jsonl"
    assert (
        main(
            [
                "search",
                "alpha",
                "--json",
                "--skills-root",
                str(ctx.skills_root),
                "--event-log",
                str(cli_log),
                "--usage-aware",
                "--usage-weight",
                "0.5",
                "--top",
                "3",
            ]
        )
        == 0
    )
    cli_events = EventLedger(cli_log).read(event=EventKind.SKILL_SEARCH)
    assert len(cli_events) == 1
    assert dict(tool_events[0].data) == dict(cli_events[0].data)


def test_skill_read_paths_frontmatter_and_events(tmp_path: Path) -> None:
    ctx = _seed_skill(tmp_path)
    skill = ctx.skills_root / "alpha"
    (skill / "references").mkdir()
    (skill / "references" / "notes.md").write_text("notes", encoding="utf-8")
    (skill / "image.bin").write_bytes(b"\xff\xfe\x00")
    (skill / "big.txt").write_text("x" * (256 * 1024 + 1), encoding="utf-8")
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    (skill / "escape.md").symlink_to(outside)

    surface = build_surface(ctx)
    read = surface.call("skill_read", {"name": "alpha"})
    assert isinstance(read, SkillReadOutput)
    assert read.name == "alpha"
    assert read.path == "SKILL.md"
    assert "Use alpha carefully." in read.content
    assert read.frontmatter["name"] == "alpha"
    nested = surface.call(
        "skill_read", {"name": "alpha", "path": "references/notes.md"}
    )
    assert isinstance(nested, SkillReadOutput)
    assert nested.content == "notes"
    assert nested.path == "references/notes.md"

    events = EventLedger(ctx.event_log or tmp_path / "events.jsonl").read(
        event=EventKind.SKILL_READ
    )
    assert {event.source for event in events} == {"mcp"}
    assert events[-1].detail == "skill://alpha/references/notes.md"

    for bad in (
        "../outside.txt",
        "/etc/passwd",
        "a\\b",
        "missing.md",
    ):
        with pytest.raises(ToolError):
            surface.call("skill_read", {"name": "alpha", "path": bad})
    with pytest.raises(ToolError, match="escapes"):
        surface.call("skill_read", {"name": "alpha", "path": "escape.md"})
    with pytest.raises(ToolError, match="UTF-8"):
        surface.call("skill_read", {"name": "alpha", "path": "image.bin"})
    with pytest.raises(ToolError, match="exceeds"):
        surface.call("skill_read", {"name": "alpha", "path": "big.txt"})
    with pytest.raises(ToolError, match="not installed"):
        surface.call("skill_read", {"name": "missing"})
    huge_skill = _write_skill(
        ctx.skills_root,
        "huge-skill",
        body="x" * (256 * 1024),
    )
    assert huge_skill.is_dir()
    (huge_skill / "notes.md").write_text("small note", encoding="utf-8")
    with pytest.raises(ToolError, match="exceeds"):
        surface.call(
            "skill_read", {"name": "huge-skill", "path": "notes.md"}
        )


def test_skill_read_soft_event_failure_and_disabled_events(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ctx = _seed_skill(tmp_path)
    broken_log = tmp_path / "log-is-a-directory"
    broken_log.mkdir()
    ctx.event_log = broken_log
    surface = build_surface(ctx)
    result = surface.call("skill_read", {"name": "alpha"})
    assert isinstance(result, SkillReadOutput)
    assert "could not record skill.read" in capsys.readouterr().err

    bad_skill = ctx.skills_root / "bad"
    bad_skill.mkdir()
    (bad_skill / "SKILL.md").write_text("not frontmatter", encoding="utf-8")
    with pytest.raises(ToolError, match="invalid SKILL.md"):
        surface.call("skill_read", {"name": "bad"})

    ctx.event_log = None
    ctx.skills_root = tmp_path / "no-events-skills"
    _write_skill(ctx.skills_root, "quiet")

    previous = os.environ.get("SKILL_REGISTRY_EVENTS")
    os.environ["SKILL_REGISTRY_EVENTS"] = "off"
    try:
        output = skill_read(
            ctx,
            SkillReadInput(name="quiet"),
        )
    finally:
        if previous is None:
            os.environ.pop("SKILL_REGISTRY_EVENTS", None)
        else:
            os.environ["SKILL_REGISTRY_EVENTS"] = previous
    assert output.name == "quiet"
    assert capsys.readouterr().err == ""


def test_skill_list_show_and_retired_filters(tmp_path: Path) -> None:
    ctx = _seed_skill(tmp_path)
    pending = _write_skill(ctx.skills_root, "beta")
    assert (
        main(
            [
                "import",
                str(pending),
                "--version",
                "0.1.0",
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
                "retire",
                "alpha",
                "--reviewer",
                "tester",
                "--repo",
                str(ctx.repo),
                "--database",
                str(ctx.database),
                "--event-log",
                str(ctx.event_log),
            ]
        )
        == 0
    )
    surface = build_surface(ctx)
    all_rows = surface.call("skill_list", {})
    assert [row.name for row in all_rows.root] == ["alpha", "beta"]
    active = surface.call("skill_list", {"status": "active"})
    assert [row.name for row in active.root] == ["beta"]
    retired = surface.call("skill_list", {"status": "retired"})
    assert [row.name for row in retired.root] == ["alpha"]
    shown = surface.call("skill_show", {"name": "alpha"})
    assert shown.root["name"] == "alpha"
    with pytest.raises(ToolError, match="not registered"):
        surface.call("skill_show", {"name": "missing-skill"})


def test_usage_report_sorting_and_events_tools(tmp_path: Path) -> None:
    ctx = _seed_skill(tmp_path)
    beta = _write_skill(ctx.skills_root, "beta")
    assert (
        main(
            [
                "import",
                str(beta),
                "--version",
                "1.0.0",
                "--approve",
                "--reviewer",
                "tester",
                "--repo",
                str(ctx.repo),
                "--database",
                str(ctx.database),
            ]
        )
        == 0
    )
    ledger = EventLedger(ctx.event_log or tmp_path / "events.jsonl")
    base = datetime(2026, 1, 1, tzinfo=UTC)
    ledger.append_event(
        EventKind.SKILL_SEARCH,
        source="cli",
        detail="alpha",
        data={
            "query": "alpha",
            "hits": [
                {"name": "alpha", "rank": 1},
                {"name": "beta", "rank": 2},
            ],
        },
        ts=base,
    )
    ledger.append_event(
        EventKind.SKILL_SEARCH,
        source="cli",
        detail="gamma",
        data={"query": "gamma", "hits": [{"name": "gamma", "rank": 1}]},
        ts=base + timedelta(seconds=1),
    )
    ledger.append_event(
        EventKind.SKILL_READ,
        skill="alpha",
        source="hook",
        ts=base + timedelta(seconds=2),
    )
    ledger.append_event(
        EventKind.SKILL_READ,
        skill="alpha",
        source="hook",
        ts=base + timedelta(seconds=3),
    )
    ledger.append_event(
        EventKind.SKILL_RETIRED,
        skill="beta",
        source="cli",
        data={"reviewer": "tester", "version": "1.0.0"},
        ts=base + timedelta(seconds=4),
    )
    surface = build_surface(ctx)
    for sort in (
        "name",
        "search_bias",
        "usage_score",
        "search_priority",
        "calls",
    ):
        report = surface.call(
            "skill_usage_report", {"sort": sort, "top": 2, "missing": True}
        )
        assert len(report.root.skills) <= 2
    report = surface.call(
        "skill_usage_report",
        {"sort": "calls", "local_only": True, "since": "2020-01-01"},
    )
    assert report.root.local_only is True
    with pytest.raises(ToolError):
        surface.call("skill_usage_report", {"since": "not-a-time"})

    summary = surface.call("skill_events_summary", {"since": "2020-01-01"})
    assert summary.root.total == 5
    events = surface.call(
        "skill_events_list",
        {
            "skill": "alpha",
            "event": "skill.read",
            "since": "2020-01-01",
            "limit": 1,
        },
    )
    assert len(events.root) == 1
    assert events.root[0].skill == "alpha"
    with pytest.raises(ToolError):
        surface.call("skill_events_summary", {"since": "bad"})
    with pytest.raises(ToolError):
        surface.call("skill_events_list", {"since": "bad"})
    assert (
        skill_events_list(
            ctx, SkillEventsListInput(limit=2)
        ).root
        == EventLedger(ctx.event_log or tmp_path / "events.jsonl").read()[-2:]
    )


def test_discover_audit_and_agents_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = _seed_skill(tmp_path)
    agent_root = tmp_path / "agent-root"
    agent_root.mkdir()
    (agent_root / "alpha").symlink_to(ctx.skills_root / "alpha")
    monkeypatch.setenv(
        "SKILL_REGISTRY_AGENT_ROOTS",
        json.dumps({"fake-agent": str(agent_root)}),
    )
    surface = build_surface(ctx)
    discovered = surface.call("skill_discover", {})
    assert discovered.skills_root == str(ctx.skills_root.resolve())
    assert any(item.name == "alpha" for item in discovered.skills)
    audit = surface.call("skill_audit", {"strict": False})
    assert isinstance(audit.errors, int)
    assert isinstance(audit.findings, tuple)
    audit_strict = surface.call("skill_audit", {"strict": True})
    assert isinstance(audit_strict.ok, bool)
    roots = surface.call("skill_agents_status", {})
    assert [root.name for root in roots.root] == ["fake-agent"]

    missing_root_ctx = ToolContext(
        skills_root=tmp_path / "missing-root",
        repo=ctx.repo,
        database=ctx.database,
        experiments_db=ctx.experiments_db,
    )
    with pytest.raises(ToolError):
        build_surface(missing_root_ctx).call("skill_discover", {})
    missing_db_ctx = ToolContext(
        skills_root=ctx.skills_root,
        repo=ctx.repo,
        database=tmp_path / "missing.db",
        experiments_db=ctx.experiments_db,
    )
    with pytest.raises(ToolError):
        build_surface(missing_db_ctx).call("skill_agents_status", {})


def test_propose_candidate_and_pending_list(tmp_path: Path) -> None:
    ctx = _seed_skill(tmp_path)
    ctx.enable_propose = True
    ctx.client_name = "test-client"
    surface = build_surface(ctx)
    names = [definition.name for definition in surface.definitions()]
    assert "skill_propose_candidate" in names
    assert "skill_pending_list" in names

    result = surface.call(
        "skill_propose_candidate",
        {
            "name": "gamma",
            "version": "0.2.0",
            "files": _bundle_files("gamma"),
            "rationale": "add gamma",
        },
    )
    assert result.status == "pending"
    assert result.name == "gamma"
    assert result.version == "0.2.0"
    assert result.validation["issues"] == []
    shown = surface.call("skill_show", {"name": "gamma"})
    candidates = shown.root["candidates"]
    assert len(candidates) == 1
    assert candidates[0]["origin"] == "human"
    assert candidates[0]["proposed_by"] == "mcp:test-client"
    assert shown.root["release"]["current"] is None

    imported_events = EventLedger(
        ctx.event_log or tmp_path / "events.jsonl"
    ).read(event=EventKind.SKILL_IMPORTED)
    assert imported_events[-1].source == "mcp"
    assert imported_events[-1].data["status"] == "pending"

    workflow = _write_workflow(tmp_path / "workflow.json")
    assert (
        main(
            [
                "workflow",
                "import",
                str(workflow),
                "--version",
                "0.1.0",
                "--repo",
                str(ctx.repo),
                "--database",
                str(ctx.database),
            ]
        )
        == 0
    )
    pending = surface.call("skill_pending_list", {})
    assert {item.name for item in pending.root} == {"gamma", "review-pipeline"}
    skill_only = surface.call(
        "skill_pending_list", {"kind": "skill", "name": "gamma"}
    )
    assert [item.name for item in skill_only.root] == ["gamma"]
    workflow_only = surface.call(
        "skill_pending_list", {"kind": "workflow"}
    )
    assert [item.name for item in workflow_only.root] == ["review-pipeline"]

    ctx.client_name = None
    result2 = surface.call(
        "skill_propose_candidate",
        {
            "name": "delta",
            "version": "0.1.0",
            "files": {
                "SKILL.md": (
                    "---\n"
                    "name: delta\n"
                    "description: delta proposed skill.\n"
                    "---\n"
                    "# Delta\n"
                )
            },
            "rationale": "add delta",
            "proposed_by": "custom-proposer",
        },
    )
    assert result2.name == "delta"
    assert (
        surface.call("skill_show", {"name": "delta"}).root["candidates"][0][
            "proposed_by"
        ]
        == "custom-proposer"
    )

    missing = {"name": "bad", "version": "0.1.0", "rationale": "x"}
    invalid_files = {"skills/bad/README.md": "no skill here"}
    with pytest.raises(ToolError) as excinfo:
        surface.call(
            "skill_propose_candidate",
            {**missing, "files": invalid_files},
        )
    assert excinfo.value.findings

    mismatch_files = _bundle_files("other-name")
    with pytest.raises(ToolError, match="defines skill"):
        surface.call(
            "skill_propose_candidate",
            {**missing, "name": "bad", "files": mismatch_files},
        )
    traversal_files = {
        "skills/pathbad/SKILL.md": (
            "---\n"
            "name: pathbad\n"
            "description: path bad skill.\n"
            "---\n"
            "# Path bad\n"
        ),
        "skills/pathbad/../evil.txt": "x",
    }
    with pytest.raises(ToolError):
        surface.call(
            "skill_propose_candidate",
            {
                "name": "pathbad",
                "version": "0.1.0",
                "rationale": "path traversal",
                "files": traversal_files,
            },
        )
    absolute_files = {
        "skills/pathbad/SKILL.md": (
            "---\n"
            "name: pathbad\n"
            "description: path bad skill.\n"
            "---\n"
            "# Path bad\n"
        ),
        "/tmp/evil.txt": "x",
    }
    with pytest.raises(ToolError):
        surface.call(
            "skill_propose_candidate",
            {
                "name": "pathbad",
                "version": "0.1.0",
                "rationale": "absolute path",
                "files": absolute_files,
            },
        )
    with pytest.raises(ToolError, match="not registered"):
        surface.call("skill_show", {"name": "pathbad"})
    with pytest.raises(ValidationError):
        surface.call(
            "skill_propose_candidate",
            {
                "name": "big",
                "version": "0.1.0",
                "rationale": "x",
                "files": {
                    "skills/big/SKILL.md": "x" * (512 * 1024 + 1)
                },
            },
        )
    with pytest.raises(ValidationError):
        SkillProposeCandidateInput(
            name="blank",
            version="0.1.0",
            files={"skills/blank/SKILL.md": "x", " ": "y"},
            rationale="x",
        )
    # Existing pending version conflicts are reported as ToolError.
    with pytest.raises(ToolError):
        surface.call(
            "skill_propose_candidate",
            {
                "name": "gamma",
                "version": "0.2.0",
                "files": _bundle_files("gamma"),
                "rationale": "duplicate",
            },
        )


def test_required_event_failure_raises_tool_error(tmp_path: Path) -> None:
    ctx = _seed_skill(tmp_path)
    ctx.enable_propose = True
    bad_log = tmp_path / "events-dir"
    bad_log.mkdir()
    ctx.event_log = bad_log
    surface = build_surface(ctx)
    with pytest.raises(ToolError, match="could not record skill.imported"):
        surface.call(
            "skill_propose_candidate",
            {
                "name": "gamma",
                "version": "0.1.0",
                "files": _bundle_files("gamma"),
                "rationale": "x",
            },
        )


def test_pending_list_excludes_rejected_candidates(tmp_path: Path) -> None:
    ctx = _seed_skill(tmp_path)
    ctx.enable_propose = True
    surface = build_surface(ctx)
    surface.call(
        "skill_propose_candidate",
        {
            "name": "rejectme",
            "version": "0.1.0",
            "files": _bundle_files("rejectme"),
            "rationale": "will be rejected",
        },
    )
    assert [
        item.name for item in surface.call("skill_pending_list", {}).root
    ] == ["rejectme"]
    assert (
        main(
            [
                "approve",
                "rejectme",
                "0.1.0",
                "--reject",
                "--reviewer",
                "tester",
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
    assert surface.call("skill_pending_list", {}).root == ()


def test_skill_optimize_skill_and_workflow(tmp_path: Path) -> None:
    ctx = _seed_skill(tmp_path)
    task_set = _task_set(ctx.skills_root)
    optimizer = _write_script(
        tmp_path, "optimizer.py", _optimizer_source()
    )
    ctx.optimizer_commands = (optimizer,)
    surface = build_surface(ctx)
    assert any(
        definition.name == "skill_optimize"
        for definition in surface.definitions()
    )
    result = surface.call(
        "skill_optimize",
        {
            "name": "alpha",
            "kind": "skill",
            "component": "skill-opt",
            "task_set": str(task_set),
            "feedback": {"note": "faster"},
            "metadata": {"team": "interop"},
        },
    )
    assert result.status == "pending"
    assert result.asset_name == "alpha"
    assert result.candidate_version == "1.1.0"
    show = surface.call("skill_show", {"name": "alpha"})
    assert show.root["release"]["current"]["version"] == "1.0.0"
    assert any(
        candidate["version"] == "1.1.0"
        for candidate in show.root["candidates"]
    )
    with SqliteExperimentStore(ctx.experiments_db) as store:
        experiments = store.list_experiments()
    assert len(experiments) == 1
    assert experiments[0].candidate_version == "1.1.0"
    proposed = EventLedger(
        ctx.event_log or tmp_path / "events.jsonl"
    ).read(event=EventKind.OPTIMIZER_PROPOSED)
    assert proposed[-1].source == "mcp"
    assert proposed[-1].data["version"] == "1.1.0"

    # Relative task-set paths resolve under the skills root.
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.chdir(ctx.skills_root)
    relative = surface.call(
        "skill_optimize",
        {
            "name": "alpha",
            "task_set": "evals/task-one",
            "metadata": {},
        },
    )
    assert relative.status in {"pending", "failed"}
    monkeypatch.undo()

    workflow = _write_workflow(tmp_path / "workflow.json")
    assert (
        main(
            [
                "workflow",
                "import",
                str(workflow),
                "--version",
                "1.0.0",
                "--approve",
                "--reviewer",
                "tester",
                "--repo",
                str(ctx.repo),
                "--database",
                str(ctx.database),
            ]
        )
        == 0
    )
    workflow_result = surface.call(
        "skill_optimize",
        {"name": "review-pipeline", "kind": "workflow"},
    )
    assert workflow_result.status == "pending"
    assert workflow_result.candidate_version == "1.1.0"

    # Multiple commands map to the two optimizer components.
    second = _write_script(
        tmp_path,
        "optimizer2.py",
        _optimizer_source(proposed_version="1.2.0").replace(
            "Optimized rules.", "Optimized rules v2."
        ),
    )
    ctx.optimizer_commands = (optimizer, second)
    assert (
        surface.call(
            "skill_optimize",
            {
                "name": "alpha",
                "component": "skillopt-sleep",
            },
        ).status
        == "pending"
    )


def test_skill_optimize_validation_and_failure(tmp_path: Path) -> None:
    ctx = _seed_skill(tmp_path)
    surface = build_surface(ctx)
    with pytest.raises(ToolError, match="no optimizer command"):
        skill_optimize(ctx, SkillOptimizeInput(name="alpha"))

    outside = tmp_path / "outside-task"
    outside.mkdir()
    failing = _write_script(
        tmp_path, "failing.py", _optimizer_source(succeed=False)
    )
    ctx.optimizer_commands = (failing,)
    surface = build_surface(ctx)
    with pytest.raises(ToolError, match="must be inside"):
        surface.call(
            "skill_optimize",
            {"name": "alpha", "task_set": str(outside)},
        )
    missing = ctx.skills_root / "evals" / "missing"
    with pytest.raises(ToolError):
        surface.call(
            "skill_optimize",
            {"name": "alpha", "task_set": str(missing)},
        )
    failed = surface.call("skill_optimize", {"name": "alpha"})
    assert failed.status == "failed"
    assert failed.candidate_version is None
    assert failed.experiment_id


def test_skill_optimize_configured_task_set_roots_whitelist(
    tmp_path: Path,
) -> None:
    ctx = _seed_skill(tmp_path)
    outside = tmp_path / "outside-root"
    outside.mkdir()
    task_set = _task_set(outside)
    failing = _write_script(
        tmp_path, "failing-root.py", _optimizer_source(succeed=False)
    )
    ctx.optimizer_commands = (failing,)
    surface = build_surface(ctx)
    with pytest.raises(ToolError):
        surface.call(
            "skill_optimize",
            {"name": "alpha", "task_set": str(task_set)},
        )
    ctx.task_set_roots = (outside,)
    result = surface.call(
        "skill_optimize",
        {"name": "alpha", "task_set": str(task_set)},
    )
    assert result.status == "failed"
    missing = outside / "evals" / "missing"
    with pytest.raises(ToolError):
        surface.call(
            "skill_optimize",
            {"name": "alpha", "task_set": str(missing)},
        )


def test_resources_list_templates_and_read(tmp_path: Path) -> None:
    ctx = _seed_skill(tmp_path)
    pending = _write_skill(ctx.skills_root, "pending")
    assert (
        main(
            [
                "import",
                str(pending),
                "--version",
                "0.1.0",
                "--repo",
                str(ctx.repo),
                "--database",
                str(ctx.database),
            ]
        )
        == 0
    )
    gone = _write_skill(ctx.skills_root, "gone")
    assert (
        main(
            [
                "import",
                str(gone),
                "--version",
                "1.0.0",
                "--approve",
                "--reviewer",
                "tester",
                "--repo",
                str(ctx.repo),
                "--database",
                str(ctx.database),
            ]
        )
        == 0
    )
    for path in gone.iterdir():
        path.unlink()
    gone.rmdir()
    outside = tmp_path / "outside-skill"
    outside.mkdir()
    (outside / "SKILL.md").write_text(
        "---\nname: escape\ndescription: escape.\n---\nbody\n",
        encoding="utf-8",
    )
    (ctx.skills_root / "escape").symlink_to(outside)
    broken = _write_skill(ctx.skills_root, "broken")
    assert (
        main(
            [
                "import",
                str(broken),
                "--version",
                "1.0.0",
                "--approve",
                "--reviewer",
                "tester",
                "--repo",
                str(ctx.repo),
                "--database",
                str(ctx.database),
            ]
        )
        == 0
    )
    (broken / "SKILL.md").write_text("broken", encoding="utf-8")
    retired = _write_skill(ctx.skills_root, "retired")
    assert (
        main(
            [
                "import",
                str(retired),
                "--version",
                "1.0.0",
                "--approve",
                "--reviewer",
                "tester",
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
                "retire",
                "retired",
                "--reviewer",
                "tester",
                "--repo",
                str(ctx.repo),
                "--database",
                str(ctx.database),
                "--event-log",
                str(ctx.event_log),
            ]
        )
        == 0
    )
    (ctx.skills_root / "alpha" / "notes.md").write_text(
        "notes", encoding="utf-8"
    )
    surface = build_surface(ctx)
    resources = surface.resources()
    assert [item["uri"] for item in resources] == ["skill://alpha"]
    assert resources[0]["mimeType"] == "text/markdown"
    templates = surface.resource_templates()
    assert {item["uriTemplate"] for item in templates} == {
        "skill://{name}",
        "skill://{name}/{path}",
    }
    read = surface.read_resource("skill://alpha")
    assert read.contents[0].text.startswith("---")
    assert read.contents[0].mimeType == "text/markdown"
    nested = surface.read_resource("skill://alpha/notes.md")
    assert nested.contents[0].text == "notes"
    assert nested.contents[0].mimeType == "text/markdown"
    events = EventLedger(
        ctx.event_log or tmp_path / "events.jsonl"
    ).read(event=EventKind.SKILL_READ)
    assert events[-1].source == "mcp-resource"
    for uri in (
        "http://example.com/x",
        "skill://",
        "skill://alpha?x=1",
        "skill://alpha#frag",
        "skill://alpha/missing.md",
        "skill://Bad_Name",
        "skill://escape",
        "skill://[::1",
    ):
        with pytest.raises(ToolError):
            surface.read_resource(uri)
    huge = _write_skill(ctx.skills_root, "huge")
    assert (
        main(
            [
                "import",
                str(huge),
                "--version",
                "1.0.0",
                "--approve",
                "--reviewer",
                "tester",
                "--repo",
                str(ctx.repo),
                "--database",
                str(ctx.database),
            ]
        )
        == 0
    )
    (huge / "SKILL.md").write_text(
        "---\nname: huge\ndescription: huge.\n---\n"
        + "x" * (256 * 1024),
        encoding="utf-8",
    )
    assert "skill://huge" not in {
        item["uri"] for item in build_surface(ctx).resources()
    }


def test_tool_output_summaries_input_validation_and_shared_ledger(
    tmp_path: Path,
) -> None:
    ctx = _seed_skill(tmp_path)
    shared = tmp_path / "shared"
    ctx.shared_ledger = shared
    surface = build_surface(ctx)
    with pytest.raises(ValidationError):
        surface.call("skill_search", {"query": "   "})
    outputs = [
        surface.call("skill_search", {"query": "alpha"}),
        surface.call("skill_list", {}),
        surface.call("skill_show", {"name": "alpha"}),
        surface.call("skill_usage_report", {}),
        surface.call("skill_events_summary", {}),
        surface.call("skill_events_list", {}),
        surface.call("skill_discover", {}),
        surface.call("skill_audit", {}),
        surface.call("skill_agents_status", {}),
    ]
    for output in outputs:
        summary = output.summary()
        assert isinstance(summary, str) and summary
    shards = list(shared.glob("*.jsonl"))
    assert shards
    assert EventLedger(shards[0]).read()


def test_soft_event_disabled_is_silent(tmp_path: Path) -> None:
    ctx = ToolContext(
        skills_root=tmp_path / "skills",
        repo=tmp_path / "repo",
        database=tmp_path / "db.sqlite",
        experiments_db=tmp_path / "exp.db",
    )
    _write_skill(ctx.skills_root, "alpha")
    assert skill_read(ctx, SkillReadInput(name="alpha")).name == "alpha"
    assert skill_search(ctx, SkillSearchInput(query="alpha")).hits


def test_event_disabled_propose_and_optimize_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = _seed_skill(tmp_path)
    ctx.enable_propose = True
    monkeypatch.setenv("SKILL_REGISTRY_EVENTS", "off")
    ctx.event_log = None
    ctx.shared_ledger = None
    surface = ToolSurface(ctx)
    result = surface.call(
        "skill_propose_candidate",
        {
            "name": "silent",
            "version": "0.1.0",
            "files": _bundle_files("silent"),
            "rationale": "x",
        },
    )
    assert result.status == "pending"


def test_bounded_utf8_reader_errors(tmp_path: Path) -> None:
    with pytest.raises(FileBoundaryError, match="could not read"):
        read_utf8_bounded(tmp_path / "missing.txt", label="missing.txt")
    directory = tmp_path / "directory"
    directory.mkdir()
    with pytest.raises(FileBoundaryError, match="could not read"):
        read_utf8_bounded(directory, label="directory")
    binary = tmp_path / "binary.bin"
    binary.write_bytes(b"\xff\xfe")
    with pytest.raises(FileBoundaryError, match="not UTF-8"):
        read_utf8_bounded(binary, label="binary.bin")
    text = tmp_path / "text.md"
    text.write_text("ok", encoding="utf-8")
    assert read_utf8_bounded(text, label="text.md") == "ok"
    with pytest.raises(FileBoundaryError, match="exceeds"):
        read_utf8_bounded(text, label="text.md", max_bytes=1)
