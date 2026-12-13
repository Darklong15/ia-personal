"""Dependency-free API contract with an optional deferred FastAPI adapter."""

from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import dataclass
from hashlib import sha256
import hmac
import json
import os
from pathlib import Path
import re
import time
import tomllib
from typing import Any, Callable, Mapping

from .doctor import run_doctor
from .execution_audit import (
    AuditEvent,
    AuditLedgerError,
    AuditUsage,
    ExecutionAuditLedger,
)
from .local_memory import LocalMemory, LocalMemoryError
from .network_guard import BindDecision, TunnelVerifier, resolve_bind_host


WORKSPACE_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
RESUME_PATH_PATTERN = re.compile(r"^/v1/workspaces/([^/]+)/resume$")
DEFAULT_TOKEN_HEADER = "x-ai-workspace-token"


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

    @classmethod
    def from_file(
        cls, path: str | Path, *, workspace_root: str | Path
    ) -> "ApiServerConfig":
        try:
            with Path(path).open("rb") as stream:
                payload = tomllib.load(stream)
            server = payload["server"]
            rate = payload["rate_limit"]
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
        event_id = f"api-{event}"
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
    ) -> None:
        if not isinstance(token, str) or len(token) < 16:
            raise ApiConfigurationError("device token must contain at least 16 characters")
        self._token = token
        self.bind_decision = bind_decision
        self.memory_root = Path(memory_root)
        self.doctor_handler = doctor_handler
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
        if method.upper() != "GET":
            return ApiResponse(405, {"error": "method_not_allowed"})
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
        return ApiResponse(404, {"error": "not_found"})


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
) -> ApiCore:
    root = Path(workspace_root)
    decision, _ = evaluate_api_configuration(
        config, environment=environment, verifier=verifier
    )
    token = _load_device_token(config, environment or os.environ)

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

    @app.api_route(
        "/{api_path:path}",
        methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        include_in_schema=False,
    )
    async def dispatch(request: Request, api_path: str) -> JSONResponse:
        client_id = request.client.host if request.client is not None else "unknown"
        response = core.handle(
            request.method,
            "/" + api_path,
            headers=dict(request.headers),
            client_id=client_id,
        )
        return JSONResponse(dict(response.body), status_code=response.status)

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
