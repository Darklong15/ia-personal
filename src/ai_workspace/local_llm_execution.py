"""Authorized loopback-only OpenAI-compatible local LLM execution."""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from hashlib import sha256
from http.client import HTTPConnection, HTTPException
import json
from pathlib import Path
import re
import socket
import threading
import time
import tomllib
from typing import Any, Callable, Mapping, Protocol
from urllib.parse import urlparse

from .approval_records import ApprovalAuthority, ApprovalRecord, ApprovalScope
from .execution_audit import AuditEvent, AuditExecution, AuditUsage, ExecutionAuditLedger
from .execution_plan import ExecutionPlan, ExecutionPlanner, ExecutionRequirements
from .local_execution import current_git_branch
from .policy import AutomaticPolicy, BudgetUsage, TaskProfile
from .provider_adapters import DryRunExecutionBoundary, ExecutionRequest
from .provider_registry import ProviderRegistry


LOCAL_LLM_PROVIDER = "local_llm"
LOCAL_LLM_ADAPTER = "local-llm"
LOCAL_LLM_PATH = "/v1/chat/completions"
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
MODEL_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}$")
RETRYABLE_HTTP_STATUSES = frozenset({408, 409, 429, 500, 502, 503, 504})


class LocalLlmExecutionError(ValueError):
    """Sanitized error raised before a request crosses the local boundary."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class LocalLlmTransportError(RuntimeError):
    """Sanitized local HTTP transport failure."""

    def __init__(
        self,
        code: str,
        *,
        retryable: bool,
        timed_out: bool = False,
        cancelled: bool = False,
        output_limited: bool = False,
    ) -> None:
        super().__init__("local LLM transport failed")
        self.code = code
        self.retryable = retryable
        self.timed_out = timed_out
        self.cancelled = cancelled
        self.output_limited = output_limited


@dataclass(frozen=True, slots=True)
class LocalLlmLimits:
    request_timeout_ms: int = 60_000
    total_timeout_ms: int = 120_000
    max_input_bytes: int = 1_000_000
    max_output_bytes: int = 2_000_000
    max_output_tokens: int = 4_096
    max_retries: int = 2
    initial_backoff_ms: int = 100
    max_backoff_ms: int = 1_000

    def __post_init__(self) -> None:
        for name in (
            "request_timeout_ms",
            "total_timeout_ms",
            "max_input_bytes",
            "max_output_bytes",
            "max_output_tokens",
            "initial_backoff_ms",
            "max_backoff_ms",
        ):
            value = getattr(self, name)
            if type(value) is not int or value <= 0:
                raise LocalLlmExecutionError(
                    "invalid_local_llm_config", f"{name} must be a positive integer"
                )
        if type(self.max_retries) is not int or not 0 <= self.max_retries <= 8:
            raise LocalLlmExecutionError(
                "invalid_local_llm_config", "max_retries must be between 0 and 8"
            )
        if self.request_timeout_ms > self.total_timeout_ms:
            raise LocalLlmExecutionError(
                "invalid_local_llm_config",
                "request_timeout_ms cannot exceed total_timeout_ms",
            )
        if self.initial_backoff_ms > self.max_backoff_ms:
            raise LocalLlmExecutionError(
                "invalid_local_llm_config",
                "initial_backoff_ms cannot exceed max_backoff_ms",
            )


@dataclass(frozen=True, slots=True)
class LocalLlmConfig:
    version: str
    host: str
    port: int
    model: str
    workspace_root: Path
    limits: LocalLlmLimits

    def __post_init__(self) -> None:
        if not isinstance(self.version, str) or not self.version.strip():
            raise LocalLlmExecutionError(
                "invalid_local_llm_config", "local LLM config version is invalid"
            )
        _validate_loopback_host(self.host)
        if type(self.port) is not int or not 1 <= self.port <= 65_535:
            raise LocalLlmExecutionError(
                "invalid_local_llm_config", "local LLM port is invalid"
            )
        if not MODEL_PATTERN.fullmatch(self.model):
            raise LocalLlmExecutionError(
                "invalid_local_llm_config", "local LLM model identifier is unsafe"
            )

    @property
    def endpoint(self) -> str:
        host = f"[{self.host}]" if self.host == "::1" else self.host
        return f"http://{host}:{self.port}{LOCAL_LLM_PATH}"

    @classmethod
    def from_file(
        cls, path: str | Path, *, workspace_root: str | Path
    ) -> "LocalLlmConfig":
        try:
            with Path(path).open("rb") as stream:
                document = tomllib.load(stream)
        except (OSError, tomllib.TOMLDecodeError) as error:
            raise LocalLlmExecutionError(
                "invalid_local_llm_config", "local LLM settings could not be loaded"
            ) from error
        if set(document) != {"local_llm"} or not isinstance(
            document["local_llm"], dict
        ):
            raise LocalLlmExecutionError(
                "invalid_local_llm_config",
                "local LLM settings do not match the schema",
            )
        value = document["local_llm"]
        required = {
            "version",
            "host",
            "port",
            "model",
            "request_timeout_ms",
            "total_timeout_ms",
            "max_input_bytes",
            "max_output_bytes",
            "max_output_tokens",
            "max_retries",
            "initial_backoff_ms",
            "max_backoff_ms",
        }
        if set(value) != required:
            raise LocalLlmExecutionError(
                "invalid_local_llm_config",
                "local LLM settings do not match the schema",
            )
        return cls(
            version=value["version"],
            host=value["host"],
            port=value["port"],
            model=value["model"],
            workspace_root=Path(workspace_root).resolve(),
            limits=LocalLlmLimits(
                request_timeout_ms=value["request_timeout_ms"],
                total_timeout_ms=value["total_timeout_ms"],
                max_input_bytes=value["max_input_bytes"],
                max_output_bytes=value["max_output_bytes"],
                max_output_tokens=value["max_output_tokens"],
                max_retries=value["max_retries"],
                initial_backoff_ms=value["initial_backoff_ms"],
                max_backoff_ms=value["max_backoff_ms"],
            ),
        )


@dataclass(frozen=True, slots=True)
class LocalLlmHttpRequest:
    url: str
    headers: Mapping[str, str]
    body: bytes = field(repr=False, compare=False)


@dataclass(frozen=True, slots=True)
class LocalLlmHttpResponse:
    status: int
    headers: Mapping[str, str]
    body: bytes = field(repr=False, compare=False)


class LocalLlmTransport(Protocol):
    def send(
        self,
        request: LocalLlmHttpRequest,
        *,
        timeout_seconds: float,
        max_response_bytes: int,
        cancel_event: threading.Event,
    ) -> LocalLlmHttpResponse:
        """Send one loopback request or raise a sanitized transport error."""


class LoopbackHttpTransport:
    """Direct loopback HTTP transport with no proxy or redirect support."""

    def __init__(
        self, connection_factory: Callable[..., Any] = HTTPConnection
    ) -> None:
        self._connection_factory = connection_factory

    def send(
        self,
        request: LocalLlmHttpRequest,
        *,
        timeout_seconds: float,
        max_response_bytes: int,
        cancel_event: threading.Event,
    ) -> LocalLlmHttpResponse:
        if cancel_event.is_set():
            raise LocalLlmTransportError(
                "local_llm_cancelled", retryable=False, cancelled=True
            )
        parsed = urlparse(request.url)
        if (
            parsed.scheme != "http"
            or parsed.hostname not in LOOPBACK_HOSTS
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
            or parsed.path != LOCAL_LLM_PATH
        ):
            raise LocalLlmTransportError("non_loopback_endpoint", retryable=False)
        try:
            port = parsed.port
        except ValueError as error:
            raise LocalLlmTransportError(
                "non_loopback_endpoint", retryable=False
            ) from error
        if port is None or not 1 <= port <= 65_535:
            raise LocalLlmTransportError("non_loopback_endpoint", retryable=False)
        connection_host = "127.0.0.1" if parsed.hostname == "localhost" else parsed.hostname
        connection = self._connection_factory(
            connection_host, port, timeout=timeout_seconds
        )
        completed = threading.Event()
        result: dict[str, Any] = {}

        def send_blocking() -> None:
            try:
                connection.request(
                    "POST",
                    LOCAL_LLM_PATH,
                    body=request.body,
                    headers=dict(request.headers),
                )
                response = connection.getresponse()
                result["response"] = LocalLlmHttpResponse(
                    status=int(response.status),
                    headers={},
                    body=_read_bounded(response, max_response_bytes),
                )
            except LocalLlmTransportError as error:
                result["error"] = error
            except (TimeoutError, socket.timeout) as error:
                result["error"] = LocalLlmTransportError(
                    "local_llm_timeout", retryable=True, timed_out=True
                )
                result["cause"] = error
            except (HTTPException, OSError) as error:
                result["error"] = LocalLlmTransportError(
                    "local_llm_connection_error", retryable=True
                )
                result["cause"] = error
            finally:
                connection.close()
                completed.set()

        worker = threading.Thread(target=send_blocking, daemon=True)
        worker.start()
        deadline = time.monotonic() + timeout_seconds
        while not completed.wait(0.01):
            if cancel_event.is_set():
                connection.close()
                completed.wait(0.25)
                raise LocalLlmTransportError(
                    "local_llm_cancelled", retryable=False, cancelled=True
                )
            if time.monotonic() >= deadline:
                connection.close()
                completed.wait(0.25)
                raise LocalLlmTransportError(
                    "local_llm_timeout", retryable=True, timed_out=True
                )
        error = result.get("error")
        if isinstance(error, LocalLlmTransportError):
            raise error
        response = result.get("response")
        if not isinstance(response, LocalLlmHttpResponse):
            raise LocalLlmTransportError(
                "local_llm_connection_error", retryable=True
            )
        if cancel_event.is_set():
            raise LocalLlmTransportError(
                "local_llm_cancelled", retryable=False, cancelled=True
            )
        return response


@dataclass(frozen=True, slots=True)
class LocalLlmUsage:
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    token_source: str
    cost_usd: Decimal = Decimal("0")
    cost_source: str = "local-zero-cost"

    def to_dict(self) -> dict[str, Any]:
        return {
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cache_read_tokens": self.cache_read_tokens,
            "total_tokens": self.input_tokens + self.output_tokens,
            "token_source": self.token_source,
            "cost_usd": "0",
            "cost_source": self.cost_source,
        }


@dataclass(frozen=True, slots=True)
class LocalLlmExecutionResult:
    status: str
    reason_code: str
    mode: str
    http_status: int | None
    attempts: int
    duration_ms: int
    input_bytes: int
    output_bytes: int
    output_sha256: str
    timed_out: bool
    cancelled: bool
    output_limited: bool
    usage: LocalLlmUsage
    audit_start_sequence: int
    audit_result_sequence: int
    response: str | None = field(repr=False, compare=False, default=None)

    @property
    def succeeded(self) -> bool:
        return self.status == "succeeded"

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "reason_code": self.reason_code,
            "provider": LOCAL_LLM_PROVIDER,
            "adapter": LOCAL_LLM_ADAPTER,
            "mode": self.mode,
            "http_status": self.http_status,
            "attempts": self.attempts,
            "duration_ms": self.duration_ms,
            "input_bytes": self.input_bytes,
            "output_bytes": self.output_bytes,
            "output_sha256": self.output_sha256,
            "timed_out": self.timed_out,
            "cancelled": self.cancelled,
            "output_limited": self.output_limited,
            "usage": self.usage.to_dict(),
            "audit_start_sequence": self.audit_start_sequence,
            "audit_result_sequence": self.audit_result_sequence,
        }


@dataclass(frozen=True, slots=True)
class _LocalLlmOutcome:
    status: str
    reason_code: str
    http_status: int | None
    attempts: int
    duration_ms: int
    response_bytes: bytes = field(repr=False)
    response_text: str | None = field(repr=False)
    timed_out: bool = False
    cancelled: bool = False
    output_limited: bool = False
    usage: LocalLlmUsage | None = None


class LocalLlmExecutionBoundary:
    """Authorize, call, sanitize, retry, and audit one local LLM request."""

    def __init__(
        self,
        *,
        policy: AutomaticPolicy,
        providers: ProviderRegistry,
        config: LocalLlmConfig,
        audit_ledger: ExecutionAuditLedger,
        transport: LocalLlmTransport | None = None,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        _validate_loopback_endpoint(config.endpoint)
        self.policy = policy
        self.providers = providers
        self.config = config
        self.audit_ledger = audit_ledger
        self.transport = transport or LoopbackHttpTransport()
        self.monotonic = monotonic

    def execute(
        self,
        task: TaskProfile,
        usage: BudgetUsage,
        request: ExecutionRequest,
        *,
        approval_authority: ApprovalAuthority | None = None,
        approval_record: ApprovalRecord | None = None,
        capabilities: tuple[str, ...] = (),
        allow_remote: bool = False,
        cancel_event: threading.Event | None = None,
    ) -> LocalLlmExecutionResult:
        if allow_remote:
            raise LocalLlmExecutionError(
                "remote_forbidden", "local LLM execution requires allow_remote=false"
            )
        normalized_capabilities = tuple(
            sorted(set((*capabilities, "private-context")))
        )
        prompt_bytes = request.prompt.encode("utf-8")
        if len(prompt_bytes) > self.config.limits.max_input_bytes:
            raise LocalLlmExecutionError(
                "input_limit_exceeded", "local LLM input exceeds the configured limit"
            )
        requirements = ExecutionRequirements(
            capabilities=normalized_capabilities,
            allow_remote=False,
            provider=LOCAL_LLM_PROVIDER,
        )
        plan, approved, approval_reference = self._authorize(
            task,
            usage,
            request,
            requirements,
            approval_authority,
            approval_record,
        )
        body = json.dumps(
            {
                "model": self.config.model,
                "messages": [{"role": "user", "content": request.prompt}],
                "max_tokens": self.config.limits.max_output_tokens,
                "stream": False,
            },
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        if len(body) > self.config.limits.max_input_bytes:
            raise LocalLlmExecutionError(
                "input_limit_exceeded", "local LLM request exceeds the configured limit"
            )
        approval_status = "approved" if approved else "not-required"
        start_record = self.audit_ledger.append(
            AuditEvent(
                task_id=request.task_id,
                task_sha256=request.prompt_sha256,
                policy_version=str(self.policy.config["workspace"]["policy_version"]),
                provider=LOCAL_LLM_PROVIDER,
                mode=plan.decision.mode,
                status="prepared",
                approval_status=approval_status,
                approval_reference=approval_reference,
                usage=AuditUsage(),
                reason_codes=("local_llm_execution_started",),
                execution=AuditExecution(input_bytes=len(prompt_bytes)),
            )
        )
        outcome = self._perform(
            task=task,
            estimated_usage=usage,
            request=request,
            requirements=requirements,
            approval_authority=approval_authority,
            approval_record=approval_record,
            body=body,
            cancel_event=cancel_event or threading.Event(),
        )
        actual_usage = outcome.usage or _estimated_usage(usage)
        output_hash = sha256(outcome.response_bytes).hexdigest()
        reasons = [
            outcome.reason_code,
            (
                "provider_usage_reported"
                if actual_usage.token_source == "provider-reported"
                else "usage_estimated"
            ),
            "local_zero_cost",
        ]
        if outcome.attempts > 1:
            reasons.append("retries_performed")
        result_record = self.audit_ledger.append(
            AuditEvent(
                task_id=request.task_id,
                task_sha256=request.prompt_sha256,
                policy_version=str(self.policy.config["workspace"]["policy_version"]),
                provider=LOCAL_LLM_PROVIDER,
                mode=plan.decision.mode,
                status=outcome.status,
                approval_status=approval_status,
                approval_reference=approval_reference,
                usage=AuditUsage(
                    input_tokens=actual_usage.input_tokens,
                    output_tokens=actual_usage.output_tokens,
                    cache_read_tokens=actual_usage.cache_read_tokens,
                    cost_usd=Decimal("0"),
                    rounds=max(1, outcome.attempts),
                    agents=1,
                ),
                reason_codes=tuple(reasons),
                execution=AuditExecution(
                    duration_ms=outcome.duration_ms,
                    exit_code=(
                        0 if outcome.status == "succeeded" else outcome.http_status
                    ),
                    input_bytes=len(prompt_bytes),
                    stdout_bytes=len(outcome.response_bytes),
                    timed_out=outcome.timed_out,
                    cancelled=outcome.cancelled,
                    output_limited=outcome.output_limited,
                    stdout_sha256=output_hash,
                    stderr_sha256=sha256(b"").hexdigest(),
                ),
            )
        )
        return LocalLlmExecutionResult(
            status=outcome.status,
            reason_code=outcome.reason_code,
            mode=plan.decision.mode,
            http_status=outcome.http_status,
            attempts=outcome.attempts,
            duration_ms=outcome.duration_ms,
            input_bytes=len(prompt_bytes),
            output_bytes=len(outcome.response_bytes),
            output_sha256=output_hash,
            timed_out=outcome.timed_out,
            cancelled=outcome.cancelled,
            output_limited=outcome.output_limited,
            usage=actual_usage,
            audit_start_sequence=start_record["sequence"],
            audit_result_sequence=result_record["sequence"],
            response=outcome.response_text,
        )

    def _perform(
        self,
        *,
        task: TaskProfile,
        estimated_usage: BudgetUsage,
        request: ExecutionRequest,
        requirements: ExecutionRequirements,
        approval_authority: ApprovalAuthority | None,
        approval_record: ApprovalRecord | None,
        body: bytes,
        cancel_event: threading.Event,
    ) -> _LocalLlmOutcome:
        started = self.monotonic()
        deadline = started + self.config.limits.total_timeout_ms / 1000
        attempts = 0
        last_status: int | None = None
        while attempts <= self.config.limits.max_retries:
            if cancel_event.is_set():
                return self._terminal(
                    "cancelled",
                    "local_llm_cancelled",
                    attempts,
                    started,
                    cancelled=True,
                )
            remaining = deadline - self.monotonic()
            if remaining <= 0:
                return self._terminal(
                    "timed-out",
                    "local_llm_timeout",
                    attempts,
                    started,
                    timed_out=True,
                )
            try:
                self._authorize(
                    task,
                    estimated_usage,
                    request,
                    requirements,
                    approval_authority,
                    approval_record,
                )
            except LocalLlmExecutionError:
                return self._terminal(
                    "blocked",
                    "local_llm_reauthorization_failed",
                    attempts,
                    started,
                )
            remaining = deadline - self.monotonic()
            if remaining <= 0:
                return self._terminal(
                    "timed-out",
                    "local_llm_timeout",
                    attempts,
                    started,
                    timed_out=True,
                )
            attempts += 1
            try:
                response = self.transport.send(
                    LocalLlmHttpRequest(
                        url=self.config.endpoint,
                        headers={
                            "Content-Type": "application/json",
                            "Accept": "application/json",
                            "User-Agent": "ia-personal/1.0",
                        },
                        body=body,
                    ),
                    timeout_seconds=min(
                        self.config.limits.request_timeout_ms / 1000, remaining
                    ),
                    max_response_bytes=self.config.limits.max_output_bytes,
                    cancel_event=cancel_event,
                )
            except LocalLlmTransportError as error:
                if error.cancelled:
                    return self._terminal(
                        "cancelled",
                        error.code,
                        attempts,
                        started,
                        cancelled=True,
                    )
                if error.output_limited:
                    return self._terminal(
                        "failed",
                        error.code,
                        attempts,
                        started,
                        output_limited=True,
                    )
                if not error.retryable or attempts > self.config.limits.max_retries:
                    return self._terminal(
                        "timed-out" if error.timed_out else "failed",
                        (
                            "local_llm_retry_exhausted"
                            if error.retryable
                            else error.code
                        ),
                        attempts,
                        started,
                        timed_out=error.timed_out,
                    )
                if not self._backoff(attempts, deadline, cancel_event):
                    return self._interrupted(attempts, started, cancel_event)
                continue
            last_status = response.status
            if 200 <= response.status < 300:
                try:
                    payload = _response_payload(response.body)
                    response_text = _extract_response_text(payload)
                    actual_usage = _extract_usage(payload, estimated_usage)
                except LocalLlmExecutionError as error:
                    return self._terminal(
                        "failed",
                        error.code,
                        attempts,
                        started,
                        http_status=response.status,
                        response_bytes=response.body,
                    )
                return _LocalLlmOutcome(
                    status="succeeded",
                    reason_code="local_llm_execution_succeeded",
                    http_status=response.status,
                    attempts=attempts,
                    duration_ms=_duration_ms(started, self.monotonic()),
                    response_bytes=response.body,
                    response_text=response_text,
                    usage=actual_usage,
                )
            if 300 <= response.status < 400:
                return self._terminal(
                    "failed",
                    "local_llm_redirect_forbidden",
                    attempts,
                    started,
                    http_status=response.status,
                    response_bytes=response.body,
                )
            retryable = response.status in RETRYABLE_HTTP_STATUSES
            if retryable and attempts <= self.config.limits.max_retries:
                if not self._backoff(attempts, deadline, cancel_event):
                    return self._interrupted(attempts, started, cancel_event)
                continue
            return self._terminal(
                "failed",
                (
                    "local_llm_retry_exhausted"
                    if retryable
                    else "local_llm_request_rejected"
                ),
                attempts,
                started,
                http_status=response.status,
                response_bytes=response.body,
            )
        return self._terminal(
            "failed",
            "local_llm_retry_exhausted",
            attempts,
            started,
            http_status=last_status,
        )

    def _authorize(
        self,
        task: TaskProfile,
        usage: BudgetUsage,
        request: ExecutionRequest,
        requirements: ExecutionRequirements,
        approval_authority: ApprovalAuthority | None,
        approval_record: ApprovalRecord | None,
    ) -> tuple[ExecutionPlan, bool, str | None]:
        self._validate_active_branch(task.branch)
        planner = ExecutionPlanner(self.policy, self.providers)
        initial = planner.plan(task, usage, requirements=requirements)
        self._validate_local_llm_plan(initial)
        approved = False
        approval_reference = None
        if initial.decision.approval_required or approval_record is not None:
            if approval_authority is None or approval_record is None:
                raise LocalLlmExecutionError(
                    "approval_required",
                    "a signed approval record is required for local LLM execution",
                )
            verification = approval_authority.verify(
                approval_record, self._approval_scope(initial, task, usage, request)
            )
            if not verification.valid:
                raise LocalLlmExecutionError(
                    "approval_invalid",
                    "local LLM approval is invalid: "
                    + ", ".join(verification.reasons),
                )
            approved = True
            approval_reference = approval_record.approval_id
        final = planner.plan(
            task,
            usage,
            requirements=requirements,
            human_approved=approved,
        )
        self._validate_active_branch(task.branch)
        self._validate_local_llm_plan(final)
        invocation = DryRunExecutionBoundary().prepare(final, request)
        if invocation.adapter != LOCAL_LLM_ADAPTER or invocation.remote:
            raise LocalLlmExecutionError(
                "adapter_mismatch", "plan did not cross the local LLM adapter"
            )
        return final, approved, approval_reference

    def _approval_scope(
        self,
        plan: ExecutionPlan,
        task: TaskProfile,
        usage: BudgetUsage,
        request: ExecutionRequest,
    ) -> ApprovalScope:
        provider = plan.primary_provider
        if provider is None:
            raise LocalLlmExecutionError(
                "no_local_llm_provider", "local LLM plan has no provider"
            )
        return ApprovalScope(
            task_id=request.task_id,
            task_sha256=request.prompt_sha256,
            branch=task.branch,
            provider=provider.name,
            mode=plan.decision.mode,
            policy_version=str(self.policy.config["workspace"]["policy_version"]),
            registry_version=plan.registry_version,
            capabilities=tuple(sorted(plan.required_capabilities)),
            allow_remote=plan.allow_remote,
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

    def _validate_active_branch(self, expected_branch: str) -> None:
        active = current_git_branch(self.config.workspace_root)
        if active == "main":
            raise LocalLlmExecutionError(
                "main_forbidden", "local LLM execution is forbidden on main"
            )
        if active != expected_branch:
            raise LocalLlmExecutionError(
                "branch_mismatch", "task branch does not match the active branch"
            )

    @staticmethod
    def _validate_local_llm_plan(plan: ExecutionPlan) -> None:
        if plan.hard_stop:
            raise LocalLlmExecutionError(
                "plan_hard_stop", "local LLM execution plan contains a hard stop"
            )
        provider = plan.primary_provider
        if (
            provider is None
            or provider.name != LOCAL_LLM_PROVIDER
            or provider.adapter != LOCAL_LLM_ADAPTER
        ):
            raise LocalLlmExecutionError(
                "no_local_llm_provider",
                "plan did not select the local LLM provider",
            )
        if plan.allow_remote or provider.remote or provider.requires_network:
            raise LocalLlmExecutionError(
                "remote_forbidden", "local LLM provider must remain local-only"
            )

    def _backoff(
        self, attempt: int, deadline: float, cancel_event: threading.Event
    ) -> bool:
        delay_ms = min(
            self.config.limits.initial_backoff_ms * (2 ** max(0, attempt - 1)),
            self.config.limits.max_backoff_ms,
        )
        remaining = deadline - self.monotonic()
        if remaining <= 0 or delay_ms / 1000 > remaining:
            return False
        return not cancel_event.wait(delay_ms / 1000)

    def _interrupted(
        self, attempts: int, started: float, cancel_event: threading.Event
    ) -> _LocalLlmOutcome:
        if cancel_event.is_set():
            return self._terminal(
                "cancelled",
                "local_llm_cancelled",
                attempts,
                started,
                cancelled=True,
            )
        return self._terminal(
            "timed-out",
            "local_llm_timeout",
            attempts,
            started,
            timed_out=True,
        )

    def _terminal(
        self,
        status: str,
        reason_code: str,
        attempts: int,
        started: float,
        *,
        http_status: int | None = None,
        response_bytes: bytes = b"",
        timed_out: bool = False,
        cancelled: bool = False,
        output_limited: bool = False,
    ) -> _LocalLlmOutcome:
        return _LocalLlmOutcome(
            status=status,
            reason_code=reason_code,
            http_status=http_status,
            attempts=attempts,
            duration_ms=_duration_ms(started, self.monotonic()),
            response_bytes=response_bytes,
            response_text=None,
            timed_out=timed_out,
            cancelled=cancelled,
            output_limited=output_limited,
        )


def _validate_loopback_host(host: object) -> str:
    if not isinstance(host, str) or host not in LOOPBACK_HOSTS:
        raise LocalLlmExecutionError(
            "non_loopback_endpoint",
            "local LLM host must be 127.0.0.1, localhost, or ::1",
        )
    return host


def _validate_loopback_endpoint(value: str) -> str:
    parsed = urlparse(value)
    if (
        parsed.scheme != "http"
        or parsed.hostname not in LOOPBACK_HOSTS
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or parsed.path != LOCAL_LLM_PATH
    ):
        raise LocalLlmExecutionError(
            "non_loopback_endpoint", "local LLM endpoint must stay on loopback"
        )
    try:
        port = parsed.port
    except ValueError as error:
        raise LocalLlmExecutionError(
            "non_loopback_endpoint", "local LLM endpoint port is invalid"
        ) from error
    if port is None or not 1 <= port <= 65_535:
        raise LocalLlmExecutionError(
            "non_loopback_endpoint", "local LLM endpoint port is invalid"
        )
    return value


def _read_bounded(stream: Any, limit: int) -> bytes:
    body = stream.read(limit + 1)
    if len(body) > limit:
        raise LocalLlmTransportError(
            "output_limit_exceeded", retryable=False, output_limited=True
        )
    return body


def _response_payload(body: bytes) -> dict[str, Any]:
    try:
        value = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise LocalLlmExecutionError(
            "invalid_provider_response", "local LLM returned an invalid response"
        ) from error
    if not isinstance(value, dict):
        raise LocalLlmExecutionError(
            "invalid_provider_response", "local LLM returned an invalid response"
        )
    return value


def _extract_response_text(payload: Mapping[str, Any]) -> str:
    choices = payload.get("choices")
    if isinstance(choices, list) and choices:
        first = choices[0]
        message = first.get("message") if isinstance(first, dict) else None
        content = message.get("content") if isinstance(message, dict) else None
        if isinstance(content, str):
            return content
    raise LocalLlmExecutionError(
        "missing_provider_output", "local LLM response contains no text output"
    )


def _extract_usage(
    payload: Mapping[str, Any], estimated: BudgetUsage
) -> LocalLlmUsage:
    raw = payload.get("usage")
    if isinstance(raw, dict):
        input_tokens = raw.get("prompt_tokens")
        output_tokens = raw.get("completion_tokens")
        details = raw.get("prompt_tokens_details")
        cached = details.get("cached_tokens", 0) if isinstance(details, dict) else 0
        if all(
            type(value) is int and value >= 0
            for value in (input_tokens, output_tokens, cached)
        ):
            return LocalLlmUsage(
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cache_read_tokens=cached,
                token_source="provider-reported",
            )
    return _estimated_usage(estimated)


def _estimated_usage(usage: BudgetUsage) -> LocalLlmUsage:
    return LocalLlmUsage(
        input_tokens=usage.estimated_input_tokens,
        output_tokens=usage.estimated_output_tokens,
        cache_read_tokens=0,
        token_source="estimated",
    )


def _duration_ms(started: float, finished: float) -> int:
    return max(0, int((finished - started) * 1000))
