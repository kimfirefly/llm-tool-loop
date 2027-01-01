from __future__ import annotations

import io
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from llm_tool_loop import (
    DEFAULT_BASE_URL,
    DEFAULT_MODEL,
    ChatClient,
    build_parser,
    main,
    resolve_api_key,
    resolve_base_url,
    resolve_model,
)

try:
    from .mock_upstream import TEST_KEY, MockUpstream, text_response
except ImportError:
    from mock_upstream import TEST_KEY, MockUpstream, text_response

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SCRUBBED_ENV_NAMES = {
    "LLM_API_KEY",
    "DEEPSEEK_API_KEY",
    "DEEPSEEK_KEY",
    "OPENAI_API_KEY",
    "LLM_BASE_URL",
    "OPENAI_BASE_URL",
    "LLM_MODEL",
}


def isolated_env(**overrides: str) -> dict[str, str]:
    env = {
        key: value
        for key, value in os.environ.items()
        if key.upper() not in SCRUBBED_ENV_NAMES and "PROXY" not in key.upper()
    }
    env["NO_PROXY"] = "127.0.0.1,localhost"
    env["no_proxy"] = "127.0.0.1,localhost"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env.update(overrides)
    return env


class CliAndConfigTests(unittest.TestCase):
    def test_scenario4_cli_main_plain_text_and_base_url_precedence(self) -> None:
        with MockUpstream() as server, tempfile.TemporaryDirectory() as tmp:
            server.responses.append(text_response("CLI plain response"))
            env = isolated_env(
                LLM_API_KEY=TEST_KEY,
                LLM_BASE_URL="http://127.0.0.1:1/should-not-be-used",
                LLM_MODEL="env-model-should-lose",
            )
            stdout, stderr = io.StringIO(), io.StringIO()
            with mock.patch.dict(os.environ, env, clear=True), redirect_stdout(stdout), redirect_stderr(stderr):
                code = main([
                    "hello from cli",
                    "--base-url", server.base_url,
                    "--model", "cli-model",
                    "--system", "Custom neutral instruction",
                    "--no-tools",
                ])
            self.assertEqual(code, 0, stderr.getvalue())
            self.assertEqual(stdout.getvalue(), "CLI plain response\n")
            self.assertEqual(stderr.getvalue(), "")
            self.assertEqual(len(server.requests), 1)
            sent = server.requests[0]["json"]
            self.assertEqual(sent["model"], "cli-model")
            self.assertNotIn("tools", sent)
            self.assertEqual(sent["messages"][0], {"role": "system", "content": "Custom neutral instruction"})
            self.assertEqual(sent["messages"][1], {"role": "user", "content": "hello from cli"})
            self.assertEqual(server.requests[0]["headers"]["Authorization"], f"Bearer {TEST_KEY}")

    def test_cli_help_via_module_and_direct_script(self) -> None:
        commands = [
            [sys.executable, "-B", "-m", "llm_tool_loop", "--help"],
            [sys.executable, "-B", str(PROJECT_ROOT / "llm_tool_loop" / "__main__.py"), "--help"],
        ]
        for command in commands:
            with self.subTest(command=command[2]):
                completed = subprocess.run(
                    command,
                    cwd=str(PROJECT_ROOT),
                    env=isolated_env(),
                    capture_output=True,
                    text=True,
                    timeout=20,
                )
                self.assertEqual(completed.returncode, 0, completed.stderr)
                for option in ("--base-url", "--model", "--workspace", "--enable-write", "--enable-shell"):
                    self.assertIn(option, completed.stdout)
                self.assertNotIn("Traceback", completed.stderr)

    def test_cli_help_in_process_and_argument_parsing(self) -> None:
        parser = build_parser()
        defaults = parser.parse_args(["hi"])
        self.assertFalse(defaults.enable_write)
        self.assertFalse(defaults.enable_shell)
        self.assertFalse(defaults.no_tools)

        enabled = parser.parse_args([
            "hi", "--enable-write", "--enable-shell", "--no-web-fetch", "--workspace", "."
        ])
        self.assertTrue(enabled.enable_write)
        self.assertTrue(enabled.enable_shell)
        self.assertTrue(enabled.no_web_fetch)

        stdout = io.StringIO()
        with redirect_stdout(stdout), self.assertRaises(SystemExit) as ctx:
            parser.parse_args(["--help"])
        self.assertEqual(ctx.exception.code, 0)

    def test_missing_api_key_main_exit_2_and_zero_http_requests(self) -> None:
        with MockUpstream() as server:
            stdout, stderr = io.StringIO(), io.StringIO()
            env = isolated_env()
            with mock.patch.dict(os.environ, env, clear=True), redirect_stdout(stdout), redirect_stderr(stderr):
                code = main(["hello", "--base-url", server.base_url])
            self.assertEqual(code, 2)
            self.assertEqual(stdout.getvalue(), "")
            self.assertIn("LLM_API_KEY", stderr.getvalue())
            self.assertIn("DEEPSEEK_API_KEY", stderr.getvalue())
            self.assertEqual(server.requests, [])

    def test_missing_api_key_subprocess_exit_code_and_no_http(self) -> None:
        with MockUpstream() as server:
            completed = subprocess.run(
                [sys.executable, "-B", "-m", "llm_tool_loop", "hello", "--base-url", server.base_url],
                cwd=str(PROJECT_ROOT),
                env=isolated_env(),
                capture_output=True,
                text=True,
                timeout=20,
            )
            self.assertEqual(completed.returncode, 2)
            self.assertIn("LLM_API_KEY", completed.stderr)
            self.assertEqual(server.requests, [])

    def test_cli_http_error_exit_2_without_key_leak(self) -> None:
        with MockUpstream() as server:
            server.responses.append((401, {"error": {"message": "bad token " + TEST_KEY}}))
            env = isolated_env(LLM_API_KEY=TEST_KEY)
            stdout, stderr = io.StringIO(), io.StringIO()
            with mock.patch.dict(os.environ, env, clear=True), redirect_stdout(stdout), redirect_stderr(stderr):
                code = main(["hello", "--base-url", server.base_url, "--no-tools"])
            self.assertEqual(code, 2)
            self.assertIn("HTTP 401", stderr.getvalue())
            self.assertNotIn(TEST_KEY, stderr.getvalue())
            self.assertEqual(stdout.getvalue(), "")

    def test_env_and_cli_resolution_precedence(self) -> None:
        env = {
            "LLM_BASE_URL": "https://llm.example.test/v1",
            "OPENAI_BASE_URL": "https://openai.example.test/v1",
            "LLM_MODEL": "model-from-llm-env",
            "LLM_API_KEY": "primary-" + "x" * 20,
            "DEEPSEEK_API_KEY": "secondary-" + "x" * 20,
            "DEEPSEEK_KEY": "tertiary-" + "x" * 20,
        }
        self.assertEqual(resolve_base_url(None, env), "https://llm.example.test/v1")
        self.assertEqual(resolve_base_url("https://cli.example.test/v1/", env), "https://cli.example.test/v1")
        self.assertEqual(resolve_model(None, env), "model-from-llm-env")
        self.assertEqual(resolve_model("cli-model", env), "cli-model")
        self.assertEqual(resolve_api_key(env), "primary-" + "x" * 20)
        self.assertEqual(resolve_api_key({"DEEPSEEK_API_KEY": "deep-api", "DEEPSEEK_KEY": "deep-key"}), "deep-api")
        self.assertEqual(resolve_api_key({"DEEPSEEK_KEY": "deep-key"}), "deep-key")
        self.assertEqual(
            resolve_base_url(None, {"OPENAI_BASE_URL": "https://openai.example.test/v1"}),
            "https://openai.example.test/v1",
        )
        self.assertEqual(resolve_base_url(None, {}), DEFAULT_BASE_URL)
        self.assertEqual(resolve_model(None, {}), DEFAULT_MODEL)

    def test_from_env_reads_key_only_from_environment_mapping(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(
            os.environ, isolated_env(LLM_API_KEY=TEST_KEY), clear=True
        ):
            client = ChatClient.from_env(workspace=tmp, base_url="http://127.0.0.1:9/v1")
            self.assertEqual(client.api_key, TEST_KEY)

            for bad_url in ("ftp://example.invalid/v1", "https://user:pass@example.invalid/v1"):
                with self.subTest(bad_url=bad_url):
                    from llm_tool_loop import ConfigError
                    with self.assertRaises(ConfigError):
                        ChatClient(api_key=TEST_KEY, base_url=bad_url, workspace=tmp)


if __name__ == "__main__":
    unittest.main()
