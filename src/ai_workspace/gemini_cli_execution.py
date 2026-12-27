"""Authorized Gemini CLI execution behind the provider adapter boundary."""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import threading
import tomllib
from typing import Any, Mapping

from .approval_records import ApprovalAuthority, ApprovalRecord, ApprovalScope
from .execution_audit import (
    AuditEvent,
    AuditExecution,
    AuditUsage,
    ExecutionAuditLedger,
)
from .execution_plan import ExecutionPlan, ExecutionPlanner, ExecutionRequirements
from .local_execution import current_git_branch
from .policy import AutomaticPolicy, BudgetUsage, TaskProfile
from .process_execution import ProcessOutcome, run_bounded_process
from .provider_adapters import DryRunExecutionBoundary, ExecutionRequest
from .provider_registry import ProviderRegistry


GEMINI_PROVIDER = "gemini_cli"
GEMINI_ADAPTER = "gemini-cli"
PRIVATE_RUNTIME_DIRECTORY = ".ai-workspace"
VERSION_PATTERN = re.compile(r"(?<!\d)v?(\d+)\.(\d+)\.(\d+)(?!\d)")
ALLOWED_EXECUTABLE_NAMES = frozenset({"gemini", "gemini.exe", "gemini.cmd"})
EXECUTION_ARGUMENTS = (
    "--output-format",
    "json",
    "--approval-mode",
    "plan",
    "--skip-trust",
)
PROVIDER_ENVIRONMENT_NAMES = (
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "GOOGLE_GENAI_USE_VERTEXAI",
    "GOOGLE_CLOUD_PROJECT",
    "GOOGLE_CLOUD_LOCATION",
)


