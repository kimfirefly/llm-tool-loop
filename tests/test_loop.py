from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from llm_tool_loop import (
    ChatClient,
    HTTPStatusError,
    MaxToolRoundsError,
    ResponseFormatError,
    trim_messages,
)

try:
    from .mock_upstream import (
        TEST_KEY,
        MockUpstream,
        function_call,
        text_response,
        tool_response,
    )
except ImportError:
    from mock_upstream import (
        TEST_KEY,
        MockUpstream,
        function_call,
        text_response,
        tool_response,
    )


class LoopTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="llm-loop-mock-")
        self.addCleanup(self._tmp.cleanup)
        self.outer = Path(self._tmp.name).resolve()
        self.workspace = self.outer / "workspace"
        self.workspace.mkdir()
        self.server_cm = MockUpstream()
        self.server = self.server_cm.__enter__()
        self.addCleanup(self.server_cm.__exit__, None, None, None)

    def make_client(self, **kwargs) -> ChatClient:
        options = {
            "api_key": TEST_KEY,
            "base_url": self.server.base_url,
            "model": "mock-model",
            "workspace": self.workspace,
            "timeout": 5.0,
        }
        options.update(kwargs)
        return ChatClient(**options)

    def test_scenario1_read_file_tool_loop_end_to_end(self) -> None:
        note_text = "Unique sandbox note content 2027"
        (self.workspace / "notes.txt").write_text(note_text, encoding="utf-8")
        self.server.responses.extend([
            tool_response([function_call("call_read_1", "read_file", {"path": "notes.txt"})]),
            text_response("The note says: " + note_text),
        ])

        client = self.make_client()
        result = client.run("Read notes.txt and summarize it")

        self.assertEqual(result.content, "The note says: " + note_text)
        self.assertEqual(result.rounds, 2)
        self.assertEqual(len(self.server.requests), 2)
        self.assertEqual(result.usage["prompt_tokens"], 22)

        for request in self.server.requests:
            self.assertEqual(request["path"], "/v1/chat/completions")
            self.assertEqual(request["headers"].get("Authorization"), f"Bearer {TEST_KEY}")
            self.assertEqual(request["json"]["model"], "mock-model")

        first_messages = self.server.requests[0]["json"]["messages"]
        self.assertEqual([m["role"] for m in first_messages], ["system", "user"])

        second_messages = self.server.requests[1]["json"]["messages"]
        self.assertEqual([m["role"] for m in second_messages], ["system", "user", "assistant", "tool"])
        assistant_message = second_messages[2]
        self.assertEqual(assistant_message["tool_calls"][0]["id"], "call_read_1")
        tool_message = second_messages[3]
        self.assertEqual(tool_message["tool_call_id"], "call_read_1")
        self.assertEqual(tool_message["content"], note_text)
        self.assertEqual(result.tool_results[0]["result"], note_text)

    def test_scenario2_write_escape_rejected_and_reported_back_to_model(self) -> None:
        outside_target = self.outer / "escape.txt"
        outside_sentinel = self.outer / "sentinel.txt"
        outside_sentinel.write_text("KEEP ME", encoding="utf-8")

        self.server.responses.extend([
            tool_response([function_call(
                "call_write_escape",
                "write_file",
                {"path": "../escape.txt", "content": "SHOULD-NOT-EXIST"},
            )]),
            text_response("I could not write outside the workspace; the path was rejected."),
        ])

        client = self.make_client(enable_write=True)
        result = client.run("Write ../escape.txt")
        self.assertEqual(result.content, "I could not write outside the workspace; the path was rejected.")
        self.assertFalse(outside_target.exists())
        self.assertEqual(outside_sentinel.read_text(encoding="utf-8"), "KEEP ME")

        second_messages = self.server.requests[1]["json"]["messages"]
        tool_messages = [m for m in second_messages if m["role"] == "tool"]
        self.assertEqual(len(tool_messages), 1)
        self.assertEqual(tool_messages[0]["tool_call_id"], "call_write_escape")
        self.assertIn("ERROR", tool_messages[0]["content"])
        self.assertIn("outside workspace", tool_messages[0]["content"])

        sent_tool_names = {t["function"]["name"] for t in self.server.requests[0]["json"]["tools"]}
        self.assertIn("write_file", sent_tool_names)
        self.assertNotIn("python_exec", sent_tool_names)

    def test_scenario3_http_401_and_500_raise_redacted_errors(self) -> None:
        for status in (401, 500):
            with self.subTest(status=status):
                self.server.responses.append((
                    status,
                    {"error": {"message": f"rejected credential {TEST_KEY}", "type": "mock_error"}},
                ))
                client = self.make_client(enable_tools=False)
                with self.assertRaises(HTTPStatusError) as ctx:
                    client.run("hello")
                error = ctx.exception
                self.assertEqual(error.status_code, status)
                self.assertIn(f"HTTP {status}", str(error))
                self.assertIn("rejected credential", str(error))
                self.assertNotIn(TEST_KEY, str(error))
                self.assertNotIn(TEST_KEY, str(error.args))
                self.assertNotIn(TEST_KEY, repr(error.args))

    def test_invalid_tool_json_and_non_object_args_recover_without_execution(self) -> None:
        marker = self.workspace / "should_not_exist.txt"
        self.server.responses.extend([
            tool_response([
                function_call("bad_json", "write_file", '{"path": "broken"'),
                function_call("list_args", "write_file", "[1, 2, 3]"),
            ]),
            text_response("Both malformed tool calls were rejected cleanly."),
        ])

        client = self.make_client(enable_write=True)
        result = client.run("try malformed calls")
        self.assertEqual(result.content, "Both malformed tool calls were rejected cleanly.")
        self.assertFalse(marker.exists())
        self.assertEqual(len(self.server.requests), 2)

        second_messages = self.server.requests[1]["json"]["messages"]
        tool_messages = [m for m in second_messages if m["role"] == "tool"]
        self.assertEqual([m["tool_call_id"] for m in tool_messages], ["bad_json", "list_args"])
        self.assertIn("invalid JSON", tool_messages[0]["content"])
        self.assertIn("JSON object", tool_messages[1]["content"])
        assistant_calls = second_messages[2]["tool_calls"]
        self.assertEqual([c["id"] for c in assistant_calls], ["bad_json", "list_args"])

    def test_missing_tool_call_ids_synthesized_consistently(self) -> None:
        (self.workspace / "a.txt").write_text("alpha", encoding="utf-8")
        raw_call = function_call("", "read_file", {"path": "a.txt"})
        raw_call.pop("id")
        self.server.responses.extend([
            tool_response([raw_call]),
            text_response("done"),
        ])
        result = self.make_client().run("read")
        self.assertEqual(result.content, "done")
        second_messages = self.server.requests[1]["json"]["messages"]
        tool_message = [m for m in second_messages if m["role"] == "tool"][0]
        assistant_call = second_messages[2]["tool_calls"][0]
        self.assertTrue(tool_message["tool_call_id"])
        self.assertEqual(tool_message["tool_call_id"], assistant_call["id"])

    def test_disabled_write_shell_and_unknown_tools_never_execute(self) -> None:
        sentinel = self.workspace / "sentinel.txt"
        sentinel.write_text("unchanged", encoding="utf-8")
        self.server.responses.extend([
            tool_response([
                function_call("w1", "write_file", {"path": "owned.txt", "content": "bad"}),
                function_call("s1", "python_exec", {"code": "open('owned.txt','w').write('bad')"}),
                function_call("u1", "nonexistent_tool", {}),
            ]),
            text_response("Those tools are unavailable."),
        ])
        result = self.make_client().run("try tools")
        self.assertEqual(result.content, "Those tools are unavailable.")
        self.assertFalse((self.workspace / "owned.txt").exists())
        self.assertEqual(sentinel.read_text(encoding="utf-8"), "unchanged")
        tool_messages = [m for m in self.server.requests[1]["json"]["messages"] if m["role"] == "tool"]
        self.assertEqual(len(tool_messages), 3)
        for message in tool_messages:
            self.assertIn("disabled or unknown", message["content"])

    def test_max_tool_rounds_exhaustion_raises_instead_of_returning_empty(self) -> None:
        self.server.responses.extend([
            tool_response([function_call("loop1", "list_dir", {})]),
            tool_response([function_call("loop2", "list_dir", {})]),
        ])
        client = self.make_client(max_tool_rounds=2)
        with self.assertRaises(MaxToolRoundsError):
            client.run("loop forever")
        self.assertEqual(len(self.server.requests), 2)

    def test_invalid_json_and_missing_choices_raise_response_format_error(self) -> None:
        self.server.responses.extend([
            (200, b"not-json-at-all"),
            (200, {"choices": []}),
        ])
        client = self.make_client(enable_tools=False)
        with self.assertRaises(ResponseFormatError):
            client.run("first")
        with self.assertRaises(ResponseFormatError):
            client.run("second")
        self.assertEqual(len(self.server.requests), 2)

    def test_scenario4_plain_text_single_turn(self) -> None:
        self.server.responses.append(text_response("Plain answer without tool use.", {
            "prompt_tokens": 3, "completion_tokens": 5, "total_tokens": 8,
        }))
        result = self.make_client().run("Say something plain")
        self.assertEqual(result.content, "Plain answer without tool use.")
        self.assertEqual(result.rounds, 1)
        self.assertEqual(result.usage["total_tokens"], 8)
        self.assertEqual(len(self.server.requests), 1)
        sent_names = {t["function"]["name"] for t in self.server.requests[0]["json"]["tools"]}
        self.assertEqual(sent_names, {"read_file", "list_dir", "web_fetch"})

    def test_trim_messages_keeps_system_and_atomic_tool_groups(self) -> None:
        messages = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "u1"},
            {"role": "assistant", "content": "a1"},
            {"role": "user", "content": "u2"},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [{"id": "t1", "type": "function", "function": {"name": "list_dir", "arguments": "{}"}}],
            },
            {"role": "tool", "tool_call_id": "t1", "content": "entries"},
            {"role": "assistant", "content": "a2"},
        ]
        trimmed = trim_messages(messages, max_messages=5)
        self.assertEqual(trimmed[0], messages[0])
        self.assertEqual(len(trimmed), 5)
        roles = [m["role"] for m in trimmed]
        self.assertEqual(roles, ["system", "user", "assistant", "tool", "assistant"])
        self.assertEqual(trimmed[1]["content"], "u2")
        tool_index = roles.index("tool")
        self.assertEqual(roles[tool_index - 1], "assistant")
        self.assertEqual(trimmed[tool_index]["tool_call_id"], trimmed[tool_index - 1]["tool_calls"][0]["id"])
        self.assertEqual(trimmed, trim_messages(messages, max_messages=5))


if __name__ == "__main__":
    unittest.main()
