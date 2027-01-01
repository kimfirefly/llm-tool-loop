# llm-tool-loop

A small, importable **OpenAI-compatible chat client and agent tool loop** written entirely with the Python standard library. It talks to `/chat/completions`, executes selected tools inside a workspace sandbox, and returns structured results as a library or a CLI.

- Zero third-party runtime or test dependencies.
- API keys are read from environment variables only; keys are never read from files, never saved to disk, and never accepted as CLI arguments.
- Read-only file tools are enabled by default; file overwrite and Python subprocess tools require explicit opt-in flags.
- Paths are resolved against one workspace root, with component-aware containment checks, symlink resolution, and backslash normalization.

## Requirements

- Python **3.10+** (tested CI matrix template: 3.10, 3.11, 3.12, 3.13).
- No packages to install. Run from a checkout, or add the checkout root to `PYTHONPATH`.

## Layout

- `llm_tool_loop/core.py` — client, tool registry, sandbox, exceptions, and CLI parser.
- `llm_tool_loop/__init__.py` — public library exports.
- `llm_tool_loop/__main__.py` — `python -m llm_tool_loop` and direct script entry point.
- `tests/` — offline unit tests using a local `ThreadingHTTPServer` mock upstream on `127.0.0.1` port `0`.
- `ci/test.yml` — GitHub Actions workflow template.

## Configuration

### Environment variables

| Variable | Purpose | Precedence / default |
| --- | --- | --- |
| `LLM_API_KEY` | API credential | First choice for CLI key resolution |
| `DEEPSEEK_API_KEY` | API credential fallback | Used if `LLM_API_KEY` is unset or blank |
| `DEEPSEEK_KEY` | Legacy API credential fallback | Used if neither variable above is set |
| `LLM_BASE_URL` | Base URL | First environment choice |
| `OPENAI_BASE_URL` | Base URL fallback | Used if `LLM_BASE_URL` is unset or blank |
| `LLM_MODEL` | Model identifier | Environment override for the model |

Resolution order:

- **Base URL**: `--base-url` (alias `--base`) > `LLM_BASE_URL` > `OPENAI_BASE_URL` > `https://api.openai.com/v1`.
- **Model**: `--model` / `-m` > `LLM_MODEL` > `gpt-4o-mini`.
- **API key**: `LLM_API_KEY` > `DEEPSEEK_API_KEY` > `DEEPSEEK_KEY`. If none is set and non-blank, the CLI prints a clear error and exits with status code `2` before sending any HTTP request.

The library constructor `ChatClient(api_key=...)` also accepts an in-memory string for programmatic use (useful for secret managers and tests). It never opens key files. `ChatClient.from_env()` performs environment-only key resolution, and the CLI exclusively uses that path.

### Provider examples

Default OpenAI-compatible endpoint:

```bash
export LLM_API_KEY='<your-key>'
python -B -m llm_tool_loop "Explain recursion in one sentence"
```

Using a DeepSeek OpenAI-compatible endpoint (override base URL, model, and optionally use its fallback key variable):

```bash
export LLM_BASE_URL="https://api.deepseek.com/v1"
export LLM_MODEL="deepseek-chat"
export DEEPSEEK_API_KEY='<your-key>'
python -B -m llm_tool_loop "Write a Python function that computes a factorial"
```

## CLI usage

```bash
# Plain chat (no tool schemas sent)
python -B -m llm_tool_loop "Give me three names for a space cat" --no-tools

# Read from stdin; read-only tools enabled in the current directory
cat notes.txt | python -B -m llm_tool_loop - --workspace .

# Override system prompt and model
python -B -m llm_tool_loop "Summarize project notes" \
  --system "You are a concise technical editor." \
  --model "gpt-4o-mini" \
  --workspace ./project

# Opt in to sandboxed file writes and/or Python execution
python -B -m llm_tool_loop "Create report.md summarizing notes.txt" \
  --workspace ./project \
  --enable-write

python -B -m llm_tool_loop "Run a small Python calculation and explain the result" \
  --workspace ./project \
  --enable-shell

# Show aggregate token usage on stderr
python -B -m llm_tool_loop "Hello" --show-usage

# Direct script invocation also works
python -B llm_tool_loop/__main__.py --help
```

### Main CLI flags

