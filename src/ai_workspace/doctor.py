"""Read-only diagnostics for the AI Workspace environment."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from fnmatch import fnmatchcase
from http.client import HTTPConnection, HTTPException
import os
from pathlib import Path
import socket
from typing import Any, Callable, Mapping

from .execution_audit import ExecutionAuditLedger
from .gemini_cli_execution import (
    GeminiCliConfig,
    GeminiCliExecutionError,
    _sanitized_environment as gemini_version_environment,
    resolve_gemini_cli,
    validate_gemini_cli_version,
)
from .local_execution import LocalExecutionError, current_git_branch
from .local_llm_execution import LocalLlmConfig, LocalLlmExecutionError
from .policy import AutomaticPolicy, PolicyConfigError
from .provider_registry import ProviderConfigError, ProviderRegistry
from .skill_registry import SkillRegistry


STATUS_VALUES = ("ok", "warn", "fail")
DEFAULT_ALLOWED_BRANCH_PATTERNS = (
    "develob",
    "feature/*",
    "fix/*",
    "chore/*",
    "docs/*",
    "test/*",
    "refactor/*",
    "release/*",
    "hotfix/*",
)
LOCAL_LLM_HEALTH_PATH = "/v1/models"
LOCAL_LLM_HEALTH_TIMEOUT_SECONDS = 2.0
REQUIRED_GEMINI_MINIMUM_VERSION = (0, 68, 0)


@dataclass(frozen=True, slots=True)
class DoctorCheck:
    """One sanitized diagnostic result."""

    name: str
    status: str
    detail: Mapping[str, Any]

    def __post_init__(self) -> None:
        if self.status not in STATUS_VALUES:
            raise ValueError("invalid doctor check status")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class DoctorReport:
    """Aggregate result for all read-only checks."""

    overall_status: str
    checks: tuple[DoctorCheck, ...]

    @property
    def exit_code(self) -> int:
        return 2 if self.overall_status == "fail" else 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "overall_status": self.overall_status,
            "checks": [check.to_dict() for check in self.checks],
        }


@dataclass(frozen=True, slots=True)
class LocalLlmProbeResult:
    available: bool
    http_status: int | None = None
    reason: str = "available"


def run_doctor(
    *,
    workspace_root: str | Path,
    policy_config: str | Path,
    providers_config: str | Path,
    skills_root: str | Path,
    local_llm_config: str | Path,
    gemini_config: str | Path,
    audit_ledger: str | Path,
    check_live: bool = False,
    gemini_executable: Path | None = None,
    environment: Mapping[str, str] | None = None,
    local_probe: Callable[[LocalLlmConfig], LocalLlmProbeResult] | None = None,
) -> DoctorReport:
    """Run deterministic checks without writing files or invoking inference."""

    root = Path(workspace_root).resolve()
    policy, policy_check = _check_policy(policy_config)
    allowed_patterns = DEFAULT_ALLOWED_BRANCH_PATTERNS
    if policy is not None:
        allowed_patterns = tuple(
            policy.config["workspace"]["allowed_branch_patterns"]
        )
    checks = [
        _check_git_branch(root, allowed_patterns),
        policy_check,
        _check_skills(skills_root),
        _check_providers(providers_config),
        _check_local_llm(
            local_llm_config,
            root,
            check_live=check_live,
            probe=local_probe or probe_local_llm,
        ),
        _check_gemini(
            gemini_config,
            root,
            check_live=check_live,
            executable=gemini_executable,
        ),
        _check_credentials(environment if environment is not None else os.environ),
        _check_audit_ledger(audit_ledger),
    ]
    overall = "fail" if any(check.status == "fail" for check in checks) else (
        "warn" if any(check.status == "warn" for check in checks) else "ok"
    )
    return DoctorReport(overall, tuple(checks))


def probe_local_llm(config: LocalLlmConfig) -> LocalLlmProbeResult:
    """Probe the configured loopback service without submitting a prompt."""

    if config.host != "127.0.0.1":
        return LocalLlmProbeResult(False, reason="live_probe_requires_ipv4_loopback")
    connection = HTTPConnection(
        "127.0.0.1", config.port, timeout=LOCAL_LLM_HEALTH_TIMEOUT_SECONDS
    )
    try:
        connection.request(
            "GET",
            LOCAL_LLM_HEALTH_PATH,
            headers={"Accept": "application/json", "Connection": "close"},
        )
        response = connection.getresponse()
        status = int(response.status)
        response.read(1)
    except (HTTPException, OSError, TimeoutError, socket.timeout):
        return LocalLlmProbeResult(False, reason="connection_failed")
    finally:
        connection.close()
    if 200 <= status < 300:
        return LocalLlmProbeResult(True, http_status=status)
    return LocalLlmProbeResult(False, http_status=status, reason="unexpected_status")


def _check_git_branch(
    workspace_root: Path, allowed_patterns: tuple[str, ...]
) -> DoctorCheck:
    try:
        branch = current_git_branch(workspace_root)
    except (LocalExecutionError, OSError, UnicodeError):
        return DoctorCheck(
            "git_branch", "warn", {"determined": False, "reason": "unavailable"}
        )
    if branch == "main":
        return DoctorCheck(
            "git_branch", "fail", {"determined": True, "branch": "main"}
        )
    if any(fnmatchcase(branch, pattern) for pattern in allowed_patterns):
        return DoctorCheck(
            "git_branch", "ok", {"determined": True, "branch": branch}
        )
    return DoctorCheck(
        "git_branch",
        "warn",
        {"determined": True, "branch": branch, "reason": "unrecognized_work_branch"},
    )


def _check_policy(
    path: str | Path,
) -> tuple[AutomaticPolicy | None, DoctorCheck]:
    try:
        policy = AutomaticPolicy.from_file(path)
    except (OSError, PolicyConfigError, KeyError, TypeError, ValueError):
        return None, DoctorCheck(
            "policy_and_budgets", "fail", {"valid": False}
        )
    return policy, DoctorCheck(
        "policy_and_budgets",
        "ok",
        {
            "valid": True,
            "policy_version": str(policy.config["workspace"]["policy_version"]),
        },
    )


def _check_skills(root: str | Path) -> DoctorCheck:
    try:
        issues = SkillRegistry([root]).validate()
    except (OSError, UnicodeError, ValueError):
        return DoctorCheck("skills", "fail", {"valid": False})
    errors = tuple(issue for issue in issues if issue.severity == "error")
    warnings = tuple(issue for issue in issues if issue.severity != "error")
    status = "fail" if errors else ("warn" if warnings else "ok")
    return DoctorCheck(
        "skills",
        status,
        {"valid": not errors, "errors": len(errors), "warnings": len(warnings)},
    )


def _check_providers(path: str | Path) -> DoctorCheck:
    try:
        registry = ProviderRegistry.from_file(path)
    except (OSError, ProviderConfigError, KeyError, TypeError, ValueError):
        return DoctorCheck("providers", "fail", {"valid": False})
    return DoctorCheck(
        "providers",
        "ok",
        {
            "valid": True,
            "registry_version": registry.version,
            "providers": len(registry.catalog(include_disabled=True)),
        },
    )


def _check_local_llm(
    path: str | Path,
    workspace_root: Path,
    *,
    check_live: bool,
    probe: Callable[[LocalLlmConfig], LocalLlmProbeResult],
) -> DoctorCheck:
    try:
        config = LocalLlmConfig.from_file(path, workspace_root=workspace_root)
    except (LocalLlmExecutionError, OSError, TypeError, ValueError):
        return DoctorCheck(
            "local_llm", "fail", {"valid": False, "live_checked": False}
        )
    detail: dict[str, Any] = {
        "valid": True,
        "loopback_only": True,
        "host": config.host,
        "port": config.port,
        "live_checked": check_live,
    }
    if not check_live:
        return DoctorCheck("local_llm", "ok", detail)
    result = probe(config)
    detail["available"] = result.available
    detail["reason"] = result.reason
    if result.http_status is not None:
        detail["http_status"] = result.http_status
    return DoctorCheck("local_llm", "ok" if result.available else "fail", detail)


def _check_gemini(
    path: str | Path,
    workspace_root: Path,
    *,
    check_live: bool,
    executable: Path | None,
) -> DoctorCheck:
    try:
        config = GeminiCliConfig.from_file(path, workspace_root=workspace_root)
    except (GeminiCliExecutionError, OSError, TypeError, ValueError):
        return DoctorCheck(
            "gemini_cli", "fail", {"valid": False, "live_checked": False}
        )
    if config.minimum_version < REQUIRED_GEMINI_MINIMUM_VERSION:
        return DoctorCheck(
            "gemini_cli",
            "fail",
            {
                "valid": False,
                "live_checked": False,
                "reason": "minimum_version_below_required",
            },
        )
    should_check = executable is not None or (
        check_live and bool(config.executable_paths)
    )
    detail: dict[str, Any] = {
        "valid": True,
        "minimum_version": ".".join(str(part) for part in config.minimum_version),
        "configured_paths": len(config.executable_paths),
        "live_checked": should_check,
    }
    if not should_check:
        return DoctorCheck("gemini_cli", "ok", detail)
    try:
        command = resolve_gemini_cli(config, explicit_path=executable)
        version = validate_gemini_cli_version(
            command,
            config,
            gemini_version_environment(
                command.executable, include_credentials=False
            ),
        )
    except GeminiCliExecutionError as error:
        detail["available"] = False
        detail["reason"] = error.code
        return DoctorCheck("gemini_cli", "fail", detail)
    detail["available"] = True
    detail["version"] = version
    return DoctorCheck("gemini_cli", "ok", detail)


def _check_credentials(environment: Mapping[str, str]) -> DoctorCheck:
    openai = bool(environment.get("OPENAI_API_KEY", "").strip())
    gemini_key = bool(environment.get("GEMINI_API_KEY", "").strip())
    gemini_auth = gemini_key or bool(
        environment.get("GOOGLE_API_KEY", "").strip()
        or environment.get("GOOGLE_CLOUD_PROJECT", "").strip()
    )
    status = "ok" if openai and gemini_auth else "warn"
    return DoctorCheck(
        "remote_credentials",
        status,
        {
            "openai_api_key": {"configured": openai},
            "gemini_api_key": {"configured": gemini_key},
            "gemini_auth": {"configured": gemini_auth},
        },
    )


def _check_audit_ledger(path: str | Path) -> DoctorCheck:
    ledger_path = Path(path)
    if not ledger_path.exists():
        return DoctorCheck(
            "audit_ledger_v2",
            "warn",
            {"exists": False, "valid": True, "entries": 0},
        )
    verification = ExecutionAuditLedger(ledger_path).verify()
    return DoctorCheck(
        "audit_ledger_v2",
        "ok" if verification.valid else "fail",
        {
            "exists": True,
            "valid": verification.valid,
            "entries": verification.entries,
            "errors": len(verification.errors),
        },
    )
