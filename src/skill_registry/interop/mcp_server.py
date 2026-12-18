"""Minimal MCP stdio server (pinned specification ``2026-07-28``).

Implements newline-delimited JSON-RPC 2.0 over stdio with the ``tools`` and
``resources`` capabilities. The wire method names, error codes, and handshake
fields track the ``2026-07-28`` MCP schema. No network transport, prompts,
sampling, or elicitation is exposed; write tools only stage pending candidates
when explicitly enabled at server startup.
"""

from __future__ import annotations

import json
import math
import sys
from typing import Any, TextIO

from pydantic import ValidationError

from skill_registry import __version__
from skill_registry.interop.tools import ToolError, ToolSurface

MCP_PROTOCOL_VERSION = "2026-07-28"
SERVER_NAME = "skill-registry"
_SUPPORTED_PROTOCOL_VERSIONS = (
    MCP_PROTOCOL_VERSION,
    "2025-11-25",
    "2025-06-18",
    "2025-03-26",
    "2024-11-05",
)

_PARSE_ERROR = -32700
_INVALID_REQUEST = -32600
_METHOD_NOT_FOUND = -32601
_INVALID_PARAMS = -32602
_INTERNAL_ERROR = -32603
_UNSUPPORTED_PROTOCOL_VERSION = -32022

_SERVER_INFO_KEY = "io.modelcontextprotocol/serverInfo"
_PROTOCOL_VERSION_KEY = "io.modelcontextprotocol/protocolVersion"
_CLIENT_INFO_KEY = "io.modelcontextprotocol/clientInfo"
_CLIENT_CAPABILITIES_KEY = "io.modelcontextprotocol/clientCapabilities"
_MODERN_META_KEYS = (
    _PROTOCOL_VERSION_KEY,
    _CLIENT_INFO_KEY,
    _CLIENT_CAPABILITIES_KEY,
)
_MISSING = object()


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
        raw_id = message.get("id", _MISSING)
        if raw_id is _MISSING:
            request_id = None
            is_notification = True
        elif not _valid_request_id(raw_id):
            return _error(
                None,
                _INVALID_REQUEST,
                "id must be a string or number",
            )
        else:
            request_id = raw_id
            is_notification = False
        if message.get("jsonrpc") != "2.0":
            return _error(
                request_id,
                _INVALID_REQUEST,
                "jsonrpc must be 2.0",
            )
        method = message.get("method")
        if not isinstance(method, str) or not method:
            return _error(request_id, _INVALID_REQUEST, "method must be a string")
        params = message.get("params")
        if params is None:
            params = {}
        if not isinstance(params, dict):
            if is_notification:
                return None
            return _error(request_id, _INVALID_PARAMS, "params must be an object")
        modern_meta = _modern_meta(params)
        if modern_meta is not None:
            invalid = _validate_modern_meta(modern_meta, request_id)
            if invalid is not None:
                return invalid
            previous = self._surface.ctx.client_name
            self._surface.ctx.client_name = _modern_client_name(modern_meta)
            try:
                response = self._dispatch(
                    method, params, request_id, is_notification
                )
            finally:
                self._surface.ctx.client_name = previous
        else:
            response = self._dispatch(
                method, params, request_id, is_notification
            )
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
        if method == "server/discover":
            return self._discover(request_id)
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
                    ),
                    "ttlMs": 0,
                    "cacheScope": "private",
                },
            )
        if method == "resources/read":
            return self._resources_read(params, request_id)
        if is_notification:
            return None
        return None

    def _discover(self, request_id: Any) -> dict[str, Any]:
        return _result(
            request_id,
            {
                "resultType": "complete",
                "supportedVersions": [MCP_PROTOCOL_VERSION],
                "capabilities": self.capabilities(),
                "instructions": (
                    "Read installed Agent Skills, search them, and read "
                    "their files through SkillRegistry's read-only tools."
                ),
                "_meta": {
                    _SERVER_INFO_KEY: {
                        "name": SERVER_NAME,
                        "version": __version__,
                    }
                },
                "ttlMs": 0,
                "cacheScope": "private",
            },
        )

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
                "protocolVersion": _negotiated_protocol_version(params),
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
            ],
            "ttlMs": 0,
            "cacheScope": "private",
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
            return _error(request_id, _INVALID_PARAMS, str(exc))
        return _result(
            request_id,
            {
                "resources": resources,
                "ttlMs": 0,
                "cacheScope": "private",
            },
        )

    def _resources_read(
        self, params: dict[str, Any], request_id: Any
    ) -> dict[str, Any]:
        uri = params.get("uri")
        if not isinstance(uri, str) or not uri:
            return _error(request_id, _INVALID_PARAMS, "uri is required")
        try:
            output = self._surface.read_resource(uri)
        except ToolError as exc:
            return _error(request_id, _INVALID_PARAMS, str(exc))
        result = output.model_dump(mode="json")
        result["ttlMs"] = 0
        result["cacheScope"] = "private"
        return _result(request_id, result)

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
    message: str, structured: dict[str, Any]
) -> dict[str, Any]:
    return {
        "content": [{"type": "text", "text": message}],
        "structuredContent": structured,
        "isError": True,
    }


