from __future__ import annotations

import argparse
import http.client
import json
import math
import os
import re
import socket
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence

DEFAULT_BASE_URL = "https://api.openai.com/v1"
DEFAULT_MODEL = "gpt-4o-mini"
DEFAULT_SYSTEM_PROMPT = "You are a helpful, accurate, and concise AI assistant."
DEFAULT_TIMEOUT = 60.0
DEFAULT_MAX_TOKENS = 2000
DEFAULT_MAX_TOOL_ROUNDS = 8
DEFAULT_MAX_CONTEXT_MESSAGES = 80
MAX_TOOL_RESULT_CHARS = 8000
__version__ = "0.1.0"
KEY_ENV_NAMES = ("LLM_API_KEY", "DEEPSEEK_API_KEY", "DEEPSEEK_KEY")

_API_KEY_ENV_NAMES_FOR_CHILD = frozenset({
    "LLM_API_KEY",
    "DEEPSEEK_API_KEY",
    "DEEPSEEK_KEY",
    "OPENAI_API_KEY",
})


class LLMError(Exception):
    """Base class for configuration, transport, and protocol errors."""


class ConfigError(LLMError):
    """Raised when required configuration is missing or invalid."""


class APIConnectionError(LLMError):
    """Raised when the upstream cannot be reached or times out."""


class ResponseFormatError(LLMError):
    """Raised when the upstream response is not valid chat-completions JSON."""


class MaxToolRoundsError(LLMError):
    """Raised when the model keeps requesting tools past the configured limit."""


class HTTPStatusError(LLMError):
    """Raised for non-2xx HTTP responses, with credentials redacted."""

    def __init__(self, status_code: int, detail: str = "", reason: str = "") -> None:
        self.status_code = int(status_code)
        self.detail = detail
        self.reason = reason
        message = f"HTTP {self.status_code} from chat completions API"
        extra = detail or reason
        if extra:
            message += f": {extra}"
        super().__init__(message)


class SandboxError(PermissionError):
    """Raised when a tool path escapes or cannot be safely resolved in the workspace."""


