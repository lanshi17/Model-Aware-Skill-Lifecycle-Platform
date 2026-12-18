"""Minimal MCP stdio server (pinned specification ``2026-07-28``).

Implements newline-delimited JSON-RPC 2.0 over stdio with the ``tools`` and
``resources`` capabilities. The wire method names, error codes, and handshake
fields track the ``2026-07-28`` MCP schema. No network transport, prompts,
sampling, or elicitation is exposed; write tools only stage pending candidates
when explicitly enabled at server startup.
"""

from __future__ import annotations

import json
import sys
from typing import Any, TextIO

from pydantic import ValidationError

from skill_registry import __version__
from skill_registry.interop.tools import ToolError, ToolSurface

MCP_PROTOCOL_VERSION = "2026-07-28"
SERVER_NAME = "skill-registry"

_PARSE_ERROR = -32700
_INVALID_REQUEST = -32600
_METHOD_NOT_FOUND = -32601
_INVALID_PARAMS = -32602
_INTERNAL_ERROR = -32603
_RESOURCE_NOT_FOUND = -32002


class McpServer:
    """JSON-RPC 2.0 MCP server bound to one :class:`ToolSurface`."""

    def __init__(self, surface: ToolSurface) -> None:
        self._surface = surface

    @property
    def surface(self) -> ToolSurface:
        return self._surface

    def capabilities(self) -> dict[str, Any]:
        return {
            "tools": {"listChanged": False},
            "resources": {"subscribe": False, "listChanged": False},
        }

    def handle_message(self, message: Any) -> dict[str, Any] | None:
        if not isinstance(message, dict):
            return _error(None, _INVALID_REQUEST, "request must be an object")
        request_id = message.get("id")
        method = message.get("method")
        if not isinstance(method, str) or not method:
            return _error(request_id, _INVALID_REQUEST, "method must be a string")
        params = message.get("params")
        if params is None:
            params = {}
        is_notification = "id" not in message
        if not isinstance(params, dict):
            if is_notification:
                return None
            return _error(request_id, _INVALID_PARAMS, "params must be an object")
        response = self._dispatch(method, params, request_id, is_notification)
        if is_notification:
            return None
        if response is None:
            return _error(
                request_id,
                _METHOD_NOT_FOUND,
                f"unknown method {method!r}",
            )
        return response

    def _dispatch(
        self,
        method: str,
        params: dict[str, Any],
        request_id: Any,
        is_notification: bool,
    ) -> dict[str, Any] | None:
        if method == "initialize":
            return self._initialize(params, request_id)
        if method == "notifications/initialized":
            return None
        if method == "ping":
            return _result(request_id, {})
        if method == "tools/list":
            return _result(request_id, self._tools_list())
        if method == "tools/call":
            return self._tools_call(params, request_id)
        if method == "resources/list":
            return self._resources_list(request_id)
        if method == "resources/templates/list":
            return _result(
                request_id,
                {
                    "resourceTemplates": list(
                        self._surface.resource_templates()
                    )
                },
            )
        if method == "resources/read":
            return self._resources_read(params, request_id)
        if is_notification:
            return None
        return None

    def _initialize(
        self, params: dict[str, Any], request_id: Any
    ) -> dict[str, Any]:
        client = params.get("clientInfo")
        if isinstance(client, dict):
            name = client.get("name")
            if isinstance(name, str) and name.strip():
                self._surface.ctx.client_name = name.strip()
        return _result(
            request_id,
            {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": self.capabilities(),
                "serverInfo": {
                    "name": SERVER_NAME,
                    "version": __version__,
                },
            },
        )

    def _tools_list(self) -> dict[str, Any]:
        return {
            "tools": [
                definition.mcp_definition()
                for definition in self._surface.definitions()
            ]
        }

    def _tools_call(
        self, params: dict[str, Any], request_id: Any
    ) -> dict[str, Any]:
        name = params.get("name")
        arguments = params.get("arguments", {})
        if not isinstance(name, str) or not name:
            return _error(request_id, _INVALID_PARAMS, "tool name is required")
        if not isinstance(arguments, dict):
            return _error(
                request_id, _INVALID_PARAMS, "tool arguments must be an object"
            )
        definition = self._surface.get(name)
        if definition is None:
            return _error(
                request_id, _INVALID_PARAMS, f"unknown tool {name!r}"
            )
        try:
            output = self._surface.call(name, arguments)
        except ValidationError as exc:
            return _result(
                request_id,
                _tool_error_result(
                    f"invalid arguments for {name}: {exc}",
                    {"error": str(exc)},
                ),
            )
        except ToolError as exc:
            structured: dict[str, Any] = {"error": str(exc)}
            if exc.findings:
                structured["findings"] = [
                    finding.model_dump(mode="json")
                    for finding in exc.findings
                ]
            return _result(
                request_id,
                _tool_error_result(str(exc), structured),
            )
        dumped = output.model_dump(mode="json")
        summary_attr = getattr(output, "summary", None)
        text = (
            summary_attr()
            if callable(summary_attr)
            else json.dumps(dumped, ensure_ascii=False, sort_keys=True)
        )
        return _result(
            request_id,
            {
                "content": [{"type": "text", "text": text}],
                "structuredContent": dumped,
                "isError": False,
            },
        )

    def _resources_list(self, request_id: Any) -> dict[str, Any]:
        try:
            resources = list(self._surface.resources())
        except ToolError as exc:
            return _error(request_id, _RESOURCE_NOT_FOUND, str(exc))
        return _result(request_id, {"resources": resources})

    def _resources_read(
        self, params: dict[str, Any], request_id: Any
    ) -> dict[str, Any]:
        uri = params.get("uri")
        if not isinstance(uri, str) or not uri:
            return _error(request_id, _INVALID_PARAMS, "uri is required")
        try:
            output = self._surface.read_resource(uri)
        except ToolError as exc:
            return _error(request_id, _RESOURCE_NOT_FOUND, str(exc))
        return _result(request_id, output.model_dump(mode="json"))

    def serve(
        self, stdin: TextIO | None = None, stdout: TextIO | None = None
    ) -> int:
        input_stream = sys.stdin if stdin is None else stdin
        output_stream = sys.stdout if stdout is None else stdout
        for line in input_stream:
            if not line.strip():
                continue
            response = self._handle_line(line)
            if response is None:
                continue
            output_stream.write(
                json.dumps(
                    response,
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
                + "\n"
            )
            output_stream.flush()
        return 0

    def _handle_line(self, line: str) -> dict[str, Any] | None:
        try:
            payload: Any = json.loads(line)
        except json.JSONDecodeError as exc:
            return _error(None, _PARSE_ERROR, f"parse error: {exc}")
        try:
            return self.handle_message(payload)
        except Exception as exc:  # pragma: no cover - defensive boundary
            print(f"mcp server error: {exc}", file=sys.stderr)
            request_id = (
                payload.get("id") if isinstance(payload, dict) else None
            )
            return _error(request_id, _INTERNAL_ERROR, str(exc))


def _tool_error_result(
    message: str, structured: dict[str, Any] | None = None
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "content": [{"type": "text", "text": message}],
        "isError": True,
    }
    if structured is not None:
        result["structuredContent"] = structured
    return result


def _result(request_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def _error(
    request_id: Any, code: int, message: str
) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": {"code": code, "message": message},
    }


def serve_stdio(surface: ToolSurface) -> int:
    """Run the MCP server on stdio until stdin closes."""
    return McpServer(surface).serve()
