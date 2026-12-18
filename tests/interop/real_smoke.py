"""Credential-gated real interop smoke runners used by tests and scripts."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from skill_registry.events import EventKind, EventLedger
from skill_registry.execution.models import HarnessRequest
from skill_registry.interop.acp_harness import AcpHarness, Grader
from skill_registry.interop.otel import OtelExportRequest, export_otel
from skill_registry.usage import build_usage_report

REAL_SMOKE_ENV = "SKILL_REGISTRY_REAL_SMOKE"
_TRUTHY = {"1", "true", "yes", "on"}

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SRC = _REPO_ROOT / "src"
_GRADER = _REPO_ROOT / "tests" / "fixtures" / "deterministic_grader.py"


def _gate_missing() -> list[str]:
    raw = os.environ.get(REAL_SMOKE_ENV, "").strip().lower()
    if raw in _TRUTHY:
        return []
    return [f"{REAL_SMOKE_ENV}=1"]


def _claude_login_missing() -> list[str]:
    claude = shutil.which("claude")
    if claude is None:
        return ["Claude Code CLI (claude on PATH and logged in)"]
    try:
        result = subprocess.run(
            [claude, "auth", "status"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ["Claude Code CLI auth status"]
    if result.returncode != 0:
        return ["Claude Code login (claude auth status)"]
    try:
        payload: Any = json.loads(result.stdout)
        logged_in = isinstance(payload, dict) and payload.get("loggedIn") is True
    except json.JSONDecodeError:
        logged_in = False
    if not logged_in:
        return ["Claude Code login (claude auth status loggedIn=true)"]
    return []


def _dsh_runtime_missing() -> list[str]:
    install = os.environ.get("DSH_INSTALL_DIR")
    if not install:
        return ["DSH runtime (DSH_INSTALL_DIR with lib/bin.js)"]
    bin_path = Path(install) / "lib" / "bin.js"
    if not bin_path.is_file() or shutil.which("node") is None:
        return ["DSH runtime (DSH_INSTALL_DIR/lib/bin.js and node on PATH)"]
    return []


def missing_host_mcp_requirements() -> list[str]:
    """Return missing prerequisites for the real host MCP smoke."""
    return [*_gate_missing(), *_claude_login_missing()]


def missing_dsh_provider_requirements() -> list[str]:
    """Return missing prerequisites for the real DSH ACP provider smoke."""
    missing = [*_gate_missing(), *_dsh_runtime_missing()]
    if not os.environ.get("DEEPSEEK_API_KEY", "").strip():
        missing.append("DEEPSEEK_API_KEY for DSH default deepseek-official provider")
    return missing


def missing_otlp_collector_requirements() -> list[str]:
    """Return missing prerequisites for the real OTLP collector POST smoke."""
    return _gate_missing()


def _run_cli(args: list[str], *, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            "-c",
            "from skill_registry.cli import main; raise SystemExit(main())",
            *args,
        ],
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
        env=env,
    )


def _seed_skill(root: Path) -> tuple[Path, Path, Path, Path]:
    skills_root = root / "skills"
    skill_dir = skills_root / "real-smoke"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\n"
        "name: real-smoke\n"
        "description: Real smoke skill for MCP host verification.\n"
        "---\n"
        "# Real smoke\n\nUse this skill for real MCP host smoke tests.\n",
        encoding="utf-8",
    )
    repo = root / "repo"
    database = root / "registry.db"
    event_log = root / "events.jsonl"
    env = {
        **os.environ,
        "PYTHONPATH": str(_SRC),
        "SKILL_REGISTRY_EVENTS": str(event_log),
    }
    imported = _run_cli(
        [
            "import",
            str(skill_dir),
            "--version",
            "1.0.0",
            "--approve",
            "--reviewer",
            "real-smoke",
            "--repo",
            str(repo),
            "--database",
            str(database),
        ],
        env=env,
    )
    if imported.returncode != 0:
        raise RuntimeError(f"seed import failed: {imported.stderr}")
    return skills_root, repo, database, event_log


def run_host_mcp_smoke(root: Path) -> dict[str, Any]:
    """Run a real Claude Code host tool-call against ``skill-registry mcp serve``."""
    skills_root, repo, database, event_log = _seed_skill(root)
    project = root / "project"
    project.mkdir()
    config = root / "mcp.json"
    config.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "skill-registry": {
                        "type": "stdio",
                        "command": sys.executable,
                        "args": [
                            "-c",
                            "from skill_registry.cli import main; "
                            "raise SystemExit(main())",
                            "mcp",
                            "serve",
                            "--skills-root",
                            str(skills_root),
                            "--repo",
                            str(repo),
                            "--database",
                            str(database),
                            "--experiments-db",
                            str(root / "experiments.db"),
                            "--event-log",
                            str(event_log),
                        ],
                        "env": {"PYTHONPATH": str(_SRC)},
                    }
                }
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    prompt = (
        "Use the skill_search tool with query 'real-smoke'. "
        "Then use skill_read to read SKILL.md for skill 'real-smoke'. "
        "Reply with the skill name."
    )
    claude = shutil.which("claude")
    if claude is None:  # pragma: no cover - guarded by prerequisite check
        raise RuntimeError("claude CLI is not available")
    completed = subprocess.run(
        [
            claude,
            "--mcp-config",
            str(config),
            "--strict-mcp-config",
            "--print",
            "--output-format",
            "json",
            "--dangerously-skip-permissions",
            prompt,
        ],
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
        cwd=str(project),
    )
    if completed.returncode != 0:
        raise RuntimeError(
            f"claude host smoke failed ({completed.returncode}): "
            f"{completed.stderr.strip() or completed.stdout.strip()}"
        )
    host_result: Any = json.loads(completed.stdout)
    if isinstance(host_result, dict) and host_result.get("is_error"):
        message = str(host_result.get("result", "unknown host error"))
        if "no_credential" in message or "Not logged in" in message:
            raise RuntimeError(f"missing Claude credentials: {message}")
        raise RuntimeError(f"claude host reported error: {message}")
    events = EventLedger(event_log).read()
    search_events = [e for e in events if e.event is EventKind.SKILL_SEARCH]
    read_events = [e for e in events if e.event is EventKind.SKILL_READ]
    if not search_events or not read_events:
        raise RuntimeError(
            "MCP host did not produce expected skill.search/skill.read events: "
            f"events={[event.event.value for event in events]}"
        )
    if any(event.source != "mcp" for event in (*search_events, *read_events)):
        raise RuntimeError("unexpected event source from MCP host smoke")
    report = build_usage_report(skills_root=skills_root, event_log=event_log)
    row = next(item for item in report.skills if item.skill == "real-smoke")
    if row.calls < 1 or row.search_hits < 1:
        raise RuntimeError(f"usage report missing MCP signals: {row}")
    return {
        "host": "claude-code",
        "prompt": prompt,
        "result": host_result,
        "events": len(events),
        "usage": row.model_dump(mode="json"),
    }


def run_dsh_provider_smoke(root: Path) -> dict[str, Any]:
    """Run one real DSH ACP prompt using its default configured provider."""
    root.mkdir(parents=True, exist_ok=True)
    install = Path(os.environ["DSH_INSTALL_DIR"])
    command = (
        "node",
        str(install / "lib" / "bin.js"),
        "--profile",
        "acp",
    )
    grader = Grader((sys.executable, str(_GRADER)))
    harness = AcpHarness(
        command,
        harness_id="dsh-acp-real",
        timeout_seconds=180,
        grader=grader,
        working_directory=root,
    )
    request = HarnessRequest(
        task_set_id="dsh-real-provider-smoke",
        task_id="hello",
        prompt="Reply with exactly: READY",
        model_id="deepseek-v4-flash",
    )
    outcome = harness.run(request)
    if outcome.trace_payload is None or outcome.trace_payload.get("stop_reason") != "end_turn":
        raise RuntimeError(f"unexpected DSH ACP outcome: {outcome}")
    if "READY" not in str(outcome.trace_payload.get("final_text", "")).upper():
        raise RuntimeError(
            f"DSH ACP response missing READY: {outcome.trace_payload.get('final_text')!r}"
        )
    return {
        "host": "dsh-acp",
        "model": "deepseek-v4-flash",
        "outcome": outcome.model_dump(mode="json"),
    }


def run_otlp_collector_smoke(root: Path) -> dict[str, Any]:
    """Export seeded events to a local OTLP/HTTP collector and verify delivery."""
    event_log = root / "events.jsonl"
    ledger = EventLedger(event_log)
    ledger.append_event(
        EventKind.SKILL_READ,
        skill="real-smoke",
        source="mcp",
        detail="skill://real-smoke/SKILL.md",
        data={"device": "real-smoke"},
    )
    received: list[dict[str, Any]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length)
            received.append(
                {
                    "path": self.path,
                    "content_type": self.headers.get("Content-Type"),
                    "payload": json.loads(body),
                }
            )
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, fmt: str, *args: Any) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        output = root / "otlp-output.jsonl"
        result = export_otel(
            OtelExportRequest(
                source="events",
                event_log=event_log,
                output=output,
                otlp_endpoint=(
                    f"http://127.0.0.1:{server.server_port}/v1/traces"
                ),
            )
        )
    finally:
        server.shutdown()
        server.server_close()
    batches = [
        json.loads(line)
        for line in output.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    if result.posted != len(batches) or len(received) != len(batches):
        raise RuntimeError(
            f"collector count mismatch: posted={result.posted} "
            f"received={len(received)} batches={len(batches)}"
        )
    if [item["payload"] for item in received] != batches:
        raise RuntimeError("collector payload differs from written OTLP batches")
    second = root / "otlp-output-2.jsonl"
    export_otel(
        OtelExportRequest(
            source="events",
            event_log=event_log,
            output=second,
        )
    )
    if second.read_text(encoding="utf-8") != output.read_text(encoding="utf-8"):
        raise RuntimeError("OTLP export IDs are not stable across repeated runs")
    return {
        "batches": len(batches),
        "posted": result.posted,
        "received": len(received),
        "stable_ids": True,
    }


def run_smoke_matrix() -> dict[str, Any]:
    """Run every real smoke whose prerequisites are present; report missing ones."""
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        results: dict[str, Any] = {}
        missing: dict[str, list[str]] = {}
        for name, missing_fn, runner in (
            (
                "host_mcp",
                missing_host_mcp_requirements,
                run_host_mcp_smoke,
            ),
            (
                "dsh_acp_provider",
                missing_dsh_provider_requirements,
                run_dsh_provider_smoke,
            ),
            (
                "otlp_collector",
                missing_otlp_collector_requirements,
                run_otlp_collector_smoke,
            ),
        ):
            requirements = missing_fn()
            if requirements:
                missing[name] = requirements
                continue
            try:
                results[name] = runner(root / name)
            except Exception as exc:
                results[name] = {"error": str(exc)}
        return {"results": results, "missing": missing}
