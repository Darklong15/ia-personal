from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from ai_workspace.approval_records import ApprovalAuthority, ApprovalScope
from ai_workspace.execution_audit import ExecutionAuditLedger
from ai_workspace.local_llm_execution import (
    LocalLlmConfig,
    LocalLlmExecutionBoundary,
    LocalLlmExecutionError,
    LocalLlmHttpRequest,
    LocalLlmHttpResponse,
    LocalLlmLimits,
    LocalLlmTransportError,
    LoopbackHttpTransport,
)
from ai_workspace.policy import AutomaticPolicy, BudgetUsage, TaskProfile
from ai_workspace.provider_adapters import ExecutionRequest
from ai_workspace.provider_registry import ProviderRegistry


ROOT = Path(__file__).resolve().parents[1]
POLICY_PATH = ROOT / "config" / "automatic.toml"
PROVIDERS_PATH = ROOT / "config" / "providers.toml"
BRANCH = "feature/local-llm-backend"


class FakeTransport:
    def __init__(self, outcomes: list[object]) -> None:
        self.outcomes = list(outcomes)
        self.requests: list[LocalLlmHttpRequest] = []

    def send(
        self,
        request: LocalLlmHttpRequest,
        *,
        timeout_seconds: float,
        max_response_bytes: int,
        cancel_event: threading.Event,
    ) -> LocalLlmHttpResponse:
        self.requests.append(request)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        if not isinstance(outcome, LocalLlmHttpResponse):
            raise AssertionError("invalid fake transport outcome")
        if len(outcome.body) > max_response_bytes:
            raise LocalLlmTransportError(
                "output_limit_exceeded", retryable=False, output_limited=True
            )
        return outcome


def response(
    status: int = 200,
    *,
    text: str = "private local response",
    usage: dict[str, object] | None = None,
) -> LocalLlmHttpResponse:
    if 200 <= status < 300:
        payload: dict[str, object] = {
            "choices": [
                {"message": {"role": "assistant", "content": text}}
            ],
            "usage": (
                usage
                if usage is not None
                else {
                    "prompt_tokens": 42,
                    "completion_tokens": 11,
                    "prompt_tokens_details": {"cached_tokens": 3},
                }
            ),
        }
    else:
        payload = {"error": {"message": text}}
    return LocalLlmHttpResponse(status, {}, json.dumps(payload).encode("utf-8"))


class FakeHttpResponse:
    def __init__(self, status: int, body: bytes) -> None:
        self.status = status
        self._body = body

    def read(self, size: int) -> bytes:
        return self._body[:size]


class FakeConnection:
    def __init__(
        self,
        host: str,
        port: int,
        *,
        timeout: float,
        response_value: FakeHttpResponse,
        block: bool = False,
    ) -> None:
        self.host = host
        self.port = port
        self.timeout = timeout
        self.response_value = response_value
        self.block = block
        self.closed = threading.Event()
        self.requests: list[tuple[object, ...]] = []

    def request(
        self, method: str, path: str, *, body: bytes, headers: dict[str, str]
    ) -> None:
        self.requests.append((method, path, body, headers))
        if self.block:
            self.closed.wait(5)

    def getresponse(self) -> FakeHttpResponse:
        if self.block and self.closed.is_set():
            raise OSError("closed")
        return self.response_value

    def close(self) -> None:
        self.closed.set()


