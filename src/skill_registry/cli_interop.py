"""CLI commands for interoperability transports, ACP, and OTel export."""

from __future__ import annotations

import argparse
import shlex
import sys
from pathlib import Path
from typing import Any

from skill_registry.domain.errors import LifecycleError
from skill_registry.events import default_skills_root, parse_since
from skill_registry.interop.agent_card import (
    agent_card_json,
    build_a2a_agent_card,
    build_mcp_server_metadata,
    server_metadata_json,
)
from skill_registry.interop.governance import (
    build_governance_report,
    governance_report_json,
)
from skill_registry.interop.mcp_server import serve_stdio
from skill_registry.interop.otel import (
    GENAI_SEMCONV_VERSION,
    OtelExportRequest,
    export_otel,
)
from skill_registry.interop.tools import ToolContext, build_surface

_DEFAULT_REPO = Path(".skill-registry/repo")
_DEFAULT_DATABASE = Path(".skill-registry/registry.db")
_DEFAULT_EXPERIMENTS_DB = Path(".skill-registry/experiments.db")


def _skills_root(args: argparse.Namespace) -> Path:
    raw: Path | None = args.skills_root
    return default_skills_root() if raw is None else raw.expanduser()


def _optimizer_commands(args: argparse.Namespace) -> tuple[tuple[str, ...], ...]:
    commands: list[tuple[str, ...]] = []
    for raw in args.optimizer_command or ():
        try:
            parsed = shlex.split(raw)
        except ValueError as exc:
            raise LifecycleError(
                f"invalid --optimizer-command {raw!r}: {exc}"
            ) from exc
        if not parsed or not all(part.strip() for part in parsed):
            raise LifecycleError(
                "--optimizer-command must be a non-empty command"
            )
        commands.append(tuple(parsed))
    return tuple(commands)


def _mcp_serve(args: argparse.Namespace) -> int:
    commands = _optimizer_commands(args)
    if args.enable_optimize and not commands:
        raise LifecycleError(
            "--enable-optimize requires at least one --optimizer-command"
        )
    if args.enable_optimize and args.optimizer_timeout <= 0:
        raise LifecycleError("--optimizer-timeout must be positive")
    context = ToolContext(
        skills_root=_skills_root(args),
        repo=args.repo,
        database=args.database,
        experiments_db=args.experiments_db,
        event_log=args.event_log,
        shared_ledger=args.shared_ledger,
        enable_propose=bool(args.enable_propose),
        task_set_roots=tuple(args.task_set_root or ()),
        optimizer_commands=commands if args.enable_optimize else (),
        optimizer_timeout=args.optimizer_timeout,
    )
    return serve_stdio(build_surface(context))


def _export_otel(args: argparse.Namespace) -> int:
    since = parse_since(args.since)
    request = OtelExportRequest(
        source=args.source,
        event_log=args.event_log,
        skills_root=_skills_root(args),
        records_dir=args.records_dir,
        run_id=args.run_id,
        trace_dir=args.trace_dir,
        since=since,
        include_payload=bool(args.include_payload),
        skill_name=args.skill_name,
        harness_id=args.harness_id,
        semconv_version=args.semconv_version,
        output=args.output,
        otlp_endpoint=args.otlp_endpoint,
    )
    export_otel(request)
    return 0


def _write_metadata(text: str, output: Path | None) -> int:
    if output is None or str(output) == "-":
        sys.stdout.write(text)
        sys.stdout.flush()
        return 0
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(text, encoding="utf-8")
    print(f"written: {output}")
    return 0


def _mcp_agent_card(args: argparse.Namespace) -> int:
    card = build_a2a_agent_card(
        skills_root=args.skills_root,
        database=args.database,
        url=args.url,
    )
    return _write_metadata(agent_card_json(card), args.output)


def _mcp_server_json(args: argparse.Namespace) -> int:
    metadata = build_mcp_server_metadata()
    return _write_metadata(server_metadata_json(metadata), args.output)


def _mcp_governance_report(args: argparse.Namespace) -> int:
    report = build_governance_report(
        skills_root=args.skills_root,
        database=args.database,
        event_log=args.event_log,
        shared_ledger=args.shared_ledger,
    )
    return _write_metadata(governance_report_json(report), args.output)


