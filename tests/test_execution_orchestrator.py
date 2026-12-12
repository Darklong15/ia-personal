from __future__ import annotations

from decimal import Decimal
from hashlib import sha256
import json
from pathlib import Path
import tempfile
import threading
import unittest

from ai_workspace.approval_records import ApprovalAuthority, ApprovalScope
from ai_workspace.execution_audit import ExecutionAuditLedger
from ai_workspace.execution_orchestrator import (
    AdapterAttempt,
    AttemptUsage,
    ExecutionOrchestrator,
    OrchestrationRules,
)
from ai_workspace.execution_plan import ExecutionPlanner, ExecutionRequirements
from ai_workspace.policy import AutomaticPolicy, BudgetUsage, TaskProfile
from ai_workspace.provider_adapters import ExecutionRequest
from ai_workspace.provider_registry import ProviderRegistry


ROOT = Path(__file__).resolve().parents[1]
BRANCH = "feature/execution-orchestrator"
EVIDENCE = sha256(b"adapter evidence").hexdigest()


class FakeAdapter:
    def __init__(self, *outcomes: AdapterAttempt, cancel: threading.Event | None = None):
        self.outcomes = list(outcomes)
        self.calls = 0
        self.cancel = cancel

    def execute(self, provider, task, usage, request, **kwargs) -> AdapterAttempt:
        del provider, task, usage, request, kwargs
        self.calls += 1
        if self.cancel is not None:
            self.cancel.set()
        if not self.outcomes:
            raise AssertionError("unexpected adapter call")
        return self.outcomes.pop(0)


def succeeded(*, cost: str = "0.01") -> AdapterAttempt:
    return AdapterAttempt(
        status="succeeded",
        reason_code="fake_succeeded",
        usage=AttemptUsage(input_tokens=10, output_tokens=5, cost_usd=Decimal(cost)),
        evidence_sha256=EVIDENCE,
    )


def recoverable(*, cost: str = "0.01") -> AdapterAttempt:
    return AdapterAttempt(
        status="failed",
        reason_code="fake_recoverable",
        usage=AttemptUsage(input_tokens=10, output_tokens=2, cost_usd=Decimal(cost)),
        retryable=True,
    )


def definitive() -> AdapterAttempt:
    return AdapterAttempt(
        status="failed", reason_code="fake_definitive", retryable=False
    )


class ExecutionOrchestratorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.policy = AutomaticPolicy.from_file(ROOT / "config" / "automatic.toml")
        self.providers = ProviderRegistry.from_file(ROOT / "config" / "providers.toml")
        self.task = TaskProfile(
            risk="medium", scope="small", depth="standard", branch=BRANCH
        )
        self.usage = BudgetUsage(
            estimated_input_tokens=10,
            estimated_output_tokens=5,
            estimated_cost_usd=0.01,
        )
        self.request = ExecutionRequest(
            task_id="orchestrator-test", prompt="private prompt sentinel"
        )
        self.authority = ApprovalAuthority(b"a" * 32)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.ledger_path = Path(self.temp.name) / "audit.jsonl"

    def orchestrator(self, adapters, *, estimator=None, branch=BRANCH):
        return ExecutionOrchestrator(
            policy=self.policy,
            providers=self.providers,
            adapters=adapters,
            audit_ledger=ExecutionAuditLedger(self.ledger_path),
            workspace_root=ROOT,
            usage_estimator=estimator,
            branch_reader=lambda root: branch,
        )

    def approval(
        self,
        provider: str,
        *,
        task: TaskProfile | None = None,
        usage: BudgetUsage | None = None,
        requirements: ExecutionRequirements | None = None,
    ):
        task = task or self.task
        usage = usage or self.usage
        requirements = requirements or ExecutionRequirements()
        plan = ExecutionPlanner(self.policy, self.providers).plan(
            task, usage, requirements=requirements
        )
        descriptor = self.providers.get(provider)
        capabilities = tuple(sorted(plan.required_capabilities))
        if not descriptor.remote:
            capabilities = tuple(sorted(set((*capabilities, "private-context"))))
        scope = ApprovalScope(
            task_id=self.request.task_id,
            task_sha256=self.request.prompt_sha256,
            branch=task.branch,
            provider=provider,
            mode=plan.decision.mode,
            policy_version="1.0",
            registry_version=plan.registry_version,
            capabilities=capabilities,
            allow_remote=descriptor.remote and requirements.allow_remote,
            risk=task.risk,
            scope=task.scope,
            depth=task.depth,
            critical=task.critical,
            external_write=task.external_write,
            destructive_action=task.destructive_action,
            secret_access=task.secret_access,
            estimated_input_tokens=usage.estimated_input_tokens,
            estimated_output_tokens=usage.estimated_output_tokens,
            estimated_cost_usd=Decimal(str(usage.estimated_cost_usd)),
        )
        return self.authority.issue(scope, "test-reviewer")

    def execute_case(self, adapters, **kwargs):
        return self.orchestrator(adapters, estimator=kwargs.pop("estimator", None)).execute(
            task=kwargs.pop("task", self.task),
            usage=kwargs.pop("usage", self.usage),
            request=self.request,
            requirements=kwargs.pop("requirements", ExecutionRequirements()),
            rules=kwargs.pop("rules", OrchestrationRules()),
            approval_authority=kwargs.pop("approval_authority", None),
            approval_records=kwargs.pop("approval_records", None),
            cancel_event=kwargs.pop("cancel_event", None),
        )

    def test_primary_provider_succeeds_with_real_evidence(self) -> None:
        primary = FakeAdapter(succeeded())
        result = self.execute_case({"gemini_cli": primary})
        self.assertTrue(result.succeeded)
        self.assertEqual("gemini_cli", result.provider)
        self.assertEqual(EVIDENCE, result.evidence_sha256)
        self.assertEqual(1, primary.calls)

    def test_authorized_fallback_runs_only_after_recoverable_failure(self) -> None:
        primary = FakeAdapter(recoverable())
        fallback = FakeAdapter(succeeded())
        result = self.execute_case(
            {"gemini_cli": primary, "chatgpt": fallback},
            rules=OrchestrationRules(allow_fallback=True),
            approval_authority=self.authority,
            approval_records={"chatgpt": self.approval("chatgpt")},
        )
        self.assertTrue(result.succeeded)
        self.assertEqual("chatgpt", result.provider)
        self.assertEqual(["primary", "fallback"], [item.kind for item in result.attempts])

    def test_definitive_failure_never_falls_back(self) -> None:
        primary = FakeAdapter(definitive())
        fallback = FakeAdapter(succeeded())
        result = self.execute_case(
            {"gemini_cli": primary, "chatgpt": fallback},
            rules=OrchestrationRules(allow_fallback=True),
            approval_authority=self.authority,
            approval_records={"chatgpt": self.approval("chatgpt")},
        )
        self.assertFalse(result.succeeded)
        self.assertEqual("fake_definitive", result.reason_code)
        self.assertEqual(0, fallback.calls)

    def test_fallback_requires_hmac_scope_for_exact_destination(self) -> None:
        fallback = FakeAdapter(succeeded())
        wrong = self.approval("gemini_cli")
        result = self.execute_case(
            {"gemini_cli": FakeAdapter(recoverable()), "chatgpt": fallback},
            rules=OrchestrationRules(allow_fallback=True),
            approval_authority=self.authority,
            approval_records={"chatgpt": wrong},
        )
        self.assertFalse(result.succeeded)
        self.assertEqual("approval_invalid", result.reason_code)
        self.assertEqual(0, fallback.calls)

    def test_private_and_local_only_routes_never_reach_remote_adapter(self) -> None:
        private_task = TaskProfile(
            risk="low", scope="small", depth="basic", branch=BRANCH
        )
        requirements = ExecutionRequirements(
            capabilities=("private-context",), allow_remote=False
        )
        remote = FakeAdapter(succeeded())
        result = self.execute_case(
            {
                "local_llm": FakeAdapter(recoverable()),
                "local": FakeAdapter(recoverable()),
                "gemini_cli": remote,
                "chatgpt": remote,
            },
            task=private_task,
            requirements=requirements,
            rules=OrchestrationRules(allow_fallback=True),
        )
        self.assertFalse(result.succeeded)
        self.assertEqual(0, remote.calls)

    def test_recalculates_cost_and_stops_before_retry(self) -> None:
        estimates = []

        def estimator(provider, ordinal, accumulated):
            del provider
            estimates.append((ordinal, accumulated.cost_usd))
            return BudgetUsage(
                estimated_input_tokens=10,
                estimated_output_tokens=5,
                estimated_cost_usd=0.10,
            )

        task = TaskProfile(risk="low", scope="small", depth="basic", branch=BRANCH)
        primary = FakeAdapter(recoverable(cost="0.20"), succeeded())
        result = self.execute_case(
            {"local_llm": primary},
            task=task,
            estimator=estimator,
            rules=OrchestrationRules(max_attempts_per_provider=2),
        )
        self.assertEqual("run_cost_limit_exceeded", result.reason_code)
        self.assertEqual([(1, Decimal("0")), (2, Decimal("0.20"))], estimates)
        self.assertEqual(1, primary.calls)

    def test_stops_on_round_token_and_monthly_hard_limits(self) -> None:
        task = TaskProfile(risk="low", scope="small", depth="basic", branch=BRANCH)

        with self.subTest("rounds"):
            adapter = FakeAdapter(recoverable(), recoverable(), recoverable(), succeeded())
            result = self.execute_case(
                {"local_llm": adapter},
                task=task,
                rules=OrchestrationRules(max_attempts_per_provider=4),
            )
            self.assertEqual("round_limit_exceeded", result.reason_code)
            self.assertEqual(3, adapter.calls)

        self.ledger_path = Path(self.temp.name) / "tokens.jsonl"
        with self.subTest("tokens"):
            calls = 0

            def token_estimator(provider, ordinal, accumulated):
                nonlocal calls
                del provider, ordinal, accumulated
                calls += 1
                return BudgetUsage(estimated_input_tokens=7_000, estimated_output_tokens=1_000)

            adapter = FakeAdapter(
                AdapterAttempt(
                    status="failed",
                    reason_code="fake_recoverable",
                    usage=AttemptUsage(input_tokens=7_000, output_tokens=1_000),
                    retryable=True,
                ),
                succeeded(),
            )
            result = self.execute_case(
                {"local_llm": adapter},
                task=task,
                estimator=token_estimator,
                rules=OrchestrationRules(max_attempts_per_provider=2),
            )
            self.assertEqual("input_token_limit_exceeded", result.reason_code)
            self.assertEqual(2, calls)
            self.assertEqual(1, adapter.calls)

        self.ledger_path = Path(self.temp.name) / "monthly.jsonl"
        with self.subTest("monthly"):
            adapter = FakeAdapter(succeeded())
            result = self.execute_case(
                {"local_llm": adapter},
                task=task,
                usage=BudgetUsage(
                    estimated_input_tokens=1,
                    estimated_output_tokens=1,
                    estimated_cost_usd=0.20,
                    monthly_cost_to_date_usd=99.90,
                ),
            )
            self.assertEqual("monthly_cost_hard_stop", result.reason_code)
            self.assertEqual(0, adapter.calls)

    def test_cancellation_main_rejection_and_sanitized_complete_audit(self) -> None:
        with self.subTest("cancelled during adapter"):
            cancel = threading.Event()
            adapter = FakeAdapter(
                AdapterAttempt(
                    status="cancelled",
                    reason_code="fake_cancelled",
                    cancelled=True,
                ),
                cancel=cancel,
            )
            result = self.execute_case({"gemini_cli": adapter}, cancel_event=cancel)
            self.assertEqual("cancelled", result.status)

        self.ledger_path = Path(self.temp.name) / "main.jsonl"
        with self.subTest("main"):
            adapter = FakeAdapter(succeeded())
            result = self.orchestrator({"gemini_cli": adapter}, branch="main").execute(
                task=self.task,
                usage=self.usage,
                request=self.request,
            )
            self.assertEqual("main_forbidden", result.reason_code)
            self.assertEqual(0, adapter.calls)

        self.ledger_path = Path(self.temp.name) / "sanitized.jsonl"
        with self.subTest("audit"):
            result = self.execute_case({"gemini_cli": FakeAdapter(succeeded())})
            self.assertTrue(result.succeeded)
            verification = ExecutionAuditLedger(self.ledger_path).verify()
            self.assertTrue(verification.valid)
            records = [json.loads(line) for line in self.ledger_path.read_text().splitlines()]
            self.assertEqual(1, len(records))
            serialized = json.dumps(records)
            self.assertNotIn(self.request.prompt, serialized)
            self.assertNotIn("adapter evidence", serialized)
            self.assertEqual("succeeded", records[0]["status"])
            self.assertIn("primary_attempt", records[0]["reason_codes"])


if __name__ == "__main__":
    unittest.main()
