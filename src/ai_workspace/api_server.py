"""Dependency-free API contract with an optional deferred FastAPI adapter."""

from __future__ import annotations

import base64
import binascii
from collections import defaultdict, deque
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
import hmac
import json
import os
from pathlib import Path
import re
import time
import tomllib
from typing import Any, Callable, Mapping

from .approval_records import (
    ApprovalAuthority,
    ApprovalRecord,
    ApprovalRecordError,
    ApprovalScope,
)
from .context_summaries import ContextSummaryError, sanitize_text
from .doctor import run_doctor
from .execution_audit import (
    AuditEvent,
    AuditLedgerError,
    AuditUsage,
    ExecutionAuditLedger,
)
from .local_memory import LocalMemory, LocalMemoryError
from .network_guard import BindDecision, TunnelVerifier, resolve_bind_host
from .remote_approvals import NonceRegistry, NonceRegistryError
from .voice_pipeline import VoicePipeline, VoiceValidationError


WORKSPACE_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
RESUME_PATH_PATTERN = re.compile(r"^/v1/workspaces/([^/]+)/resume$")
BRIEF_PATH_PATTERN = re.compile(r"^/v1/workspaces/([^/]+)/brief$")
SEARCH_PATH_PATTERN = re.compile(r"^/v1/workspaces/([^/]+)/search$")
NONCE_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{15,127}$")
DEFAULT_TOKEN_HEADER = "x-ai-workspace-token"
VOICE_WRITE_TERMS = frozenset(
    {
        "create",
        "delete",
        "deploy",
        "destroy",
        "drop",
        "execute",
        "merge",
        "modify",
        "push",
        "remove",
        "run",
        "update",
        "write",
    }
)
VOICE_READ_INTENTS = frozenset({"brief", "doctor", "health", "resume"})


class ApiConfigurationError(ValueError):
    """Raised when the API configuration cannot be trusted."""


class ApiDependencyError(RuntimeError):
    """Raised when the optional API extra is unavailable."""


@dataclass(frozen=True, slots=True)
class ApiServerConfig:
    host: str
    port: int
    allow_private_tunnel: bool
    wireguard_interface: str | None
    enable_docs: bool
    token_env: str
    token_file: Path
    rate_limit_requests: int
    rate_limit_window_seconds: int
    max_remote_approval_ttl_seconds: int = 300
    max_search_limit: int = 20
    max_query_length: int = 200

    @classmethod
    def from_file(
        cls, path: str | Path, *, workspace_root: str | Path
    ) -> "ApiServerConfig":
        try:
            with Path(path).open("rb") as stream:
                payload = tomllib.load(stream)
            server = payload["server"]
            rate = payload["rate_limit"]
            limits = payload.get("limits", {})
            interface = server.get("wireguard_interface", "")
            token_path = Path(server["token_file"])
            if not token_path.is_absolute():
                token_path = Path(workspace_root) / token_path
            config = cls(
                host=server["host"],
                port=server["port"],
                allow_private_tunnel=server["allow_private_tunnel"],
                wireguard_interface=interface or None,
                enable_docs=server["enable_docs"],
                token_env=server["token_env"],
                token_file=token_path,
                rate_limit_requests=rate["requests"],
                rate_limit_window_seconds=rate["window_seconds"],
                max_remote_approval_ttl_seconds=limits.get(
                    "max_remote_approval_ttl_seconds", 300
                ),
                max_search_limit=limits.get("max_search_limit", 20),
                max_query_length=limits.get("max_query_length", 200),
            )
        except (OSError, KeyError, TypeError, tomllib.TOMLDecodeError) as error:
            raise ApiConfigurationError("invalid API server configuration") from error
        config._validate()
        return config

    def _validate(self) -> None:
        if not isinstance(self.host, str) or not self.host:
            raise ApiConfigurationError("host must be a non-empty IP address")
        if type(self.port) is not int or not 1 <= self.port <= 65535:
            raise ApiConfigurationError("port must be between 1 and 65535")
        for name in ("allow_private_tunnel", "enable_docs"):
            if type(getattr(self, name)) is not bool:
                raise ApiConfigurationError(f"{name} must be a boolean")
        if self.wireguard_interface is not None and not isinstance(
            self.wireguard_interface, str
        ):
            raise ApiConfigurationError("wireguard_interface must be a string")
        if not re.fullmatch(r"[A-Z][A-Z0-9_]{0,63}", self.token_env):
            raise ApiConfigurationError("token_env must be a safe environment name")
        if type(self.rate_limit_requests) is not int or not (
            1 <= self.rate_limit_requests <= 10_000
        ):
            raise ApiConfigurationError("rate limit requests must be between 1 and 10000")
        if type(self.rate_limit_window_seconds) is not int or not (
            1 <= self.rate_limit_window_seconds <= 3600
        ):
            raise ApiConfigurationError("rate limit window must be between 1 and 3600")
        if type(self.max_remote_approval_ttl_seconds) is not int or not (
            1 <= self.max_remote_approval_ttl_seconds <= 300
        ):
            raise ApiConfigurationError(
                "remote approval TTL limit must be between 1 and 300 seconds"
            )
        if type(self.max_search_limit) is not int or not (
            1 <= self.max_search_limit <= 100
        ):
            raise ApiConfigurationError("search limit must be between 1 and 100")
        if type(self.max_query_length) is not int or not (
            1 <= self.max_query_length <= 500
        ):
            raise ApiConfigurationError("query length must be between 1 and 500")

    def sanitized(self, decision: BindDecision, *, token_configured: bool) -> dict[str, Any]:
        return {
            "bind": decision.to_dict(),
            "port": self.port,
            "docs_enabled": self.enable_docs,
            "authentication": {
                "required": True,
                "configured": token_configured,
            },
            "rate_limit": {
                "requests": self.rate_limit_requests,
                "window_seconds": self.rate_limit_window_seconds,
            },
            "limits": {
                "max_remote_approval_ttl_seconds": self.max_remote_approval_ttl_seconds,
                "max_search_limit": self.max_search_limit,
                "max_query_length": self.max_query_length,
            },
        }