- `prompt` (optional positional): prompt text. Use `-` or pipe stdin to read from standard input. Omitting it in an interactive terminal prints help and exits `2`.
- `--base-url` / `--base`: API base URL; also accepts a full `/chat/completions` URL.
- `-m, --model`: model name.
- `--system`: system prompt. Default: `"You are a helpful, accurate, and concise AI assistant."`
- `--temperature`: sampling temperature (default `0.3`, must be finite).
- `--max-tokens`: positive integer (default `2000`).
- `--timeout`: positive HTTP timeout in seconds (default `60`).
- `--workspace`: existing directory used as the file sandbox root (default: current working directory).
- `--no-tools`: send no tool definitions at all.
- `--no-web-fetch`: omit the network `web_fetch` tool while keeping file read tools.
- `--enable-write` (alias `--enable-write-file`): enable sandboxed `write_file`.
- `--enable-shell` (alias `--enable-python-exec`): enable high-risk `python_exec`.
- `--max-tool-rounds`: positive cap on tool-calling rounds (default `8`).
- `--max-context-messages`: non-negative message count target per request (default `80`; `0` disables trimming). Oldest complete turns are dropped first; leading system messages and assistant `tool_calls` + matching `role: tool` groups are kept intact.
- `--show-usage`: print summed token usage JSON to stderr.

Exit codes: `0` on success, `2` for configuration, prompt, sandbox initialization, HTTP, network, response-format, or max-tool-round errors, and `130` for keyboard interruption. `argparse` errors (such as invalid option values) also exit `2`.

## Tools and defaults

| Tool | Default when tools are enabled | Opt-in / opt-out | Behavior |
| --- | --- | --- | --- |
| `read_file` | Enabled | Omit via `--no-tools` | Reads UTF-8 text inside workspace (up to 8000 output chars). |
| `list_dir` | Enabled | Omit via `--no-tools` | Lists immediate entries of a workspace directory (up to 200 entries). |
| `web_fetch` | Enabled | `--no-web-fetch` | GET-only `http://` / `https://` fetch, default 15 s timeout, max 64 KiB response read. |
| `write_file` | **Disabled** | `--enable-write` | Creates parent directories and overwrites UTF-8 files inside workspace only. |
| `python_exec` | **Disabled** | `--enable-shell` | Runs `sys.executable -B -c <code>` with `cwd` set to the workspace, timeout (default 10 s), capped output. |

Only schemas for enabled tools are sent to the model. If a model nevertheless requests a disabled or unknown tool, the loop records an `ERROR:` tool result for that exact `tool_call_id` and sends it back without executing anything.

## Security model and boundaries

1. **Path containment**: backslashes are normalized to forward slashes so `..\\escape` is checked on every OS. Windows drive-relative (`C:...`) and non-native drive paths are rejected. Candidate paths are resolved with `Path.resolve(strict=False)` (following existing symlinks) and verified with component-aware `Path.relative_to(workspace_root)` — not string prefix matching. Paths such as a sibling directory named `workspace-other` or nested `sub/../../outside` therefore fail containment. Reads/writes require a non-root target entry.
2. **Symlink escapes**: an existing symlink inside the workspace that points outside resolves outside the root and is refused for both reads and writes.
3. **Sandbox is not a hostile-process boundary**: the checks protect against model-generated paths and accidental traversal. A separate local process running under your user account could race filesystem changes (TOCTOU) or alter files directly.
4. **`python_exec` is high risk and not filesystem-sandboxed**: `--enable-shell` sets the subprocess working directory and strips known API-key environment variables (`LLM_API_KEY`, `DEEPSEEK_API_KEY`, `DEEPSEEK_KEY`, `OPENAI_API_KEY`, case-insensitively), but Python code still runs with **your OS user privileges**, can read host files, and can make network connections. Enable it only for trusted prompts and review its actions.
5. **Network reach of `web_fetch`**: the model can ask `web_fetch` to retrieve arbitrary HTTP(S) URLs, which may include intranet or loopback addresses reachable from your machine. Use `--no-web-fetch` or `--no-tools` when that network access is unwanted.
6. **Credential hygiene**: keys come from environment variables, are sent only in the `Authorization: Bearer` header to the configured base URL, are not written to history files, and are redacted from HTTP error details and network exception strings. Upstream error bodies are truncated before display. The client refuses base URLs containing embedded URL credentials, query strings, or fragments.
7. **Bounded execution**: tool rounds, tool output length, read characters, web response bytes, timeouts, and request context size are all bounded. Invalid JSON tool arguments or non-object JSON arguments are reported back as tool errors instead of being coerced to `{}` and executed.

