"""Local OpenAI-completions mock server for real DSH ACP integration tests.

Runs an HTTP server on 127.0.0.1, writes its port to ``--port-file`` and logs
every request JSON object to ``--request-log``. In ``tool`` mode the first
model turn requests one tool call and the follow-up turn returns the final
text, allowing tests to exercise real ACP session/update and permission flows
without external model credentials.
"""

from __future__ import annotations

import argparse
import json
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any


def _chunk(
    model: str,
    delta: dict[str, Any],
    *,
    finish_reason: str | None,
) -> dict[str, Any]:
    return {
        "id": "chatcmpl-mock",
        "object": "chat.completion.chunk",
        "created": 1,
        "model": model,
        "choices": [
            {
                "index": 0,
                "delta": delta,
                "finish_reason": finish_reason,
            }
        ],
    }


def _has_tool_message(payload: dict[str, Any]) -> bool:
    messages = payload.get("messages")
    if not isinstance(messages, list):
        return False
    return any(
        isinstance(message, dict) and message.get("role") == "tool"
        for message in messages
    )


class _Handler(BaseHTTPRequestHandler):
    request_log = Path("requests.log")
    mode = "text"
    tool_name = "bash"
    tool_arguments = '{"command":"printf hi","description":"run test command"}'
    final_text = "READY"
    delay_ms = 0

    def _response_chunks(self, payload: dict[str, Any]) -> list[dict[str, Any]]:
        model = str(payload.get("model", "mock-model"))
        if self.mode == "tool" and not _has_tool_message(payload):
            return [
                _chunk(
                    model,
                    {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "call-1",
                                "type": "function",
                                "function": {
                                    "name": self.tool_name,
                                    "arguments": self.tool_arguments,
                                },
                            }
                        ],
                    },
                    finish_reason="tool_calls",
                ),
                _chunk(
                    model,
                    {},
                    finish_reason=None,
                ),
            ]
        return [
            _chunk(
                model,
                {"role": "assistant", "content": self.final_text},
                finish_reason=None,
            ),
            _chunk(model, {}, finish_reason="stop"),
        ]

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        payload: dict[str, Any] = json.loads(
            self.rfile.read(length).decode("utf-8")
        )
        with self.request_log.open("a", encoding="utf-8") as handle:
            handle.write(
                json.dumps(payload, sort_keys=True, ensure_ascii=False) + "\n"
            )
        if self.delay_ms:
            time.sleep(self.delay_ms / 1000)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        for chunk in self._response_chunks(payload):
            self.wfile.write(
                ("data: " + json.dumps(chunk, ensure_ascii=False) + "\n\n").encode(
                    "utf-8"
                )
            )
            self.wfile.flush()
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()

    def log_message(self, fmt: str, *args: Any) -> None:
        return


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port-file", required=True)
    parser.add_argument("--request-log", required=True)
    parser.add_argument("--mode", choices=["text", "tool"], default="text")
    parser.add_argument("--tool-name", default="bash")
    parser.add_argument(
        "--tool-arguments",
        default='{"command":"printf hi","description":"run test command"}',
    )
    parser.add_argument("--final-text", default="READY")
    parser.add_argument("--delay-ms", type=int, default=0)
    args = parser.parse_args()
    _Handler.request_log = Path(args.request_log)
    _Handler.mode = args.mode
    _Handler.tool_name = args.tool_name
    _Handler.tool_arguments = args.tool_arguments
    _Handler.final_text = args.final_text
    _Handler.delay_ms = args.delay_ms
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    Path(args.port_file).write_text(str(server.server_port), encoding="utf-8")
    server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
