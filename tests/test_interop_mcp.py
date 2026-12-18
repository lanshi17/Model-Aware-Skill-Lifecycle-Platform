"""MCP stdio transport tests driven by line-delimited JSON-RPC."""

from __future__ import annotations

import asyncio
import io
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import BaseModel

from skill_registry.cli import main
from skill_registry.events import EventKind, EventLedger
from skill_registry.interop.mcp_server import (
    MCP_PROTOCOL_VERSION,
    McpServer,
)
from skill_registry.interop.tools import ToolContext, build_surface

_SRC = str(Path(__file__).resolve().parents[1] / "src")


def _write_skill(root: Path, name: str = "alpha") -> Path:
    skill = root / name
    skill.mkdir(parents=True, exist_ok=True)
    (skill / "SKILL.md").write_text(
        "---\n"
        f"name: {name}\n"
        f"description: {name} sample skill.\n"
        "---\n"
        "# Instructions\n\nUse alpha carefully.\n",
        encoding="utf-8",
    )
    return skill


def _seed(tmp_path: Path, **overrides: Any) -> ToolContext:
    root = tmp_path / "skills"
    skill = _write_skill(root)
    assert (
        main(
            [
                "import",
                str(skill),
                "--version",
                "1.0.0",
                "--approve",
                "--reviewer",
                "tester",
                "--repo",
                str(tmp_path / "repo"),
                "--database",
                str(tmp_path / "registry.db"),
            ]
        )
        == 0
    )
    params: dict[str, Any] = {
        "skills_root": root,
        "repo": tmp_path / "repo",
        "database": tmp_path / "registry.db",
        "experiments_db": tmp_path / "experiments.db",
        "event_log": tmp_path / "events.jsonl",
    }
    params.update(overrides)
    return ToolContext(**params)


def _request(
    request_id: Any, method: str, params: dict[str, Any] | None = None
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "jsonrpc": "2.0",
        "id": request_id,
        "method": method,
    }
    if params is not None:
        payload["params"] = params
    return payload


def _call(server: McpServer, message: Any) -> dict[str, Any] | None:
    return server.handle_message(message)


def _structured(result: Any) -> dict[str, Any]:
    value = getattr(result, "structuredContent", None)
    if value is None:
        value = getattr(result, "structured_content", None)
    assert isinstance(value, dict)
    return value


def test_mcp_initialize_tools_and_calls(tmp_path: Path) -> None:
    ctx = _seed(tmp_path)
    server = McpServer(build_surface(ctx))
    assert server.surface.ctx is ctx
    init = _call(
        server,
        _request(
            "init-1",
            "initialize",
            {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "test-client", "version": "0.1"},
            },
        ),
    )
    assert init is not None
    result = init["result"]
    assert result["protocolVersion"] == "2026-07-28"
    assert result["serverInfo"]["name"] == "skill-registry"
    assert result["capabilities"] == {
        "tools": {"listChanged": False},
        "resources": {"subscribe": False, "listChanged": False},
    }
    assert ctx.client_name == "test-client"

    listing = _call(server, _request(2, "tools/list"))
    assert listing is not None
    tools = listing["result"]["tools"]
    assert len(tools) == 10
    by_name = {tool["name"]: tool for tool in tools}
    assert "skill_propose_candidate" not in by_name
    assert by_name["skill_search"]["annotations"] == {
        "readOnlyHint": True,
        "destructiveHint": False,
    }
    assert "inputSchema" in by_name["skill_search"]
    assert "outputSchema" in by_name["skill_search"]
    # Legacy SDKs require Tool.outputSchema to be object-typed; list/root
    # schemas that are not objects must omit it to stay dual-era compatible.
    assert "outputSchema" not in by_name["skill_list"]

    search = _call(
        server,
        _request(
            3,
            "tools/call",
            {"name": "skill_search", "arguments": {"query": "alpha"}},
        ),
    )
    assert search is not None
    call_result = search["result"]
    assert call_result["isError"] is False
    assert call_result["structuredContent"]["hits"][0]["name"] == "alpha"
    assert call_result["content"][0]["type"] == "text"
    assert "alpha" in call_result["content"][0]["text"]

    show = _call(
        server,
        _request(
            4,
            "tools/call",
            {"name": "skill_show", "arguments": {"name": "alpha"}},
        ),
    )
    assert show is not None
    assert show["result"]["structuredContent"]["name"] == "alpha"
    assert "skill alpha record" in show["result"]["content"][0]["text"]

    no_client = _call(server, _request(11, "initialize", {}))
    assert no_client is not None
    assert no_client["result"]["protocolVersion"] == MCP_PROTOCOL_VERSION
    blank_client = _call(
        server,
        _request(
            12,
            "initialize",
            {"clientInfo": {"name": "   "}},
        ),
    )
    assert blank_client is not None
    assert ctx.client_name == "test-client"
    negotiated = _call(
        server,
        _request(
            13,
            "initialize",
            {"protocolVersion": "2025-06-18", "clientInfo": {"name": "legacy"}},
        ),
    )
    assert negotiated is not None
    assert negotiated["result"]["protocolVersion"] == "2025-06-18"
    unknown_version = _call(
        server,
        _request(
            14,
            "initialize",
            {"protocolVersion": "1999-01-01"},
        ),
    )
    assert unknown_version is not None
    assert unknown_version["result"]["protocolVersion"] == MCP_PROTOCOL_VERSION


