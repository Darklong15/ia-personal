from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest

from ai_workspace.cli import main


class CliTests(unittest.TestCase):
    def test_requested_case_is_machine_readable_and_blocked_pending_approval(self) -> None:
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            exit_code = main(
                [
                    "classify",
                    "--risk",
                    "high",
                    "--scope",
                    "large",
                    "--depth",
                    "advanced",
                    "--critical",
                ]
            )
        result = json.loads(output.getvalue())
        self.assertEqual(2, exit_code)
        self.assertEqual("quality", result["mode"])
        self.assertTrue(result["approval_required"])

    def test_skill_catalog_lists_built_in_skills(self) -> None:
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            exit_code = main(["skills", "list"])
        result = json.loads(output.getvalue())
        self.assertEqual(0, exit_code)
        self.assertEqual(
            ["automatic-mode", "repository-development"],
            [skill["name"] for skill in result],
        )

    def test_skill_validation_is_machine_readable(self) -> None:
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            exit_code = main(["skills", "validate"])
        result = json.loads(output.getvalue())
        self.assertEqual(0, exit_code)
        self.assertTrue(result["valid"])
        self.assertEqual([], result["issues"])

    def test_provider_catalog_is_machine_readable(self) -> None:
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            exit_code = main(["providers", "list"])
        result = json.loads(output.getvalue())
        self.assertEqual(0, exit_code)
        self.assertEqual(
            ["chatgpt", "gemini_cli", "local"],
            [provider["name"] for provider in result],
        )

    def test_execution_plan_selects_local_for_private_context(self) -> None:
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            exit_code = main(
                [
                    "plan",
                    "--risk",
                    "low",
                    "--scope",
                    "small",
                    "--depth",
                    "basic",
                    "--branch",
                    "feature/provider-orchestration",
                    "--capability",
                    "private-context",
                    "--local-only",
                ]
            )
        result = json.loads(output.getvalue())
        self.assertEqual(0, exit_code)
        self.assertTrue(result["execution_allowed"])
        self.assertEqual("local", result["routing"]["primary"]["name"])

    def test_dry_run_prepares_local_invocation_without_echoing_prompt(self) -> None:
        prompt = "contenido privado que no debe aparecer"
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "prompt.txt"
            path.write_text(prompt, encoding="utf-8")
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                exit_code = main(
                    [
                        "dry-run",
                        "--risk",
                        "low",
                        "--scope",
                        "small",
                        "--depth",
                        "basic",
                        "--branch",
                        "feature/provider-adapters",
                        "--capability",
                        "private-context",
                        "--local-only",
                        "--task-id",
                        "cli-local-001",
                        "--prompt-file",
                        str(path),
                    ]
                )
        payload = output.getvalue()
        result = json.loads(payload)
        self.assertEqual(0, exit_code)
        self.assertEqual("prepared", result["status"])
        self.assertFalse(result["executed"])
        self.assertEqual("local", result["invocation"]["provider"])
        self.assertNotIn(prompt, payload)

    def test_dry_run_rejects_plan_waiting_for_approval(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "prompt.txt"
            path.write_text("test", encoding="utf-8")
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                exit_code = main(
                    [
                        "dry-run",
                        "--risk",
                        "high",
                        "--scope",
                        "large",
                        "--depth",
                        "advanced",
                        "--branch",
                        "feature/provider-adapters",
                        "--task-id",
                        "cli-blocked-001",
                        "--prompt-file",
                        str(path),
                    ]
                )
        result = json.loads(output.getvalue())
        self.assertEqual(2, exit_code)
        self.assertIn("not authorized", result["error"])


if __name__ == "__main__":
    unittest.main()
