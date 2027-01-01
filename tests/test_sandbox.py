from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from llm_tool_loop import SandboxError, ToolRegistry, WorkspaceSandbox

try:
    from .mock_upstream import TEST_KEY
except ImportError:
    from mock_upstream import TEST_KEY


class SandboxTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="llm-loop-sandbox-")
        self.addCleanup(self._tmp.cleanup)
        self.outer = Path(self._tmp.name).resolve()
        self.root = self.outer / "workspace"
        self.root.mkdir()
        self.outside_sentinel = self.outer / "outside.txt"
        self.outside_sentinel.write_text("OUTSIDE-SENTINEL-INTACT", encoding="utf-8")
        self.sandbox = WorkspaceSandbox(self.root)

    def test_relative_traversal_variants_rejected_and_sentinel_intact(self) -> None:
        registry = ToolRegistry(self.root, enable_write=True)
        variants = [
            "../outside.txt",
            "sub/../../outside.txt",
            "..\\escape.txt",
            "sub\\..\\..\\outside.txt",
            "sub/..\\..\\outside.txt",
            "./../outside.txt",
        ]
        for bad in variants:
            with self.subTest(path=bad):
                with self.assertRaises(SandboxError):
                    self.sandbox.resolve(bad)
                write_result = registry.execute("write_file", {"path": bad, "content": "PWNED"})
                read_result = registry.execute("read_file", {"path": bad})
                self.assertTrue(write_result.startswith("ERROR:"), write_result)
                self.assertIn("outside workspace", write_result)
                self.assertTrue(read_result.startswith("ERROR:"), read_result)

        self.assertEqual(self.outside_sentinel.read_text(encoding="utf-8"), "OUTSIDE-SENTINEL-INTACT")
        self.assertFalse((self.outer / "escape.txt").exists())
        self.assertFalse((self.outer / "PWNED").exists())
        self.assertFalse((self.root / "escape.txt").exists())

    def test_absolute_outside_drive_and_unc_paths_rejected(self) -> None:
        registry = ToolRegistry(self.root, enable_write=True)
        outside_abs = str(self.outside_sentinel)
        drive_style = "C" + ":\\outside-drive.txt"
        unc_style = "\\" + "\\127.0.0.1\\share\\outside.txt"
        candidates = [outside_abs, "/etc/passwd", drive_style, unc_style]

        for bad in candidates:
            with self.subTest(path=bad):
                with self.assertRaises(SandboxError):
                    self.sandbox.resolve(bad)
                result = registry.execute("write_file", {"path": bad, "content": "bad"})
                self.assertTrue(result.startswith("ERROR:"), result)

        self.assertEqual(self.outside_sentinel.read_text(encoding="utf-8"), "OUTSIDE-SENTINEL-INTACT")
        self.assertFalse((self.outer / "workspace" / "etc" / "passwd").exists())

    def test_normal_relative_backslash_nested_and_inside_absolute_allowed(self) -> None:
        registry = ToolRegistry(self.root, enable_write=True)
        write_result = registry.execute(
            "write_file", {"path": "sub\\nested\\note.txt", "content": "hello-sandbox"}
        )
        self.assertIn("[ok]", write_result)
        target = self.root / "sub" / "nested" / "note.txt"
        self.assertEqual(target.read_text(encoding="utf-8"), "hello-sandbox")

        self.assertEqual(registry.execute("read_file", {"path": "sub/nested/note.txt"}), "hello-sandbox")
        self.assertEqual(registry.execute("read_file", {"path": str(target)}), "hello-sandbox")
        self.assertIn("D  nested", registry.execute("list_dir", {"path": "sub"}))
        self.assertIn("F  note.txt", registry.execute("list_dir", {"path": "sub/nested"}))
        self.assertIn("D  sub", registry.execute("list_dir", {}))
        self.assertEqual(self.outside_sentinel.read_text(encoding="utf-8"), "OUTSIDE-SENTINEL-INTACT")

    def test_symlink_escape_rejected_when_supported(self) -> None:
        (self.outer / "secret.txt").write_text("SECRET-OUTSIDE", encoding="utf-8")
        (self.root / "inside.txt").write_text("INSIDE-OK", encoding="utf-8")

        dir_link = self.root / "escape_dir"
        dir_link_created = False
        try:
            dir_link.symlink_to(self.outer, target_is_directory=True)
            dir_link_created = True
        except (OSError, NotImplementedError) as exc:
            print(f"[test] inline symlink-dir subcheck skipped: {type(exc).__name__} winerror={getattr(exc, 'winerror', None)}", file=sys.stderr)

        if dir_link_created:
            try:
                with self.assertRaises(SandboxError):
                    self.sandbox.resolve("escape_dir/secret.txt")
                read_result = ToolRegistry(self.root).execute(
                    "read_file", {"path": "escape_dir/secret.txt"}
                )
                write_result = ToolRegistry(self.root, enable_write=True).execute(
                    "write_file", {"path": "escape_dir/created_by_escape.txt", "content": "BAD"}
                )
                self.assertIn("outside workspace", read_result)
                self.assertIn("outside workspace", write_result)
                self.assertFalse((self.outer / "created_by_escape.txt").exists())
            finally:
                try:
                    dir_link.unlink()
                except OSError:
                    dir_link.rmdir()

        file_link = self.root / "escape_file.txt"
        file_link_created = False
        try:
            file_link.symlink_to(self.outside_sentinel, target_is_directory=False)
            file_link_created = True
        except (OSError, NotImplementedError) as exc:
            print(f"[test] inline symlink-file subcheck skipped: {type(exc).__name__} winerror={getattr(exc, 'winerror', None)}", file=sys.stderr)

        if file_link_created:
            try:
                write_result = ToolRegistry(self.root, enable_write=True).execute(
                    "write_file", {"path": "escape_file.txt", "content": "OVERWRITTEN"}
                )
                self.assertIn("outside workspace", write_result)
            finally:
                file_link.unlink()

        self.assertEqual(self.outside_sentinel.read_text(encoding="utf-8"), "OUTSIDE-SENTINEL-INTACT")
        self.assertEqual((self.root / "inside.txt").read_text(encoding="utf-8"), "INSIDE-OK")

    def test_dangerous_tools_disabled_by_default_and_enable_flags_work(self) -> None:
        default_registry = ToolRegistry(self.root)
        self.assertEqual(default_registry.enabled_names(), {"read_file", "list_dir", "web_fetch"})
        self.assertNotIn("write_file", {s["function"]["name"] for s in default_registry.schemas()})

        write_attempt = default_registry.execute("write_file", {"path": "a.txt", "content": "x"})
        shell_attempt = default_registry.execute("python_exec", {"code": "print(1)"})
        self.assertIn("disabled or unknown", write_attempt)
        self.assertIn("disabled or unknown", shell_attempt)
        self.assertFalse((self.root / "a.txt").exists())

        enabled_names = ToolRegistry(
            self.root, enable_write=True, enable_shell=True
        ).enabled_names()
        self.assertIn("write_file", enabled_names)
        self.assertIn("python_exec", enabled_names)

    def test_python_exec_opt_in_uses_workspace_cwd_and_strips_api_keys(self) -> None:
        registry = ToolRegistry(self.root, enable_shell=True, python_timeout=10)
        code = (
            "import os; "
            "print(os.getcwd()); "
            "print('KEY=' + os.environ.get('LLM_API_KEY', 'unset'))"
        )
        with mock.patch.dict(os.environ, {"LLM_API_KEY": TEST_KEY}):
            output = registry.execute("python_exec", {"code": code})
        self.assertIn("[exit=0]", output)
        self.assertNotIn(TEST_KEY, output)
        self.assertIn("KEY=unset", output)
        cwd_line = output.splitlines()[1]
        self.assertEqual(Path(cwd_line).resolve(), self.root)

    def test_python_exec_timeout_is_bounded_and_reported(self) -> None:
        registry = ToolRegistry(self.root, enable_shell=True, python_timeout=0.2)
        result = registry.execute("python_exec", {"code": "import time; time.sleep(5)"})
        self.assertIn("timed out", result)

    def test_web_fetch_rejects_non_http_schemes_without_network(self) -> None:
        registry = ToolRegistry(self.root)
        for url in ("file:///etc/passwd", "ftp://example.invalid/a", "gopher://127.0.0.1/"):
            with self.subTest(url=url):
                result = registry.execute("web_fetch", {"url": url})
                self.assertIn("only supports http", result)

    def test_nonexistent_workspace_root_rejected(self) -> None:
        with self.assertRaises(SandboxError):
            WorkspaceSandbox(self.outer / "does-not-exist")


if __name__ == "__main__":
    unittest.main()