def test_mcp_enabled_write_tools_and_errors(tmp_path: Path) -> None:
    ctx = _seed(tmp_path, enable_propose=True)
    server = McpServer(build_surface(ctx))
    listing = _call(server, _request(1, "tools/list"))
    assert listing is not None
    names = {tool["name"] for tool in listing["result"]["tools"]}
    assert {
        "skill_propose_candidate",
        "skill_pending_list",
    } <= names
    assert "skill_optimize" not in names

    proposed = _call(
        server,
        _request(
            2,
            "tools/call",
            {
                "name": "skill_propose_candidate",
                "arguments": {
                    "name": "beta",
                    "version": "0.1.0",
                    "files": {
                        "skills/beta/SKILL.md": (
                            "---\n"
                            "name: beta\n"
                            "description: beta skill.\n"
                            "---\n"
                            "# Beta\n"
                        )
                    },
                    "rationale": "add beta",
                },
            },
        ),
    )
    assert proposed is not None
    assert proposed["result"]["isError"] is False
    assert proposed["result"]["structuredContent"]["status"] == "pending"
    pending = _call(
        server,
        _request(
            3,
            "tools/call",
            {"name": "skill_pending_list", "arguments": {}},
        ),
    )
    assert pending is not None
    assert pending["result"]["structuredContent"][0]["name"] == "beta"

    modern = _call(
        server,
        _request(
            "modern-propose",
            "tools/call",
            {
                "name": "skill_propose_candidate",
                "arguments": {
                    "name": "modern",
                    "version": "0.1.0",
                    "files": {
                        "SKILL.md": (
                            "---\n"
                            "name: modern\n"
                            "description: modern skill.\n"
                            "---\n"
                            "# Modern\n"
                        )
                    },
                    "rationale": "modern meta",
                },
                "_meta": {
                    "io.modelcontextprotocol/protocolVersion": (
                        MCP_PROTOCOL_VERSION
                    ),
                    "io.modelcontextprotocol/clientInfo": {
                        "name": "modern-client",
                        "version": "1.0",
                    },
                    "io.modelcontextprotocol/clientCapabilities": {},
                },
            },
        ),
    )
    assert modern is not None
    assert modern["result"]["isError"] is False
    modern_pending = _call(
        server,
        _request(
            4,
            "tools/call",
            {"name": "skill_pending_list", "arguments": {"name": "modern"}},
        ),
    )
    assert modern_pending is not None
    assert (
        modern_pending["result"]["structuredContent"][0]["proposed_by"]
        == "mcp:modern-client"
    )
    assert ctx.client_name is None

    invalid = _call(
        server,
        _request(
            4,
            "tools/call",
            {
                "name": "skill_propose_candidate",
                "arguments": {
                    "name": "bad",
                    "version": "0.1.0",
                    "files": {"skills/bad/README.md": "oops"},
                    "rationale": "x",
                },
            },
        ),
    )
    assert invalid is not None
    assert invalid["result"]["isError"] is True
    assert invalid["result"]["structuredContent"]["findings"]

    schema_error = _call(
        server,
        _request(
            5,
            "tools/call",
            {
                "name": "skill_propose_candidate",
                "arguments": {"name": "bad"},
            },
        ),
    )
    assert schema_error is not None
    assert schema_error["result"]["isError"] is True
    assert "invalid arguments" in schema_error["result"]["content"][0]["text"]

    missing_tool = _call(
        server,
        _request(
            6,
            "tools/call",
            {"name": "skill_show", "arguments": {"name": "missing"}},
        ),
    )
    assert missing_tool is not None
    assert missing_tool["result"]["isError"] is True
    assert "structuredContent" in missing_tool["result"]