def _modern_meta(params: dict[str, Any]) -> dict[str, Any] | None:
    meta = params.get("_meta")
    if isinstance(meta, dict) and any(
        key in meta for key in _MODERN_META_KEYS
    ):
        return meta
    return None


def _valid_request_id(value: Any) -> bool:
    if isinstance(value, str):
        return True
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return True
    return isinstance(value, float) and math.isfinite(value)


def _validate_modern_meta(
    meta: dict[str, Any], request_id: Any
) -> dict[str, Any] | None:
    requested = meta.get(_PROTOCOL_VERSION_KEY)
    if not isinstance(requested, str) or not requested.strip():
        return _error(
            request_id,
            _INVALID_PARAMS,
            f"missing _meta.{_PROTOCOL_VERSION_KEY}",
        )
    if requested != MCP_PROTOCOL_VERSION:
        return _error(
            request_id,
            _UNSUPPORTED_PROTOCOL_VERSION,
            f"unsupported protocol version {requested!r}",
            data={
                "supported": [MCP_PROTOCOL_VERSION],
                "requested": requested,
            },
        )
    capabilities = meta.get(_CLIENT_CAPABILITIES_KEY)
    if not isinstance(capabilities, dict):
        return _error(
            request_id,
            _INVALID_PARAMS,
            f"missing _meta.{_CLIENT_CAPABILITIES_KEY}",
        )
    return None


def _modern_client_name(meta: dict[str, Any]) -> str | None:
    client = meta.get(_CLIENT_INFO_KEY)
    if not isinstance(client, dict):
        return None
    name = client.get("name")
    if isinstance(name, str) and name.strip():
        return name.strip()
    return None


def _negotiated_protocol_version(params: dict[str, Any]) -> str:
    requested = params.get("protocolVersion")
    if (
        isinstance(requested, str)
        and requested in _SUPPORTED_PROTOCOL_VERSIONS
    ):
        return requested
    return MCP_PROTOCOL_VERSION


def _result(request_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    enriched = dict(result)
    enriched.setdefault("resultType", "complete")
    enriched.setdefault(
        "_meta",
        {
            _SERVER_INFO_KEY: {
                "name": SERVER_NAME,
                "version": __version__,
            }
        },
    )
    return {"jsonrpc": "2.0", "id": request_id, "result": enriched}


def _error(
    request_id: Any,
    code: int,
    message: str,
    *,
    data: dict[str, Any] | None = None,
) -> dict[str, Any]:
    error: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        error["data"] = data
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": error,
    }


def serve_stdio(surface: ToolSurface) -> int:
    """Run the MCP server on stdio until stdin closes."""
    return McpServer(surface).serve()
