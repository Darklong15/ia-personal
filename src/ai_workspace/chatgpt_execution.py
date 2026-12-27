"""Authorized OpenAI-compatible Responses API execution boundary.

The module keeps credentials, prompts, and provider responses ephemeral.  Its
public result and audit records contain only bounded, sanitized metadata.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from email.utils import parsedate_to_datetime
from hashlib import sha256
from http.client import HTTPException, HTTPSConnection
import json
import os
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


CHATGPT_PROVIDER = "chatgpt"
CHATGPT_ADAPTER = "chatgpt"
PRIVATE_RUNTIME_DIRECTORY = ".ai-workspace"
ENVIRONMENT_NAME_PATTERN = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
MODEL_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
RETRYABLE_HTTP_STATUSES = frozenset({408, 409, 429, 500, 502, 503, 504})
NON_RETRYABLE_LIMIT_CODES = frozenset(
    {
        "api_key_spend_limit_exceeded",
        "credit_balance_exhausted",
        "insufficient_quota",
        "organization_spend_limit_exceeded",
        "organization_usage_limit_exceeded",
        "project_spend_limit_exceeded",
    }
)


class ChatGptExecutionError(ValueError):
    """Safe error raised before a request is allowed to cross the boundary."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class ChatGptTransportError(RuntimeError):
    """Sanitized transport failure without response bodies or credentials."""

    def __init__(
        self,
        code: str,
        *,
        retryable: bool,
        timed_out: bool = False,
        cancelled: bool = False,
        output_limited: bool = False,
    ) -> None:
        super().__init__("ChatGPT transport failed")
        self.code = code
        self.retryable = retryable
        self.timed_out = timed_out
        self.cancelled = cancelled
        self.output_limited = output_limited


@dataclass(frozen=True, slots=True)
class ChatGptLimits:
    request_timeout_ms: int = 60_000
    total_timeout_ms: int = 120_000
    max_input_bytes: int = 1_000_000
    max_output_bytes: int = 2_000_000
    max_output_tokens: int = 4_096
    max_retries: int = 2
    initial_backoff_ms: int = 250
    max_backoff_ms: int = 2_000

    def __post_init__(self) -> None:
        positive = (
            "request_timeout_ms",
            "total_timeout_ms",
            "max_input_bytes",
            "max_output_bytes",
            "max_output_tokens",
            "initial_backoff_ms",
            "max_backoff_ms",
        )
        for name in positive:
            value = getattr(self, name)
            if type(value) is not int or value <= 0:
                raise ChatGptExecutionError(
                    "invalid_chatgpt_config", f"{name} must be a positive integer"
                )
        if type(self.max_retries) is not int or not 0 <= self.max_retries <= 8:
            raise ChatGptExecutionError(
                "invalid_chatgpt_config", "max_retries must be between 0 and 8"
            )
        if self.request_timeout_ms > self.total_timeout_ms:
            raise ChatGptExecutionError(
                "invalid_chatgpt_config",
                "request_timeout_ms cannot exceed total_timeout_ms",
            )
        if self.initial_backoff_ms > self.max_backoff_ms:
            raise ChatGptExecutionError(
                "invalid_chatgpt_config",
                "initial_backoff_ms cannot exceed max_backoff_ms",
            )