def add_interop_commands(subparsers: Any) -> None:
    parser = subparsers.add_parser(
        "mcp",
        help="serve the platform tool surface over MCP stdio",
    )
    sub = parser.add_subparsers(dest="mcp_command", required=True)
    serve = sub.add_parser(
        "serve", help="run the read-mostly MCP stdio server"
    )
    serve.add_argument(
        "--skills-root",
        type=Path,
        help="default: $SKILL_REGISTRY_SKILLS_ROOT or ~/.agents/skills",
    )
    serve.add_argument("--event-log", type=Path)
    serve.add_argument(
        "--shared-ledger",
        type=Path,
        help=(
            "shared ledger directory of per-device JSONL shards "
            "(default: $SKILL_REGISTRY_SHARED_LEDGER)"
        ),
    )
    serve.add_argument("--repo", type=Path, default=_DEFAULT_REPO)
    serve.add_argument("--database", type=Path, default=_DEFAULT_DATABASE)
    serve.add_argument(
        "--experiments-db",
        type=Path,
        default=_DEFAULT_EXPERIMENTS_DB,
    )
    serve.add_argument(
        "--transport",
        choices=["stdio"],
        default="stdio",
    )
    serve.add_argument(
        "--enable-propose",
        action="store_true",
        help="expose pending-candidate proposal tools",
    )
    serve.add_argument(
        "--task-set-root",
        action="append",
        type=Path,
        default=[],
        metavar="DIR",
        help="additional allowed task-set root (repeatable)",
    )
    serve.add_argument(
        "--enable-optimize",
        action="store_true",
        help="expose the optimizer wrapper tool",
    )
    serve.add_argument(
        "--optimizer-command",
        action="append",
        metavar="CMD",
        help="fixed optimizer wrapper command; repeatable",
    )
    serve.add_argument("--optimizer-timeout", type=float, default=600.0)
    serve.set_defaults(handler=_mcp_serve)

    agent_card = sub.add_parser(
        "agent-card",
        help="export a read-only A2A Agent Card from active released skills",
    )
    agent_card.add_argument(
        "--skills-root",
        type=Path,
        help="default: $SKILL_REGISTRY_SKILLS_ROOT or ~/.agents/skills",
    )
    agent_card.add_argument("--database", type=Path, default=_DEFAULT_DATABASE)
    agent_card.add_argument("--url", default="local://skill-registry")
    agent_card.add_argument("--output", type=Path)
    agent_card.set_defaults(handler=_mcp_agent_card)

    server_json = sub.add_parser(
        "server-json",
        aliases=["server.json"],
        help="export MCP Registry style server.json metadata",
    )
    server_json.add_argument("--output", type=Path)
    server_json.set_defaults(handler=_mcp_server_json)

    governance = sub.add_parser(
        "governance-report",
        help="export a read-only MCP/ACP proposal and event audit report",
    )
    governance.add_argument(
        "--skills-root",
        type=Path,
        help="default: $SKILL_REGISTRY_SKILLS_ROOT or ~/.agents/skills",
    )
    governance.add_argument("--database", type=Path, default=_DEFAULT_DATABASE)
    governance.add_argument("--event-log", type=Path)
    governance.add_argument("--shared-ledger", type=Path)
    governance.add_argument("--output", type=Path)
    governance.set_defaults(handler=_mcp_governance_report)

    export = subparsers.add_parser(
        "export-otel",
        help="export lifecycle events or evaluation records as OTLP/JSON",
    )
    export.add_argument(
        "--source",
        choices=["events", "evaluation", "metrics"],
        required=True,
    )
    export.add_argument("--event-log", type=Path)
    export.add_argument(
        "--skills-root",
        type=Path,
        help="default: $SKILL_REGISTRY_SKILLS_ROOT or ~/.agents/skills",
    )
    export.add_argument("--records-dir", type=Path)
    export.add_argument("--run-id")
    export.add_argument("--trace-dir", type=Path)
    export.add_argument(
        "--since",
        help="ISO8601 timestamp or relative duration (30d/12h/5m)",
    )
    export.add_argument("--include-payload", action="store_true")
    export.add_argument(
        "--skill-name",
        help="skill name attribute for evaluation export (overrides metadata)",
    )
    export.add_argument(
        "--harness-id",
        help="harness id attribute for evaluation export (overrides metadata)",
    )
    export.add_argument(
        "--semconv-version",
        default=GENAI_SEMCONV_VERSION,
        help=(
            "GenAI semantic convention mapping version "
            f"(default and only supported: {GENAI_SEMCONV_VERSION})"
        ),
    )
    export.add_argument("--output", type=Path, required=True)
    export.add_argument("--otlp-endpoint")
    export.set_defaults(handler=_export_otel)