def _clean_env_value(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def resolve_api_key(env: Mapping[str, str] | None = None) -> str:
    source = os.environ if env is None else env
    for name in KEY_ENV_NAMES:
        value = _clean_env_value(source.get(name))
        if value:
            return value
    raise ConfigError(
        "no API key in environment; set LLM_API_KEY "
        "(fallbacks: DEEPSEEK_API_KEY, DEEPSEEK_KEY)"
    )


def _normalize_base_url(value: str) -> str:
    candidate = value.strip().rstrip("/")
    try:
        parsed = urllib.parse.urlsplit(candidate)
    except ValueError as exc:
        raise ConfigError("base URL is invalid") from exc
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.netloc
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise ConfigError(
            "base URL must be an http(s) origin/path without credentials, query, or fragment"
        )
    return candidate


def resolve_base_url(explicit: str | None = None, env: Mapping[str, str] | None = None) -> str:
    source = os.environ if env is None else env
    candidate = (
        _clean_env_value(explicit)
        or _clean_env_value(source.get("LLM_BASE_URL"))
        or _clean_env_value(source.get("OPENAI_BASE_URL"))
        or DEFAULT_BASE_URL
    )
    return _normalize_base_url(candidate)


def resolve_model(explicit: str | None = None, env: Mapping[str, str] | None = None) -> str:
    source = os.environ if env is None else env
    return (
        _clean_env_value(explicit)
        or _clean_env_value(source.get("LLM_MODEL"))
        or DEFAULT_MODEL
    )


def _redact(text: Any, secrets: Sequence[str] = ()) -> str:
    result = str(text)
    for secret in secrets:
        if secret:
            result = result.replace(secret, "[REDACTED]")
            escaped = json.dumps(secret, ensure_ascii=True)[1:-1]
            if escaped and escaped != secret:
                result = result.replace(escaped, "[REDACTED]")
    result = re.sub(r"(?i)bearer\s+[^\s\"']+", "Bearer [REDACTED]", result)
    result = re.sub(r"\bsk-[A-Za-z0-9_-]{8,}", "[REDACTED]", result)
    return result


class WorkspaceSandbox:
    """Resolve and access files strictly inside one workspace root."""

    def __init__(self, root: str | os.PathLike[str]) -> None:
        self.root = Path(root).expanduser().resolve()
        if not self.root.is_dir():
            raise SandboxError("workspace root must be an existing directory")

    def resolve(self, path_value: str, allow_root: bool = True) -> Path:
        if not isinstance(path_value, str) or not path_value.strip():
            raise SandboxError("path must be a non-empty string")
        if "\x00" in path_value:
            raise SandboxError("path must not contain NUL characters")

        normalized = path_value.replace("\\", "/")
        if re.match(r"^[A-Za-z]:", normalized):
            if os.name != "nt" or not re.match(r"^[A-Za-z]:/", normalized):
                raise SandboxError("path outside workspace sandbox")

        path = Path(normalized)
        candidate = path if path.is_absolute() else self.root / path
        try:
            resolved = candidate.resolve(strict=False)
        except (OSError, RuntimeError) as exc:
            raise SandboxError("path could not be resolved safely") from exc

        try:
            relative = resolved.relative_to(self.root)
        except ValueError:
            raise SandboxError("path outside workspace sandbox") from None
        if not allow_root and resolved == self.root:
            raise SandboxError("path must name an entry inside the workspace, not its root")
        return resolved

    def relative_label(self, path: Path) -> str:
        rel = path.relative_to(self.root).as_posix()
        return rel or "."

    def read_file(self, path_value: str, max_chars: int = 8000) -> str:
        path = self.resolve(path_value, allow_root=False)
        if not path.exists():
            return f"ERROR: file not found: {self.relative_label(path)}"
        if not path.is_file():
            return f"ERROR: not a regular file: {self.relative_label(path)}"
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            text = handle.read(max_chars + 1)
        marker = "\n[truncated]"
        if len(text) > max_chars:
            keep = max(0, max_chars - len(marker))
            return text[:keep] + marker
        return text

    def write_file(self, path_value: str, content: str) -> str:
        if not isinstance(content, str):
            raise ValueError("content must be a string")
        path = self.resolve(path_value, allow_root=False)
        path.parent.mkdir(parents=True, exist_ok=True)
        confirmed = self.resolve(path_value, allow_root=False)
        with confirmed.open("w", encoding="utf-8", newline="") as handle:
            handle.write(content)
        return f"[ok] wrote {len(content)} chars to {self.relative_label(confirmed)}"

    def list_dir(self, path_value: str = ".", limit: int = 200) -> str:
        path = self.resolve(path_value, allow_root=True)
        if not path.exists():
            return f"ERROR: directory not found: {self.relative_label(path)}"
        if not path.is_dir():
            return f"ERROR: not a directory: {self.relative_label(path)}"
        entries = sorted(
            path.iterdir(),
            key=lambda entry: (not entry.is_dir(), entry.name.lower()),
        )
        lines = [f"{'D' if entry.is_dir() else 'F'}  {entry.name}" for entry in entries[:limit]]
        result = "\n".join(lines) if lines else "(empty directory)"
        if len(entries) > limit:
            result += f"\n[+{len(entries) - limit} more]"
        return result


def _require_str(args: Mapping[str, Any], key: str) -> str:
    value = args.get(key)
    if not isinstance(value, str):
        raise ValueError(f"argument '{key}' must be a string")
    return value


class ToolRegistry:
    """Tool schemas and handlers. Read-only file tools are on by default."""

    def __init__(
        self,
        workspace: str | os.PathLike[str],
        *,
        enable_write: bool = False,
        enable_shell: bool = False,
        enable_web: bool = True,
        python_timeout: float = 10.0,
        web_timeout: float = 15.0,
        web_max_bytes: int = 65536,
    ) -> None:
        self.sandbox = WorkspaceSandbox(workspace)
        self.enable_write = bool(enable_write)
        self.enable_shell = bool(enable_shell)
        self.enable_web = bool(enable_web)
        self.python_timeout = float(python_timeout)
        self.web_timeout = float(web_timeout)
        self.web_max_bytes = int(web_max_bytes)

    def _specs(self) -> dict[str, dict[str, Any]]:
        specs: dict[str, dict[str, Any]] = {
            "read_file": {
                "type": "function",
                "function": {
                    "name": "read_file",
                    "description": "Read a UTF-8 file relative to the workspace (max 8000 chars).",
                    "parameters": {
                        "type": "object",
                        "properties": {"path": {"type": "string"}},
                        "required": ["path"],
                    },
                },
            },
            "list_dir": {
                "type": "function",
                "function": {
                    "name": "list_dir",
                    "description": "List immediate entries of a directory inside the workspace.",
                    "parameters": {
                        "type": "object",
                        "properties": {"path": {"type": "string", "description": "Default '.'"}},
                        "required": [],
                    },
                },
            },
        }
        if self.enable_web:
            specs["web_fetch"] = {
                "type": "function",
                "function": {
                    "name": "web_fetch",
                    "description": "Fetch an HTTP(S) URL and return bounded text content.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "url": {"type": "string"},
                            "max_bytes": {"type": "integer"},
                        },
                        "required": ["url"],
                    },
                },
            }
        if self.enable_write:
            specs["write_file"] = {
                "type": "function",
                "function": {
                    "name": "write_file",
                    "description": "Write a UTF-8 file inside the workspace (overwrites).",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string"},
                            "content": {"type": "string"},
                        },
                        "required": ["path", "content"],
                    },
                },
            }
        if self.enable_shell:
            specs["python_exec"] = {
                "type": "function",
                "function": {
                    "name": "python_exec",
                    "description": (
                        "Run Python code in a subprocess with cwd set to the workspace. "
                        "This executes with the host process privileges."
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {"code": {"type": "string"}},
                        "required": ["code"],
                    },
                },
            }
        return specs

    def schemas(self) -> list[dict[str, Any]]:
        return [spec for spec in self._specs().values()]

    def enabled_names(self) -> set[str]:
        return set(self._specs())

    def execute(self, name: str, arguments: Mapping[str, Any]) -> str:
        if not isinstance(arguments, Mapping):
            return "ERROR: tool arguments must be a JSON object"
        dispatch = {
            "read_file": self._run_read_file,
            "list_dir": self._run_list_dir,
        }
        if self.enable_web:
            dispatch["web_fetch"] = self._run_web_fetch
        if self.enable_write:
            dispatch["write_file"] = self._run_write_file
        if self.enable_shell:
            dispatch["python_exec"] = self._run_python_exec

        handler = dispatch.get(name) if isinstance(name, str) else None
        if handler is None:
            label = re.sub(r"\s+", " ", str(name))[:80]
            return f"ERROR: tool is disabled or unknown: {label}"

        try:
            result = handler(arguments)
            return result[:MAX_TOOL_RESULT_CHARS]
        except SandboxError as exc:
            return f"ERROR: {exc}"
        except (ValueError, TypeError, KeyError) as exc:
            return f"ERROR: invalid arguments: {exc}"
        except Exception as exc:
            detail = _redact(str(exc))[:300]
            return f"ERROR: tool failed ({type(exc).__name__}): {detail}"

    def _run_read_file(self, args: Mapping[str, Any]) -> str:
        path = _require_str(args, "path")
        return self.sandbox.read_file(path)

    def _run_list_dir(self, args: Mapping[str, Any]) -> str:
        path = args.get("path", ".")
        if not isinstance(path, str):
            raise ValueError("argument 'path' must be a string")
        return self.sandbox.list_dir(path)

    def _run_write_file(self, args: Mapping[str, Any]) -> str:
        path = _require_str(args, "path")
        content = _require_str(args, "content")
        return self.sandbox.write_file(path, content)

    def _run_python_exec(self, args: Mapping[str, Any]) -> str:
        code = _require_str(args, "code")
        child_env = {
            key: value
            for key, value in os.environ.items()
            if key.upper() not in _API_KEY_ENV_NAMES_FOR_CHILD
        }
        child_env["PYTHONDONTWRITEBYTECODE"] = "1"
        try:
            completed = subprocess.run(
                [sys.executable, "-B", "-c", code],
                cwd=str(self.sandbox.root),
                capture_output=True,
                timeout=self.python_timeout,
                encoding="utf-8",
                errors="replace",
                text=True,
                env=child_env,
            )
        except subprocess.TimeoutExpired:
            return f"ERROR: python_exec timed out after {self.python_timeout:g}s"
        stdout = completed.stdout or ""
        stderr = completed.stderr or ""
        body = stdout + (f"\n[stderr]\n{stderr}" if stderr else "")
        body = body.strip() or "(no output)"
        return f"[exit={completed.returncode}]\n{body}"[:MAX_TOOL_RESULT_CHARS]

    def _run_web_fetch(self, args: Mapping[str, Any]) -> str:
        url = _require_str(args, "url").strip()
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            return "ERROR: web_fetch only supports http:// and https:// URLs"
        requested_cap = args.get("max_bytes", self.web_max_bytes)
        if isinstance(requested_cap, bool) or not isinstance(requested_cap, int) or requested_cap <= 0:
            raise ValueError("max_bytes must be a positive integer")
        cap = min(requested_cap, self.web_max_bytes)
        request = urllib.request.Request(url, headers={"User-Agent": "llm-tool-loop/0.1"})
        try:
            with urllib.request.urlopen(request, timeout=self.web_timeout) as response:
                data = response.read(cap + 1)
                content_type = (response.headers.get("Content-Type") or "").lower()
                status = getattr(response, "status", 200)
            truncated = len(data) > cap
            data = data[:cap]
            if b"\x00" in data[:200]:
                return f"[ok] content-type={content_type} (binary response omitted)"
            text = data.decode("utf-8", errors="replace")
            suffix = f"\n[truncated to {cap} bytes]" if truncated else ""
            return f"[ok] status={status} content-type={content_type}{suffix}\n{text}"
        except urllib.error.HTTPError as exc:
            body = exc.read(min(cap, 4000)).decode("utf-8", errors="replace")
            exc.close()
            return f"ERROR: HTTP {exc.code}: {body}"[:MAX_TOOL_RESULT_CHARS]
        except (urllib.error.URLError, TimeoutError, socket.timeout) as exc:
            reason = _redact(getattr(exc, "reason", exc))[:200]
            return f"ERROR: fetch failed: {reason}"