@dataclass(frozen=True, slots=True)
class ChatGptConfig:
    version: str
    endpoint: str
    model: str
    credential_env: str
    allowed_hosts: tuple[str, ...]
    workspace_root: Path
    workdir: Path
    limits: ChatGptLimits

    @classmethod
    def from_file(
        cls, path: str | Path, *, workspace_root: str | Path
    ) -> "ChatGptConfig":
        try:
            with Path(path).open("rb") as stream:
                document = tomllib.load(stream)
        except (OSError, tomllib.TOMLDecodeError) as error:
            raise ChatGptExecutionError(
                "invalid_chatgpt_config", "ChatGPT settings could not be loaded"
            ) from error
        if set(document) != {"chatgpt"} or not isinstance(document["chatgpt"], dict):
            raise ChatGptExecutionError(
                "invalid_chatgpt_config", "ChatGPT settings do not match the schema"
            )
        value = document["chatgpt"]
        required = {
            "version",
            "endpoint",
            "model",
            "credential_env",
            "allowed_hosts",
            "workdir",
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
            raise ChatGptExecutionError(
                "invalid_chatgpt_config", "ChatGPT settings do not match the schema"
            )
        for name in ("version", "endpoint", "model", "credential_env", "workdir"):
            if not isinstance(value[name], str) or not value[name].strip():
                raise ChatGptExecutionError(
                    "invalid_chatgpt_config", f"ChatGPT {name} is invalid"
                )
        endpoint = _validated_endpoint(value["endpoint"])
        allowed_hosts_value = value["allowed_hosts"]
        if (
            not isinstance(allowed_hosts_value, list)
            or not allowed_hosts_value
            or any(
                not isinstance(host, str)
                or not host
                or host != host.lower()
                or any(character not in "abcdefghijklmnopqrstuvwxyz0123456789.-" for character in host)
                for host in allowed_hosts_value
            )
            or len(allowed_hosts_value) != len(set(allowed_hosts_value))
        ):
            raise ChatGptExecutionError(
                "invalid_chatgpt_config", "ChatGPT allowed_hosts is invalid"
            )
        endpoint_host = urlparse(endpoint).hostname
        if endpoint_host not in allowed_hosts_value:
            raise ChatGptExecutionError(
                "untrusted_endpoint", "ChatGPT endpoint host is not explicitly allowed"
            )
        if not MODEL_PATTERN.fullmatch(value["model"]):
            raise ChatGptExecutionError(
                "invalid_chatgpt_config", "ChatGPT model identifier is unsafe"
            )
        if not ENVIRONMENT_NAME_PATTERN.fullmatch(value["credential_env"]):
            raise ChatGptExecutionError(
                "invalid_chatgpt_config", "ChatGPT credential variable is unsafe"
            )
        root = Path(workspace_root).resolve()
        relative_workdir = Path(value["workdir"])
        if relative_workdir.is_absolute():
            raise ChatGptExecutionError(
                "unsafe_workdir", "ChatGPT workdir must be relative"
            )
        workdir = (root / relative_workdir).resolve()
        private_root = (root / PRIVATE_RUNTIME_DIRECTORY).resolve()
        if not workdir.is_relative_to(private_root):
            raise ChatGptExecutionError(
                "unsafe_workdir", "ChatGPT workdir must stay inside .ai-workspace"
            )
        return cls(
            version=value["version"],
            endpoint=endpoint,
            model=value["model"],
            credential_env=value["credential_env"],
            allowed_hosts=tuple(allowed_hosts_value),
            workspace_root=root,
            workdir=workdir,
            limits=ChatGptLimits(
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
class ChatGptHttpRequest:
    url: str
    headers: Mapping[str, str] = field(repr=False, compare=False)
    body: bytes = field(repr=False, compare=False)


@dataclass(frozen=True, slots=True)
class ChatGptHttpResponse:
    status: int
    headers: Mapping[str, str]
    body: bytes = field(repr=False, compare=False)


class ChatGptTransport(Protocol):
    def send(
        self,
        request: ChatGptHttpRequest,
        *,
        timeout_seconds: float,
        max_response_bytes: int,
        cancel_event: threading.Event,
    ) -> ChatGptHttpResponse:
        """Send one bounded request or raise a sanitized transport error."""


class HttpsChatGptTransport:
    """Dependency-free HTTPS transport with a cancellable wall-clock deadline."""

    def __init__(
        self,
        connection_factory: Callable[..., Any] = HTTPSConnection,
    ) -> None:
        self._connection_factory = connection_factory

    def send(
        self,
        request: ChatGptHttpRequest,
        *,
        timeout_seconds: float,
        max_response_bytes: int,
        cancel_event: threading.Event,
    ) -> ChatGptHttpResponse:
        if cancel_event.is_set():
            raise ChatGptTransportError(
                "chatgpt_cancelled", retryable=False, cancelled=True
            )
        parsed = urlparse(request.url)
        if parsed.scheme != "https" or not parsed.hostname:
            raise ChatGptTransportError("unsafe_endpoint", retryable=False)
        try:
            port = parsed.port or 443
        except ValueError as error:
            raise ChatGptTransportError("unsafe_endpoint", retryable=False) from error
        path = parsed.path or "/"
        connection = self._connection_factory(
            parsed.hostname, port, timeout=timeout_seconds
        )
        completed = threading.Event()
        abandoned = threading.Event()
        result: dict[str, Any] = {}
        upstream = None

        def interrupt() -> None:
            abandoned.set()
            active_socket = upstream or getattr(connection, "sock", None)
            if active_socket is not None:
                try:
                    active_socket.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
            else:
                # Injected transports without a socket retain the close contract.
                # A real connection still establishing TLS is closed by its worker.
                if not isinstance(connection, HTTPSConnection):
                    connection.close()

        def send_blocking() -> None:
            nonlocal upstream
            response = None
            try:
                if isinstance(connection, HTTPSConnection):
                    connection.connect()
                    connection.auto_open = 0
                upstream = getattr(connection, "sock", None)
                if abandoned.is_set() or cancel_event.is_set():
                    return
                connection.request(
                    "POST", path, body=request.body, headers=dict(request.headers)
                )
                upstream = getattr(connection, "sock", None) or upstream
                if abandoned.is_set() or cancel_event.is_set():
                    return
                response = connection.getresponse()
                body = _read_bounded(response, max_response_bytes)
                result["response"] = ChatGptHttpResponse(
                    status=int(response.status),
                    headers=_safe_response_headers(response.headers),
                    body=body,
                )
            except ChatGptTransportError as error:
                result["error"] = error
            except (TimeoutError, socket.timeout) as error:
                result["error"] = ChatGptTransportError(
                    "chatgpt_timeout", retryable=True, timed_out=True
                )
                result["cause"] = error
            except (HTTPException, OSError) as error:
                result["error"] = ChatGptTransportError(
                    "chatgpt_network_error", retryable=True
                )
                result["cause"] = error
            finally:
                try:
                    if response is not None and hasattr(response, "close"):
                        response.close()
                    connection.close()
                finally:
                    completed.set()

        worker = threading.Thread(target=send_blocking, daemon=True)
        worker.start()
        deadline = time.monotonic() + timeout_seconds
        while not completed.wait(0.01):
            if cancel_event.is_set():
                interrupt()
                completed.wait(0.25)
                raise ChatGptTransportError(
                    "chatgpt_cancelled", retryable=False, cancelled=True
                )
            if time.monotonic() >= deadline:
                interrupt()
                completed.wait(0.25)
                raise ChatGptTransportError(
                    "chatgpt_timeout", retryable=True, timed_out=True
                )
        if cancel_event.is_set():
            raise ChatGptTransportError(
                "chatgpt_cancelled", retryable=False, cancelled=True
            )
        error = result.get("error")
        if isinstance(error, ChatGptTransportError):
            raise error
        response = result.get("response")
        if not isinstance(response, ChatGptHttpResponse):
            raise ChatGptTransportError("chatgpt_network_error", retryable=True)
        return response


# Compatibility name retained for callers from the feature's first draft.
UrlLibChatGptTransport = HttpsChatGptTransport


@dataclass(frozen=True, slots=True)
class ChatGptUsage:
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    token_source: str
    cost_usd: Decimal
    cost_source: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cache_read_tokens": self.cache_read_tokens,
            "total_tokens": self.input_tokens + self.output_tokens,
            "token_source": self.token_source,
            "cost_usd": _canonical_decimal(self.cost_usd),
            "cost_source": self.cost_source,
        }


@dataclass(frozen=True, slots=True)
class ChatGptExecutionResult:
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
    usage: ChatGptUsage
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
            "provider": CHATGPT_PROVIDER,
            "adapter": CHATGPT_ADAPTER,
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
class _RequestOutcome:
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
    usage: ChatGptUsage | None = None


class ChatGptExecutionBoundary:
    """Authorize, call, sanitize, retry, and audit one Responses request."""

    def __init__(
        self,
        *,
        policy: AutomaticPolicy,
        providers: ProviderRegistry,
        config: ChatGptConfig,
        audit_ledger: ExecutionAuditLedger,
        transport: ChatGptTransport | None = None,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        endpoint = _validated_endpoint(config.endpoint)
        endpoint_host = urlparse(endpoint).hostname
        if endpoint_host not in config.allowed_hosts:
            raise ChatGptExecutionError(
                "untrusted_endpoint", "ChatGPT endpoint host is not explicitly allowed"
            )
        if not MODEL_PATTERN.fullmatch(config.model):
            raise ChatGptExecutionError(
                "invalid_chatgpt_config", "ChatGPT model identifier is unsafe"
            )
        if not ENVIRONMENT_NAME_PATTERN.fullmatch(config.credential_env):
            raise ChatGptExecutionError(
                "invalid_chatgpt_config", "ChatGPT credential variable is unsafe"
            )
        self.policy = policy
        self.providers = providers
        self.config = config
        self.audit_ledger = audit_ledger
        self.transport = transport or UrlLibChatGptTransport()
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
        allow_remote: bool = True,
        cancel_event: threading.Event | None = None,
        environment: Mapping[str, str] | None = None,
    ) -> ChatGptExecutionResult:
        normalized_capabilities = tuple(sorted(set(capabilities)))
        if not allow_remote:
            raise ChatGptExecutionError(
                "remote_forbidden", "ChatGPT requires remote execution"
            )
        if "private-context" in normalized_capabilities:
            raise ChatGptExecutionError(
                "private_context_forbidden",
                "private-context tasks cannot cross the ChatGPT boundary",
            )
        prompt_bytes = request.prompt.encode("utf-8")
        if len(prompt_bytes) > self.config.limits.max_input_bytes:
            raise ChatGptExecutionError(
                "input_limit_exceeded", "ChatGPT input exceeds the configured limit"
            )
        cancel = cancel_event or threading.Event()
        requirements = ExecutionRequirements(
            capabilities=normalized_capabilities,
            allow_remote=True,
            provider=CHATGPT_PROVIDER,
        )
        plan, approved, approval_reference = self._authorize(
            task,
            usage,
            request,
            requirements,
            approval_authority,
            approval_record,
        )
        credential = _load_credential(
            self.config.credential_env,
            os.environ if environment is None else environment,
        )
        body = json.dumps(
            {
                "model": self.config.model,
                "input": request.prompt,
                "max_output_tokens": self.config.limits.max_output_tokens,
                "store": False,
            },
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        if len(body) > self.config.limits.max_input_bytes:
            raise ChatGptExecutionError(
                "input_limit_exceeded", "ChatGPT request exceeds the configured limit"
            )
        self.config.workdir.mkdir(parents=True, exist_ok=True)
        approval_status = "approved" if approved else "not-required"
        start_record = self.audit_ledger.append(
            AuditEvent(
                task_id=request.task_id,
                task_sha256=request.prompt_sha256,
                policy_version=str(self.policy.config["workspace"]["policy_version"]),
                provider=CHATGPT_PROVIDER,
                mode=plan.decision.mode,
                status="prepared",
                approval_status=approval_status,
                approval_reference=approval_reference,
                usage=AuditUsage(),
                reason_codes=("chatgpt_execution_started",),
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
            credential=credential,
            body=body,
            cancel_event=cancel,
        )
        actual_usage = outcome.usage or _estimated_usage(usage)
        output_hash = sha256(outcome.response_bytes).hexdigest()
        usage_reason = (
            "provider_usage_reported"
            if actual_usage.token_source == "provider-reported"
            else "usage_estimated"
        )
        cost_reason = (
            "provider_cost_reported"
            if actual_usage.cost_source == "provider-reported"
            else "cost_estimated"
        )
        reasons = [outcome.reason_code, usage_reason, cost_reason]
        if outcome.attempts > 1:
            reasons.append("retries_performed")
        exit_code = 0 if outcome.status == "succeeded" else outcome.http_status
        result_record = self.audit_ledger.append(
            AuditEvent(
                task_id=request.task_id,
                task_sha256=request.prompt_sha256,
                policy_version=str(self.policy.config["workspace"]["policy_version"]),
                provider=CHATGPT_PROVIDER,
                mode=plan.decision.mode,
                status=outcome.status,
                approval_status=approval_status,
                approval_reference=approval_reference,
                usage=AuditUsage(
                    input_tokens=actual_usage.input_tokens,
                    output_tokens=actual_usage.output_tokens,
                    cache_read_tokens=actual_usage.cache_read_tokens,
                    cost_usd=actual_usage.cost_usd,
                    rounds=max(1, outcome.attempts),
                    agents=1,
                ),
                reason_codes=tuple(reasons),
                execution=AuditExecution(
                    duration_ms=outcome.duration_ms,
                    exit_code=exit_code,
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
        return ChatGptExecutionResult(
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
        credential: str,
        body: bytes,
        cancel_event: threading.Event,
    ) -> _RequestOutcome:
        started = self.monotonic()
        deadline = started + (self.config.limits.total_timeout_ms / 1000)
        attempts = 0
        last_status: int | None = None
        while attempts <= self.config.limits.max_retries:
            if cancel_event.is_set():
                return self._terminal(
                    "cancelled", "chatgpt_cancelled", attempts, started, cancelled=True
                )
            remaining = deadline - self.monotonic()
            if remaining <= 0:
                return self._terminal(
                    "timed-out", "chatgpt_timeout", attempts, started, timed_out=True
                )
            try:
                # Repeat branch, policy, adapter, and HMAC checks immediately before
                # every network attempt.  No simple CLI boolean reaches this method.
                self._authorize(
                    task,
                    estimated_usage,
                    request,
                    requirements,
                    approval_authority,
                    approval_record,
                )
            except ChatGptExecutionError:
                return self._terminal(
                    "blocked", "chatgpt_reauthorization_failed", attempts, started
                )
            remaining = deadline - self.monotonic()
            if remaining <= 0:
                return self._terminal(
                    "timed-out", "chatgpt_timeout", attempts, started, timed_out=True
                )
            attempts += 1
            http_request = ChatGptHttpRequest(
                url=self.config.endpoint,
                headers={
                    "Authorization": f"Bearer {credential}",
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                    "User-Agent": "ia-personal/1.0",
                    "X-Client-Request-Id": f"{request.task_id}-{attempts}",
                },
                body=body,
            )
            try:
                response = self.transport.send(
                    http_request,
                    timeout_seconds=min(
                        self.config.limits.request_timeout_ms / 1000, remaining
                    ),
                    max_response_bytes=self.config.limits.max_output_bytes,
                    cancel_event=cancel_event,
                )
            except ChatGptTransportError as error:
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
                        "chatgpt_retry_exhausted" if error.retryable else error.code,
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
                except ChatGptExecutionError as error:
                    return self._terminal(
                        "failed",
                        error.code,
                        attempts,
                        started,
                        http_status=response.status,
                        response_bytes=response.body,
                    )
                return _RequestOutcome(
                    status="succeeded",
                    reason_code="chatgpt_execution_succeeded",
                    http_status=response.status,
                    attempts=attempts,
                    duration_ms=_duration_ms(started, self.monotonic()),
                    response_bytes=response.body,
                    response_text=response_text,
                    usage=actual_usage,
                )
            retryable = _retryable_response(response.status, response.body)
            if retryable and attempts <= self.config.limits.max_retries:
                retry_after = _retry_after_seconds(response.headers)
                if retry_after is not None:
                    if retry_after * 1000 > self.config.limits.max_backoff_ms:
                        return self._terminal(
                            "failed",
                            "chatgpt_retry_delay_exceeded",
                            attempts,
                            started,
                            http_status=response.status,
                            response_bytes=response.body,
                        )
                    if not self._wait(retry_after, deadline, cancel_event):
                        return self._interrupted(attempts, started, cancel_event)
                elif not self._backoff(attempts, deadline, cancel_event):
                    return self._interrupted(attempts, started, cancel_event)
                continue
            reason = _http_reason(response.status, retryable)
            return self._terminal(
                "failed",
                reason,
                attempts,
                started,
                http_status=response.status,
                response_bytes=response.body,
            )
        return self._terminal(
            "failed",
            "chatgpt_retry_exhausted",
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
        self._validate_chatgpt_plan(initial)
        approved = False
        approval_reference = None
        if initial.decision.approval_required or approval_record is not None:
            if approval_authority is None or approval_record is None:
                raise ChatGptExecutionError(
                    "approval_required",
                    "a signed approval record is required for ChatGPT execution",
                )
            verification = approval_authority.verify(
                approval_record, self._approval_scope(initial, task, usage, request)
            )
            if not verification.valid:
                raise ChatGptExecutionError(
                    "approval_invalid",
                    "ChatGPT approval is invalid: " + ", ".join(verification.reasons),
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
        self._validate_chatgpt_plan(final)
        invocation = DryRunExecutionBoundary().prepare(final, request)
        if invocation.adapter != CHATGPT_ADAPTER or not invocation.remote:
            raise ChatGptExecutionError(
                "adapter_mismatch", "plan did not cross the ChatGPT adapter"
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
            raise ChatGptExecutionError(
                "no_chatgpt_provider", "ChatGPT plan has no provider"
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
            raise ChatGptExecutionError(
                "main_forbidden", "ChatGPT execution is forbidden on main"
            )
        if active != expected_branch:
            raise ChatGptExecutionError(
                "branch_mismatch", "task branch does not match the active branch"
            )

    @staticmethod
    def _validate_chatgpt_plan(plan: ExecutionPlan) -> None:
        if plan.hard_stop:
            raise ChatGptExecutionError(
                "plan_hard_stop", "ChatGPT execution plan contains a hard stop"
            )
        provider = plan.primary_provider
        if (
            provider is None
            or provider.name != CHATGPT_PROVIDER
            or provider.adapter != CHATGPT_ADAPTER
        ):
            raise ChatGptExecutionError(
                "no_chatgpt_provider", "plan did not select the ChatGPT provider"
            )
        if not plan.allow_remote or not provider.remote or not provider.requires_network:
            raise ChatGptExecutionError(
                "remote_required", "ChatGPT provider must be explicitly remote"
            )

    def _backoff(
        self, attempt: int, deadline: float, cancel_event: threading.Event
    ) -> bool:
        delay_ms = min(
            self.config.limits.initial_backoff_ms * (2 ** max(0, attempt - 1)),
            self.config.limits.max_backoff_ms,
        )
        return self._wait(delay_ms / 1000, deadline, cancel_event)

    def _wait(
        self, delay_seconds: float, deadline: float, cancel_event: threading.Event
    ) -> bool:
        remaining = deadline - self.monotonic()
        if remaining <= 0 or delay_seconds > remaining:
            return False
        return not cancel_event.wait(delay_seconds)

    def _interrupted(
        self, attempts: int, started: float, cancel_event: threading.Event
    ) -> _RequestOutcome:
        if cancel_event.is_set():
            return self._terminal(
                "cancelled", "chatgpt_cancelled", attempts, started, cancelled=True
            )
        return self._terminal(
            "timed-out", "chatgpt_timeout", attempts, started, timed_out=True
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
    ) -> _RequestOutcome:
        return _RequestOutcome(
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


def _validated_endpoint(value: str) -> str:
    parsed = urlparse(value)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or parsed.path.rstrip("/") != "/v1/responses"
    ):
        raise ChatGptExecutionError(
            "invalid_chatgpt_config",
            "ChatGPT endpoint must be an HTTPS /v1/responses URL",
        )
    return value.rstrip("/")


def _load_credential(name: str, environment: Mapping[str, str]) -> str:
    value = environment.get(name)
    if value is None or not value.strip():
        raise ChatGptExecutionError(
            "credential_missing", "ChatGPT API credential is not configured"
        )
    if len(value) > 4_096 or any(ord(character) < 33 for character in value):
        raise ChatGptExecutionError(
            "credential_invalid", "ChatGPT API credential is invalid"
        )
    return value


def _read_bounded(stream: Any, limit: int) -> bytes:
    body = stream.read(limit + 1)
    if len(body) > limit:
        raise ChatGptTransportError(
            "output_limit_exceeded", retryable=False, output_limited=True
        )
    return body


def _safe_response_headers(headers: Any) -> dict[str, str]:
    result: dict[str, str] = {}
    if headers is None:
        return result
    for name in ("Retry-After",):
        value = headers.get(name)
        if isinstance(value, str) and len(value) <= 64:
            result[name.lower()] = value
    return result


def _response_payload(body: bytes) -> dict[str, Any]:
    try:
        value = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ChatGptExecutionError(
            "invalid_provider_response", "ChatGPT returned an invalid response"
        ) from error
    if not isinstance(value, dict):
        raise ChatGptExecutionError(
            "invalid_provider_response", "ChatGPT returned an invalid response"
        )
    return value


def _extract_response_text(payload: Mapping[str, Any]) -> str:
    direct = payload.get("output_text")
    if isinstance(direct, str):
        return direct
    pieces: list[str] = []
    output = payload.get("output")
    if isinstance(output, list):
        for item in output:
            if not isinstance(item, dict) or not isinstance(item.get("content"), list):
                continue
            for content in item["content"]:
                if (
                    isinstance(content, dict)
                    and content.get("type") == "output_text"
                    and isinstance(content.get("text"), str)
                ):
                    pieces.append(content["text"])
    if not pieces:
        raise ChatGptExecutionError(
            "missing_provider_output", "ChatGPT response contains no text output"
        )
    return "".join(pieces)


def _extract_usage(
    payload: Mapping[str, Any], estimated: BudgetUsage
) -> ChatGptUsage:
    raw_usage = payload.get("usage")
    if isinstance(raw_usage, dict):
        input_tokens = raw_usage.get("input_tokens")
        output_tokens = raw_usage.get("output_tokens")
        details = raw_usage.get("input_tokens_details")
        cached = details.get("cached_tokens", 0) if isinstance(details, dict) else 0
        if all(type(value) is int and value >= 0 for value in (input_tokens, output_tokens, cached)):
            cost, cost_source = _reported_cost(payload, raw_usage, estimated)
            return ChatGptUsage(
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cache_read_tokens=cached,
                token_source="provider-reported",
                cost_usd=cost,
                cost_source=cost_source,
            )
    return _estimated_usage(estimated)


def _reported_cost(
    payload: Mapping[str, Any], raw_usage: Mapping[str, Any], estimated: BudgetUsage
) -> tuple[Decimal, str]:
    candidate = raw_usage.get("cost_usd", payload.get("cost_usd"))
    try:
        cost = Decimal(str(candidate))
    except (InvalidOperation, TypeError, ValueError):
        return Decimal(str(estimated.estimated_cost_usd)), "estimated"
    if not cost.is_finite() or cost < 0:
        return Decimal(str(estimated.estimated_cost_usd)), "estimated"
    return cost, "provider-reported"


def _estimated_usage(usage: BudgetUsage) -> ChatGptUsage:
    return ChatGptUsage(
        input_tokens=usage.estimated_input_tokens,
        output_tokens=usage.estimated_output_tokens,
        cache_read_tokens=0,
        token_source="estimated",
        cost_usd=Decimal(str(usage.estimated_cost_usd)),
        cost_source="estimated",
    )


def _retryable_response(status: int, body: bytes) -> bool:
    if status not in RETRYABLE_HTTP_STATUSES:
        return False
    if status != 429:
        return True
    try:
        payload = json.loads(body.decode("utf-8"))
        error = payload.get("error") if isinstance(payload, dict) else None
        code = error.get("code") if isinstance(error, dict) else None
    except (UnicodeDecodeError, json.JSONDecodeError):
        code = None
    return code not in NON_RETRYABLE_LIMIT_CODES


def _http_reason(status: int, was_retryable: bool) -> str:
    if was_retryable:
        return "chatgpt_retry_exhausted"
    if status == 401:
        return "credential_rejected"
    if status in {400, 404, 422}:
        return "request_rejected"
    if status == 403:
        return "permission_denied"
    if status == 429:
        return "provider_limit_reached"
    return "provider_request_failed"


def _retry_after_seconds(headers: Mapping[str, str]) -> float | None:
    value = headers.get("retry-after")
    if value is None:
        return None
    try:
        result = float(value)
    except ValueError:
        try:
            parsed = parsedate_to_datetime(value)
        except (TypeError, ValueError, OverflowError):
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        result = (parsed - datetime.now(timezone.utc)).total_seconds()
    return result if 0 <= result else None


def _duration_ms(started: float, finished: float) -> int:
    return max(0, int((finished - started) * 1000))


def _canonical_decimal(value: Decimal) -> str:
    normalized = value.normalize()
    if normalized == normalized.to_integral():
        return str(normalized.quantize(Decimal("1")))
    return format(normalized, "f")
