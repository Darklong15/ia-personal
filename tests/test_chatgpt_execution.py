from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path
import socket
import tempfile
import threading
import time
import unittest

from ai_workspace.approval_records import ApprovalAuthority, ApprovalScope
from ai_workspace.chatgpt_execution import (
    ChatGptConfig,
    ChatGptExecutionBoundary,
    ChatGptExecutionError,
    ChatGptHttpRequest,
    ChatGptHttpResponse,
    ChatGptLimits,
    ChatGptTransportError,
    HttpsChatGptTransport,
)
from ai_workspace.execution_audit import ExecutionAuditLedger
from ai_workspace.policy import AutomaticPolicy, BudgetUsage, TaskProfile
from ai_workspace.provider_adapters import ExecutionRequest
from ai_workspace.provider_registry import ProviderRegistry


ROOT = Path(__file__).resolve().parents[1]
POLICY_PATH = ROOT / "config" / "automatic.toml"
PROVIDERS_PATH = ROOT / "config" / "providers.toml"
BRANCH = "feature/chatgpt-execution"
TEST_CREDENTIAL = "test-credential-that-must-never-leak"


class FakeTransport:
    def __init__(self, outcomes: list[object]) -> None:
        self.outcomes = list(outcomes)
        self.requests: list[ChatGptHttpRequest] = []
        self.timeouts: list[float] = []

    def send(
        self,
        request: ChatGptHttpRequest,
        *,
        timeout_seconds: float,
        max_response_bytes: int,
        cancel_event: threading.Event,
    ) -> ChatGptHttpResponse:
        self.requests.append(request)
        self.timeouts.append(timeout_seconds)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        if not isinstance(outcome, ChatGptHttpResponse):
            raise AssertionError("fake transport received an invalid outcome")
        if len(outcome.body) > max_response_bytes:
            raise ChatGptTransportError(
                "output_limit_exceeded", retryable=False, output_limited=True
            )
        return outcome


class FakeHttpResponse:
    def __init__(self, status: int, body: bytes, headers: dict[str, str] | None = None):
        self.status = status
        self._body = body
        self.headers = headers or {}

    def read(self, size: int) -> bytes:
        return self._body[:size]


class FakeHttpsConnection:
    def __init__(
        self,
        host: str,
        port: int,
        *,
        timeout: float,
        response: FakeHttpResponse,
        block: bool = False,
    ) -> None:
        self.host = host
        self.port = port
        self.timeout = timeout
        self.response = response
        self.block = block
        self.closed = threading.Event()
        self.requests: list[tuple[object, ...]] = []

    def request(self, method: str, path: str, *, body: bytes, headers: dict[str, str]) -> None:
        self.requests.append((method, path, body, headers))
        if self.block:
            self.closed.wait(5)

    def getresponse(self) -> FakeHttpResponse:
        if self.block and self.closed.is_set():
            raise OSError("closed")
        return self.response

    def close(self) -> None:
        self.closed.set()


def response(
    status: int = 200,
    *,
    text: str = "private fake response",
    usage: dict[str, object] | None = None,
    headers: dict[str, str] | None = None,
) -> ChatGptHttpResponse:
    if status == 200:
        document: dict[str, object] = {
            "output": [
                {
                    "type": "message",
                    "content": [{"type": "output_text", "text": text}],
                }
            ],
            "usage": (
                usage
                if usage is not None
                else {
                    "input_tokens": 120,
                    "output_tokens": 45,
                    "input_tokens_details": {"cached_tokens": 10},
                    "cost_usd": "0.0123",
                }
            ),
        }
    else:
        document = {"error": {"message": text, "code": "temporary_error"}}
    return ChatGptHttpResponse(
        status=status,
        headers=headers or {},
        body=json.dumps(document).encode("utf-8"),
    )


