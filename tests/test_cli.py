from __future__ import annotations

import contextlib
from datetime import datetime, timezone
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

    def test_audit_commands_record_verify_and_summarize_usage(self) -> None:
        month = datetime.now(timezone.utc).strftime("%Y-%m")
        with tempfile.TemporaryDirectory() as directory:
            ledger = Path(directory) / "audit.jsonl"
            record_output = io.StringIO()
            with contextlib.redirect_stdout(record_output):
                record_exit = main(
                    [
                        "audit",
                        "record",
                        "--ledger",
                        str(ledger),
                        "--task-id",
                        "cli-audit-001",
                        "--task-sha256",
                        "a" * 64,
                        "--provider",
                        "local",
                        "--mode",
                        "quality",
                        "--status",
                        "succeeded",
                        "--approval-status",
                        "approved",
                        "--approval-reference",
                        "approval-cli-001",
                        "--input-tokens",
                        "120",
                        "--output-tokens",
                        "30",
                        "--cache-read-tokens",
                        "20",
                        "--cost-usd",
                        "0.50",
                        "--rounds",
                        "2",
                        "--reason-code",
                        "human_approval_recorded",
                    ]
                )
            verify_output = io.StringIO()
            with contextlib.redirect_stdout(verify_output):
                verify_exit = main(
                    ["audit", "verify", "--ledger", str(ledger)]
                )
            summary_output = io.StringIO()
            with contextlib.redirect_stdout(summary_output):
                summary_exit = main(
                    [
                        "audit",
                        "summary",
                        "--ledger",
                        str(ledger),
                        "--month",
                        month,
                    ]
                )

        recorded = json.loads(record_output.getvalue())
        verified = json.loads(verify_output.getvalue())
        summary = json.loads(summary_output.getvalue())
        self.assertEqual(0, record_exit)
        self.assertTrue(recorded["recorded"])
        self.assertEqual(0, verify_exit)
        self.assertTrue(verified["valid"])
        self.assertEqual(0, summary_exit)
        self.assertEqual("0.5", summary["cost_usd"])
        self.assertEqual(150, summary["total_tokens"])

    def test_audit_command_rejects_unapproved_success(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                exit_code = main(
                    [
                        "audit",
                        "record",
                        "--ledger",
                        str(Path(directory) / "audit.jsonl"),
                        "--task-id",
                        "cli-audit-blocked",
                        "--task-sha256",
                        "a" * 64,
                        "--provider",
                        "local",
                        "--mode",
                        "quality",
                        "--status",
                        "succeeded",
                        "--approval-status",
                        "required",
                    ]
                )

        result = json.loads(output.getvalue())
        self.assertEqual(2, exit_code)
        self.assertIn("unapproved", result["error"])


if __name__ == "__main__":
    unittest.main()
