"""Offline tests for the governed test runner."""

import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from threading import Event, Thread
import unittest
from unittest.mock import Mock, patch

from ai_workspace.code_context import CodeContextError
from ai_workspace.code_test_runner import MAX_OUTPUT_BYTES, detect_test_runners, run_repo_tests


class CodeTestRunnerTests(unittest.TestCase):
    def setUp(self):
        self.parent = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.repo = self.parent / "repo"
        self.repo.mkdir()

    def write(self, relative, text=""):
        path = self.repo / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def test_detect_catalog_without_execution(self):
        self.write("tests/test_example.py")
        self.write("package.json", '{"scripts":{"test":"node --test"}}')
        commands = {"node": self.parent / "node.exe", "npm": self.parent / "npm.exe",
                    "pytest": self.parent / "pytest.exe"}
        with patch("ai_workspace.code_test_runner._command", side_effect=commands.get):
            self.assertEqual(detect_test_runners(self.repo),
                             ["python_unittest", "pytest", "node_test", "npm_test"])
            self.write("package.json", '{"scripts":{"test":"  "}}')
            self.assertNotIn("npm_test", detect_test_runners(self.repo))
            (self.repo / "package.json").unlink()
            self.write("tests/sample.test.mjs")
            self.assertIn("node_test", detect_test_runners(self.repo))
        with patch("ai_workspace.code_test_runner._command", return_value=None):
            self.assertEqual(detect_test_runners(self.repo), ["python_unittest"])

    def test_unsafe_runner_target_and_root_never_execute(self):
        self.write("tests/test_example.py")
        executor = Mock()
        for runner in ("unknown", "-e", "--eval", ["python_unittest"]):
            with self.subTest(runner=runner), self.assertRaises(CodeContextError):
                run_repo_tests(self.repo, runner, runner_exec=executor)
        for target in ("../test.py", "tests/../test.py", "-e", "--eval", "tests/-e.py",
                       "tests/--eval.py", str(self.repo / "tests/test_example.py"), ".env",
                       ".git/config", "tests/test_example.py:stream", "tests/missing.py"):
            with self.subTest(target=target), self.assertRaises(CodeContextError):
                run_repo_tests(self.repo, "python_unittest", target_file=target, runner_exec=executor)
        with self.assertRaises(CodeContextError):
            run_repo_tests(self.repo, "npm_test", target_file="tests/test_example.py", runner_exec=executor)
        for root in (Path(self.repo.anchor), self.repo / "missing", self.repo / ".git"):
            with self.subTest(root=root), self.assertRaises(CodeContextError):
                run_repo_tests(root, "python_unittest", runner_exec=executor)
        for timeout in (0, 61, True, "30"):
            with self.subTest(timeout=timeout), self.assertRaises(CodeContextError):
                run_repo_tests(self.repo, "python_unittest", timeout_s=timeout, runner_exec=executor)
        executor.assert_not_called()

    def test_linked_target_and_repository_are_rejected(self):
        outside = self.parent / "outside.py"
        outside.write_text("fixture", encoding="utf-8")
        self.write("tests/test_example.py")
        alias = self.parent / "alias"
        try:
            (self.repo / "tests/linked.py").symlink_to(outside)
            alias.symlink_to(self.repo, target_is_directory=True)
        except OSError:
            self.skipTest("Link creation unavailable")
        with self.assertRaises(CodeContextError):
            run_repo_tests(self.repo, "python_unittest", target_file="tests/linked.py")
        with self.assertRaises(CodeContextError):
            detect_test_runners(alias)

    def test_environment_output_limit_and_timeout(self):
        self.write("tests/test_example.py")
        fixture = "sk-" + "x" * 40

        def fake(command, **kwargs):
            self.assertEqual(command[1:], ["-m", "unittest", "discover", "-s", "tests", "-v"])
            self.assertIs(kwargs["shell"], False)
            self.assertEqual(kwargs["cwd"], self.repo)
            self.assertEqual(kwargs["timeout"], 30)
            self.assertEqual(kwargs["stderr"], subprocess.STDOUT)
            for name in ("OPENAI_API_KEY", "GEMINI_API_KEY", "GITHUB_TOKEN", "PYTHONPATH",
                         "NODE_OPTIONS", "CUSTOM_PRIVATE_SETTING"):
                self.assertNotIn(name, kwargs["env"])
            for _ in range(100):
                os.write(kwargs["stdout"], b"fixture " * 100 + b"\n")
            os.write(kwargs["stdout"], ("OPENAI_API_KEY=" + fixture + "\n").encode())
            os.write(kwargs["stdout"], ("File " + str(self.repo / "tests/example.py") + "\n").encode())
            os.write(kwargs["stdout"], b"FAIL: sample\n")
            return subprocess.CompletedProcess(command, 1)

        secret_env = dict.fromkeys(("OPENAI_API_KEY", "GEMINI_API_KEY", "GITHUB_TOKEN", "PYTHONPATH",
                                    "NODE_OPTIONS", "CUSTOM_PRIVATE_SETTING"), "fixture")
        with patch.dict(os.environ, secret_env):
            result = run_repo_tests(self.repo, "python_unittest", runner_exec=fake)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["exit_code"], 1)
        self.assertTrue(result["truncated"])
        self.assertLessEqual(len(result["output_excerpt"].encode()), MAX_OUTPUT_BYTES)
        self.assertIn("FAIL: sample", result["output_excerpt"])
        self.assertNotIn(fixture, result["output_excerpt"])
        self.assertNotIn(str(self.repo), result["output_excerpt"])

        def timeout(command, **kwargs):
            os.write(kwargs["stdout"], b"partial failure\n")
            raise subprocess.TimeoutExpired(command, kwargs["timeout"])

        timed = run_repo_tests(self.repo, "python_unittest", timeout_s=1, runner_exec=timeout)
        self.assertEqual(timed["status"], "timeout")
        self.assertIsNone(timed["exit_code"])
        self.assertIn("partial failure", timed["output_excerpt"])

    def test_real_unittest_pass_fail_and_target(self):
        self.write("tests/test_ok.py", "import unittest\nclass Example(unittest.TestCase):\n"
                   "    def test_ok(self): self.assertEqual(2, 2)\n")
        passed = run_repo_tests(self.repo, "python_unittest")
        self.assertEqual(passed["status"], "passed", passed)
        self.assertEqual(passed["exit_code"], 0)
        self.write("tests/test_fail.py", "import unittest\nclass Example(unittest.TestCase):\n"
                   "    def test_failure(self): self.assertEqual(2, 3)\n")
        failed = run_repo_tests(self.repo, "python_unittest", target_file="tests/test_fail.py")
        self.assertEqual(failed["status"], "failed", failed)
        self.assertIn("AssertionError", failed["output_excerpt"])
        self.assertNotIn(str(self.repo), failed["output_excerpt"])
        self.assertEqual(run_repo_tests(self.repo, "python_unittest",
                                        target_file="tests/test_ok.py")["status"], "passed")

    def test_unavailable_and_concurrent_execution(self):
        with patch("ai_workspace.code_test_runner._command", return_value=None):
            self.assertEqual(run_repo_tests(self.repo, "node_test")["status"], "unavailable")
        self.write("tests/test_example.py")
        entered, release = Event(), Event()
        results = []

        def fake(command, **kwargs):
            entered.set()
            release.wait(5)
            return subprocess.CompletedProcess(command, 0)

        worker = Thread(target=lambda: results.append(
            run_repo_tests(self.repo, "python_unittest", runner_exec=fake)), daemon=True)
        worker.start()
        try:
            self.assertTrue(entered.wait(5))
            with self.assertRaisesRegex(CodeContextError, "test_runner_busy"):
                run_repo_tests(self.repo, "python_unittest", runner_exec=Mock())
        finally:
            release.set()
            worker.join(5)
        self.assertEqual(results[0]["status"], "passed")
