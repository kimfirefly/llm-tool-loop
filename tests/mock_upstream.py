from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

TEST_KEY = "test-" + "k" * 32


def text_response(text: str, usage: dict[str, int] | None = None) -> tuple[int, dict[str, Any]]:
    message: dict[str, Any] = {"role": "assistant", "content": text}
    return 200, {
        "id": "chatcmpl-mock",
        "object": "chat.completion",
        "created": 1700000000,
        "model": "mock-model",
        "choices": [{"index": 0, "message": message, "finish_reason": "stop"}],
        "usage": usage or {"prompt_tokens": 10, "completion_tokens": 4, "total_tokens": 14},
    }


def tool_response(calls: list[dict[str, Any]]) -> tuple[int, dict[str, Any]]:
    return 200, {
        "id": "chatcmpl-tools",
        "object": "chat.completion",
        "created": 1700000000,
        "model": "mock-model",
        "choices": [{
            "index": 0,
            "message": {"role": "assistant", "content": None, "tool_calls": calls},
            "finish_reason": "tool_calls",
        }],
        "usage": {"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20},
    }


def function_call(call_id: str, name: str, arguments: Any) -> dict[str, Any]:
    args_text = arguments if isinstance(arguments, str) else json.dumps(arguments)
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": args_text},
    }


class MockUpstream:
    """Local HTTP server speaking just enough of /chat/completions."""

    def __init__(self) -> None:
        self.responses: list[Any] = []
        self.requests: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length)
                try:
                    payload = json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    payload = None
                with owner._lock:
                    owner.requests.append({
                        "path": self.path,
                        "headers": dict(self.headers.items()),
                        "json": payload,
                    })
                    item = owner.responses.pop(0) if owner.responses else (
                        500, {"error": {"message": "no scripted response"}}
                    )
                if callable(item):
                    item = item(len(owner.requests), payload)
                status, body = item[0], item[1]
                extra_headers = item[2] if len(item) > 2 else {}
                raw_body = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
                try:
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw_body)))
                    for key, value in extra_headers.items():
                        self.send_header(key, value)
                    self.end_headers()
                    self.wfile.write(raw_body)
                    self.wfile.flush()
                except OSError:
                    pass

            def log_message(self, format: str, *args: Any) -> None:
                return

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self._started = False

    @property
    def base_url(self) -> str:
        host, port = self.server.server_address[:2]
        return f"http://{host}:{port}/v1"

    def __enter__(self) -> "MockUpstream":
        self.thread.start()
        self._started = True
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.server.shutdown()
        self.server.server_close()
        if self._started:
            self.thread.join(timeout=5)
