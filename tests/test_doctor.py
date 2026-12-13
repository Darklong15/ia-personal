from __future__ import annotations

from decimal import Decimal
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from ai_workspace.doctor import LocalLlmProbeResult, run_doctor
from ai_workspace.execution_audit import (
    AuditEvent,
    AuditUsage,
    ExecutionAuditLedger,
)
from ai_workspace.gemini_cli_execution import (
    GeminiCliCommand,
    GeminiCliExecutionError,
)


ROOT = Path(__file__).resolve().parents[1]


def audit_event() -> AuditEvent:
    return AuditEvent(
        task_id="doctor-test",
        task_sha256="a" * 64,
        policy_version="1.0",
        provider="local",
        mode="fast",
        status="succeeded",
        approval_status="not-required",
        usage=AuditUsage(cost_usd=Decimal("0")),
        reason_codes=("doctor_fixture",),
    )


def check(report, name: str):
    return next(item for item in report.checks if item.name == name)


class DoctorTests(unittest.TestCase):
    def run_report(self, audit_ledger: Path, **overrides):
        arguments = {
            "workspace_root": ROOT,
            "policy_config": ROOT / "config" / "automatic.toml",
            "providers_config": ROOT / "config" / "providers.toml",
            "skills_root": ROOT / ".agents" / "skills",
            "local_llm_config": ROOT / "config" / "local_llm.toml",
            "gemini_config": ROOT / "config" / "gemini_cli.toml",
            "audit_ledger": audit_ledger,
            "environment": {
                "OPENAI_API_KEY": "set",
                "GEMINI_API_KEY": "set",
            },
        }
        arguments.update(overrides)
        return run_doctor(**arguments)

    def test_healthy_diagnostic_with_valid_v2_ledger_is_ok(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            ledger_path = Path(directory) / "audit.jsonl"
            ExecutionAuditLedger(ledger_path).append(audit_event())
            with patch(
                "ai_workspace.doctor.current_git_branch",
                return_value="feature/doctor-cli",
            ):
                report = self.run_report(ledger_path)

        self.assertEqual("ok", report.overall_status)
        self.assertEqual(0, report.exit_code)
        self.assertTrue(check(report, "audit_ledger_v2").detail["valid"])

    def test_main_branch_is_a_failure(self) -> None:
        with tempfile.TemporaryDirectory() as directory, patch(
            "ai_workspace.doctor.current_git_branch", return_value="main"
        ):
            report = self.run_report(Path(directory) / "missing.jsonl")

        self.assertEqual("fail", report.overall_status)
        self.assertEqual(2, report.exit_code)
        self.assertEqual("fail", check(report, "git_branch").status)

    def test_tampered_v2_ledger_is_a_failure(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            ledger_path = Path(directory) / "audit.jsonl"
            ExecutionAuditLedger(ledger_path).append(audit_event())
            content = ledger_path.read_text(encoding="utf-8")
            ledger_path.write_text(
                content.replace('"cost_usd":"0"', '"cost_usd":"9"'),
                encoding="utf-8",
            )
            with patch(
                "ai_workspace.doctor.current_git_branch",
                return_value="feature/doctor-cli",
            ):
                report = self.run_report(ledger_path)

        ledger_check = check(report, "audit_ledger_v2")
        self.assertEqual("fail", ledger_check.status)
        self.assertFalse(ledger_check.detail["valid"])

    def test_credentials_are_only_reported_as_booleans(self) -> None:
        openai_secret = "sk-openai-never-print-this"
        gemini_secret = "gemini-never-print-this"
        with tempfile.TemporaryDirectory() as directory, patch(
            "ai_workspace.doctor.current_git_branch",
            return_value="feature/doctor-cli",
        ):
            report = self.run_report(
                Path(directory) / "missing.jsonl",
                environment={
                    "OPENAI_API_KEY": openai_secret,
                    "GEMINI_API_KEY": gemini_secret,
                },
            )

        payload = json.dumps(report.to_dict())
        self.assertNotIn(openai_secret, payload)
        self.assertNotIn(gemini_secret, payload)
        credentials = check(report, "remote_credentials").detail
        self.assertTrue(credentials["openai_api_key"]["configured"])
        self.assertTrue(credentials["gemini_api_key"]["configured"])

    def test_local_llm_live_probe_available_and_unavailable(self) -> None:
        with tempfile.TemporaryDirectory() as directory, patch(
            "ai_workspace.doctor.current_git_branch",
            return_value="feature/doctor-cli",
        ):
            ledger = Path(directory) / "missing.jsonl"
            available = self.run_report(
                ledger,
                check_live=True,
                local_probe=lambda _config: LocalLlmProbeResult(True, 200),
            )
            unavailable = self.run_report(
                ledger,
                check_live=True,
                local_probe=lambda _config: LocalLlmProbeResult(
                    False, reason="connection_failed"
                ),
            )

        self.assertEqual("ok", check(available, "local_llm").status)
        self.assertEqual("fail", check(unavailable, "local_llm").status)

    def test_gemini_live_probe_available_and_unavailable(self) -> None:
        with tempfile.TemporaryDirectory() as directory, patch(
            "ai_workspace.doctor.current_git_branch",
            return_value="feature/doctor-cli",
        ):
            executable = Path(directory).resolve() / (
                "gemini.cmd" if os.name == "nt" else "gemini"
            )
            ledger = Path(directory) / "missing.jsonl"
            command = GeminiCliCommand(executable)
            with patch(
                "ai_workspace.doctor.resolve_gemini_cli", return_value=command
            ), patch(
                "ai_workspace.doctor.validate_gemini_cli_version",
                return_value="0.68.0",
            ):
                available = self.run_report(
                    ledger, gemini_executable=executable
                )
            with patch(
                "ai_workspace.doctor.resolve_gemini_cli",
                side_effect=GeminiCliExecutionError(
                    "executable_not_found", "not available"
                ),
            ):
                unavailable = self.run_report(
                    ledger, gemini_executable=executable
                )

        gemini_available = check(available, "gemini_cli")
        gemini_unavailable = check(unavailable, "gemini_cli")
        self.assertEqual("ok", gemini_available.status)
        self.assertEqual("0.68.0", gemini_available.detail["version"])
        self.assertEqual("fail", gemini_unavailable.status)
        self.assertEqual(
            "executable_not_found", gemini_unavailable.detail["reason"]
        )


if __name__ == "__main__":
    unittest.main()