class ChatGptExecutionTests(unittest.TestCase):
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
        max_retries: int = 2,
        request_timeout_ms: int = 500,
        total_timeout_ms: int = 2_000,
        max_output_bytes: int = 20_000,
    ) -> tuple[ChatGptExecutionBoundary, ExecutionAuditLedger]:
        ledger = ExecutionAuditLedger(workspace / ".ai-workspace" / "audit.jsonl")
        config = ChatGptConfig(
            version="1.0",
            endpoint="https://api.openai.com/v1/responses",
            model="fake-model",
            credential_env="OPENAI_API_KEY",
            allowed_hosts=("api.openai.com",),
            workspace_root=workspace,
            workdir=workspace / ".ai-workspace" / "chatgpt-runtime",
            limits=ChatGptLimits(
                request_timeout_ms=request_timeout_ms,
                total_timeout_ms=total_timeout_ms,
                max_input_bytes=10_000,
                max_output_bytes=max_output_bytes,
                max_output_tokens=500,
                max_retries=max_retries,
                initial_backoff_ms=1,
                max_backoff_ms=4,
            ),
        )
        return (
            ChatGptExecutionBoundary(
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
        return TaskProfile(risk="low", scope="small", depth="basic", branch=branch)

    @staticmethod
    def _medium_task(branch: str = BRANCH) -> TaskProfile:
        return TaskProfile(
            risk="medium", scope="medium", depth="standard", branch=branch
        )

    @staticmethod
    def _high_task(branch: str = BRANCH) -> TaskProfile:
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
        return authority.issue(
            ApprovalScope(
                task_id=request.task_id,
                task_sha256=request.prompt_sha256,
                branch=BRANCH,
                provider="chatgpt",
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
            ),
            "owner-001",
            expires_in_minutes=30,
            now=issued_at,
        )

    def test_success_captures_reported_usage_and_cost_without_private_data(self) -> None:
        prompt = "private prompt for fake ChatGPT"
        transport = FakeTransport([response()])
        with tempfile.TemporaryDirectory() as directory:
            boundary, ledger = self._boundary(self._workspace(directory), transport)
            result = boundary.execute(
                task=self._medium_task(),
                usage=BudgetUsage(1000, 250, 1.25),
                request=ExecutionRequest("chatgpt-success-001", prompt),
                environment={
                    "OPENAI_API_KEY": TEST_CREDENTIAL,
                    "OTHER_SECRET": "hidden",
                },
            )
            serialized = ledger.path.read_text(encoding="utf-8")
            records = [json.loads(line) for line in serialized.splitlines()]

        self.assertTrue(result.succeeded)
        self.assertEqual("private fake response", result.response)
        self.assertEqual("provider-reported", result.usage.token_source)
        self.assertEqual("provider-reported", result.usage.cost_source)
        self.assertEqual(Decimal("0.0123"), result.usage.cost_usd)
        self.assertEqual(10, result.usage.cache_read_tokens)
        self.assertNotIn(prompt, serialized)
        self.assertNotIn("private fake response", serialized)
        self.assertNotIn(TEST_CREDENTIAL, serialized + json.dumps(result.to_dict()))
        self.assertNotIn(TEST_CREDENTIAL, repr(transport.requests[0]))
        self.assertNotIn("OTHER_SECRET", json.dumps(dict(transport.requests[0].headers)))
        self.assertIn("provider_usage_reported", records[1]["reason_codes"])
        self.assertIn("provider_cost_reported", records[1]["reason_codes"])
        self.assertTrue(ledger.verify().valid)

    def test_missing_and_invalid_credentials_are_sanitized(self) -> None:
        for environment, expected in (
            ({}, "credential_missing"),
            ({"OPENAI_API_KEY": f"{TEST_CREDENTIAL}\n"}, "credential_invalid"),
        ):
            with self.subTest(expected=expected), tempfile.TemporaryDirectory() as directory:
                transport = FakeTransport([response()])
                boundary, ledger = self._boundary(self._workspace(directory), transport)
                with self.assertRaises(ChatGptExecutionError) as raised:
                    boundary.execute(
                        task=self._low_task(),
                        usage=BudgetUsage(),
                        request=ExecutionRequest("credential-001", "private"),
                        environment=environment,
                    )
                self.assertEqual(expected, raised.exception.code)
                self.assertNotIn(TEST_CREDENTIAL, str(raised.exception))
                self.assertFalse(transport.requests)
                self.assertFalse(ledger.path.exists())

    def test_main_branch_mismatch_and_remote_boundaries_are_rejected(self) -> None:
        cases = (
            ("main", self._low_task("main"), {}, "main_forbidden"),
            ("feature/other", self._low_task(), {}, "branch_mismatch"),
            (BRANCH, self._low_task(), {"allow_remote": False}, "remote_forbidden"),
            (
                BRANCH,
                self._low_task(),
                {"capabilities": ("private-context",)},
                "private_context_forbidden",
            ),
        )
        for active, task, options, expected in cases:
            with self.subTest(expected=expected), tempfile.TemporaryDirectory() as directory:
                transport = FakeTransport([response()])
                boundary, ledger = self._boundary(
                    self._workspace(directory, active), transport
                )
                with self.assertRaises(ChatGptExecutionError) as raised:
                    boundary.execute(
                        task=task,
                        usage=BudgetUsage(),
                        request=ExecutionRequest("boundary-001", "private"),
                        environment=(
                            {}
                            if expected == "main_forbidden"
                            else {"OPENAI_API_KEY": TEST_CREDENTIAL}
                        ),
                        **options,
                    )
                self.assertEqual(expected, raised.exception.code)
                self.assertFalse(transport.requests)
                self.assertFalse(ledger.path.exists())

    def test_missing_invalid_and_expired_approval_records_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            transport = FakeTransport([response()])
            boundary, _ = self._boundary(self._workspace(directory), transport)
            request = ExecutionRequest("approval-001", "private")
            with self.assertRaises(ChatGptExecutionError) as missing:
                boundary.execute(
                    task=self._high_task(),
                    usage=BudgetUsage(1000, 250, 1.25),
                    request=request,
                    environment={"OPENAI_API_KEY": TEST_CREDENTIAL},
                )
            self.assertEqual("approval_required", missing.exception.code)

            issuer = ApprovalAuthority(b"k" * 32)
            wrong = ApprovalAuthority(b"z" * 32)
            with self.assertRaisesRegex(ChatGptExecutionError, "signature_mismatch"):
                boundary.execute(
                    task=self._high_task(),
                    usage=BudgetUsage(1000, 250, 1.25),
                    request=request,
                    approval_authority=wrong,
                    approval_record=self._approval(issuer, request),
                    environment={"OPENAI_API_KEY": TEST_CREDENTIAL},
                )
            expired = self._approval(
                issuer,
                request,
                issued_at=datetime.now(timezone.utc) - timedelta(hours=2),
            )
            with self.assertRaisesRegex(ChatGptExecutionError, "approval_expired"):
                boundary.execute(
                    task=self._high_task(),
                    usage=BudgetUsage(1000, 250, 1.25),
                    request=request,
                    approval_authority=issuer,
                    approval_record=expired,
                    environment={"OPENAI_API_KEY": TEST_CREDENTIAL},
                )
            self.assertFalse(transport.requests)

    def test_valid_signed_approval_is_rechecked_before_transport(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            transport = FakeTransport([response()])
            boundary, ledger = self._boundary(self._workspace(directory), transport)
            request = ExecutionRequest("approval-valid-001", "private")
            authority = ApprovalAuthority(b"k" * 32)
            result = boundary.execute(
                task=self._high_task(),
                usage=BudgetUsage(1000, 250, 1.25),
                request=request,
                approval_authority=authority,
                approval_record=self._approval(authority, request),
                environment={"OPENAI_API_KEY": TEST_CREDENTIAL},
            )
            records = [
                json.loads(line)
                for line in ledger.path.read_text(encoding="utf-8").splitlines()
            ]
        self.assertTrue(result.succeeded)
        self.assertEqual(1, len(transport.requests))
        self.assertEqual("approved", records[0]["approval"]["status"])
        self.assertEqual(
            records[0]["approval"]["reference"],
            records[1]["approval"]["reference"],
        )

    def test_retryable_network_and_http_errors_use_bounded_backoff(self) -> None:
        transport = FakeTransport(
            [
                ChatGptTransportError("chatgpt_network_error", retryable=True),
                response(503, text="private provider outage"),
                response(),
            ]
        )
        with tempfile.TemporaryDirectory() as directory:
            boundary, ledger = self._boundary(self._workspace(directory), transport)
            result = boundary.execute(
                task=self._low_task(),
                usage=BudgetUsage(10, 10, 0.1),
                request=ExecutionRequest("retry-success-001", "private"),
                environment={"OPENAI_API_KEY": TEST_CREDENTIAL},
            )
            serialized = ledger.path.read_text(encoding="utf-8")

        self.assertTrue(result.succeeded)
        self.assertEqual(3, result.attempts)
        self.assertEqual(3, len(transport.requests))
        self.assertNotIn("private provider outage", serialized)
        self.assertIn("retries_performed", serialized)

    def test_definitive_error_and_retry_exhaustion_are_distinct(self) -> None:
        cases = (
            ([response(400, text="private malformed request")], 2, "request_rejected", 1),
            (
                [
                    ChatGptTransportError("chatgpt_network_error", retryable=True),
                    ChatGptTransportError("chatgpt_network_error", retryable=True),
                ],
                1,
                "chatgpt_retry_exhausted",
                2,
            ),
        )
        for outcomes, retries, reason_code, attempts in cases:
            with self.subTest(reason=reason_code), tempfile.TemporaryDirectory() as directory:
                transport = FakeTransport(outcomes)
                boundary, ledger = self._boundary(
                    self._workspace(directory), transport, max_retries=retries
                )
                result = boundary.execute(
                    task=self._low_task(),
                    usage=BudgetUsage(),
                    request=ExecutionRequest("failure-001", "private"),
                    environment={"OPENAI_API_KEY": TEST_CREDENTIAL},
                )
                serialized = ledger.path.read_text(encoding="utf-8")
                self.assertEqual(reason_code, result.reason_code)
                self.assertEqual(attempts, result.attempts)
                self.assertNotIn(
                    TEST_CREDENTIAL, serialized + json.dumps(result.to_dict())
                )
                self.assertTrue(ledger.verify().valid)

    def test_timeout_cancellation_and_output_limit_are_audited(self) -> None:
        cases = (
            (
                ChatGptTransportError(
                    "chatgpt_timeout", retryable=True, timed_out=True
                ),
                "timed-out",
                "chatgpt_retry_exhausted",
            ),
            (
                ChatGptTransportError(
                    "output_limit_exceeded",
                    retryable=False,
                    output_limited=True,
                ),
                "failed",
                "output_limit_exceeded",
            ),
        )
        for failure, status, reason in cases:
            with self.subTest(status=status), tempfile.TemporaryDirectory() as directory:
                transport = FakeTransport([failure])
                boundary, ledger = self._boundary(
                    self._workspace(directory), transport, max_retries=0
                )
                result = boundary.execute(
                    task=self._low_task(),
                    usage=BudgetUsage(),
                    request=ExecutionRequest("bounded-001", "private"),
                    environment={"OPENAI_API_KEY": TEST_CREDENTIAL},
                )
                self.assertEqual(status, result.status)
                self.assertEqual(reason, result.reason_code)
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
                environment={"OPENAI_API_KEY": TEST_CREDENTIAL},
                cancel_event=cancel,
            )
            self.assertEqual("cancelled", result.status)
            self.assertFalse(transport.requests)
            self.assertTrue(ledger.verify().valid)

    def test_missing_usage_is_marked_as_estimated(self) -> None:
        transport = FakeTransport([response(usage={})])
        with tempfile.TemporaryDirectory() as directory:
            boundary, ledger = self._boundary(self._workspace(directory), transport)
            result = boundary.execute(
                task=self._medium_task(),
                usage=BudgetUsage(200, 50, 0.75),
                request=ExecutionRequest("estimated-001", "private"),
                environment={"OPENAI_API_KEY": TEST_CREDENTIAL},
            )
            serialized = ledger.path.read_text(encoding="utf-8")
        self.assertEqual("estimated", result.usage.token_source)
        self.assertEqual("estimated", result.usage.cost_source)
        self.assertEqual(200, result.usage.input_tokens)
        self.assertIn("usage_estimated", serialized)

    def test_repository_configuration_is_valid_and_private(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            config = ChatGptConfig.from_file(
                ROOT / "config" / "chatgpt.toml", workspace_root=directory
            )
            with self.assertRaises(ChatGptExecutionError) as raised:
                ChatGptExecutionBoundary(
                    policy=AutomaticPolicy.from_file(POLICY_PATH),
                    providers=ProviderRegistry.from_file(PROVIDERS_PATH),
                    config=replace(
                        config, endpoint="https://evil.invalid/v1/responses"
                    ),
                    audit_ledger=ExecutionAuditLedger(
                        Path(directory) / ".ai-workspace" / "audit.jsonl"
                    ),
                    transport=FakeTransport([response()]),
                )
        self.assertEqual("OPENAI_API_KEY", config.credential_env)
        self.assertEqual(("api.openai.com",), config.allowed_hosts)
        self.assertEqual("https://api.openai.com/v1/responses", config.endpoint)
        self.assertEqual("untrusted_endpoint", raised.exception.code)
        self.assertTrue(
            config.workdir.is_relative_to(
                (Path(directory) / ".ai-workspace").resolve()
            )
        )

    def test_standard_transport_does_not_follow_redirects_and_bounds_reads(self) -> None:
        connections: list[FakeHttpsConnection] = []

        def factory(host: str, port: int, *, timeout: float) -> FakeHttpsConnection:
            connection = FakeHttpsConnection(
                host,
                port,
                timeout=timeout,
                response=FakeHttpResponse(
                    302, b"redirect body", {"Location": "https://evil.invalid/"}
                ),
            )
            connections.append(connection)
            return connection

        transport = HttpsChatGptTransport(factory)
        result = transport.send(
            ChatGptHttpRequest(
                "https://api.openai.com/v1/responses",
                {"Authorization": "Bearer private-test-credential"},
                b"{}",
            ),
            timeout_seconds=1,
            max_response_bytes=100,
            cancel_event=threading.Event(),
        )
        self.assertEqual(302, result.status)
        self.assertEqual(1, len(connections))
        self.assertEqual("api.openai.com", connections[0].host)
        self.assertEqual("/v1/responses", connections[0].requests[0][1])

        def oversized_factory(
            host: str, port: int, *, timeout: float
        ) -> FakeHttpsConnection:
            return FakeHttpsConnection(
                host,
                port,
                timeout=timeout,
                response=FakeHttpResponse(200, b"123456"),
            )

        with self.assertRaises(ChatGptTransportError) as raised:
            HttpsChatGptTransport(oversized_factory).send(
                ChatGptHttpRequest(
                    "https://api.openai.com/v1/responses", {}, b"{}"
                ),
                timeout_seconds=1,
                max_response_bytes=5,
                cancel_event=threading.Event(),
            )
        self.assertTrue(raised.exception.output_limited)

    def test_cancel_shuts_down_socket_even_after_http_response_detaches_it(self) -> None:
        reading, stopped, cancel = threading.Event(), threading.Event(), threading.Event()
        shutdown_calls = []

        class Upstream:
            def shutdown(self, how):
                shutdown_calls.append(how)
                stopped.set()

        class BlockingResponse(FakeHttpResponse):
            def read(self, size):
                reading.set()
                if not stopped.wait(2):
                    raise AssertionError("socket was not shut down")
                raise OSError("socket closed")

        class DetachedConnection(FakeHttpsConnection):
            def __init__(self, host, port, *, timeout):
                super().__init__(host, port, timeout=timeout, response=BlockingResponse(200, b""))
                self.sock = Upstream()

            def getresponse(self):
                self.sock = None
                return self.response

        def stop():
            if reading.wait(1):
                cancel.set()

        controller = threading.Thread(target=stop, daemon=True)
        controller.start()
        with self.assertRaises(ChatGptTransportError) as cancelled:
            HttpsChatGptTransport(DetachedConnection).send(
                ChatGptHttpRequest("https://api.openai.com/v1/responses", {}, b"{}"),
                timeout_seconds=2, max_response_bytes=100, cancel_event=cancel,
            )
        controller.join(1)
        self.assertTrue(cancelled.exception.cancelled)
        self.assertEqual(shutdown_calls, [socket.SHUT_RDWR])

    def test_standard_transport_cancels_active_connection_and_enforces_deadline(self) -> None:
        def blocking_factory(
            host: str, port: int, *, timeout: float
        ) -> FakeHttpsConnection:
            return FakeHttpsConnection(
                host,
                port,
                timeout=timeout,
                response=FakeHttpResponse(200, b"{}"),
                block=True,
            )

        request = ChatGptHttpRequest(
            "https://api.openai.com/v1/responses", {}, b"{}"
        )
        cancel = threading.Event()
        timer = threading.Timer(0.02, cancel.set)
        timer.start()
        started = time.monotonic()
        with self.assertRaises(ChatGptTransportError) as cancelled:
            HttpsChatGptTransport(blocking_factory).send(
                request,
                timeout_seconds=1,
                max_response_bytes=100,
                cancel_event=cancel,
            )
        timer.join()
        self.assertTrue(cancelled.exception.cancelled)
        self.assertLess(time.monotonic() - started, 0.5)

        started = time.monotonic()
        with self.assertRaises(ChatGptTransportError) as timed_out:
            HttpsChatGptTransport(blocking_factory).send(
                request,
                timeout_seconds=0.03,
                max_response_bytes=100,
                cancel_event=threading.Event(),
            )
        self.assertTrue(timed_out.exception.timed_out)
        self.assertLess(time.monotonic() - started, 0.5)


if __name__ == "__main__":
    unittest.main()
