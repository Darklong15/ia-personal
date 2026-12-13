from __future__ import annotations

import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from ai_workspace.approval_records import ApprovalAuthority
from ai_workspace.execution_audit import ExecutionAuditLedger
from ai_workspace.execution_orchestrator import AdapterAttempt, ExecutionOrchestrator
from ai_workspace.execution_plan import ExecutionRequirements
from ai_workspace.interactive_approval import InteractiveApproval
from ai_workspace.policy import AutomaticPolicy, BudgetUsage, TaskProfile
from ai_workspace.provider_adapters import ExecutionRequest
from ai_workspace.provider_registry import ProviderRegistry


ROOT = Path(__file__).resolve().parents[1]
BRANCH = "feature/interactive-approval"
PROMPT = "private prompt that must never be displayed"
KEY = b"interactive-secret-key-material!!"


class FakeAdapter:
    def __init__(self) -> None:
        self.calls = 0

    def execute(self, provider, task, usage, request, **kwargs) -> AdapterAttempt:
        del provider, task, usage, request, kwargs
        self.calls += 1
        return AdapterAttempt(
            status="succeeded",
            reason_code="fake_succeeded",
            evidence_sha256="a" * 64,
        )


class InterruptingInput(io.StringIO):
    def readline(self, *args, **kwargs):
        del args, kwargs
        raise KeyboardInterrupt


class InteractiveApprovalTests(unittest.TestCase):
    def setUp(self) -> None:
        self.policy = AutomaticPolicy.from_file(ROOT / "config" / "automatic.toml")
        self.providers = ProviderRegistry.from_file(ROOT / "config" / "providers.toml")
        self.authority = ApprovalAuthority(KEY)
        self.task = TaskProfile(
            risk="high", scope="small", depth="standard", branch=BRANCH
        )
        self.usage = BudgetUsage(
            estimated_input_tokens=25,
            estimated_output_tokens=10,
            estimated_cost_usd=0.02,
        )
        self.request = ExecutionRequest(task_id="interactive-test", prompt=PROMPT)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)

    def run_case(self, approval, *, branch=BRANCH, usage=None):
        adapter = FakeAdapter()
        adapters = {
            "local": adapter,
            "local_llm": adapter,
            "gemini_cli": adapter,
            "chatgpt": adapter,
        }
        result = ExecutionOrchestrator(
            policy=self.policy,
            providers=self.providers,
            adapters=adapters,
            audit_ledger=ExecutionAuditLedger(Path(self.temp.name) / "audit.jsonl"),
            workspace_root=ROOT,
            branch_reader=lambda root: branch,
        ).execute(
            task=self.task,
            usage=usage or self.usage,
            request=self.request,
            requirements=ExecutionRequirements(),
            approval_authority=self.authority,
            interactive_approval_issuer=approval,
        )
        return result, adapter

    def test_explicit_confirmation_issues_valid_hmac_and_executes(self) -> None:
        output = io.StringIO()
        interactive = InteractiveApproval(
            self.authority,
            input_stream=io.StringIO("APPROVE\n"),
            output_stream=output,
        )
        result, adapter = self.run_case(interactive.request)
        self.assertTrue(result.succeeded, result.to_dict())
        self.assertEqual(1, adapter.calls)
        self.assertIn(self.request.prompt_sha256, output.getvalue())

    def test_rejection_empty_eof_and_cancellation_fail_closed(self) -> None:
        cases = {
            "rejection": io.StringIO("no\n"),
            "empty": io.StringIO("\n"),
            "eof": io.StringIO(""),
            "cancelled": InterruptingInput(),
        }
        for name, input_stream in cases.items():
            with self.subTest(name=name):
                interactive = InteractiveApproval(
                    self.authority,
                    input_stream=input_stream,
                    output_stream=io.StringIO(),
                )
                result, adapter = self.run_case(interactive.request)
                self.assertEqual("approval_required", result.reason_code)
                self.assertEqual(0, adapter.calls)

    def test_non_interactive_environment_fails_closed(self) -> None:
        interactive = InteractiveApproval(
            self.authority,
            output_stream=io.StringIO(),
        )
        with patch("ai_workspace.interactive_approval.sys.stdin", io.StringIO("APPROVE\n")):
            result, adapter = self.run_case(interactive.request)
        self.assertEqual("approval_required", result.reason_code)
        self.assertEqual(0, adapter.calls)

    def test_main_and_monthly_hard_stop_never_request_approval(self) -> None:
        requests = 0

        def approval(scope, reason):
            nonlocal requests
            del scope, reason
            requests += 1
            raise AssertionError("hard stops must precede interactive approval")

        with self.subTest("main"):
            result, adapter = self.run_case(approval, branch="main")
            self.assertEqual("main_forbidden", result.reason_code)
            self.assertEqual(0, adapter.calls)
        with self.subTest("monthly"):
            result, adapter = self.run_case(
                approval,
                usage=BudgetUsage(
                    estimated_input_tokens=1,
                    estimated_output_tokens=1,
                    estimated_cost_usd=0.01,
                    monthly_cost_to_date_usd=100.0,
                ),
            )
            self.assertEqual("monthly_cost_hard_stop", result.reason_code)
            self.assertEqual(0, adapter.calls)
        self.assertEqual(0, requests)

    def test_summary_excludes_prompt_and_hmac_key(self) -> None:
        output = io.StringIO()
        interactive = InteractiveApproval(
            self.authority,
            input_stream=io.StringIO("no\n"),
            output_stream=output,
        )
        result, adapter = self.run_case(interactive.request)
        summary = output.getvalue()
        self.assertEqual("approval_required", result.reason_code)
        self.assertEqual(0, adapter.calls)
        self.assertNotIn(PROMPT, summary)
        self.assertNotIn(KEY.decode("ascii"), summary)
        self.assertIn(self.request.prompt_sha256, summary)


if __name__ == "__main__":
    unittest.main()