@dataclass
class LoopResult:
    content: str
    messages: list[dict[str, Any]]
    usage: dict[str, int] = field(default_factory=dict)
    tool_results: list[dict[str, str]] = field(default_factory=list)
    rounds: int = 1


def _merge_usage(total: dict[str, int], current: Mapping[str, Any]) -> None:
    for key, value in current.items():
        if isinstance(value, int) and not isinstance(value, bool):
            total[key] = total.get(key, 0) + value


def trim_messages(messages: Sequence[Mapping[str, Any]], max_messages: int) -> list[dict[str, Any]]:
    """Trim oldest turns while keeping system prompts and tool-call groups intact."""
    copied = [dict(message) for message in messages]
    if max_messages <= 0 or len(copied) <= max_messages:
        return copied

    prefix: list[dict[str, Any]] = []
    index = 0
    while index < len(copied) and copied[index].get("role") == "system":
        prefix.append(copied[index])
        index += 1

    groups: list[list[dict[str, Any]]] = []
    rest = copied[index:]
    cursor = 0
    while cursor < len(rest):
        start = cursor
        cursor += 1
        current = rest[start]
        if current.get("role") == "assistant" and current.get("tool_calls"):
            while cursor < len(rest) and rest[cursor].get("role") == "tool":
                cursor += 1
        elif current.get("role") == "tool":
            while cursor < len(rest) and rest[cursor].get("role") == "tool":
                cursor += 1
        groups.append(rest[start:cursor])

    budget = max(1, max_messages - len(prefix))
    selected: list[list[dict[str, Any]]] = []
    used = 0
    for group in reversed(groups):
        size = len(group)
        if selected and used + size > budget:
            break
        if not selected and used + size > budget and budget < size:
            selected.append(group)
            break
        selected.append(group)
        used += size
        if used >= budget:
            break

    result = prefix[:]
    for group in reversed(selected):
        result.extend(group)
    return result