def test_mcp_resources_and_rpc_errors(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ctx = _seed(tmp_path)
    server = McpServer(build_surface(ctx))
    resources = _call(server, _request(1, "resources/list"))
    assert resources is not None
    assert resources["result"]["resources"] == [
        {
            "uri": "skill://alpha",
            "name": "alpha",
            "description": "alpha sample skill.",
            "mimeType": "text/markdown",
        }
    ]
    templates = _call(server, _request(2, "resources/templates/list"))
    assert templates is not None
    assert len(templates["result"]["resourceTemplates"]) == 2
    read = _call(
        server,
        _request(3, "resources/read", {"uri": "skill://alpha"}),
    )
    assert read is not None
    contents = read["result"]["contents"]
    assert contents[0]["uri"] == "skill://alpha"
    assert "Use alpha carefully." in contents[0]["text"]

    bad_read = _call(
        server,
        _request(4, "resources/read", {"uri": "skill://missing"}),
    )
    assert bad_read is not None
    assert bad_read["error"]["code"] == -32602
    missing_uri = _call(server, _request(5, "resources/read", {}))
    assert missing_uri is not None
    assert missing_uri["error"]["code"] == -32602

    assert (
        _call(server, {"jsonrpc": "2.0", "method": "notifications/initialized"})
        is None
    )
    assert _call(server, {"jsonrpc": "2.0", "method": "unknown/notification"}) is None
    assert (
        _call(
            server,
            {
                "jsonrpc": "2.0",
                "method": "notifications/initialized",
                "params": [],
            },
        )
        is None
    )
    ping = _call(server, _request("p", "ping"))
    assert ping is not None
    assert ping["result"]["resultType"] == "complete"
    assert ping["result"]["_meta"]["io.modelcontextprotocol/serverInfo"] == {
        "name": "skill-registry",
        "version": "0.1.0",
    }
    unknown_notification = _call(
        server,
        {"jsonrpc": "2.0", "method": "nope"},
    )
    assert unknown_notification is None
    unknown = _call(server, _request(6, "unknown/method"))
    assert unknown is not None
    assert unknown["error"]["code"] == -32601
    not_object = _call(server, [])
    assert not_object is not None and not_object["error"]["code"] == -32600
    no_method = _call(server, {"jsonrpc": "2.0", "id": 7})
    assert no_method is not None and no_method["error"]["code"] == -32600
    bad_params = _call(server, _request(8, "tools/list", []))  # type: ignore[arg-type]
    assert bad_params is not None and bad_params["error"]["code"] == -32602
    bad_tool_name = _call(
        server, _request(9, "tools/call", {"name": "", "arguments": {}})
    )
    assert bad_tool_name is not None and bad_tool_name["error"]["code"] == -32602
    bad_arguments = _call(
        server,
        _request(
            10,
            "tools/call",
            {"name": "skill_list", "arguments": []},
        ),
    )
    assert bad_arguments is not None
    assert bad_arguments["error"]["code"] == -32602
    unknown_tool = _call(
        server,
        _request(
            11,
            "tools/call",
            {"name": "nope", "arguments": {}},
        ),
    )
    assert unknown_tool is not None
    assert unknown_tool["error"]["code"] == -32602
    missing_jsonrpc = _call(server, {"id": 12, "method": "ping"})
    assert missing_jsonrpc is not None
    assert missing_jsonrpc["error"]["code"] == -32600
    wrong_jsonrpc = _call(
        server,
        {"jsonrpc": "1.0", "id": 13, "method": "ping"},
    )
    assert wrong_jsonrpc is not None
    assert wrong_jsonrpc["error"]["code"] == -32600
    null_id = _call(
        server,
        {"jsonrpc": "2.0", "id": None, "method": "ping"},
    )
    assert null_id is not None
    assert null_id["error"]["code"] == -32600
    bad_id = _call(
        server,
        {"jsonrpc": "2.0", "id": {"bad": 1}, "method": "ping"},
    )
    assert bad_id is not None
    assert bad_id["error"]["code"] == -32600
    bool_id = _call(
        server,
        {"jsonrpc": "2.0", "id": True, "method": "ping"},
    )
    assert bool_id is not None
    assert bool_id["error"]["code"] == -32600
    nan_id = _call(
        server,
        {"jsonrpc": "2.0", "id": float("nan"), "method": "ping"},
    )
    assert nan_id is not None
    assert nan_id["error"]["code"] == -32600

    parse_error = server._handle_line("{not json")
    assert parse_error is not None
    assert parse_error["error"]["code"] == -32700
    capsys.readouterr()


class _SummaryOutput(BaseModel):
    summary: str


def test_mcp_tool_output_with_summary_field_and_resource_failure(
    tmp_path: Path,
) -> None:
    ctx = _seed(tmp_path)
    surface = build_surface(ctx)
    fake_surface = SimpleNamespace(
        ctx=ctx,
        get=lambda name: surface.get(name),
        call=lambda name, arguments: _SummaryOutput(summary="optimizer done"),
        definitions=surface.definitions,
        resource_templates=surface.resource_templates,
        resources=surface.resources,
        read_resource=surface.read_resource,
    )
    server = McpServer(fake_surface)  # type: ignore[arg-type]
    result = _call(
        server,
        _request(
            1,
            "tools/call",
            {"name": "skill_list", "arguments": {}},
        ),
    )
    assert result is not None
    assert result["result"]["structuredContent"] == {"summary": "optimizer done"}
    assert result["result"]["content"][0]["text"] == '{"summary": "optimizer done"}'

    class _BrokenSurface:
        def __init__(self, context: ToolContext) -> None:
            self.ctx = context

        def resources(self) -> tuple[dict[str, Any], ...]:
            from skill_registry.interop.tools import ToolError

            raise ToolError("no registry")

    broken = McpServer(_BrokenSurface(ctx))  # type: ignore[arg-type]
    listed = _call(broken, _request(2, "resources/list"))
    assert listed is not None and listed["error"]["code"] == -32602


def test_mcp_modern_discover_and_per_request_meta(tmp_path: Path) -> None:
    ctx = _seed(tmp_path)
    server = McpServer(build_surface(ctx))
    meta = {
        "io.modelcontextprotocol/protocolVersion": MCP_PROTOCOL_VERSION,
        "io.modelcontextprotocol/clientInfo": {
            "name": "modern-client",
            "version": "1.0",
        },
        "io.modelcontextprotocol/clientCapabilities": {},
    }
    discover = _call(
        server,
        _request("d1", "server/discover", {"_meta": meta}),
    )
    assert discover is not None
    result = discover["result"]
    assert result["resultType"] == "complete"
    assert result["supportedVersions"] == [MCP_PROTOCOL_VERSION]
    assert result["capabilities"]["tools"] == {"listChanged": False}
    assert result["ttlMs"] == 0
    assert result["cacheScope"] == "private"
    assert result["_meta"]["io.modelcontextprotocol/serverInfo"] == {
        "name": "skill-registry",
        "version": "0.1.0",
    }
    assert "instructions" in result
    assert ctx.client_name is None

    listed = _call(
        server,
        _request("d2", "tools/list", {"_meta": meta}),
    )
    assert listed is not None
    assert listed["result"]["resultType"] == "complete"
    assert listed["result"]["ttlMs"] == 0
    assert listed["result"]["cacheScope"] == "private"
    no_client_meta = {
        "io.modelcontextprotocol/protocolVersion": MCP_PROTOCOL_VERSION,
        "io.modelcontextprotocol/clientCapabilities": {},
    }
    no_client_listed = _call(
        server,
        _request("d2b", "tools/list", {"_meta": no_client_meta}),
    )
    assert no_client_listed is not None
    assert no_client_listed["result"]["resultType"] == "complete"
    bad_client = _call(
        server,
        _request(
            "d2c",
            "tools/list",
            {"_meta": {**meta, "io.modelcontextprotocol/clientInfo": "bad"}},
        ),
    )
    assert bad_client is not None
    assert bad_client["result"]["resultType"] == "complete"
    resources = _call(
        server,
        _request("d3", "resources/list", {"_meta": meta}),
    )
    assert resources is not None
    assert resources["result"]["ttlMs"] == 0
    templates = _call(
        server,
        _request("d4", "resources/templates/list", {"_meta": meta}),
    )
    assert templates is not None
    assert templates["result"]["cacheScope"] == "private"
    read = _call(
        server,
        _request(
            "d5",
            "resources/read",
            {"uri": "skill://alpha", "_meta": meta},
        ),
    )
    assert read is not None
    assert read["result"]["ttlMs"] == 0
    assert read["result"]["cacheScope"] == "private"

    missing_caps = _call(
        server,
        _request(
            "bad-1",
            "tools/list",
            {
                "_meta": {
                    "io.modelcontextprotocol/protocolVersion": (
                        MCP_PROTOCOL_VERSION
                    )
                }
            },
        ),
    )
    assert missing_caps is not None
    assert missing_caps["error"]["code"] == -32602
    missing_version = _call(
        server,
        _request(
            "bad-2",
            "tools/list",
            {
                "_meta": {
                    "io.modelcontextprotocol/clientCapabilities": {}
                }
            },
        ),
    )
    assert missing_version is not None
    assert missing_version["error"]["code"] == -32602
    unsupported = _call(
        server,
        _request(
            "bad-3",
            "tools/list",
            {
                "_meta": {
                    "io.modelcontextprotocol/protocolVersion": "2025-11-25",
                    "io.modelcontextprotocol/clientCapabilities": {},
                }
            },
        ),
    )
    assert unsupported is not None
    assert unsupported["error"]["code"] == -32022
    assert unsupported["error"]["data"] == {
        "supported": [MCP_PROTOCOL_VERSION],
        "requested": "2025-11-25",
    }


def test_mcp_serve_stream_and_stdin_close(tmp_path: Path) -> None:
    ctx = _seed(tmp_path)
    server = McpServer(build_surface(ctx))
    messages = [
        "",
        json.dumps(_request(1, "initialize", {"clientInfo": {"name": "stdio"}})),
        json.dumps(_request(2, "tools/list")),
        "not-json",
        json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
        json.dumps(_request(3, "resources/list")),
    ]
    stdout = io.StringIO()
    assert server.serve(stdin=io.StringIO("\n".join(messages) + "\n"), stdout=stdout) == 0
    lines = [json.loads(line) for line in stdout.getvalue().splitlines()]
    assert len(lines) == 4
    assert lines[0]["id"] == 1
    assert lines[1]["id"] == 2
    assert lines[2]["error"]["code"] == -32700
    assert lines[3]["id"] == 3


def _run_server_cli(
    args: list[str], input_text: str
) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = _SRC
    return subprocess.run(
        [
            sys.executable,
            "-c",
            "from skill_registry.cli import main; raise SystemExit(main())",
            "mcp",
            "serve",
            *args,
        ],
        input=input_text,
        capture_output=True,
        text=True,
        timeout=30,
        env=env,
    )


def test_mcp_cli_subprocess_stdio_exit_and_flags(tmp_path: Path) -> None:
    ctx = _seed(tmp_path)
    base = [
        "--skills-root",
        str(ctx.skills_root),
        "--event-log",
        str(ctx.event_log),
        "--repo",
        str(ctx.repo),
        "--database",
        str(ctx.database),
        "--experiments-db",
        str(ctx.experiments_db),
    ]
    requests = "\n".join(
        [
            json.dumps(
                _request(
                    1,
                    "initialize",
                    {
                        "protocolVersion": MCP_PROTOCOL_VERSION,
                        "clientInfo": {"name": "cli-client"},
                    },
                )
            ),
            json.dumps(_request(2, "tools/list")),
            json.dumps(
                _request(
                    3,
                    "tools/call",
                    {"name": "skill_search", "arguments": {"query": "alpha"}},
                )
            ),
            json.dumps(_request(4, "resources/read", {"uri": "skill://alpha"})),
        ]
    ) + "\n"
    completed = _run_server_cli(base, requests)
    assert completed.returncode == 0, completed.stderr
    assert completed.stderr == ""
    responses = [
        json.loads(line)
        for line in completed.stdout.splitlines()
    ]
    assert [item["id"] for item in responses] == [1, 2, 3, 4]
    names = {tool["name"] for tool in responses[1]["result"]["tools"]}
    assert len(names) == 10
    assert responses[2]["result"]["structuredContent"]["hits"]
    assert responses[3]["result"]["contents"][0]["text"]

    enabled = _run_server_cli(
        base
        + [
            "--enable-propose",
            "--enable-optimize",
            "--optimizer-command",
            f"{sys.executable} -c pass",
        ],
        json.dumps(_request(1, "tools/list")) + "\n",
    )
    assert enabled.returncode == 0, enabled.stderr
    tools = json.loads(enabled.stdout.splitlines()[0])["result"]["tools"]
    tool_names = {tool["name"] for tool in tools}
    assert {
        "skill_propose_candidate",
        "skill_pending_list",
        "skill_optimize",
    } <= tool_names
    optimize = next(tool for tool in tools if tool["name"] == "skill_optimize")
    assert optimize["annotations"] == {
        "readOnlyHint": False,
        "destructiveHint": False,
    }

    # stdin closes immediately -> exit code 0.
    empty = _run_server_cli(base, "")
    assert empty.returncode == 0
    assert empty.stdout == ""


def test_mcp_cli_startup_validation(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base = [
        "mcp",
        "serve",
        "--skills-root",
        str(tmp_path / "skills"),
        "--repo",
        str(tmp_path / "repo"),
        "--database",
        str(tmp_path / "registry.db"),
        "--experiments-db",
        str(tmp_path / "exp.db"),
    ]
    assert main([*base, "--enable-optimize"]) == 1
    assert "--enable-optimize requires" in capsys.readouterr().err
    assert (
        main(
            [
                *base,
                "--enable-optimize",
                "--optimizer-timeout",
                "0",
                "--optimizer-command",
                "true",
            ]
        )
        == 1
    )
    assert "must be positive" in capsys.readouterr().err
    assert main([*base, "--optimizer-command", "'"]) == 1
    assert "invalid --optimizer-command" in capsys.readouterr().err
    assert main([*base, "--optimizer-command", "   "]) == 1
    assert "non-empty" in capsys.readouterr().err


def test_mcp_cli_serve_in_process_uses_default_skills_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    stdout = io.StringIO()
    monkeypatch.setattr(sys, "stdout", stdout)
    assert (
        main(
            [
                "mcp",
                "serve",
                "--event-log",
                str(tmp_path / "events.jsonl"),
                "--task-set-root",
                str(tmp_path),
            ]
        )
        == 0
    )
    assert stdout.getvalue() == ""


def test_mcp_official_sdk_consistency(tmp_path: Path) -> None:
    mcp = pytest.importorskip(
        "mcp", reason="official mcp SDK is not installed in this environment"
    )
    client_cls = getattr(mcp, "Client", None)
    params_cls = getattr(mcp, "StdioServerParameters", None)
    if client_cls is None or params_cls is None:
        pytest.skip("installed mcp SDK lacks the modern Client API")
    ctx = _seed(tmp_path)
    events_path = tmp_path / "sdk-events.jsonl"
    server = params_cls(
        command=sys.executable,
        args=[
            "-c",
            "from skill_registry.cli import main; raise SystemExit(main())",
            "mcp",
            "serve",
            "--skills-root",
            str(ctx.skills_root),
            "--repo",
            str(ctx.repo),
            "--database",
            str(ctx.database),
            "--experiments-db",
            str(ctx.experiments_db),
            "--event-log",
            str(events_path),
        ],
        env={**os.environ, "PYTHONPATH": _SRC},
        cwd=str(tmp_path),
    )

    async def exercise(mode: str) -> None:
        async with client_cls(server, mode=mode) as client:
            tools = await client.list_tools()
            assert len(tools.tools) == 10
            resources = await client.list_resources()
            assert [str(item.uri) for item in resources.resources] == [
                "skill://alpha"
            ]
            templates = await client.list_resource_templates()
            template_items = getattr(
                templates,
                "resourceTemplates",
                getattr(templates, "resource_templates", []),
            )
            assert [
                getattr(
                    item,
                    "uriTemplate",
                    getattr(item, "uri_template", ""),
                )
                for item in template_items
            ] == ["skill://{name}", "skill://{name}/{path}"]
            search = await client.call_tool(
                "skill_search", {"query": "alpha"}
            )
            structured = _structured(search)
            assert structured["hits"][0]["name"] == "alpha"
            read = await client.call_tool(
                "skill_read", {"name": "alpha"}
            )
            structured = _structured(read)
            assert structured["name"] == "alpha"
            resource = await client.read_resource("skill://alpha")
            assert "Use alpha carefully." in resource.contents[0].text

    asyncio.run(exercise("2026-07-28"))
    asyncio.run(exercise("legacy"))
    events = EventLedger(events_path).read()
    assert (
        len(
            [
                event
                for event in events
                if event.event is EventKind.SKILL_SEARCH
            ]
        )
        == 2
    )
    assert (
        len(
            [
                event
                for event in events
                if event.event is EventKind.SKILL_READ
            ]
        )
        == 4
    )