class LocalLlmExecutionTests(unittest.TestCase):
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
        transport: FakeTransport,
        *,
        host: str = "127.0.0.1",
        max_retries: int = 2,
        max_input_bytes: int = 10_000,
        max_output_bytes: int = 20_000,
    ) -> tuple[LocalLlmExecutionBoundary, ExecutionAuditLedger]:
        ledger = ExecutionAuditLedger(workspace / ".ai-workspace" / "audit.jsonl")
        config = LocalLlmConfig(
            version="1.0",
            host=host,
            port=11434,
            model="fake-local-model",
            workspace_root=workspace,
            limits=LocalLlmLimits(
                request_timeout_ms=500,
                total_timeout_ms=2_000,
                max_input_bytes=max_input_bytes,
                max_output_bytes=max_output_bytes,
                max_output_tokens=500,
                max_retries=max_retries,
                initial_backoff_ms=1,
                max_backoff_ms=4,
            ),
        )
        return (
            LocalLlmExecutionBoundary(
                policy=AutomaticPolicy.from_file(POLICY_PATH),
                providers=ProviderRegistry.from_file(PROVIDERS_PATH),
                config=config,
                audit_ledger=ledger,
                transport=transport,
            ),
            ledger,
        )

    @staticmethod
    def _low_task(branch: str = BRANCH) -> TaskProfile:
        return TaskProfile("low", "small", "basic", branch=branch)

    @staticmethod
    def _high_task(branch: str = BRANCH) -> TaskProfile:
        return TaskProfile("high", "large", "advanced", branch=branch)

    @staticmethod
    def _approval(
        authority: ApprovalAuthority,
        request: ExecutionRequest,
        *,
        issued_at: datetime | None = None,
    ):
        return authority.issue(
            ApprovalScope(
                task_id=request.task_id,
                task_sha256=request.prompt_sha256,
                branch=BRANCH,
                provider="local_llm",
                mode="quality",
                policy_version="1.0",
                registry_version="1.1",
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
                estimated_cost_usd=Decimal("0"),
            ),
            "owner-001",
            expires_in_minutes=30,
            now=issued_at,
        )

    def test_private_local_only_success_reports_tokens_and_zero_cost(self) -> None:
        prompt = "private local prompt"
        transport = FakeTransport([response()])
        with tempfile.TemporaryDirectory() as directory:
            boundary, ledger = self._boundary(self._workspace(directory), transport)
            result = boundary.execute(
                task=self._low_task(),
                usage=BudgetUsage(100, 20, 0),
                request=ExecutionRequest("local-llm-success-001", prompt),
                capabilities=("private-context",),
                allow_remote=False,
            )
            serialized = ledger.path.read_text(encoding="utf-8")
            records = [json.loads(line) for line in serialized.splitlines()]

        self.assertTrue(result.succeeded)
        self.assertEqual("private local response", result.response)
        self.assertEqual("provider-reported", result.usage.token_source)
        self.assertEqual(Decimal("0"), result.usage.cost_usd)
        self.assertEqual("local-zero-cost", result.usage.cost_source)
        self.assertNotIn(prompt, serialized)
        self.assertNotIn("private local response", serialized)
        self.assertNotIn("Authorization", transport.requests[0].headers)
        self.assertEqual("0", records[1]["usage"]["cost_usd"])
        self.assertIn("local_zero_cost", records[1]["reason_codes"])
        self.assertTrue(ledger.verify().valid)

    def test_non_loopback_hosts_and_remote_permission_are_rejected(self) -> None:
        for host in ("0.0.0.0", "192.168.1.5", "example.com", "127.0.0.2"):
            with self.subTest(host=host), tempfile.TemporaryDirectory() as directory:
                with self.assertRaises(LocalLlmExecutionError) as raised:
                    LocalLlmConfig(
                        version="1.0",
                        host=host,
                        port=11434,
                        model="fake",
                        workspace_root=Path(directory),
                        limits=LocalLlmLimits(),
                    )
                self.assertEqual("non_loopback_endpoint", raised.exception.code)

        with tempfile.TemporaryDirectory() as directory:
            boundary, ledger = self._boundary(
                self._workspace(directory), FakeTransport([response()])
            )
            with self.assertRaises(LocalLlmExecutionError) as raised:
                boundary.execute(
                    task=self._low_task(),
                    usage=BudgetUsage(),
                    request=ExecutionRequest("remote-001", "private"),
                    allow_remote=True,
                )
            self.assertEqual("remote_forbidden", raised.exception.code)
            self.assertFalse(ledger.path.exists())

    def test_main_branch_and_branch_mismatch_are_rejected(self) -> None:
        cases = (
            ("main", self._low_task("main"), "main_forbidden"),
            ("feature/other", self._low_task(), "branch_mismatch"),
        )
        for active, task, expected in cases:
            with self.subTest(expected=expected), tempfile.TemporaryDirectory() as directory:
                transport = FakeTransport([response()])
                boundary, ledger = self._boundary(
                    self._workspace(directory, active), transport
                )
                with self.assertRaises(LocalLlmExecutionError) as raised:
                    boundary.execute(
                        task=task,
                        usage=BudgetUsage(),
                        request=ExecutionRequest("branch-001", "private"),
                    )
                self.assertEqual(expected, raised.exception.code)
                self.assertFalse(transport.requests)
                self.assertFalse(ledger.path.exists())

    def test_missing_invalid_and_expired_approvals_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            transport = FakeTransport([response()])
            boundary, _ = self._boundary(self._workspace(directory), transport)
            request = ExecutionRequest("approval-001", "private")
            usage = BudgetUsage(1000, 250, 0)
            with self.assertRaises(LocalLlmExecutionError) as missing:
                boundary.execute(task=self._high_task(), usage=usage, request=request)
            self.assertEqual("approval_required", missing.exception.code)

            issuer = ApprovalAuthority(b"k" * 32)
            wrong = ApprovalAuthority(b"z" * 32)
            with self.assertRaisesRegex(LocalLlmExecutionError, "signature_mismatch"):
                boundary.execute(
                    task=self._high_task(),
                    usage=usage,
                    request=request,
                    approval_authority=wrong,
                    approval_record=self._approval(issuer, request),
                )
            expired = self._approval(
                issuer,
                request,
                issued_at=datetime.now(timezone.utc) - timedelta(hours=2),
            )
            with self.assertRaisesRegex(LocalLlmExecutionError, "approval_expired"):
                boundary.execute(
                    task=self._high_task(),
                    usage=usage,
                    request=request,
                    approval_authority=issuer,
                    approval_record=expired,
                )
            self.assertFalse(transport.requests)

    def test_valid_approval_is_rechecked_before_loopback_call(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            transport = FakeTransport([response()])
            boundary, ledger = self._boundary(self._workspace(directory), transport)
            request = ExecutionRequest("approval-valid-001", "private")
            authority = ApprovalAuthority(b"k" * 32)
            result = boundary.execute(
                task=self._high_task(),
                usage=BudgetUsage(1000, 250, 0),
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

    def test_connection_failures_retry_then_succeed_or_exhaust(self) -> None:
        transport = FakeTransport(
            [
                LocalLlmTransportError(
                    "local_llm_connection_error", retryable=True
                ),
                response(503, text="private server error"),
                response(),
            ]
        )
        with tempfile.TemporaryDirectory() as directory:
            boundary, ledger = self._boundary(self._workspace(directory), transport)
            result = boundary.execute(
                task=self._low_task(),
                usage=BudgetUsage(),
                request=ExecutionRequest("retry-success-001", "private"),
            )
            serialized = ledger.path.read_text(encoding="utf-8")
        self.assertTrue(result.succeeded)
        self.assertEqual(3, result.attempts)
        self.assertNotIn("private server error", serialized)
        self.assertIn("retries_performed", serialized)

        with tempfile.TemporaryDirectory() as directory:
            failures = [
                LocalLlmTransportError(
                    "local_llm_connection_error", retryable=True
                ),
                LocalLlmTransportError(
                    "local_llm_connection_error", retryable=True
                ),
            ]
            boundary, ledger = self._boundary(
                self._workspace(directory), FakeTransport(failures), max_retries=1
            )
            result = boundary.execute(
                task=self._low_task(),
                usage=BudgetUsage(),
                request=ExecutionRequest("retry-failed-001", "private"),
            )
            self.assertEqual("local_llm_retry_exhausted", result.reason_code)
            self.assertEqual(2, result.attempts)
            self.assertTrue(ledger.verify().valid)

    def test_timeout_cancellation_and_output_limit_are_audited(self) -> None:
        cases = (
            (
                LocalLlmTransportError(
                    "local_llm_timeout", retryable=True, timed_out=True
                ),
                "timed-out",
            ),
            (
                LocalLlmTransportError(
                    "output_limit_exceeded",
                    retryable=False,
                    output_limited=True,
                ),
                "failed",
            ),
        )
        for error, status in cases:
            with self.subTest(status=status), tempfile.TemporaryDirectory() as directory:
                boundary, ledger = self._boundary(
                    self._workspace(directory),
                    FakeTransport([error]),
                    max_retries=0,
                )
                result = boundary.execute(
                    task=self._low_task(),
                    usage=BudgetUsage(),
                    request=ExecutionRequest("bounded-001", "private"),
                )
                self.assertEqual(status, result.status)
                self.assertTrue(ledger.verify().valid)

        with tempfile.TemporaryDirectory() as directory:
            transport = FakeTransport([response()])
            boundary, ledger = self._boundary(self._workspace(directory), transport)
            cancel = threading.Event()
            cancel.set()
            result = boundary.execute(
                task=self._low_task(),
                usage=BudgetUsage(),
                request=ExecutionRequest("cancelled-001", "private"),
                cancel_event=cancel,
            )
            self.assertEqual("cancelled", result.status)
            self.assertFalse(transport.requests)
            self.assertTrue(ledger.verify().valid)

    def test_input_and_response_limits_are_enforced(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            transport = FakeTransport([response()])
            boundary, ledger = self._boundary(
                self._workspace(directory), transport, max_input_bytes=8
            )
            with self.assertRaises(LocalLlmExecutionError) as raised:
                boundary.execute(
                    task=self._low_task(),
                    usage=BudgetUsage(),
                    request=ExecutionRequest("input-limit-001", "too private"),
                )
            self.assertEqual("input_limit_exceeded", raised.exception.code)
            self.assertFalse(transport.requests)
            self.assertFalse(ledger.path.exists())

        with tempfile.TemporaryDirectory() as directory:
            boundary, ledger = self._boundary(
                self._workspace(directory),
                FakeTransport([response(text="x" * 100)]),
                max_output_bytes=32,
            )
            result = boundary.execute(
                task=self._low_task(),
                usage=BudgetUsage(),
                request=ExecutionRequest("output-limit-001", "private"),
            )
            self.assertTrue(result.output_limited)
            self.assertNotIn("x" * 20, ledger.path.read_text(encoding="utf-8"))

    def test_redirects_are_failed_without_following(self) -> None:
        transport = FakeTransport([response(302, text="http://example.com/private")])
        with tempfile.TemporaryDirectory() as directory:
            boundary, ledger = self._boundary(self._workspace(directory), transport)
            result = boundary.execute(
                task=self._low_task(),
                usage=BudgetUsage(),
                request=ExecutionRequest("redirect-001", "private"),
            )
            serialized = ledger.path.read_text(encoding="utf-8")
        self.assertEqual("local_llm_redirect_forbidden", result.reason_code)
        self.assertEqual(1, len(transport.requests))
        self.assertNotIn("example.com", serialized)

    def test_loopback_transport_ignores_proxy_environment_and_localhost_dns(self) -> None:
        connections: list[FakeConnection] = []

        def factory(host: str, port: int, *, timeout: float) -> FakeConnection:
            connection = FakeConnection(
                host,
                port,
                timeout=timeout,
                response_value=FakeHttpResponse(200, b"{}"),
            )
            connections.append(connection)
            return connection

        with patch.dict(
            os.environ,
            {"HTTP_PROXY": "http://example.com:8080", "NO_PROXY": ""},
        ):
            result = LoopbackHttpTransport(factory).send(
                LocalLlmHttpRequest(
                    "http://localhost:11434/v1/chat/completions",
                    {"Content-Type": "application/json"},
                    b"{}",
                ),
                timeout_seconds=1,
                max_response_bytes=100,
                cancel_event=threading.Event(),
            )
        self.assertEqual(200, result.status)
        self.assertEqual("127.0.0.1", connections[0].host)
        self.assertEqual(1, len(connections))

        with self.assertRaises(LocalLlmTransportError) as raised:
            LoopbackHttpTransport(factory).send(
                LocalLlmHttpRequest(
                    "http://example.com:11434/v1/chat/completions", {}, b"{}"
                ),
                timeout_seconds=1,
                max_response_bytes=100,
                cancel_event=threading.Event(),
            )
        self.assertEqual("non_loopback_endpoint", raised.exception.code)
        self.assertEqual(1, len(connections))

    def test_loopback_transport_cancels_active_connection_and_times_out(self) -> None:
        def factory(host: str, port: int, *, timeout: float) -> FakeConnection:
            return FakeConnection(
                host,
                port,
                timeout=timeout,
                response_value=FakeHttpResponse(200, b"{}"),
                block=True,
            )

        request = LocalLlmHttpRequest(
            "http://127.0.0.1:11434/v1/chat/completions", {}, b"{}"
        )
        cancel = threading.Event()
        timer = threading.Timer(0.02, cancel.set)
        timer.start()
        started = time.monotonic()
        with self.assertRaises(LocalLlmTransportError) as cancelled:
            LoopbackHttpTransport(factory).send(
                request,
                timeout_seconds=1,
                max_response_bytes=100,
                cancel_event=cancel,
            )
        timer.join()
        self.assertTrue(cancelled.exception.cancelled)
        self.assertLess(time.monotonic() - started, 0.5)

        started = time.monotonic()
        with self.assertRaises(LocalLlmTransportError) as timed_out:
            LoopbackHttpTransport(factory).send(
                request,
                timeout_seconds=0.03,
                max_response_bytes=100,
                cancel_event=threading.Event(),
            )
        self.assertTrue(timed_out.exception.timed_out)
        self.assertLess(time.monotonic() - started, 0.5)

    def test_repository_config_is_valid_for_ollama_and_jan_ports(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            config = LocalLlmConfig.from_file(
                ROOT / "config" / "local_llm.toml", workspace_root=directory
            )
            jan = LocalLlmConfig(
                version="1.0",
                host="127.0.0.1",
                port=1337,
                model="jan-v3-4b-base-instruct",
                workspace_root=Path(directory),
                limits=config.limits,
            )
        self.assertEqual(
            "http://127.0.0.1:11434/v1/chat/completions", config.endpoint
        )
        self.assertEqual(
            "http://127.0.0.1:1337/v1/chat/completions", jan.endpoint
        )


if __name__ == "__main__":
    unittest.main()