## Library usage

```python
from llm_tool_loop import ChatClient, HTTPStatusError, LLMError

# Environment-based configuration and API key
client = ChatClient.from_env(
    workspace=".",
    enable_write=False,
    enable_shell=False,
    max_tool_rounds=6,
)

try:
    result = client.run("List the top-level directory and describe it briefly")
    print(result.content)
    print(result.rounds, result.usage)
    for call in result.tool_results:
        print(call["name"], call["id"])
except HTTPStatusError as exc:
    print("HTTP failure:", exc.status_code)
except LLMError as exc:
    print("Client failure:", exc)
```

Multi-turn messages can be supplied explicitly; `result.messages` contains the full updated conversation including assistant tool calls and tool responses:

```python
from llm_tool_loop import ChatClient
import os

client = ChatClient(
    api_key=os.environ["LLM_API_KEY"],
    base_url="https://api.openai.com/v1",
    model="gpt-4o-mini",
    workspace=".",
    enable_tools=False,
)
result = client.run(messages=[
    {"role": "user", "content": "Reply with the single word: ready"},
])
print(result.content)
```

Exceptions raised by the library (never `sys.exit`):

- `ConfigError`: missing key or invalid URL/options.
- `HTTPStatusError` (`status_code`, `detail`, `reason`): non-2xx upstream responses; `.detail` is credential-redacted.
- `APIConnectionError`: network failures, DNS/socket errors, or timeouts.
- `ResponseFormatError`: non-JSON body or missing `choices[0].message`.
- `MaxToolRoundsError`: model kept requesting tools past `max_tool_rounds` (never silently returns an empty answer).
- `SandboxError`: invalid or escaping workspace path (also raised when resolving paths directly; tool calls convert it into an `ERROR:` tool result).

## Testing

Run all tests offline with bytecode writing disabled:

```bash
python -B -m unittest discover -s tests -v
```

The suite starts a local mock server on `127.0.0.1` port `0` in a background thread and calls `shutdown()` / `server_close()` during cleanup. It covers:

- standard OpenAI `tool_calls` round trips, `tool_call_id` pairing, returned file content, and `Authorization` headers;
- write escape attempts (`../escape.txt` and other traversal/absolute/symlink forms) with external sentinel checks;
- `401` and `500` JSON error responses (including bodies that echo the test key) asserting the full key is absent from raised exception strings and CLI stderr;
- malformed/non-object tool argument JSON recovery, missing tool call IDs, disabled tools, and max-round exhaustion;
- invalid JSON / missing choices responses, bounded subprocess timeout, and context trimming;
- plain-text single-turn chats, `python -m llm_tool_loop --help`, direct script `--help`, CLI flag parsing, and missing-key exit code `2` with zero HTTP requests.

To enable the GitHub Actions template, copy `ci/test.yml` to `.github/workflows/test.yml` in your repository. This repository intentionally ships the workflow under `ci/` only. The template sets `permissions: contents: read` and runs the same unittest command across its Python version matrix.

## Testing scope & limitations

- All network-interaction tests run against a **local mock HTTP upstream** (`127.0.0.1`) implemented with `http.server.ThreadingHTTPServer`. **No real API key is used for real DeepSeek or any other third-party cloud end-to-end call.** The tests do not access the public internet or call real LLM endpoints.
- Mock responses verify protocol handling, message sequencing, headers, sandbox enforcement, and error redaction; they do **not** prove live provider uptime, model-specific tool-calling behavior, rate-limit behavior, or real billing/cost behavior.
- The client sends non-streaming text chat requests (`stream: false`). SSE streaming, image/audio attachments, and provider-specific reasoning extensions are outside the current scope.
- On platforms where creating symlinks is denied (for example, Windows without symlink privilege or Developer Mode), symlink-escape subchecks are bypassed inline with a log message rather than reported as unittest skips; the traversal and sentinel assertions always run.
- `python_exec` is only a subprocess with cwd, timeout, and environment-variable hygiene controls. It is not a container, seccomp profile, VM, or filesystem isolation boundary.
- DeepSeek is a trademark of its respective owner. This project is an independent, general-purpose OpenAI-compatible client and is not endorsed by or affiliated with DeepSeek or OpenAI.

## License

MIT. See `LICENSE`.