def _prepare_tool_calls(
    raw_calls: Any,
    round_number: int,
) -> tuple[list[dict[str, Any]], list[tuple[str, str, Any]]]:
    normalized: list[dict[str, Any]] = []
    parsed: list[tuple[str, str, Any]] = []
    if not isinstance(raw_calls, list):
        return normalized, parsed

    seen_ids: set[str] = set()
    for index, raw in enumerate(raw_calls):
        item = dict(raw) if isinstance(raw, dict) else {}
        call_id = str(item.get("id") or f"call_{round_number}_{index}")
        if call_id in seen_ids:
            call_id = f"{call_id}_{round_number}_{index}"
        seen_ids.add(call_id)

        function = dict(item["function"]) if isinstance(item.get("function"), dict) else {}
        name_value = function.get("name")
        name = name_value if isinstance(name_value, str) else ""
        args_value = function.get("arguments", "")
        if isinstance(args_value, str):
            args_text = args_value
        elif isinstance(args_value, (dict, list)):
            args_text = json.dumps(args_value, ensure_ascii=False)
        else:
            args_text = "" if args_value is None else str(args_value)

        clean_item = dict(item)
        clean_item["id"] = call_id
        clean_item["type"] = item.get("type") if isinstance(item.get("type"), str) else "function"
        clean_item["function"] = {
            **function,
            "name": name,
            "arguments": args_text,
        }
        normalized.append(clean_item)
        parsed.append((call_id, name, args_text))
    return normalized, parsed


