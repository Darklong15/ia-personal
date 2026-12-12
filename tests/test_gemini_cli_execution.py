from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from ai_workspace.approval_records import ApprovalAuthority, ApprovalScope
from ai_workspace.execution_audit import ExecutionAuditLedger
from ai_workspace.gemini_cli_execution import (
    GeminiCliCommand,
    GeminiCliConfig,
    GeminiCliExecutionBoundary,
    GeminiCliExecutionError,
    GeminiCliLimits,
)
from ai_workspace.policy import AutomaticPolicy, BudgetUsage, TaskProfile
from ai_workspace.provider_adapters import ExecutionRequest
from ai_workspace.provider_registry import ProviderRegistry


ROOT = Path(__file__).resolve().parents[1]
POLICY_PATH = ROOT / "config" / "automatic.toml"
PROVIDERS_PATH = ROOT / "config" / "providers.toml"
FAKE_CLI = ROOT / "tests" / "fake_gemini_cli.py"
BRANCH = "feature/gemini-cli-execution"


class GeminiCliExecutionTests(unittest.TestCase):
    def _workspace(self, directory: str, branch: str = BRANCH) -> Path:
        workspace = Path(directory)
        git_dir = workspace / ".git"
        git_dir.mkdir()
        (git_dir / "HEAD").write_text(
            f"ref: refs/heads/{branch}\n", encoding="utf-8"
        )
        return workspace

    def _boundary(
        self,
        workspace: Path,
        behavior: str = "success",
        *,
        version: str = "0.71.1",
        timeout_ms: int = 2_000,
        max_output_bytes: int = 20_000,
        command: bool = True,
    ) -> tuple[GeminiCliExecutionBoundary, ExecutionAuditLedger]:
        ledger = ExecutionAuditLedger(workspace / ".ai-workspace" / "audit.jsonl")
        config = GeminiCliConfig(
            version="1.0",
            minimum_version=(0, 68, 0),
            workspace_root=workspace,
            workdir=workspace / ".ai-workspace" / "gemini-runtime",
            limits=GeminiCliLimits(
                timeout_ms=timeout_ms,
                version_timeout_ms=1_000,
                max_input_bytes=10_000,
                max_output_bytes=max_output_bytes,
                poll_interval_ms=5,
            ),
            executable_paths=(),
        )
        fake = (
            GeminiCliCommand(
                Path(sys.executable).resolve(),
                (str(FAKE_CLI), behavior, version),
            )
            if command
            else None
        )
        return (
            GeminiCliExecutionBoundary(
                policy=AutomaticPolicy.from_file(POLICY_PATH),
                providers=ProviderRegistry.from_file(PROVIDERS_PATH),
                config=config,
                audit_ledger=ledger,
                command=fake,
            ),
            ledger,
        )

    @staticmethod
    def _low_task(branch: str = BRANCH) -> TaskProfile:
        return TaskProfile(
            risk="low", scope="small", depth="basic", branch=branch
        )

    @staticmethod
    def _high_task(branch: str = BRANCH) -> TaskProfile:
        return TaskProfile(
            risk="high", scope="large", depth="advanced", branch=branch
        )

    @staticmethod
    def _medium_task(branch: str = BRANCH) -> TaskProfile:
        return TaskProfile(
            risk="medium", scope="medium", depth="standard", branch=branch
        )

    @staticmethod
    def _approval(
        authority: ApprovalAuthority,
        request: ExecutionRequest,
        *,
        issued_at: datetime | None = None,
    ):
        scope = ApprovalScope(
            task_id=request.task_id,
            task_sha256=request.prompt_sha256,
            branch=BRANCH,
            provider="gemini_cli",
            mode="quality",
            policy_version="1.0",
            registry_version="1.1",
            capabilities=(),
            allow_remote=True,
            risk="high",
            scope="large",
            depth="advanced",
            critical=False,
            external_write=False,
            destructive_action=False,
            secret_access=False,
            estimated_input_tokens=1000,
            estimated_output_tokens=250,
            estimated_cost_usd=Decimal("1.25"),
        )
        return authority.issue(
            scope, "owner-001", expires_in_minutes=30, now=issued_at
        )

    def test_success_captures_provider_reported_usage(self) -> None:
        prompt = "private prompt for fake Gemini"
        with tempfile.TemporaryDirectory() as directory:
            workspace = self._workspace(directory)
            boundary, ledger = self._boundary(workspace)
            result = boundary.execute(
                task=self._medium_task(),
                usage=BudgetUsage(1000, 250, 1.25),
                request=ExecutionRequest("gemini-success-001", prompt),
            )
            serialized = ledger.path.read_text(encoding="utf-8")
            records = [json.loads(line) for line in serialized.splitlines()]

        self.assertTrue(result.succeeded)
        self.assertEqual("0.71.1", result.cli_version)
        self.assertEqual("private fake response", result.response)
        self.assertEqual("provider-reported", result.usage.token_source)
        self.assertEqual(120, result.usage.input_tokens)
        self.assertEqual(45, result.usage.output_tokens)
        self.assertEqual(10, result.usage.cache_read_tokens)
        self.assertEqual("estimated", result.usage.cost_source)
        self.assertNotIn(prompt, serialized)
        self.assertNotIn("private fake response", serialized)
        self.assertIn("provider_usage_reported", records[1]["reason_codes"])
        self.assertTrue(ledger.verify().valid)

    def test_missing_executable_is_rejected_without_path_search(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            workspace = self._workspace(directory)
            boundary, _ = self._boundary(workspace, command=False)
            missing = workspace / "missing" / "gemini.exe"
            with self.assertRaisesRegex(
                GeminiCliExecutionError, "trusted paths"
            ):
                boundary.execute(
                    task=self._low_task(),
                    usage=BudgetUsage(),
                    request=ExecutionRequest("missing-cli-001", "private"),
                    executable=missing,
                )

    def test_invalid_and_old_versions_are_rejected(self) -> None:
        for version, code in (
            ("not-a-version", "invalid_version"),
            ("0.67.9", "version_too_old"),
        ):
            with self.subTest(version=version), tempfile.TemporaryDirectory() as directory:
                workspace = self._workspace(directory)
                boundary, _ = self._boundary(workspace, version=version)
                with self.assertRaises(GeminiCliExecutionError) as raised:
                    boundary.execute(
                        task=self._low_task(),
                        usage=BudgetUsage(),
                        request=ExecutionRequest("version-001", "private"),
                    )
                self.assertEqual(code, raised.exception.code)

    def test_main_branch_is_rejected_before_process_start(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            workspace = self._workspace(directory, "main")
            boundary, ledger = self._boundary(workspace)
            with self.assertRaisesRegex(GeminiCliExecutionError, "forbidden on main"):
                boundary.execute(
                    task=self._low_task("main"),
                    usage=BudgetUsage(),
                    request=ExecutionRequest("main-blocked-001", "private"),
                )
            self.assertFalse(ledger.path.exists())

    def test_branch_mismatch_is_rejected_before_process_start(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            workspace = self._workspace(directory, "feature/different-branch")
            boundary, ledger = self._boundary(workspace)
            with self.assertRaisesRegex(GeminiCliExecutionError, "does not match"):
                boundary.execute(
                    task=self._low_task(),
                    usage=BudgetUsage(),
                    request=ExecutionRequest("branch-blocked-001", "private"),
                )
            self.assertFalse(ledger.path.exists())

    def test_remote_and_private_context_restrictions_are_enforced(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            workspace = self._workspace(directory)
            boundary, _ = self._boundary(workspace)
            with self.assertRaisesRegex(GeminiCliExecutionError, "requires remote"):
                boundary.execute(
                    task=self._low_task(),
                    usage=BudgetUsage(),
                    request=ExecutionRequest("remote-blocked-001", "private"),
                    allow_remote=False,
                )
            with self.assertRaisesRegex(GeminiCliExecutionError, "private-context"):
                boundary.execute(
                    task=self._low_task(),
                    usage=BudgetUsage(),
                    request=ExecutionRequest("private-blocked-001", "private"),
                    capabilities=("private-context",),
                )

    def test_missing_invalid_and_expired_approvals_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            workspace = self._workspace(directory)
            boundary, _ = self._boundary(workspace)
            request = ExecutionRequest("approval-001", "private")
            with self.assertRaisesRegex(GeminiCliExecutionError, "signed approval"):
                boundary.execute(
                    task=self._high_task(),
                    usage=BudgetUsage(1000, 250, 1.25),
                    request=request,
                )

            issuer = ApprovalAuthority(b"k" * 32)
            wrong = ApprovalAuthority(b"z" * 32)
            with self.assertRaisesRegex(GeminiCliExecutionError, "signature_mismatch"):
                boundary.execute(
                    task=self._high_task(),
                    usage=BudgetUsage(1000, 250, 1.25),
                    request=request,
                    approval_authority=wrong,
                    approval_record=self._approval(issuer, request),
                )

            expired = self._approval(
                issuer,
                request,
                issued_at=datetime.now(timezone.utc) - timedelta(hours=2),
            )
            with self.assertRaisesRegex(GeminiCliExecutionError, "approval_expired"):
                boundary.execute(
                    task=self._high_task(),
                    usage=BudgetUsage(1000, 250, 1.25),
                    request=request,
                    approval_authority=issuer,
                    approval_record=expired,
                )

    def test_valid_signed_approval_unlocks_quality_execution(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            workspace = self._workspace(directory)
            boundary, ledger = self._boundary(workspace)
            request = ExecutionRequest("approval-valid-001", "private")
            authority = ApprovalAuthority(b"k" * 32)
            result = boundary.execute(
                task=self._high_task(),
                usage=BudgetUsage(1000, 250, 1.25),
                request=request,
                approval_authority=authority,
                approval_record=self._approval(authority, request),
            )
            records = [
                json.loads(line)
                for line in ledger.path.read_text(encoding="utf-8").splitlines()
            ]

        self.assertTrue(result.succeeded)
        self.assertEqual("approved", records[0]["approval"]["status"])
        self.assertEqual(
            records[0]["approval"]["reference"],
            records[1]["approval"]["reference"],
        )

    def test_timeout_cancellation_and_output_limit_are_audited(self) -> None:
        cases = (
            ("timeout", {"timeout_ms": 50}, "timed-out"),
            ("output-limit", {"max_output_bytes": 256}, "failed"),
        )
        for behavior, options, status in cases:
            with self.subTest(behavior=behavior), tempfile.TemporaryDirectory() as directory:
                workspace = self._workspace(directory)
                boundary, ledger = self._boundary(
                    workspace, behavior, **options
                )
                result = boundary.execute(
                    task=self._low_task(),
                    usage=BudgetUsage(),
                    request=ExecutionRequest(f"{behavior}-001", "private"),
                )
                self.assertEqual(status, result.status)
                self.assertTrue(ledger.verify().valid)

        with tempfile.TemporaryDirectory() as directory:
            workspace = self._workspace(directory)
            boundary, ledger = self._boundary(workspace, "timeout")
            cancelled = threading.Event()
            cancelled.set()
            result = boundary.execute(
                task=self._low_task(),
                usage=BudgetUsage(),
                request=ExecutionRequest("cancelled-001", "private"),
                cancel_event=cancelled,
            )
            self.assertEqual("cancelled", result.status)
            self.assertTrue(ledger.verify().valid)

    def test_errors_and_environment_are_sanitized(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            workspace = self._workspace(directory)
            boundary, ledger = self._boundary(workspace, "failure")
            result = boundary.execute(
                task=self._low_task(),
                usage=BudgetUsage(),
                request=ExecutionRequest("failure-001", "private"),
            )
            serialized = json.dumps(result.to_dict()) + ledger.path.read_text(
                encoding="utf-8"
            )
            self.assertEqual(7, result.exit_code)
            self.assertIn(b"private-provider-error", result.stderr)
            self.assertNotIn("private-provider-error", serialized)

        with tempfile.TemporaryDirectory() as directory:
            workspace = self._workspace(directory)
            boundary, _ = self._boundary(workspace, "environment")
            with patch.dict(
                os.environ,
                {
                    "UNRELATED_PRIVATE_SECRET": "must-not-leak",
                    "GEMINI_API_KEY": "provider-key-for-fake",
                },
            ):
                result = boundary.execute(
                    task=self._low_task(),
                    usage=BudgetUsage(),
                    request=ExecutionRequest("environment-001", "private"),
                )
            names = set(json.loads(result.response))
            self.assertIn("GEMINI_API_KEY", names)
            self.assertNotIn("UNRELATED_PRIVATE_SECRET", names)
            self.assertNotIn("provider-key-for-fake", json.dumps(result.to_dict()))

        with tempfile.TemporaryDirectory() as directory:
            workspace = self._workspace(directory)
            boundary, ledger = self._boundary(workspace, "provider-error")
            result = boundary.execute(
                task=self._low_task(),
                usage=BudgetUsage(),
                request=ExecutionRequest("provider-error-001", "private"),
            )
            serialized = json.dumps(result.to_dict()) + ledger.path.read_text(
                encoding="utf-8"
            )
            self.assertEqual("gemini_provider_error", result.reason_code)
            self.assertNotIn("private remote rejection", serialized)

    def test_missing_metrics_are_marked_as_estimated(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            workspace = self._workspace(directory)
            boundary, ledger = self._boundary(workspace, "no-usage")
            result = boundary.execute(
                task=self._medium_task(),
                usage=BudgetUsage(200, 50, 0.75),
                request=ExecutionRequest("estimated-001", "private"),
            )
            records = [
                json.loads(line)
                for line in ledger.path.read_text(encoding="utf-8").splitlines()
            ]

        self.assertEqual("estimated", result.usage.token_source)
        self.assertEqual(200, result.usage.input_tokens)
        self.assertEqual(50, result.usage.output_tokens)
        self.assertIn("usage_estimated", records[1]["reason_codes"])

    def test_repository_configuration_is_valid_and_private(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory)
            config = GeminiCliConfig.from_file(
                ROOT / "config" / "gemini_cli.toml",
                workspace_root=workspace,
            )

        self.assertEqual((0, 68, 0), config.minimum_version)
        self.assertTrue(
            config.workdir.is_relative_to(
                (workspace / ".ai-workspace").resolve()
            )
        )
        self.assertEqual((), config.executable_paths)

    def test_execution_arguments_never_contain_prompt_content(self) -> None:
        prompt = "private command history content"
        command = GeminiCliCommand(
            Path(sys.executable).resolve(),
            (str(FAKE_CLI), "success", "0.71.1"),
        )

        self.assertNotIn(prompt, " ".join(command.execution_command))
        self.assertNotIn("--prompt", command.execution_command)
        self.assertNotIn("-p", command.execution_command)


if __name__ == "__main__":
    unittest.main()