class GeminiCliExecutionError(ValueError):
    """Raised when a Gemini CLI call cannot cross the safe boundary."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True, slots=True)
class GeminiCliLimits:
    timeout_ms: int
    version_timeout_ms: int
    max_input_bytes: int
    max_output_bytes: int
    poll_interval_ms: int

    def __post_init__(self) -> None:
        for name in (
            "timeout_ms",
            "version_timeout_ms",
            "max_input_bytes",
            "max_output_bytes",
            "poll_interval_ms",
        ):
            value = getattr(self, name)
            if type(value) is not int or value <= 0:
                raise GeminiCliExecutionError(
                    "invalid_limits", f"{name} must be a positive integer"
                )
        if self.poll_interval_ms > min(self.timeout_ms, self.version_timeout_ms):
            raise GeminiCliExecutionError(
                "invalid_limits", "poll_interval_ms exceeds an execution timeout"
            )


@dataclass(frozen=True, slots=True)
class GeminiCliConfig:
    version: str
    minimum_version: tuple[int, int, int]
    workspace_root: Path
    workdir: Path
    limits: GeminiCliLimits
    executable_paths: tuple[Path, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.version, str) or not self.version.strip():
            raise GeminiCliExecutionError(
                "invalid_gemini_config", "Gemini CLI config version is invalid"
            )
        if (
            not isinstance(self.minimum_version, tuple)
            or len(self.minimum_version) != 3
            or any(type(part) is not int or part < 0 for part in self.minimum_version)
        ):
            raise GeminiCliExecutionError(
                "invalid_gemini_config", "minimum_version is invalid"
            )
        root = Path(self.workspace_root).resolve()
        workdir = Path(self.workdir).resolve()
        if not workdir.is_relative_to((root / PRIVATE_RUNTIME_DIRECTORY).resolve()):
            raise GeminiCliExecutionError(
                "unsafe_workdir", "Gemini CLI workdir must stay inside .ai-workspace"
            )
        if not isinstance(self.executable_paths, tuple) or any(
            not Path(path).is_absolute() for path in self.executable_paths
        ):
            raise GeminiCliExecutionError(
                "unsafe_executable", "Gemini CLI executable paths must be absolute"
            )

    @classmethod
    def from_file(
        cls, path: str | Path, *, workspace_root: str | Path
    ) -> "GeminiCliConfig":
        try:
            with Path(path).open("rb") as stream:
                raw = tomllib.load(stream)
        except (OSError, tomllib.TOMLDecodeError) as error:
            raise GeminiCliExecutionError(
                "invalid_gemini_config", "cannot read Gemini CLI configuration"
            ) from error
        if set(raw) != {"gemini_cli"} or not isinstance(
            raw["gemini_cli"], dict
        ):
            raise GeminiCliExecutionError(
                "invalid_gemini_config", "Gemini CLI configuration is invalid"
            )
        value = raw["gemini_cli"]
        required = {
            "version",
            "minimum_version",
            "workdir",
            "timeout_ms",
            "version_timeout_ms",
            "max_input_bytes",
            "max_output_bytes",
            "poll_interval_ms",
            "executable_paths",
        }
        if set(value) != required:
            raise GeminiCliExecutionError(
                "invalid_gemini_config", "Gemini CLI settings do not match the schema"
            )
        if not isinstance(value["version"], str) or not value["version"].strip():
            raise GeminiCliExecutionError(
                "invalid_gemini_config", "Gemini CLI config version is invalid"
            )
        minimum = _parse_version(value["minimum_version"])
        root = Path(workspace_root).resolve()
        workdir_value = value["workdir"]
        if not isinstance(workdir_value, str) or Path(workdir_value).is_absolute():
            raise GeminiCliExecutionError(
                "unsafe_workdir", "Gemini CLI workdir must be relative"
            )
        workdir = (root / workdir_value).resolve()
        private_root = (root / PRIVATE_RUNTIME_DIRECTORY).resolve()
        if not workdir.is_relative_to(private_root):
            raise GeminiCliExecutionError(
                "unsafe_workdir", "Gemini CLI workdir must stay inside .ai-workspace"
            )
        paths_value = value["executable_paths"]
        if not isinstance(paths_value, list) or not all(
            isinstance(item, str) for item in paths_value
        ):
            raise GeminiCliExecutionError(
                "invalid_gemini_config", "executable_paths must be a string list"
            )
        paths: list[Path] = []
        for item in paths_value:
            candidate = Path(item)
            if not candidate.is_absolute():
                raise GeminiCliExecutionError(
                    "unsafe_executable", "configured executable paths must be absolute"
                )
            paths.append(candidate)
        return cls(
            version=value["version"],
            minimum_version=minimum,
            workspace_root=root,
            workdir=workdir,
            limits=GeminiCliLimits(
                timeout_ms=value["timeout_ms"],
                version_timeout_ms=value["version_timeout_ms"],
                max_input_bytes=value["max_input_bytes"],
                max_output_bytes=value["max_output_bytes"],
                poll_interval_ms=value["poll_interval_ms"],
            ),
            executable_paths=tuple(paths),
        )


@dataclass(frozen=True, slots=True)
class GeminiCliCommand:
    executable: Path
    launcher_arguments: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        executable = Path(self.executable)
        if not executable.is_absolute():
            raise GeminiCliExecutionError(
                "unsafe_executable", "Gemini CLI executable must be absolute"
            )
        for argument in self.launcher_arguments:
            if (
                not isinstance(argument, str)
                or not argument
                or len(argument) > 1024
                or "\0" in argument
                or "{prompt}" in argument
                or "{input}" in argument
            ):
                raise GeminiCliExecutionError(
                    "unsafe_arguments", "Gemini CLI launcher arguments are unsafe"
                )

    @property
    def version_command(self) -> tuple[str, ...]:
        return (str(self.executable), *self.launcher_arguments, "--version")

    @property
    def execution_command(self) -> tuple[str, ...]:
        return (str(self.executable), *self.launcher_arguments, *EXECUTION_ARGUMENTS)


@dataclass(frozen=True, slots=True)
class GeminiUsage:
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    token_source: str
    cost_usd: Decimal
    cost_source: str = "estimated"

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
class GeminiCliExecutionResult:
    status: str
    reason_code: str
    mode: str
    cli_version: str
    exit_code: int | None
    duration_ms: int
    input_bytes: int
    stdout_bytes: int
    stderr_bytes: int
    stdout_sha256: str
    stderr_sha256: str
    timed_out: bool
    cancelled: bool
    output_limited: bool
    usage: GeminiUsage
    audit_start_sequence: int
    audit_result_sequence: int
    response: str | None = field(repr=False, compare=False, default=None)
    stderr: bytes = field(repr=False, compare=False, default=b"")

    @property
    def succeeded(self) -> bool:
        return self.status == "succeeded"

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "reason_code": self.reason_code,
            "provider": GEMINI_PROVIDER,
            "adapter": GEMINI_ADAPTER,
            "mode": self.mode,
            "cli_version": self.cli_version,
            "exit_code": self.exit_code,
            "duration_ms": self.duration_ms,
            "input_bytes": self.input_bytes,
            "stdout_bytes": self.stdout_bytes,
            "stderr_bytes": self.stderr_bytes,
            "stdout_sha256": self.stdout_sha256,
            "stderr_sha256": self.stderr_sha256,
            "timed_out": self.timed_out,
            "cancelled": self.cancelled,
            "output_limited": self.output_limited,
            "usage": self.usage.to_dict(),
            "audit_start_sequence": self.audit_start_sequence,
            "audit_result_sequence": self.audit_result_sequence,
        }


class GeminiCliExecutionBoundary:
    """Authorize, invoke, sanitize, and audit one Gemini CLI request."""

    def __init__(
        self,
        *,
        policy: AutomaticPolicy,
        providers: ProviderRegistry,
        config: GeminiCliConfig,
        audit_ledger: ExecutionAuditLedger,
        command: GeminiCliCommand | None = None,
    ) -> None:
        self.policy = policy
        self.providers = providers
        self.config = config
        self.audit_ledger = audit_ledger
        self.command = command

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
        executable: Path | None = None,
    ) -> GeminiCliExecutionResult:
        self._validate_active_branch(task.branch)
        normalized_capabilities = tuple(sorted(set(capabilities)))
        if not allow_remote:
            raise GeminiCliExecutionError(
                "remote_forbidden", "Gemini CLI requires remote execution"
            )
        if "private-context" in normalized_capabilities:
            raise GeminiCliExecutionError(
                "private_context_forbidden",
                "private-context tasks cannot cross the Gemini CLI boundary",
            )
        requirements = ExecutionRequirements(
            capabilities=normalized_capabilities,
            allow_remote=True,
            provider=GEMINI_PROVIDER,
        )
        planner = ExecutionPlanner(self.policy, self.providers)
        initial_plan = planner.plan(task, usage, requirements=requirements)
        self._validate_gemini_plan(initial_plan)

        approved = False
        approval_reference = None
        if initial_plan.decision.approval_required or approval_record is not None:
            if approval_authority is None or approval_record is None:
                raise GeminiCliExecutionError(
                    "approval_required",
                    "a signed approval record is required for Gemini CLI execution",
                )
            expected_scope = self._approval_scope(
                initial_plan, task, usage, request
            )
            verification = approval_authority.verify(
                approval_record, expected_scope
            )
            if not verification.valid:
                raise GeminiCliExecutionError(
                    "approval_invalid",
                    "Gemini CLI approval is invalid: "
                    + ", ".join(verification.reasons),
                )
            approved = True
            approval_reference = approval_record.approval_id

        prompt_bytes = request.prompt.encode("utf-8")
        if len(prompt_bytes) > self.config.limits.max_input_bytes:
            raise GeminiCliExecutionError(
                "input_limit_exceeded", "Gemini CLI input exceeds the configured limit"
            )
        command = self.command or resolve_gemini_cli(
            self.config, explicit_path=executable
        )
        self.config.workdir.mkdir(parents=True, exist_ok=True)
        version_environment = _sanitized_environment(
            command.executable, include_credentials=False
        )
        cancel = cancel_event or threading.Event()
        cli_version = "not-checked"
        if not cancel.is_set():
            try:
                cli_version = validate_gemini_cli_version(
                    command, self.config, version_environment, cancel_event=cancel,
                )
            except GeminiCliExecutionError:
                if not cancel.is_set():
                    raise
        environment = _sanitized_environment(
            command.executable, include_credentials=True
        )

        final_plan = planner.plan(
            task,
            usage,
            requirements=requirements,
            human_approved=approved,
        )
        self._validate_active_branch(task.branch)
        self._validate_gemini_plan(final_plan)
        invocation = DryRunExecutionBoundary().prepare(final_plan, request)
        if invocation.adapter != GEMINI_ADAPTER or not invocation.remote:
            raise GeminiCliExecutionError(
                "adapter_mismatch", "plan did not cross the Gemini CLI adapter"
            )

        approval_status = "approved" if approved else "not-required"
        start_record = self.audit_ledger.append(
            AuditEvent(
                task_id=request.task_id,
                task_sha256=request.prompt_sha256,
                policy_version=str(
                    self.policy.config["workspace"]["policy_version"]
                ),
                provider=GEMINI_PROVIDER,
                mode=final_plan.decision.mode,
                status="prepared",
                approval_status=approval_status,
                approval_reference=approval_reference,
                usage=AuditUsage(),
                reason_codes=("gemini_execution_started",),
                execution=AuditExecution(input_bytes=len(prompt_bytes)),
            )
        )
        if cancel.is_set():
            outcome = ProcessOutcome(
                status="cancelled", reason_code="cancelled", exit_code=None,
                duration_ms=0, input_bytes=len(prompt_bytes), stdout_bytes=0,
                stderr_bytes=0, stdout=b"", stderr=b"", cancelled=True,
            )
        else:
            outcome = run_bounded_process(
                command.execution_command,
                prompt_bytes,
                cwd=self.config.workdir,
                environment=environment,
                limits=self.config.limits,
                cancel_event=cancel,
                success_reason="gemini_execution_succeeded",
            )
        normalized = _normalize_outcome(outcome, usage)
        stdout_hash = sha256(outcome.stdout).hexdigest()
        stderr_hash = sha256(outcome.stderr).hexdigest()
        usage_reason = (
            "provider_usage_reported"
            if normalized.usage.token_source == "provider-reported"
            else "usage_estimated"
        )
        result_record = self.audit_ledger.append(
            AuditEvent(
                task_id=request.task_id,
                task_sha256=request.prompt_sha256,
                policy_version=str(
                    self.policy.config["workspace"]["policy_version"]
                ),
                provider=GEMINI_PROVIDER,
                mode=final_plan.decision.mode,
                status=normalized.status,
                approval_status=approval_status,
                approval_reference=approval_reference,
                usage=AuditUsage(
                    input_tokens=normalized.usage.input_tokens,
                    output_tokens=normalized.usage.output_tokens,
                    cache_read_tokens=normalized.usage.cache_read_tokens,
                    cost_usd=normalized.usage.cost_usd,
                    rounds=1,
                    agents=1,
                ),
                reason_codes=(normalized.reason_code, usage_reason, "cost_estimated"),
                execution=AuditExecution(
                    duration_ms=outcome.duration_ms,
                    exit_code=outcome.exit_code,
                    input_bytes=outcome.input_bytes,
                    stdout_bytes=outcome.stdout_bytes,
                    stderr_bytes=outcome.stderr_bytes,
                    timed_out=outcome.timed_out,
                    cancelled=outcome.cancelled,
                    output_limited=outcome.output_limited,
                    stdout_sha256=stdout_hash,
                    stderr_sha256=stderr_hash,
                ),
            )
        )
        return GeminiCliExecutionResult(
            status=normalized.status,
            reason_code=normalized.reason_code,
            mode=final_plan.decision.mode,
            cli_version=cli_version,
            exit_code=outcome.exit_code,
            duration_ms=outcome.duration_ms,
            input_bytes=outcome.input_bytes,
            stdout_bytes=outcome.stdout_bytes,
            stderr_bytes=outcome.stderr_bytes,
            stdout_sha256=stdout_hash,
            stderr_sha256=stderr_hash,
            timed_out=outcome.timed_out,
            cancelled=outcome.cancelled,
            output_limited=outcome.output_limited,
            usage=normalized.usage,
            audit_start_sequence=start_record["sequence"],
            audit_result_sequence=result_record["sequence"],
            response=normalized.response,
            stderr=outcome.stderr,
        )

    def _approval_scope(
        self,
        plan: ExecutionPlan,
        task: TaskProfile,
        usage: BudgetUsage,
        request: ExecutionRequest,
    ) -> ApprovalScope:
        provider = plan.primary_provider
        if provider is None:
            raise GeminiCliExecutionError(
                "no_gemini_provider", "Gemini CLI plan has no provider"
            )
        return ApprovalScope(
            task_id=request.task_id,
            task_sha256=request.prompt_sha256,
            branch=task.branch,
            provider=provider.name,
            mode=plan.decision.mode,
            policy_version=str(
                self.policy.config["workspace"]["policy_version"]
            ),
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
            raise GeminiCliExecutionError(
                "main_forbidden", "Gemini CLI execution is forbidden on main"
            )
        if active != expected_branch:
            raise GeminiCliExecutionError(
                "branch_mismatch", "task branch does not match the active branch"
            )

    @staticmethod
    def _validate_gemini_plan(plan: ExecutionPlan) -> None:
        if plan.hard_stop:
            raise GeminiCliExecutionError(
                "plan_hard_stop", "Gemini CLI execution plan contains a hard stop"
            )
        provider = plan.primary_provider
        if (
            provider is None
            or provider.name != GEMINI_PROVIDER
            or provider.adapter != GEMINI_ADAPTER
        ):
            raise GeminiCliExecutionError(
                "no_gemini_provider", "plan did not select the Gemini CLI provider"
            )
        if not plan.allow_remote or not provider.remote or not provider.requires_network:
            raise GeminiCliExecutionError(
                "remote_required", "Gemini CLI provider must be explicitly remote"
            )


@dataclass(frozen=True, slots=True)
class _NormalizedGeminiOutcome:
    status: str
    reason_code: str
    usage: GeminiUsage
    response: str | None = field(repr=False, default=None)


def resolve_gemini_cli(
    config: GeminiCliConfig, *, explicit_path: Path | None = None
) -> GeminiCliCommand:
    """Resolve Gemini only from explicit absolute paths or known install locations."""

    if explicit_path is not None:
        candidates = (Path(explicit_path),)
    else:
        candidates = (*config.executable_paths, *known_gemini_cli_paths())
    for candidate in candidates:
        if not candidate.is_absolute():
            continue
        if candidate.name.lower() not in ALLOWED_EXECUTABLE_NAMES:
            if explicit_path is not None:
                raise GeminiCliExecutionError(
                    "unsafe_executable", "explicit executable is not Gemini CLI"
                )
            continue
        try:
            if candidate.is_file() and (os.name == "nt" or os.access(candidate, os.X_OK)):
                # npm links into node_modules. Keep the bin directory on the
                # child's restricted PATH so the launcher can find its Node.
                return GeminiCliCommand(candidate)
        except OSError:
            continue
    raise GeminiCliExecutionError(
        "executable_not_found", "Gemini CLI executable was not found in trusted paths"
    )


def known_gemini_cli_paths() -> tuple[Path, ...]:
    """Return bounded platform locations without searching PATH."""

    paths: list[Path] = []
    if os.name == "nt":
        for name, suffix in (
            ("APPDATA", ("npm", "gemini.cmd")),
            ("LOCALAPPDATA", ("Programs", "gemini", "gemini.exe")),
            ("ProgramFiles", ("nodejs", "gemini.cmd")),
            ("ProgramFiles(x86)", ("nodejs", "gemini.cmd")),
        ):
            base = os.environ.get(name)
            if base:
                paths.append(Path(base).joinpath(*suffix))
    else:
        paths.extend(
            (
                Path("/usr/local/bin/gemini"),
                Path("/usr/bin/gemini"),
                Path.home() / ".local" / "bin" / "gemini",
                Path.home() / ".npm-global" / "bin" / "gemini",
            )
        )
    return tuple(paths)


def validate_gemini_cli_version(
    command: GeminiCliCommand,
    config: GeminiCliConfig,
    environment: dict[str, str],
    *, cancel_event: threading.Event | None = None,
) -> str:
    class VersionLimits:
        timeout_ms = config.limits.version_timeout_ms
        max_input_bytes = 1
        max_output_bytes = 4096
        poll_interval_ms = config.limits.poll_interval_ms

    outcome = run_bounded_process(
        command.version_command,
        b"",
        cwd=config.workdir,
        environment=environment,
        limits=VersionLimits(),
        cancel_event=cancel_event or threading.Event(),
        success_reason="version_check_succeeded",
    )
    if outcome.status != "succeeded":
        raise GeminiCliExecutionError(
            "version_check_failed", "Gemini CLI version check failed"
        )
    text = outcome.stdout.decode("utf-8", errors="replace")
    match = VERSION_PATTERN.search(text[:4096])
    if match is None:
        raise GeminiCliExecutionError(
            "invalid_version", "Gemini CLI returned an invalid version"
        )
    parsed = tuple(int(part) for part in match.groups())
    if parsed < config.minimum_version:
        raise GeminiCliExecutionError(
            "version_too_old", "Gemini CLI does not meet the minimum version"
        )
    return ".".join(str(part) for part in parsed)


def _normalize_outcome(
    outcome: ProcessOutcome, estimated: BudgetUsage
) -> _NormalizedGeminiOutcome:
    fallback = GeminiUsage(
        input_tokens=estimated.estimated_input_tokens,
        output_tokens=estimated.estimated_output_tokens,
        cache_read_tokens=0,
        token_source="estimated",
        cost_usd=Decimal(str(estimated.estimated_cost_usd)),
    )
    if outcome.status != "succeeded":
        return _NormalizedGeminiOutcome(
            status=outcome.status,
            reason_code=outcome.reason_code,
            usage=fallback,
        )
    try:
        payload = json.loads(outcome.stdout.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return _NormalizedGeminiOutcome(
            status="failed",
            reason_code="invalid_provider_response",
            usage=fallback,
        )
    if not isinstance(payload, dict):
        return _NormalizedGeminiOutcome(
            status="failed",
            reason_code="invalid_provider_response",
            usage=fallback,
        )
    reported = _parse_reported_usage(payload.get("stats"), estimated)
    normalized_usage = reported or fallback
    if payload.get("error") is not None:
        return _NormalizedGeminiOutcome(
            status="failed",
            reason_code="gemini_provider_error",
            usage=normalized_usage,
        )
    response = payload.get("response")
    if not isinstance(response, str):
        return _NormalizedGeminiOutcome(
            status="failed",
            reason_code="invalid_provider_response",
            usage=normalized_usage,
        )
    return _NormalizedGeminiOutcome(
        status="succeeded",
        reason_code="gemini_execution_succeeded",
        usage=normalized_usage,
        response=response,
    )


def _parse_reported_usage(
    stats: object, estimated: BudgetUsage
) -> GeminiUsage | None:
    if not isinstance(stats, Mapping):
        return None
    models = stats.get("models")
    if isinstance(models, Mapping):
        input_tokens = output_tokens = cache_tokens = 0
        recognized = False
        for model in models.values():
            if not isinstance(model, Mapping) or not isinstance(
                model.get("tokens"), Mapping
            ):
                continue
            tokens = model["tokens"]
            prompt = _token_value(tokens, "prompt", "input", "input_tokens")
            candidates = _token_value(
                tokens, "candidates", "output", "output_tokens"
            )
            thoughts = _token_value(
                tokens, "thoughts", "reasoning", "reasoning_output_tokens"
            )
            cached = _token_value(
                tokens, "cached", "cache_read", "cache_read_tokens"
            )
            if any(value is not None for value in (prompt, candidates, thoughts, cached)):
                recognized = True
            input_tokens += prompt or 0
            output_tokens += (candidates or 0) + (thoughts or 0)
            cache_tokens += cached or 0
        if recognized:
            return GeminiUsage(
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cache_read_tokens=cache_tokens,
                token_source="provider-reported",
                cost_usd=Decimal(str(estimated.estimated_cost_usd)),
            )
    input_tokens = _token_value(stats, "input_tokens")
    output_tokens = _token_value(stats, "output_tokens")
    cached = _token_value(stats, "cached", "cache_read_tokens")
    if input_tokens is None and output_tokens is None and cached is None:
        return None
    return GeminiUsage(
        input_tokens=input_tokens or 0,
        output_tokens=output_tokens or 0,
        cache_read_tokens=cached or 0,
        token_source="provider-reported",
        cost_usd=Decimal(str(estimated.estimated_cost_usd)),
    )


def _token_value(value: Mapping[str, Any], *names: str) -> int | None:
    for name in names:
        candidate = value.get(name)
        if type(candidate) is int and candidate >= 0:
            return candidate
    return None


def _sanitized_environment(
    executable: Path, *, include_credentials: bool
) -> dict[str, str]:
    environment = {
        "CI": "true",
        "NO_COLOR": "1",
        "PYTHONIOENCODING": "utf-8",
        "PYTHONUTF8": "1",
    }
    if include_credentials:
        for name in PROVIDER_ENVIRONMENT_NAMES:
            value = os.environ.get(name)
            if value:
                environment[name] = value
    if os.name == "nt":
        for name in ("SYSTEMROOT", "WINDIR", "COMSPEC", "TEMP", "TMP"):
            value = os.environ.get(name)
            if value:
                environment[name] = value
        trusted_path = [str(executable.parent)]
        program_files = os.environ.get("ProgramFiles")
        if program_files:
            node_path = Path(program_files) / "nodejs"
            if node_path.is_dir():
                trusted_path.append(str(node_path))
        environment["PATH"] = os.pathsep.join(trusted_path)
        environment["PATHEXT"] = ".COM;.EXE;.BAT;.CMD"
    else:
        environment["PATH"] = os.pathsep.join(
            (str(executable.parent), "/usr/local/bin", "/usr/bin", "/bin")
        )
    return environment


def _parse_version(value: object) -> tuple[int, int, int]:
    if not isinstance(value, str):
        raise GeminiCliExecutionError(
            "invalid_gemini_config", "minimum_version must use semantic versioning"
        )
    match = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)", value)
    if match is None:
        raise GeminiCliExecutionError(
            "invalid_gemini_config", "minimum_version must use semantic versioning"
        )
    return tuple(int(part) for part in match.groups())


def _canonical_decimal(value: Decimal) -> str:
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"