@dataclass(frozen=True, slots=True)
class ApiResponse:
    status: int
    body: Mapping[str, Any]


class SlidingWindowRateLimiter:
    def __init__(
        self,
        requests: int,
        window_seconds: int,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.requests = requests
        self.window_seconds = window_seconds
        self.clock = clock
        self._requests: dict[str, deque[float]] = defaultdict(deque)

    def allow(self, client_id: str) -> bool:
        now = self.clock()
        history = self._requests[client_id]
        cutoff = now - self.window_seconds
        while history and history[0] <= cutoff:
            history.popleft()
        if len(history) >= self.requests:
            return False
        history.append(now)
        return True


class ApiAuditLog:
    """Write bounded event codes to the existing v2 hash-chain ledger."""

    def __init__(self, ledger: ExecutionAuditLedger | None) -> None:
        self.ledger = ledger

    def log(self, event: str, *, status: str, reason: str) -> bool:
        if self.ledger is None:
            return False
        event_id = event if event.startswith("api_") else f"api-{event}"
        try:
            self.ledger.append(
                AuditEvent(
                    task_id=event_id,
                    task_sha256=sha256(f"{event}:{reason}".encode("utf-8")).hexdigest(),
                    policy_version="api-1.0",
                    provider="api-server",
                    mode="quality",
                    status=status,
                    approval_status="not-required",
                    usage=AuditUsage(),
                    reason_codes=(reason,),
                )
            )
        except (AuditLedgerError, OSError):
            return False
        return True


class ServerControl:
    """In-memory kill switch; no write endpoint is exposed."""

    def __init__(self, audit: ApiAuditLog) -> None:
        self._active = False
        self._audit = audit

    @property
    def kill_switch(self) -> bool:
        return self._active

    def set_kill_switch(self, active: bool) -> None:
        if type(active) is not bool:
            raise TypeError("kill switch state must be boolean")
        changed = active != self._active
        self._active = active
        if changed and active:
            self._audit.log(
                "kill-switch", status="succeeded", reason="kill_switch_active"
            )


class ApiCore:
    """Pure-Python request validation and read-only endpoint dispatcher."""

    def __init__(
        self,
        *,
        token: str,
        bind_decision: BindDecision,
        memory_root: str | Path,
        doctor_handler: Callable[[], Mapping[str, Any]],
        rate_limit_requests: int,
        rate_limit_window_seconds: int,
        audit_ledger: ExecutionAuditLedger | None = None,
        clock: Callable[[], float] = time.monotonic,
        approval_authority: ApprovalAuthority | None = None,
        nonce_registry_path: str | Path | None = None,
        approval_clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
        max_remote_approval_ttl_seconds: int = 300,
        max_search_limit: int = 20,
        max_query_length: int = 200,
        voice_pipeline: VoicePipeline | None = None,
    ) -> None:
        if not isinstance(token, str) or len(token) < 16:
            raise ApiConfigurationError("device token must contain at least 16 characters")
        self._token = token
        self.bind_decision = bind_decision
        self.memory_root = Path(memory_root)
        self.doctor_handler = doctor_handler
        self.approval_authority = approval_authority
        self.approval_clock = approval_clock
        self.max_remote_approval_ttl_seconds = max_remote_approval_ttl_seconds
        self.max_search_limit = max_search_limit
        self.max_query_length = max_query_length
        self.voice_pipeline = voice_pipeline
        self.nonce_registry = NonceRegistry(
            nonce_registry_path or self.memory_root / "remote-approval-nonces.sqlite3"
        )
        self.audit = ApiAuditLog(audit_ledger)
        self.control = ServerControl(self.audit)
        self.rate_limiter = SlidingWindowRateLimiter(
            rate_limit_requests,
            rate_limit_window_seconds,
            clock=clock,
        )
        self.audit.log("start", status="succeeded", reason="server_start")
        if bind_decision.degraded:
            self.audit.log(
                "failsafe", status="blocked", reason=bind_decision.reason
            )

    def handle(
        self,
        method: str,
        path: str,
        *,
        headers: Mapping[str, str] | None = None,
        client_id: str = "local",
        query_params: Mapping[str, object] | None = None,
        body: object = None,
    ) -> ApiResponse:
        normalized_headers = {
            str(key).lower(): str(value) for key, value in (headers or {}).items()
        }
        if not self.rate_limiter.allow(client_id):
            self.audit.log("rate-limit", status="blocked", reason="rate_limit")
            return ApiResponse(429, {"error": "rate_limited"})
        supplied, present = _extract_token(normalized_headers)
        if not present:
            self.audit.log("auth", status="blocked", reason="auth_missing")
            return ApiResponse(401, {"error": "authentication_required"})
        if not hmac.compare_digest(supplied, self._token):
            self.audit.log("auth", status="blocked", reason="auth_invalid")
            return ApiResponse(403, {"error": "authentication_failed"})
        if self.control.kill_switch:
            return ApiResponse(
                503, {"error": "service_disabled", "kill_switch": True}
            )
        request_method = method.upper()
        if request_method == "POST" and path == "/v1/approvals/verify":
            return self._verify_remote_approval(body)
        if request_method == "POST" and path == "/v1/voice/transcribe":
            return self._voice_transcribe(body)
        if request_method == "POST" and path == "/v1/voice/synthesize":
            return self._voice_synthesize(body)
        if request_method == "POST" and path == "/v1/voice/command":
            return self._voice_command(body)
        if request_method != "GET":
            return ApiResponse(405, {"error": "method_not_allowed"})
        return self._dispatch_read(path, query_params=query_params)

    def _dispatch_read(
        self,
        path: str,
        *,
        query_params: Mapping[str, object] | None = None,
    ) -> ApiResponse:
        if path == "/health":
            return ApiResponse(
                200,
                {
                    "status": "ok",
                    "mode": self.bind_decision.mode,
                    "kill_switch": self.control.kill_switch,
                },
            )
        if path == "/v1/doctor":
            try:
                return ApiResponse(200, dict(self.doctor_handler()))
            except (OSError, ValueError, TypeError):
                return ApiResponse(503, {"error": "doctor_unavailable"})
        match = RESUME_PATH_PATTERN.fullmatch(path)
        if match:
            workspace = match.group(1)
            if not WORKSPACE_PATTERN.fullmatch(workspace):
                return ApiResponse(400, {"error": "invalid_workspace"})
            try:
                payload = LocalMemory(self.memory_root, workspace).resume()
            except (LocalMemoryError, OSError):
                return ApiResponse(503, {"error": "memory_unavailable"})
            return ApiResponse(200, payload)
        match = BRIEF_PATH_PATTERN.fullmatch(path)
        if match:
            workspace = match.group(1)
            if not WORKSPACE_PATTERN.fullmatch(workspace):
                return ApiResponse(400, {"error": "invalid_workspace"})
            try:
                resumed = LocalMemory(self.memory_root, workspace).resume()
                latest = resumed["latest_summary"]
                brief = {
                    "workspace": workspace,
                    "task_id": latest["task_id"] if latest else None,
                    "objective": latest["objective"] if latest else None,
                    "decisions": latest["decisions"] if latest else [],
                    "pending_items": latest["pending_items"] if latest else [],
                    "open_risks": latest["open_risks"] if latest else [],
                    "indexed_file_count": len(resumed["indexed_files"]),
                }
            except (LocalMemoryError, OSError, KeyError, TypeError):
                return ApiResponse(503, {"error": "memory_unavailable"})
            self.audit.log(
                "api_brief_read", status="succeeded", reason="api_brief_read"
            )
            return ApiResponse(200, brief)
        match = SEARCH_PATH_PATTERN.fullmatch(path)
        if match:
            workspace = match.group(1)
            if not WORKSPACE_PATTERN.fullmatch(workspace):
                return ApiResponse(400, {"error": "invalid_workspace"})
            params = query_params or {}
            query = params.get("q")
            if (
                not isinstance(query, str)
                or not query.strip()
                or len(query) > self.max_query_length
            ):
                return ApiResponse(400, {"error": "invalid_query"})
            try:
                if sanitize_text(query) != query:
                    return ApiResponse(400, {"error": "sensitive_query"})
            except ContextSummaryError:
                return ApiResponse(400, {"error": "sensitive_query"})
            limit = _parse_search_limit(params.get("limit", 10))
            if limit is None or limit > self.max_search_limit:
                return ApiResponse(400, {"error": "invalid_limit"})
            try:
                matches = LocalMemory(self.memory_root, workspace).search(
                    query, limit=limit
                )
            except LocalMemoryError:
                return ApiResponse(400, {"error": "invalid_query"})
            self.audit.log(
                "api_memory_search", status="succeeded", reason="api_memory_search"
            )
            return ApiResponse(
                200,
                {"workspace": workspace, "count": len(matches), "matches": matches},
            )
        return ApiResponse(404, {"error": "not_found"})

    def _voice_transcribe(self, body: object) -> ApiResponse:
        parsed = self._parse_voice_audio_request(
            body, allowed_fields={"audio_b64", "duration_ms", "push_to_talk_active"}
        )
        if isinstance(parsed, ApiResponse):
            return parsed
        audio, duration_ms = parsed
        try:
            result = self._require_voice_pipeline().transcribe_bytes(
                audio,
                duration_ms=duration_ms,
                push_to_talk_active=True,
            )
        except VoiceValidationError:
            return self._voice_rejected("invalid_voice_input")
        except (OSError, RuntimeError, TypeError, ValueError):
            return self._voice_rejected("voice_unavailable", status=503)
        self.audit.log(
            "api_voice_transcribed",
            status="succeeded",
            reason="api_voice_transcribed",
        )
        return ApiResponse(200, _sanitized_stt_metadata(result))

    def _voice_synthesize(self, body: object) -> ApiResponse:
        if not isinstance(body, Mapping) or set(body) != {"text"}:
            return self._voice_rejected("invalid_voice_request")
        text = body["text"]
        try:
            result = self._require_voice_pipeline().synthesize_text(text)
        except VoiceValidationError:
            return self._voice_rejected("invalid_synthesis_text")
        except (OSError, RuntimeError, TypeError, ValueError):
            return self._voice_rejected("voice_unavailable", status=503)
        self.audit.log(
            "api_voice_synthesized",
            status="succeeded",
            reason="api_voice_synthesized",
        )
        return ApiResponse(
            200,
            {
                "audio_b64": base64.b64encode(result.audio).decode("ascii"),
                **_sanitized_tts_metadata(result),
            },
        )

    def _voice_command(self, body: object) -> ApiResponse:
        parsed = self._parse_voice_audio_request(
            body,
            allowed_fields={
                "audio_b64",
                "duration_ms",
                "push_to_talk_active",
                "workspace",
            },
        )
        if isinstance(parsed, ApiResponse):
            return parsed
        audio, duration_ms = parsed
        workspace_value = body.get("workspace") if isinstance(body, Mapping) else None
        if workspace_value is not None and (
            not isinstance(workspace_value, str)
            or not WORKSPACE_PATTERN.fullmatch(workspace_value)
        ):
            return self._voice_rejected("invalid_workspace")
        try:
            pipeline = self._require_voice_pipeline()
            stt_result = pipeline.transcribe_bytes(
                audio,
                duration_ms=duration_ms,
                push_to_talk_active=True,
            )
        except VoiceValidationError:
            return self._voice_rejected("invalid_voice_input")
        except (OSError, RuntimeError, TypeError, ValueError):
            return self._voice_rejected("voice_unavailable", status=503)
        self.audit.log(
            "api_voice_transcribed",
            status="succeeded",
            reason="api_voice_transcribed",
        )
        command = _parse_voice_intent(stt_result.transcript, workspace_value)
        if isinstance(command, ApiResponse):
            return self._voice_rejected(
                str(command.body["error"]), status=command.status
            )
        intent, workspace = command
        path = {
            "health": "/health",
            "doctor": "/v1/doctor",
            "brief": f"/v1/workspaces/{workspace}/brief",
            "resume": f"/v1/workspaces/{workspace}/resume",
        }[intent]
        read_response = self._dispatch_read(path)
        if read_response.status != 200:
            return self._voice_rejected(
                str(read_response.body.get("error", "command_unavailable")),
                status=read_response.status,
            )
        try:
            summary = _voice_response_summary(intent, read_response.body)
            tts_result = pipeline.synthesize_text(summary)
        except (ContextSummaryError, VoiceValidationError):
            return self._voice_rejected("unsafe_command_response", status=503)
        except (OSError, RuntimeError, TypeError, ValueError):
            return self._voice_rejected("voice_unavailable", status=503)
        self.audit.log(
            "api_voice_synthesized",
            status="succeeded",
            reason="api_voice_synthesized",
        )
        self.audit.log(
            "api_voice_command_completed",
            status="succeeded",
            reason="api_voice_command_completed",
        )
        return ApiResponse(
            200,
            {
                "intent": intent,
                "summary": summary,
                "response_audio_b64": base64.b64encode(tts_result.audio).decode(
                    "ascii"
                ),
                "input": _sanitized_stt_metadata(stt_result),
                "response": _sanitized_tts_metadata(tts_result),
                "status": "succeeded",
            },
        )

    def _parse_voice_audio_request(
        self, body: object, *, allowed_fields: set[str]
    ) -> tuple[bytes, int] | ApiResponse:
        if not isinstance(body, Mapping) or not {
            "audio_b64",
            "duration_ms",
            "push_to_talk_active",
        } <= set(body) or not set(body) <= allowed_fields:
            return self._voice_rejected("invalid_voice_request")
        push_to_talk = body["push_to_talk_active"]
        if type(push_to_talk) is not bool:
            return self._voice_rejected("invalid_push_to_talk")
        if not push_to_talk:
            return self._voice_rejected("push_to_talk_required", status=403)
        duration_ms = body["duration_ms"]
        if type(duration_ms) is not int or duration_ms <= 0:
            return self._voice_rejected("invalid_duration_ms")
        audio_b64 = body["audio_b64"]
        if not isinstance(audio_b64, str) or not audio_b64:
            return self._voice_rejected("invalid_audio_b64")
        try:
            audio = base64.b64decode(audio_b64, validate=True)
        except (binascii.Error, ValueError):
            return self._voice_rejected("invalid_audio_b64")
        if not audio:
            return self._voice_rejected("invalid_audio_b64")
        return audio, duration_ms

    def _require_voice_pipeline(self) -> VoicePipeline:
        if self.voice_pipeline is None:
            raise RuntimeError("voice pipeline is unavailable")
        return self.voice_pipeline

    def _voice_rejected(self, reason: str, *, status: int = 400) -> ApiResponse:
        self.audit.log(
            "api_voice_rejected",
            status="blocked",
            reason="api_voice_rejected",
        )
        return ApiResponse(status, {"error": reason})

    def _verify_remote_approval(self, body: object) -> ApiResponse:
        if not isinstance(body, Mapping) or set(body) != {
            "nonce",
            "record",
            "expected_scope",
        }:
            return ApiResponse(400, {"error": "invalid_approval_request"})
        nonce = body["nonce"]
        if not isinstance(nonce, str) or not NONCE_PATTERN.fullmatch(nonce):
            return ApiResponse(400, {"error": "invalid_nonce"})
        if _raw_remote_scope_forbidden(body["expected_scope"]) or (
            isinstance(body["record"], Mapping)
            and _raw_remote_scope_forbidden(body["record"].get("scope"))
        ):
            return self._approval_rejected("remote_scope_forbidden")
        try:
            record = ApprovalRecord.from_dict(body["record"])
            expected_scope = ApprovalScope.from_dict(body["expected_scope"])
        except ApprovalRecordError:
            return ApiResponse(400, {"error": "invalid_approval_request"})
        if (
            expected_scope.branch == "main"
            or expected_scope.destructive_action
            or record.scope.branch == "main"
            or record.scope.destructive_action
        ):
            return self._approval_rejected("remote_scope_forbidden")
        issued = _parse_approval_time(record.issued_at)
        expires = _parse_approval_time(record.expires_at)
        if (expires - issued).total_seconds() > self.max_remote_approval_ttl_seconds:
            return self._approval_rejected("remote_ttl_exceeded")
        if self.approval_authority is None:
            return self._approval_rejected("approval_authority_unavailable", status=503)
        now = self.approval_clock().astimezone(timezone.utc).replace(microsecond=0)
        verification = self.approval_authority.verify(
            record, expected_scope, now=now
        )
        if not verification.valid:
            reason = (
                verification.reasons[0]
                if verification.reasons
                else "approval_invalid"
            )
            return self._approval_rejected(reason)
        try:
            consumed = self.nonce_registry.consume(
                nonce, expires_at=expires, now=now
            )
        except NonceRegistryError:
            return self._approval_rejected("nonce_registry_unavailable", status=503)
        if not consumed:
            self.audit.log(
                "api_approval_replay_blocked",
                status="blocked",
                reason="api_approval_replay_blocked",
            )
            return ApiResponse(409, {"error": "nonce_replayed"})
        self.audit.log(
            "api_approval_verified",
            status="succeeded",
            reason="api_approval_verified",
        )
        return ApiResponse(
            200,
            {
                "valid": True,
                "approval_id": verification.approval_id,
                "expires_at": verification.expires_at,
            },
        )

    def _approval_rejected(self, reason: str, *, status: int = 403) -> ApiResponse:
        self.audit.log(
            "api_approval_rejected",
            status="blocked",
            reason="api_approval_rejected",
        )
        return ApiResponse(status, {"error": "approval_rejected", "reason": reason})


def evaluate_api_configuration(
    config: ApiServerConfig,
    *,
    environment: Mapping[str, str] | None = None,
    verifier: TunnelVerifier | None = None,
) -> tuple[BindDecision, bool]:
    decision = resolve_bind_host(
        config.host,
        allow_private_tunnel=config.allow_private_tunnel,
        wireguard_interface=config.wireguard_interface,
        verifier=verifier,
    )
    return decision, _token_is_configured(config, environment or os.environ)


def build_api_core(
    config: ApiServerConfig,
    *,
    workspace_root: str | Path,
    environment: Mapping[str, str] | None = None,
    verifier: TunnelVerifier | None = None,
    audit_ledger: ExecutionAuditLedger | None = None,
    approval_authority: ApprovalAuthority | None = None,
    voice_pipeline: VoicePipeline | None = None,
) -> ApiCore:
    root = Path(workspace_root)
    decision, _ = evaluate_api_configuration(
        config, environment=environment, verifier=verifier
    )
    token = _load_device_token(config, environment or os.environ)
    authority = approval_authority
    approval_key_path = root / ".ai-workspace" / "approval.key"
    if authority is None and approval_key_path.is_file():
        try:
            authority = ApprovalAuthority.from_key_file(approval_key_path)
        except ApprovalRecordError as error:
            raise ApiConfigurationError("approval authority is invalid") from error

    def doctor_handler() -> Mapping[str, Any]:
        report = run_doctor(
            workspace_root=root,
            policy_config=root / "config" / "automatic.toml",
            providers_config=root / "config" / "providers.toml",
            skills_root=root / ".agents" / "skills",
            local_llm_config=root / "config" / "local_llm.toml",
            gemini_config=root / "config" / "gemini_cli.toml",
            audit_ledger=(
                audit_ledger.path
                if audit_ledger is not None
                else root / ".ai-workspace" / "audit.jsonl"
            ),
            check_live=False,
            environment=environment or os.environ,
        )
        return report.to_dict()

    return ApiCore(
        token=token,
        bind_decision=decision,
        memory_root=root / ".ai-workspace",
        doctor_handler=doctor_handler,
        rate_limit_requests=config.rate_limit_requests,
        rate_limit_window_seconds=config.rate_limit_window_seconds,
        audit_ledger=audit_ledger,
        approval_authority=authority,
        nonce_registry_path=root
        / ".ai-workspace"
        / "remote-approval-nonces.sqlite3",
        max_remote_approval_ttl_seconds=config.max_remote_approval_ttl_seconds,
        max_search_limit=config.max_search_limit,
        max_query_length=config.max_query_length,
        voice_pipeline=voice_pipeline,
    )


def create_fastapi_app(core: ApiCore, *, enable_docs: bool = False) -> Any:
    """Build the optional web adapter without importing FastAPI at module import."""

    try:
        from fastapi import FastAPI, Request
        from fastapi.responses import JSONResponse
    except ImportError as error:
        raise ApiDependencyError(
            "api extra is required: install ia-personal[api]"
        ) from error

    app = FastAPI(
        debug=False,
        docs_url="/docs" if enable_docs else None,
        redoc_url="/redoc" if enable_docs else None,
        openapi_url="/openapi.json" if enable_docs else None,
    )

    disabled_docs_paths = (
        frozenset({"/docs", "/redoc", "/openapi.json"})
        if not enable_docs
        else frozenset()
    )

    async def dispatch(request: Any, api_path: str) -> Any:
        request_path = "/" + api_path
        if request_path in disabled_docs_paths:
            return JSONResponse({"detail": "Not Found"}, status_code=404)
        client_id = request.client.host if request.client is not None else "unknown"
        body: object = None
        if request.method == "POST":
            try:
                body = await request.json()
            except ValueError:
                return JSONResponse(
                    {"error": "invalid_request_body"}, status_code=400
                )
        response = core.handle(
            request.method,
            request_path,
            headers=dict(request.headers),
            client_id=client_id,
            query_params=dict(request.query_params),
            body=body,
        )
        return JSONResponse(dict(response.body), status_code=response.status)

    # ``Request`` is imported lazily, so postponed annotations cannot resolve it
    # from this module's globals.  Install the concrete runtime types before
    # FastAPI inspects the handler signature.
    dispatch.__annotations__ = {
        "request": Request,
        "api_path": str,
        "return": JSONResponse,
    }
    app.api_route(
        "/{api_path:path}",
        methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        include_in_schema=False,
    )(dispatch)

    return app


def run_uvicorn(app: Any, *, host: str, port: int) -> None:
    """Run Uvicorn with access logging disabled to protect authorization headers."""

    try:
        import uvicorn
    except ImportError as error:
        raise ApiDependencyError(
            "api extra is required: install ia-personal[api]"
        ) from error
    uvicorn.run(
        app,
        host=host,
        port=port,
        log_level="warning",
        access_log=False,
    )


def _extract_token(headers: Mapping[str, str]) -> tuple[str, bool]:
    authorization = headers.get("authorization", "")
    if authorization:
        scheme, separator, value = authorization.partition(" ")
        if separator and scheme.lower() == "bearer" and value:
            return value, True
        return "", True
    dedicated = headers.get(DEFAULT_TOKEN_HEADER)
    return (dedicated or "", dedicated is not None)


def _parse_search_limit(value: object) -> int | None:
    if type(value) is int:
        return value if value >= 1 else None
    if isinstance(value, str) and re.fullmatch(r"[1-9][0-9]*", value):
        return int(value)
    return None


def _parse_approval_time(value: str) -> datetime:
    return datetime.fromisoformat(value.removesuffix("Z") + "+00:00")


def _raw_remote_scope_forbidden(value: object) -> bool:
    return isinstance(value, Mapping) and (
        value.get("branch") == "main" or value.get("destructive_action") is True
    )


def _sanitized_stt_metadata(result: Any) -> dict[str, object]:
    return {
        "audio_sha256": result.audio_sha256,
        "transcript_sha256": result.transcript_sha256,
        "audio_bytes": result.audio_bytes,
        "duration_ms": result.duration_ms,
        "backend": result.backend,
        "status": result.status,
    }


def _sanitized_tts_metadata(result: Any) -> dict[str, object]:
    return {
        "text_sha256": result.text_sha256,
        "audio_sha256": result.audio_sha256,
        "audio_bytes": result.audio_bytes,
        "backend": result.backend,
        "status": result.status,
    }


def _parse_voice_intent(
    transcript: str, workspace: object
) -> tuple[str, str | None] | ApiResponse:
    words = re.findall(r"[a-z0-9._-]+", transcript.casefold())
    if not words:
        return ApiResponse(400, {"error": "unknown_voice_command"})
    if any(word in VOICE_WRITE_TERMS for word in words):
        return ApiResponse(403, {"error": "forbidden_voice_command"})
    intent = words[0]
    if intent not in VOICE_READ_INTENTS:
        return ApiResponse(400, {"error": "unknown_voice_command"})
    if intent in {"health", "doctor"}:
        if len(words) != 1 or workspace is not None:
            return ApiResponse(400, {"error": "invalid_voice_command"})
        return intent, None
    command_workspace = workspace if workspace is not None else (
        words[1] if len(words) == 2 else None
    )
    expected_words = 1 if workspace is not None else 2
    if (
        len(words) != expected_words
        or not isinstance(command_workspace, str)
        or not WORKSPACE_PATTERN.fullmatch(command_workspace)
    ):
        return ApiResponse(400, {"error": "invalid_voice_command"})
    return intent, command_workspace


def _voice_response_summary(intent: str, payload: Mapping[str, Any]) -> str:
    if intent == "health":
        raw = (
            f"Health {payload.get('status', 'unknown')}. "
            f"Mode {payload.get('mode', 'unknown')}."
        )
    elif intent == "doctor":
        raw = f"Doctor status {payload.get('overall_status', 'unknown')}."
    else:
        details = payload
        if intent == "resume" and isinstance(payload.get("latest_summary"), Mapping):
            details = payload["latest_summary"]
        objective = details.get("objective")
        if not isinstance(objective, str) or not objective.strip():
            objective = "No current objective"
        pending = details.get("pending_items", [])
        risks = details.get("open_risks", [])
        files = payload.get("indexed_file_count", len(payload.get("indexed_files", [])))
        raw = (
            f"{intent.title()} for {payload.get('workspace', 'workspace')}. "
            f"Objective: {objective}. Pending items: {len(pending)}. "
            f"Open risks: {len(risks)}. Indexed files: {files}."
        )
    return sanitize_text(raw)


def _token_is_configured(
    config: ApiServerConfig, environment: Mapping[str, str]
) -> bool:
    value = environment.get(config.token_env, "")
    if isinstance(value, str) and len(value.strip()) >= 16:
        return True
    try:
        return config.token_file.is_file() and len(
            config.token_file.read_text(encoding="utf-8").strip()
        ) >= 16
    except (OSError, UnicodeError):
        return False


def _load_device_token(
    config: ApiServerConfig, environment: Mapping[str, str]
) -> str:
    token = environment.get(config.token_env, "")
    if not isinstance(token, str) or not token.strip():
        try:
            token = config.token_file.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeError) as error:
            raise ApiConfigurationError("device token is not configured") from error
    token = token.strip()
    if len(token) < 16 or len(token) > 4096:
        raise ApiConfigurationError("device token has an invalid length")
    return token


def sanitized_json(payload: Mapping[str, Any]) -> str:
    return json.dumps(payload, indent=2, sort_keys=True)
