from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from ai_workspace.approval_records import ApprovalAuthority, ApprovalScope
from ai_workspace.execution_audit import ExecutionAuditLedger
from ai_workspace.local_execution import (
    LocalExecutionBoundary,
    LocalExecutionCatalog,
    LocalExecutionError,
    LocalExecutionLimits,
    LocalProgramSpec,
)
from ai_workspace.policy import AutomaticPolicy, BudgetUsage, TaskProfile
from ai_workspace.provider_adapters import ExecutionRequest
from ai_workspace.provider_registry import ProviderRegistry


ROOT = Path(__file__).resolve().parents[1]
POLICY_PATH = ROOT / "config" / "automatic.toml"
PROVIDERS_PATH = ROOT / "config" / "providers.toml"


def python_program(name: str, script: str) -> LocalProgramSpec:
    return LocalProgramSpec(
        name=name,
        executable=Path(sys.executable).resolve(),
        arguments=("-c", script),
    )


class LocalExecutionTests(unittest.TestCase):
    def _workspace(self, directory: str, branch: str) -> Path:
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
        program: LocalProgramSpec,
        *,
        timeout_ms: int = 2_000,
        max_input_bytes: int = 10_000,
        max_output_bytes: int = 10_000,
    ) -> tuple[LocalExecutionBoundary, ExecutionAuditLedger]:
        ledger = ExecutionAuditLedger(workspace / ".ai-workspace" / "audit.jsonl")
        catalog = LocalExecutionCatalog(
            version="1.0",
            workspace_root=workspace,
            workdir=workspace / ".ai-workspace" / "runtime",
            limits=LocalExecutionLimits(
                timeout_ms=timeout_ms,
                max_input_bytes=max_input_bytes,
                max_output_bytes=max_output_bytes,
                poll_interval_ms=5,
            ),
            programs=(program,),
        )
        return (
            LocalExecutionBoundary(
                policy=AutomaticPolicy.from_file(POLICY_PATH),
                providers=ProviderRegistry.from_file(PROVIDERS_PATH),
                catalog=catalog,
                audit_ledger=ledger,
            ),
            ledger,
        )

    @staticmethod
    def _low_task(branch: str = "feature/local-execution") -> TaskProfile:
        return TaskProfile(
            risk="low", scope="small", depth="basic", branch=branch
        )

    @staticmethod
    def _high_task(branch: str = "feature/local-execution") -> TaskProfile:
        return TaskProfile(
            risk="high", scope="large", depth="advanced", branch=branch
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
            branch="feature/local-execution",
            provider="local",
            mode="quality",
            policy_version="1.0",
            registry_version="1.0",
            capabilities=("private-context",),
            allow_remote=False,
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
            scope,
            "owner-001",
            expires_in_minutes=30,
            now=issued_at,
        )

    def test_success_uses_stdin_and_writes_sanitized_audit_events(self) -> None:
        prompt = "contenido privado local"
        script = (
            "import hashlib,sys;"
            "data=sys.stdin.buffer.read();"
            "sys.stdout.write(hashlib.sha256(data).hexdigest())"
        )
        with tempfile.TemporaryDirectory() as directory:
            workspace = self._workspace(directory, "feature/local-execution")
            boundary, ledger = self._boundary(
                workspace, python_program("hash-worker", script)
            )
            request = ExecutionRequest("local-success-001", prompt)
            authority = ApprovalAuthority(b"k" * 32)
            result = boundary.execute(
                task=self._high_task(),
                usage=BudgetUsage(1000, 250, 1.25),
                request=request,
                program_name="hash-worker",
                approval_authority=authority,
                approval_record=self._approval(authority, request),
            )
            serialized = ledger.path.read_text(encoding="utf-8")
            records = [json.loads(line) for line in serialized.splitlines()]
            summary = ledger.summary(datetime.now(timezone.utc).strftime("%Y-%m"))

        self.assertTrue(result.succeeded)
        self.assertEqual(0, result.exit_code)
        self.assertEqual(
            sha256(prompt.encode("utf-8")).hexdigest().encode("utf-8"),
            result.stdout,
        )
        self.assertEqual(2, len(records))
        self.assertEqual("prepared", records[0]["status"])
        self.assertEqual("succeeded", records[1]["status"])
        self.assertEqual(0, records[1]["execution"]["exit_code"])
        self.assertEqual("1.25", summary["cost_usd"])
        self.assertNotIn(prompt, serialized)
        self.assertTrue(ledger.verify().valid)

    def test_main_branch_is_rejected_before_execution(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            workspace = self._workspace(directory, "main")
            boundary, ledger = self._boundary(
                workspace, python_program("worker", "print('should-not-run')")
            )
            with self.assertRaisesRegex(LocalExecutionError, "forbidden on main"):
                boundary.execute(
                    task=self._low_task("main"),
                    usage=BudgetUsage(),
                    request=ExecutionRequest("main-blocked-001", "private"),
                    program_name="worker",
                )

            self.assertFalse(ledger.path.exists())

    def test_missing_approval_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            workspace = self._workspace(directory, "feature/local-execution")
            boundary, _ = self._boundary(
                workspace, python_program("worker", "print('blocked')")
            )
            with self.assertRaisesRegex(LocalExecutionError, "signed approval"):
                boundary.execute(
                    task=self._high_task(),
                    usage=BudgetUsage(1000, 250, 1.25),
                    request=ExecutionRequest("approval-missing-001", "private"),
                    program_name="worker",
                )

    def test_invalid_approval_signature_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            workspace = self._workspace(directory, "feature/local-execution")
            boundary, _ = self._boundary(
                workspace, python_program("worker", "print('blocked')")
            )
            request = ExecutionRequest("approval-invalid-001", "private")
            issuer = ApprovalAuthority(b"k" * 32)
            verifier = ApprovalAuthority(b"z" * 32)
            with self.assertRaisesRegex(LocalExecutionError, "signature_mismatch"):
                boundary.execute(
                    task=self._high_task(),
                    usage=BudgetUsage(1000, 250, 1.25),
                    request=request,
                    program_name="worker",
                    approval_authority=verifier,
                    approval_record=self._approval(issuer, request),
                )

    def test_expired_approval_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            workspace = self._workspace(directory, "feature/local-execution")
            boundary, _ = self._boundary(
                workspace, python_program("worker", "print('blocked')")
            )
            request = ExecutionRequest("approval-expired-001", "private")
            authority = ApprovalAuthority(b"k" * 32)
            expired = self._approval(
                authority,
                request,
                issued_at=datetime.now(timezone.utc) - timedelta(hours=2),
            )
            with self.assertRaisesRegex(LocalExecutionError, "approval_expired"):
                boundary.execute(
                    task=self._high_task(),
                    usage=BudgetUsage(1000, 250, 1.25),
                    request=request,
                    program_name="worker",
                    approval_authority=authority,
                    approval_record=expired,
                )

    def test_timeout_kills_process_and_audits_result(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            workspace = self._workspace(directory, "feature/local-execution")
            boundary, ledger = self._boundary(
                workspace,
                python_program("slow-worker", "import time;time.sleep(2)"),
                timeout_ms=50,
            )
            result = boundary.execute(
                task=self._low_task(),
                usage=BudgetUsage(),
                request=ExecutionRequest("timeout-001", "private"),
                program_name="slow-worker",
            )
            verification = ledger.verify()
            statuses = [
                json.loads(line)["status"]
                for line in ledger.path.read_text(encoding="utf-8").splitlines()
            ]

        self.assertEqual("timed-out", result.status)
        self.assertTrue(result.timed_out)
        self.assertEqual("execution_timeout", result.reason_code)
        self.assertTrue(verification.valid)
        self.assertEqual(["prepared", "timed-out"], statuses)

    def test_cancellation_kills_process(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            workspace = self._workspace(directory, "feature/local-execution")
            boundary, ledger = self._boundary(
                workspace,
                python_program("cancel-worker", "import time;time.sleep(2)"),
            )
            cancelled = threading.Event()
            cancelled.set()
            result = boundary.execute(
                task=self._low_task(),
                usage=BudgetUsage(),
                request=ExecutionRequest("cancel-001", "private"),
                program_name="cancel-worker",
                cancel_event=cancelled,
            )
            statuses = [
                json.loads(line)["status"]
                for line in ledger.path.read_text(encoding="utf-8").splitlines()
            ]

        self.assertEqual("cancelled", result.status)
        self.assertTrue(result.cancelled)
        self.assertEqual(["prepared", "cancelled"], statuses)

    def test_excessive_combined_output_is_stopped(self) -> None:
        script = "import sys;sys.stdout.write('x'*5000);sys.stderr.write('y'*5000)"
        with tempfile.TemporaryDirectory() as directory:
            workspace = self._workspace(directory, "feature/local-execution")
            boundary, ledger = self._boundary(
                workspace,
                python_program("noisy-worker", script),
                max_output_bytes=512,
            )
            result = boundary.execute(
                task=self._low_task(),
                usage=BudgetUsage(),
                request=ExecutionRequest("output-limit-001", "private"),
                program_name="noisy-worker",
            )
            records = [
                json.loads(line)
                for line in ledger.path.read_text(encoding="utf-8").splitlines()
            ]

        self.assertFalse(result.succeeded)
        self.assertTrue(result.output_limited)
        self.assertEqual("output_limit_exceeded", result.reason_code)
        self.assertLessEqual(len(result.stdout) + len(result.stderr), 512)
        self.assertTrue(records[1]["execution"]["output_limited"])

    def test_nonzero_exit_is_captured_without_logging_private_error(self) -> None:
        private_error = "detalle privado del proceso"
        script = (
            "import sys;"
            f"sys.stderr.write({private_error!r});"
            "raise SystemExit(7)"
        )
        with tempfile.TemporaryDirectory() as directory:
            workspace = self._workspace(directory, "feature/local-execution")
            boundary, ledger = self._boundary(
                workspace, python_program("failing-worker", script)
            )
            result = boundary.execute(
                task=self._low_task(),
                usage=BudgetUsage(),
                request=ExecutionRequest("failure-001", "private"),
                program_name="failing-worker",
            )
            serialized_result = json.dumps(result.to_dict())
            serialized_audit = ledger.path.read_text(encoding="utf-8")

        self.assertEqual("failed", result.status)
        self.assertEqual(7, result.exit_code)
        self.assertEqual("process_nonzero_exit", result.reason_code)
        self.assertIn(private_error.encode("utf-8"), result.stderr)
        self.assertNotIn(private_error, serialized_result)
        self.assertNotIn(private_error, serialized_audit)

    def test_input_limit_is_enforced_before_process_start(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            workspace = self._workspace(directory, "feature/local-execution")
            boundary, ledger = self._boundary(
                workspace,
                python_program("worker", "print('should-not-run')"),
                max_input_bytes=4,
            )
            with self.assertRaisesRegex(LocalExecutionError, "input exceeds"):
                boundary.execute(
                    task=self._low_task(),
                    usage=BudgetUsage(),
                    request=ExecutionRequest("input-limit-001", "private"),
                    program_name="worker",
                )

            self.assertFalse(ledger.path.exists())

    def test_simulation_is_deterministic_and_does_not_spawn(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            workspace = self._workspace(directory, "feature/local-execution")
            boundary, _ = self._boundary(
                workspace,
                LocalProgramSpec(
                    "missing-worker", Path(directory).resolve() / "missing.exe"
                ),
            )
            request = ExecutionRequest("simulate-001", "private")
            first = boundary.execute(
                task=self._low_task(),
                usage=BudgetUsage(),
                request=request,
                program_name="missing-worker",
                simulate=True,
            )
            second = boundary.execute(
                task=self._low_task(),
                usage=BudgetUsage(),
                request=request,
                program_name="missing-worker",
                simulate=True,
            )

        self.assertTrue(first.succeeded)
        self.assertTrue(first.simulated)
        self.assertEqual(first.stdout, second.stdout)

    def test_prompt_placeholders_are_forbidden_in_arguments(self) -> None:
        with self.assertRaisesRegex(LocalExecutionError, "placeholders"):
            LocalProgramSpec(
                "unsafe-worker",
                Path(sys.executable).resolve(),
                ("--prompt", "{prompt}"),
            )

    def test_child_receives_only_sanitized_environment(self) -> None:
        script = (
            "import json,os;"
            "print(json.dumps(sorted(os.environ),separators=(',',':')))"
        )
        with tempfile.TemporaryDirectory() as directory:
            workspace = self._workspace(directory, "feature/local-execution")
            boundary, _ = self._boundary(
                workspace, python_program("environment-worker", script)
            )
            with patch.dict(
                "os.environ", {"IA_PERSONAL_TEST_SECRET": "must-not-leak"}
            ):
                result = boundary.execute(
                    task=self._low_task(),
                    usage=BudgetUsage(),
                    request=ExecutionRequest("environment-001", "private"),
                    program_name="environment-worker",
                )

        names = set(json.loads(result.stdout))
        self.assertTrue(result.succeeded)
        self.assertNotIn("IA_PERSONAL_TEST_SECRET", names)
        self.assertNotIn("PATH", names)

    def test_repository_catalog_loads_only_builtin_worker(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            catalog = LocalExecutionCatalog.from_file(
                ROOT / "config" / "local_execution.toml",
                workspace_root=directory,
            )

        program = catalog.get("builtin_worker")
        self.assertEqual(("builtin_worker",), catalog.names())
        self.assertTrue(program.executable.is_absolute())
        self.assertEqual(("-m", "ai_workspace.local_worker"), program.arguments)

    def test_repository_builtin_worker_completes_real_process(self) -> None:
        prompt = "entrada privada para el trabajador integrado"
        with tempfile.TemporaryDirectory() as directory:
            workspace = self._workspace(directory, "feature/local-execution")
            catalog = LocalExecutionCatalog.from_file(
                ROOT / "config" / "local_execution.toml",
                workspace_root=workspace,
            )
            ledger = ExecutionAuditLedger(
                workspace / ".ai-workspace" / "audit.jsonl"
            )
            boundary = LocalExecutionBoundary(
                policy=AutomaticPolicy.from_file(POLICY_PATH),
                providers=ProviderRegistry.from_file(PROVIDERS_PATH),
                catalog=catalog,
                audit_ledger=ledger,
            )
            result = boundary.execute(
                task=self._low_task(),
                usage=BudgetUsage(),
                request=ExecutionRequest("builtin-worker-001", prompt),
                program_name="builtin_worker",
            )
            response = json.loads(result.stdout)

        self.assertTrue(result.succeeded)
        self.assertEqual(0, result.exit_code)
        self.assertEqual(len(prompt.encode("utf-8")), response["input_bytes"])
        self.assertEqual(
            sha256(prompt.encode("utf-8")).hexdigest(),
            response["prompt_sha256"],
        )
        self.assertNotIn(prompt, result.stdout.decode("utf-8"))
        self.assertTrue(ledger.verify().valid)


if __name__ == "__main__":
    unittest.main()