class ChatClient:
    """OpenAI-compatible chat client with an optional bounded tool loop."""

    def __init__(
        self,
        api_key: str,
        *,
        base_url: str | None = None,
        model: str | None = None,
        workspace: str | os.PathLike[str] | None = None,
        system_prompt: str | None = DEFAULT_SYSTEM_PROMPT,
        timeout: float = DEFAULT_TIMEOUT,
        temperature: float = 0.3,
        max_tokens: int = DEFAULT_MAX_TOKENS,
        enable_tools: bool = True,
        enable_web: bool = True,
        enable_write: bool = False,
        enable_shell: bool = False,
        python_timeout: float = 10.0,
        max_tool_rounds: int = DEFAULT_MAX_TOOL_ROUNDS,
        max_context_messages: int = DEFAULT_MAX_CONTEXT_MESSAGES,
    ) -> None:
        cleaned_key = api_key.strip() if isinstance(api_key, str) else ""
        if not cleaned_key:
            raise ConfigError("api_key must be a non-empty string")
        self.api_key = cleaned_key
        self.base_url = resolve_base_url(base_url)
        self.model = model.strip() if isinstance(model, str) and model.strip() else resolve_model()
        self.workspace = Path(workspace).expanduser().resolve() if workspace is not None else Path.cwd().resolve()
        self.system_prompt = system_prompt
        self.timeout = float(timeout)
        self.temperature = float(temperature)
        self.max_tokens = int(max_tokens)
        self.enable_tools = bool(enable_tools)
        self.max_tool_rounds = int(max_tool_rounds)
        self.max_context_messages = int(max_context_messages)

        if not math.isfinite(self.timeout) or self.timeout <= 0:
            raise ConfigError("timeout must be a positive finite number")
        if self.max_tokens <= 0:
            raise ConfigError("max_tokens must be positive")
        if self.max_tool_rounds <= 0:
            raise ConfigError("max_tool_rounds must be positive")
        if self.max_context_messages < 0:
            raise ConfigError("max_context_messages must be >= 0 (0 disables trimming)")

        self.tools = ToolRegistry(
            self.workspace,
            enable_write=enable_write,
            enable_shell=enable_shell,
            enable_web=enable_web,
            python_timeout=python_timeout,
        )

    @classmethod
    def from_env(cls, **overrides: Any) -> "ChatClient":
        explicit_base = overrides.pop("base_url", None)
        explicit_model = overrides.pop("model", None)
        api_key = resolve_api_key()
        return cls(
            api_key=api_key,
            base_url=resolve_base_url(explicit_base),
            model=resolve_model(explicit_model),
            **overrides,
        )

    @property
    def chat_completions_url(self) -> str:
        if self.base_url.endswith("/chat/completions"):
            return self.base_url
        return self.base_url + "/chat/completions"

    def complete(
        self,
        messages: Sequence[Mapping[str, Any]],
        tools: Sequence[Mapping[str, Any]] | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": list(messages),
            "temperature": self.temperature,
            "max_tokens": self.max_tokens,
            "stream": False,
        }
        if tools:
            payload["tools"] = list(tools)

        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(
            self.chat_completions_url,
            data=body,
            method="POST",
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
        )

        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                raw = response.read()
                status = getattr(response, "status", 200)
        except urllib.error.HTTPError as exc:
            raw = exc.read(16384)
            exc.close()
            body_text = raw.decode("utf-8", errors="replace")
            detail = _extract_error_detail(body_text, self.api_key)
            reason = _redact(str(exc.reason or ""), [self.api_key])[:200]
            raise HTTPStatusError(exc.code, detail=detail, reason=reason) from None
        except (urllib.error.URLError, TimeoutError, socket.timeout, ConnectionError, http.client.HTTPException) as exc:
            reason = getattr(exc, "reason", exc)
            detail = _redact(reason, [self.api_key])[:300]
            raise APIConnectionError(f"request failed or timed out: {detail}") from None
        except OSError as exc:
            detail = _redact(exc, [self.api_key])[:300]
            raise APIConnectionError(f"network error: {detail}") from None

        if status < 200 or status >= 300:
            raise HTTPStatusError(status, detail="unexpected non-success status")

        try:
            decoded = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise ResponseFormatError("upstream returned invalid JSON") from None

        if not isinstance(decoded, dict):
            raise ResponseFormatError("upstream JSON response must be an object")
        choices = decoded.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise ResponseFormatError("upstream response is missing choices[0]")
        message = choices[0].get("message")
        if not isinstance(message, dict):
            raise ResponseFormatError("upstream response is missing choices[0].message")
        usage = decoded.get("usage")
        return dict(message), dict(usage) if isinstance(usage, dict) else {}

    def run(
        self,
        prompt: str | None = None,
        *,
        messages: Sequence[Mapping[str, Any]] | None = None,
    ) -> LoopResult:
        conversation: list[dict[str, Any]] = []
        if messages is not None:
            for item in messages:
                if not isinstance(item, Mapping):
                    raise ValueError("messages must contain mappings")
                conversation.append(dict(item))
        if self.system_prompt and (
            not conversation or conversation[0].get("role") != "system"
        ):
            conversation.insert(0, {"role": "system", "content": self.system_prompt})
        if prompt is not None:
            if not isinstance(prompt, str) or not prompt.strip():
                raise ValueError("prompt must be a non-empty string")
            conversation.append({"role": "user", "content": prompt})
        if not conversation:
            raise ValueError("either prompt or messages must be provided")

        tools = self.tools.schemas() if self.enable_tools else []
        usage_total: dict[str, int] = {}
        tool_results: list[dict[str, str]] = []
        rounds = 0

        while rounds < self.max_tool_rounds:
            request_messages = trim_messages(conversation, self.max_context_messages)
            message, usage = self.complete(request_messages, tools=tools or None)
            rounds += 1
            _merge_usage(usage_total, usage)

            raw_tool_calls = message.get("tool_calls")
            has_tool_calls = isinstance(raw_tool_calls, list) and bool(raw_tool_calls)
            assistant_message = dict(message)
            assistant_message["role"] = "assistant"
            if assistant_message.get("content") is None:
                assistant_message["content"] = ""

            if has_tool_calls:
                normalized_calls, parsed_calls = _prepare_tool_calls(raw_tool_calls, rounds)
                assistant_message["tool_calls"] = normalized_calls
            conversation.append(assistant_message)

            if not has_tool_calls:
                content = message.get("content") or ""
                if not isinstance(content, str):
                    content = str(content)
                return LoopResult(
                    content=content,
                    messages=conversation,
                    usage=usage_total,
                    tool_results=tool_results,
                    rounds=rounds,
                )

            for call_id, name, raw_args in parsed_calls:
                try:
                    decoded_args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                except json.JSONDecodeError:
                    result = "ERROR: invalid JSON in tool arguments; tool was not executed"
                    decoded_args = None
                else:
                    if not isinstance(decoded_args, dict):
                        result = "ERROR: tool arguments must be a JSON object; tool was not executed"
                    elif not self.enable_tools:
                        result = f"ERROR: tool calling is disabled: {name[:80]}"
                    else:
                        result = self.tools.execute(name, decoded_args)

                result_text = result[:MAX_TOOL_RESULT_CHARS]
                tool_results.append({
                    "id": call_id,
                    "name": name,
                    "arguments": raw_args if isinstance(raw_args, str) else str(raw_args),
                    "result": result_text,
                })
                conversation.append({
                    "role": "tool",
                    "tool_call_id": call_id,
                    "content": result_text,
                })

        raise MaxToolRoundsError(f"maximum tool rounds exceeded ({self.max_tool_rounds})")


