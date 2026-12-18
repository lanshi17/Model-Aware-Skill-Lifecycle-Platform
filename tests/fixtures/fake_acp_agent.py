"""Minimal stdlib ACP v1 agent used by interop tests."""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from typing import Any


def _send(payload: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def _log_method(message: dict[str, Any]) -> None:
    path = os.environ.get("FAKE_ACP_METHOD_LOG")
    if path:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(
                json.dumps(
                    {
                        "method": message.get("method"),
                        "id": message.get("id"),
                        "params": message.get("params"),
                    }
                )
                + "\n"
            )


def _read() -> dict[str, Any] | None:
    line = sys.stdin.readline()
    if not line:
        return None
    payload: Any = json.loads(line)
    if not isinstance(payload, dict):
        return None
    result: dict[str, Any] = {}
    for key, value in payload.items():
        result[str(key)] = value
    return result


def _result(request_id: Any, result: Any) -> None:
    _send({"jsonrpc": "2.0", "id": request_id, "result": result})


def _notify(method: str, params: dict[str, Any]) -> None:
    _send({"jsonrpc": "2.0", "method": method, "params": params})


def _update(session_id: str, update: dict[str, Any]) -> None:
    _notify(
        "session/update",
        {"sessionId": session_id, "update": update},
    )


def _wait_for_response(request_id: Any) -> dict[str, Any] | None:
    while True:
        message = _read()
        if message is None:
            return None
        if message.get("id") == request_id and "method" not in message:
            return message


def _permission_flow(session_id: str, mode: str) -> None:
    request_id = 9001
    options = [
        {"optionId": "allow-once", "name": "Allow once", "kind": "allow_once"},
        {"optionId": "reject-once", "name": "Reject once", "kind": "reject_once"},
    ]
    if mode == "permission-cancelled":
        options = [{"optionId": "mystery", "name": "Mystery"}]
    elif mode == "permission-no-id":
        options = [{"name": "Reject it", "kind": "reject_once"}]
    elif mode == "permission-name-fallback":
        options = [{"optionId": "r1", "name": "Reject this"}]
    _send(
        {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": "session/request_permission",
            "params": {
                "sessionId": session_id,
                "toolCall": {"toolCallId": "perm-1", "title": "write file"},
                "options": options,
            },
        }
    )
    response = _wait_for_response(request_id)
    outcome: dict[str, Any] = {}
    if response and isinstance(response.get("result"), dict):
        raw_outcome = response["result"].get("outcome")
        if isinstance(raw_outcome, dict):
            outcome = raw_outcome
    selected = outcome.get("optionId") if isinstance(outcome, dict) else None
    _update(
        session_id,
        {
            "sessionUpdate": "agent_message_chunk",
            "content": {
                "type": "text",
                "text": f"permission={selected or outcome.get('outcome')}",
            },
        },
    )
    if mode == "permission-two":
        _permission_flow(session_id, "permission")


def _fs_flow(session_id: str) -> None:
    request_id = 9002
    _send(
        {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": "fs/read_text_file",
            "params": {"sessionId": session_id, "path": "/etc/passwd"},
        }
    )
    response = _wait_for_response(request_id)
    code = None
    if response and isinstance(response.get("error"), dict):
        code = response["error"].get("code")
    _update(
        session_id,
        {
            "sessionUpdate": "agent_message_chunk",
            "content": {"type": "text", "text": f"fs-error={code}"},
        },
    )


def _normal_updates(session_id: str) -> None:
    _update(
        session_id,
        {
            "sessionUpdate": "agent_message_chunk",
            "content": {"type": "text", "text": "Hello "},
        },
    )
    _update(
        session_id,
        {
            "sessionUpdate": "tool_call",
            "toolCallId": "call-1",
            "title": "read_file",
            "kind": "read",
            "status": "in_progress",
        },
    )
    _update(
        session_id,
        {
            "sessionUpdate": "tool_call_update",
            "toolCallId": "call-1",
            "status": "completed",
        },
    )
    _update(
        session_id,
        {
            "sessionUpdate": "tool_call",
            "toolCallId": "call-2",
            "kind": "search",
            "status": "completed",
        },
    )
    _update(
        session_id,
        {
            "sessionUpdate": "usage_update",
            "usage": {"input_tokens": 10, "output_tokens": 4},
        },
    )
    _update(
        session_id,
        {
            "sessionUpdate": "agent_message_chunk",
            "content": {"type": "text", "text": "world"},
        },
    )


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", default="normal")
    args = parser.parse_args()
    mode = args.mode
    session_id = "session-1"
    pending: dict[Any, str] = {}
    while True:
        message = _read()
        if message is None:
            return 0
        if "method" not in message:
            continue
        method = message["method"]
        _log_method(message)
        request_id = message.get("id")
        params = message.get("params") or {}
        if method == "initialize":
            if mode == "init-error":
                _send(
                    {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "error": {"code": -32000, "message": "init failed"},
                    }
                )
                continue
            capabilities: dict[str, Any] = {
                "sessionCapabilities": {"close": {}}
            }
            if mode == "no-close-capability":
                capabilities = {}
            _result(
                request_id,
                {
                    "protocolVersion": 1,
                    "agentCapabilities": capabilities,
                    "agentInfo": {"name": "fake-acp", "version": "0.1.0"},
                },
            )
        elif method == "session/new":
            if mode == "no-session-id":
                _result(request_id, {})
                continue
            pending[request_id] = str(params.get("cwd"))
            _result(request_id, {"sessionId": session_id})
        elif method == "session/prompt":
            if mode == "cancel-log":
                continue
            if mode == "sleep":
                time.sleep(30)
            if mode == "exit":
                return 3
            if mode == "invalid-json":
                sys.stdout.write("this is not json\n")
                sys.stdout.flush()
                continue
            if mode == "list-message":
                sys.stdout.write("[]\n")
                sys.stdout.flush()
                continue
            if mode == "invalid-message":
                _send({"jsonrpc": "2.0"})
                continue
            if mode == "wrong-id":
                _send(
                    {
                        "jsonrpc": "2.0",
                        "id": 99999,
                        "result": {"stopReason": "wrong"},
                    }
                )
            if mode == "protocol-error":
                _send(
                    {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "error": {"code": -32000, "message": "prompt failed"},
                    }
                )
                continue
            if mode == "non-object-result":
                _result(request_id, [])
                continue
            if mode.startswith("permission"):
                _permission_flow(session_id, mode)
            if mode == "fs":
                _fs_flow(session_id)
            if mode in {"normal", "long-text", "no-close-capability"}:
                if mode == "long-text":
                    _update(
                        session_id,
                        {
                            "sessionUpdate": "agent_message_chunk",
                            "content": {"type": "text", "text": "x" * 20000},
                        },
                    )
                else:
                    _normal_updates(session_id)
            if mode == "no-stop-reason":
                _result(request_id, {})
                continue
            if mode == "huge-message":
                _send(
                    {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "result": {"stopReason": "end_turn"},
                        "padding": "x" * (1024 * 1024),
                    }
                )
                continue
            if mode == "usage-update":
                _update(
                    session_id,
                    {
                        "sessionUpdate": "usage_update",
                        "input_tokens": 3,
                    },
                )
                _result(request_id, {"stopReason": "end_turn"})
                continue
            if mode == "direct-update":
                _notify(
                    "session/update",
                    {
                        "sessionId": session_id,
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": "direct"},
                    },
                )
                _result(request_id, {"stopReason": "end_turn"})
                continue
            if mode == "bad-usage":
                _update(
                    session_id,
                    {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": "bad"},
                        "usage": {"cost": float("nan")},
                    },
                )
            if mode == "usage-cost":
                _normal_updates(session_id)
                _update(
                    session_id,
                    {
                        "sessionUpdate": "usage_update",
                        "usage": {"cost_usd": 0.5},
                    },
                )
                _result(
                    request_id,
                    {"stopReason": "end_turn", "usage": {"cost_usd": 0.5}},
                )
                continue
            _result(
                request_id,
                {
                    "stopReason": "end_turn",
                    "usage": {"input_tokens": 10, "output_tokens": 4},
                },
            )
        elif method == "session/close":
            _result(request_id, {})
        elif method == "session/cancel" and mode == "cancel-log":
            time.sleep(30)


if __name__ == "__main__":
    raise SystemExit(main())