def _extract_error_detail(body_text: str, api_key: str) -> str:
    redacted = _redact(body_text, [api_key])
    try:
        parsed = json.loads(body_text)
    except json.JSONDecodeError:
        return redacted.strip()[:600]
    detail: Any = parsed
    if isinstance(parsed, dict):
        error = parsed.get("error")
        if isinstance(error, dict):
            detail = error.get("message") or error.get("type") or error
        elif error is not None:
            detail = error
        elif "message" in parsed:
            detail = parsed["message"]
    if isinstance(detail, str):
        return _redact(detail, [api_key]).strip()[:600]
    return _redact(json.dumps(detail, ensure_ascii=False), [api_key])[:600]


def _positive_float(value: str) -> float:
    try:
        parsed = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError("must be a number") from None
    if not math.isfinite(parsed) or parsed <= 0:
        raise argparse.ArgumentTypeError("must be a positive finite number")
    return parsed


def _positive_int(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("must be an integer") from None
    if parsed <= 0:
        raise argparse.ArgumentTypeError("must be positive")
    return parsed


def _non_negative_int(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("must be an integer") from None
    if parsed < 0:
        raise argparse.ArgumentTypeError("must be >= 0")
    return parsed


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="llm-tool-loop",
        description="OpenAI-compatible chat CLI with a workspace-sandboxed tool loop (stdlib only).",
    )
    parser.add_argument("prompt", nargs="?", help="prompt text; '-' or piped stdin reads stdin")
    parser.add_argument("--base-url", "--base", dest="base_url", default=None,
                        help="API base URL (overrides LLM_BASE_URL and OPENAI_BASE_URL)")
    parser.add_argument("-m", "--model", default=None,
                        help="model name (overrides LLM_MODEL)")
    parser.add_argument("--system", default=None,
                        help=f"system prompt (default: {DEFAULT_SYSTEM_PROMPT})")
    parser.add_argument("--temperature", type=float, default=0.3)
    parser.add_argument("--max-tokens", type=_positive_int, default=DEFAULT_MAX_TOKENS)
    parser.add_argument("--timeout", type=_positive_float, default=DEFAULT_TIMEOUT,
                        help="HTTP request timeout in seconds")
    parser.add_argument("--workspace", type=Path, default=None,
                        help="workspace root for file tools (default: current directory)")
    parser.add_argument("--no-tools", action="store_true",
                        help="disable tool schemas entirely (plain chat)")
    parser.add_argument("--no-web-fetch", action="store_true",
                        help="disable the default read-only web_fetch tool")
    parser.add_argument("--enable-write", "--enable-write-file", dest="enable_write",
                        action="store_true", help="enable sandboxed write_file tool")
    parser.add_argument("--enable-shell", "--enable-python-exec", dest="enable_shell",
                        action="store_true", help="enable high-risk python_exec tool")
    parser.add_argument("--max-tool-rounds", type=_positive_int, default=DEFAULT_MAX_TOOL_ROUNDS)
    parser.add_argument("--max-context-messages", type=_non_negative_int,
                        default=DEFAULT_MAX_CONTEXT_MESSAGES,
                        help="max messages sent per request (0 disables trimming; groups stay intact)")
    parser.add_argument("--show-usage", action="store_true",
                        help="print aggregate token usage as JSON to stderr")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    if not math.isfinite(args.temperature):
        parser.error("--temperature must be finite")

    try:
        client = ChatClient.from_env(
            base_url=args.base_url,
            model=args.model,
            workspace=args.workspace if args.workspace is not None else Path.cwd(),
            system_prompt=args.system if args.system is not None else DEFAULT_SYSTEM_PROMPT,
            temperature=args.temperature,
            max_tokens=args.max_tokens,
            timeout=args.timeout,
            enable_tools=not args.no_tools,
            enable_web=not args.no_web_fetch,
            enable_write=args.enable_write,
            enable_shell=args.enable_shell,
            max_tool_rounds=args.max_tool_rounds,
            max_context_messages=args.max_context_messages,
        )
    except (LLMError, SandboxError) as exc:
        sys.stderr.write(f"error: {exc}\n")
        return 2

    if args.prompt == "-":
        prompt_text = sys.stdin.read()
    elif args.prompt is not None:
        prompt_text = args.prompt
    elif not sys.stdin.isatty():
        prompt_text = sys.stdin.read()
    else:
        parser.print_help(sys.stderr)
        return 2

    if not prompt_text.strip():
        sys.stderr.write("error: prompt must not be empty\n")
        return 2

    try:
        result = client.run(prompt_text)
    except (LLMError, SandboxError) as exc:
        sys.stderr.write(f"error: {exc}\n")
        return 2
    except KeyboardInterrupt:
        sys.stderr.write("error: interrupted\n")
        return 130

    sys.stdout.write(result.content + ("\n" if not result.content.endswith("\n") else ""))
    sys.stdout.flush()
    if args.show_usage:
        sys.stderr.write(f"[usage] {json.dumps(result.usage, ensure_ascii=False, sort_keys=True)}\n")
    return 0
