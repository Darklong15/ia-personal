"""Controlled local subprocess execution behind the local provider adapter."""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
from time import monotonic
import tomllib
from typing import Any, BinaryIO

from .approval_records import ApprovalAuthority, ApprovalRecord, ApprovalScope
from .execution_audit import (
    AuditEvent,
    AuditExecution,
    AuditUsage,
    ExecutionAuditLedger,
)
from .execution_plan import ExecutionPlan, ExecutionPlanner, ExecutionRequirements
from .policy import AutomaticPolicy, BudgetUsage, TaskProfile
from .provider_adapters import DryRunExecutionBoundary, ExecutionRequest
from .provider_registry import ProviderRegistry


SAFE_NAME_CHARS = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-"
)
PRIVATE_RUNTIME_DIRECTORY = ".ai-workspace"


class LocalExecutionError(ValueError):
    """Raised before execution when a local request is unsafe or unauthorized."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True, slots=True)
class LocalProgramSpec:
    """One allowlisted executable with fixed arguments."""

    name: str
    executable: Path
    arguments: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _validate_safe_name("program name", self.name)
        executable = Path(self.executable)
        if not executable.is_absolute():
            raise LocalExecutionError(
                "unsafe_executable", "local executables must use absolute paths"
            )
        for argument in self.arguments:
            if not isinstance(argument, str) or not argument or len(argument) > 1024:
                raise LocalExecutionError(
                    "unsafe_arguments", "program arguments must be bounded strings"
                )
            if "\0" in argument or "{prompt}" in argument or "{input}" in argument:
                raise LocalExecutionError(
                    "unsafe_arguments",
                    "prompt content and input placeholders are forbidden in arguments",
                )

    @property
    def command(self) -> tuple[str, ...]:
        return (str(self.executable), *self.arguments)


@dataclass(frozen=True, slots=True)
class LocalExecutionLimits:
    """Resource limits enforced for every local child process."""

    timeout_ms: int = 30_000
    max_input_bytes: int = 1_000_000
    max_output_bytes: int = 1_000_000
    poll_interval_ms: int = 10

    def __post_init__(self) -> None:
        for name in (
            "timeout_ms",
            "max_input_bytes",
            "max_output_bytes",
            "poll_interval_ms",
        ):
            value = getattr(self, name)
            if type(value) is not int or value <= 0:
                raise LocalExecutionError(
                    "invalid_limits", f"{name} must be a positive integer"
                )
        if self.poll_interval_ms > self.timeout_ms:
            raise LocalExecutionError(
                "invalid_limits", "poll_interval_ms cannot exceed timeout_ms"
            )


class LocalExecutionCatalog:
    """Validated local allowlist and controlled runtime directory."""

    def __init__(
        self,
        *,
        version: str,
        workspace_root: Path,
        workdir: Path,
        limits: LocalExecutionLimits,
        programs: tuple[LocalProgramSpec, ...],
    ) -> None:
        _validate_safe_name("catalog version", version)
        root = workspace_root.resolve()
        private_root = (root / PRIVATE_RUNTIME_DIRECTORY).resolve()
        resolved_workdir = workdir.resolve()
        if not resolved_workdir.is_relative_to(private_root):
            raise LocalExecutionError(
                "unsafe_workdir",
                "local workdir must stay inside .ai-workspace",
            )
        if not programs:
            raise LocalExecutionError(
                "empty_allowlist", "at least one local program is required"
            )
        program_map: dict[str, LocalProgramSpec] = {}
        for program in programs:
            if program.name in program_map:
                raise LocalExecutionError(
                    "duplicate_program", f"duplicate local program: {program.name}"
                )
            program_map[program.name] = program
        self.version = version
        self.workspace_root = root
        self.workdir = resolved_workdir
        self.limits = limits
        self._programs = program_map

    @classmethod
    def from_file(
        cls, path: str | Path, *, workspace_root: str | Path
    ) -> "LocalExecutionCatalog":
        source = Path(path)
        try:
            with source.open("rb") as stream:
                config = tomllib.load(stream)
        except (OSError, tomllib.TOMLDecodeError) as error:
            raise LocalExecutionError(
                "invalid_local_config", f"cannot read local execution config: {error}"
            ) from error
        if set(config) != {"local", "programs"}:
            raise LocalExecutionError(
                "invalid_local_config", "local config must contain local and programs"
            )
        local = config["local"]
        required_local = {
            "version",
            "workdir",
            "timeout_ms",
            "max_input_bytes",
            "max_output_bytes",
            "poll_interval_ms",
        }
        if not isinstance(local, dict) or set(local) != required_local:
            raise LocalExecutionError(
                "invalid_local_config", "local settings do not match the schema"
            )
        root = Path(workspace_root).resolve()
        workdir_value = local["workdir"]
        if not isinstance(workdir_value, str) or Path(workdir_value).is_absolute():
            raise LocalExecutionError(
                "unsafe_workdir", "configured workdir must be a relative path"
            )
        programs_value = config["programs"]
        if not isinstance(programs_value, dict):
            raise LocalExecutionError(
                "invalid_local_config", "programs must be a TOML table"
            )
        programs: list[LocalProgramSpec] = []
        for name, value in programs_value.items():
            if not isinstance(value, dict) or set(value) != {
                "executable",
                "arguments",
            }:
                raise LocalExecutionError(
                    "invalid_local_config", f"invalid program entry: {name}"
                )
            executable_value = value["executable"]
            if executable_value == "{python}":
                executable = Path(sys.executable).resolve()
            elif isinstance(executable_value, str):
                executable = Path(executable_value)
            else:
                raise LocalExecutionError(
                    "invalid_local_config", f"invalid executable for {name}"
                )
            arguments = value["arguments"]
            if not isinstance(arguments, list) or not all(
                isinstance(argument, str) for argument in arguments
            ):
                raise LocalExecutionError(
                    "invalid_local_config", f"invalid arguments for {name}"
                )
            programs.append(
                LocalProgramSpec(name, executable, tuple(arguments))
            )
        return cls(
            version=local["version"],
            workspace_root=root,
            workdir=root / workdir_value,
            limits=LocalExecutionLimits(
                timeout_ms=local["timeout_ms"],
                max_input_bytes=local["max_input_bytes"],
                max_output_bytes=local["max_output_bytes"],
                poll_interval_ms=local["poll_interval_ms"],
            ),
            programs=tuple(programs),
        )

    def get(self, name: str) -> LocalProgramSpec:
        try:
            return self._programs[name]
        except KeyError as error:
            raise LocalExecutionError(
                "unknown_program", f"local program is not allowlisted: {name}"
            ) from error

    def names(self) -> tuple[str, ...]:
        return tuple(sorted(self._programs))


@dataclass(frozen=True, slots=True)
class LocalExecutionResult:
    """Sanitized result plus transient output available only to the caller."""

    status: str
    reason_code: str
    provider: str
    program: str
    mode: str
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
    simulated: bool
    audit_start_sequence: int
    audit_result_sequence: int
    stdout: bytes = field(repr=False, compare=False, default=b"")
    stderr: bytes = field(repr=False, compare=False, default=b"")

    @property
    def succeeded(self) -> bool:
        return self.status == "succeeded"

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "reason_code": self.reason_code,
            "provider": self.provider,
            "program": self.program,
            "mode": self.mode,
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
            "simulated": self.simulated,
            "audit_start_sequence": self.audit_start_sequence,
            "audit_result_sequence": self.audit_result_sequence,
        }


@dataclass(frozen=True, slots=True)
class _ProcessOutcome:
    status: str
    reason_code: str
    exit_code: int | None
    duration_ms: int
    input_bytes: int
    stdout_bytes: int
    stderr_bytes: int
    stdout: bytes = field(repr=False)
    stderr: bytes = field(repr=False)
    timed_out: bool = False
    cancelled: bool = False
    output_limited: bool = False
    simulated: bool = False


class LocalExecutionBoundary:
    """Authorize, execute, and audit one allowlisted local program."""

    def __init__(
        self,
        *,
        policy: AutomaticPolicy,
        providers: ProviderRegistry,
        catalog: LocalExecutionCatalog,
        audit_ledger: ExecutionAuditLedger,
    ) -> None:
        self.policy = policy
        self.providers = providers
        self.catalog = catalog
        self.audit_ledger = audit_ledger

    def execute(
        self,
        task: TaskProfile,
        usage: BudgetUsage,
        request: ExecutionRequest,
        *,
        program_name: str,
        approval_authority: ApprovalAuthority | None = None,
        approval_record: ApprovalRecord | None = None,
        capabilities: tuple[str, ...] = (),
        cancel_event: threading.Event | None = None,
        simulate: bool = False,
    ) -> LocalExecutionResult:
        self._validate_active_branch(task.branch)
        requirements = ExecutionRequirements(
            capabilities=tuple(sorted(set((*capabilities, "private-context")))),
            allow_remote=False,
        )
        planner = ExecutionPlanner(self.policy, self.providers)
        initial_plan = planner.plan(task, usage, requirements=requirements)
        self._validate_local_plan(initial_plan)

        approved = False
        approval_reference = None
        if initial_plan.decision.approval_required or approval_record is not None:
            if approval_authority is None or approval_record is None:
                raise LocalExecutionError(
                    "approval_required",
                    "a signed approval record is required for local execution",
                )
            expected_scope = self._approval_scope(
                initial_plan, task, usage, request
            )
            verification = approval_authority.verify(
                approval_record, expected_scope
            )
            if not verification.valid:
                raise LocalExecutionError(
                    "approval_invalid",
                    "approval record is invalid: "
                    + ", ".join(verification.reasons),
                )
            approved = True
            approval_reference = approval_record.approval_id

        final_plan = planner.plan(
            task,
            usage,
            requirements=requirements,
            human_approved=approved,
        )
        self._validate_active_branch(task.branch)
        self._validate_local_plan(final_plan)
        invocation = DryRunExecutionBoundary().prepare(final_plan, request)
        if invocation.adapter != "local" or invocation.remote:
            raise LocalExecutionError(
                "non_local_adapter", "execution did not resolve to the local adapter"
            )

        program = self.catalog.get(program_name)
        prompt_bytes = request.prompt.encode("utf-8")
        if len(prompt_bytes) > self.catalog.limits.max_input_bytes:
            raise LocalExecutionError(
                "input_limit_exceeded", "local input exceeds the configured limit"
            )
        approval_status = "approved" if approved else "not-required"
        start_record = self.audit_ledger.append(
            AuditEvent(
                task_id=request.task_id,
                task_sha256=request.prompt_sha256,
                policy_version=str(
                    self.policy.config["workspace"]["policy_version"]
                ),
                provider="local",
                mode=final_plan.decision.mode,
                status="prepared",
                approval_status=approval_status,
                approval_reference=approval_reference,
                usage=AuditUsage(),
                reason_codes=("local_execution_started",),
                execution=AuditExecution(
                    input_bytes=len(prompt_bytes), simulated=simulate
                ),
            )
        )

        if simulate:
            outcome = self._simulate(program, request)
        else:
            self.catalog.workdir.mkdir(parents=True, exist_ok=True)
            outcome = self._run(
                program, prompt_bytes, cancel_event or threading.Event()
            )
        result_usage = AuditUsage(
            input_tokens=usage.estimated_input_tokens,
            output_tokens=usage.estimated_output_tokens,
            cost_usd=Decimal(str(usage.estimated_cost_usd)),
            rounds=1,
            agents=1,
        )
        stdout_hash = sha256(outcome.stdout).hexdigest()
        stderr_hash = sha256(outcome.stderr).hexdigest()
        result_record = self.audit_ledger.append(
            AuditEvent(
                task_id=request.task_id,
                task_sha256=request.prompt_sha256,
                policy_version=str(
                    self.policy.config["workspace"]["policy_version"]
                ),
                provider="local",
                mode=final_plan.decision.mode,
                status=outcome.status,
                approval_status=approval_status,
                approval_reference=approval_reference,
                usage=result_usage,
                reason_codes=(outcome.reason_code,),
                execution=AuditExecution(
                    duration_ms=outcome.duration_ms,
                    exit_code=outcome.exit_code,
                    input_bytes=outcome.input_bytes,
                    stdout_bytes=outcome.stdout_bytes,
                    stderr_bytes=outcome.stderr_bytes,
                    timed_out=outcome.timed_out,
                    cancelled=outcome.cancelled,
                    output_limited=outcome.output_limited,
                    simulated=outcome.simulated,
                    stdout_sha256=stdout_hash,
                    stderr_sha256=stderr_hash,
                ),
            )
        )
        return LocalExecutionResult(
            status=outcome.status,
            reason_code=outcome.reason_code,
            provider="local",
            program=program.name,
            mode=final_plan.decision.mode,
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
            simulated=outcome.simulated,
            audit_start_sequence=start_record["sequence"],
            audit_result_sequence=result_record["sequence"],
            stdout=outcome.stdout,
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
            raise LocalExecutionError(
                "no_local_provider", "local plan has no provider"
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
        active_branch = current_git_branch(self.catalog.workspace_root)
        if active_branch == "main":
            raise LocalExecutionError(
                "main_forbidden", "local execution is forbidden on main"
            )
        if active_branch != expected_branch:
            raise LocalExecutionError(
                "branch_mismatch",
                "task branch does not match the active repository branch",
            )

    @staticmethod
    def _validate_local_plan(plan: ExecutionPlan) -> None:
        if plan.hard_stop:
            raise LocalExecutionError(
                "plan_hard_stop", "local execution plan contains a hard stop"
            )
        provider = plan.primary_provider
        if provider is None or provider.name != "local" or provider.adapter != "local":
            raise LocalExecutionError(
                "no_local_provider", "execution plan did not select the local provider"
            )
        if plan.allow_remote or provider.remote or provider.requires_network:
            raise LocalExecutionError(
                "remote_forbidden", "local execution cannot require remote access"
            )

    def _simulate(
        self, program: LocalProgramSpec, request: ExecutionRequest
    ) -> _ProcessOutcome:
        payload = json.dumps(
            {
                "input_bytes": len(request.prompt.encode("utf-8")),
                "program": program.name,
                "prompt_sha256": request.prompt_sha256,
                "simulated": True,
                "task_id": request.task_id,
            },
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
        limited = len(payload) > self.catalog.limits.max_output_bytes
        captured = payload[: self.catalog.limits.max_output_bytes]
        return _ProcessOutcome(
            status="failed" if limited else "succeeded",
            reason_code=(
                "output_limit_exceeded" if limited else "local_execution_succeeded"
            ),
            exit_code=None if limited else 0,
            duration_ms=0,
            input_bytes=len(request.prompt.encode("utf-8")),
            stdout_bytes=len(payload),
            stderr_bytes=0,
            stdout=captured,
            stderr=b"",
            output_limited=limited,
            simulated=True,
        )

    def _run(
        self,
        program: LocalProgramSpec,
        prompt: bytes,
        cancel_event: threading.Event,
    ) -> _ProcessOutcome:
        started = monotonic()
        try:
            process = subprocess.Popen(
                list(program.command),
                shell=False,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=self.catalog.workdir,
                env=_sanitized_environment(),
            )
        except OSError:
            return _ProcessOutcome(
                status="failed",
                reason_code="process_spawn_failed",
                exit_code=None,
                duration_ms=_elapsed_ms(started),
                input_bytes=len(prompt),
                stdout_bytes=0,
                stderr_bytes=0,
                stdout=b"",
                stderr=b"",
            )

        stdout_buffer = bytearray()
        stderr_buffer = bytearray()
        observed = {"stdout": 0, "stderr": 0}
        lock = threading.Lock()
        output_limit = threading.Event()
        readers = (
            threading.Thread(
                target=_read_bounded,
                args=(
                    process.stdout,
                    stdout_buffer,
                    "stdout",
                    observed,
                    lock,
                    output_limit,
                    self.catalog.limits.max_output_bytes,
                ),
                daemon=True,
            ),
            threading.Thread(
                target=_read_bounded,
                args=(
                    process.stderr,
                    stderr_buffer,
                    "stderr",
                    observed,
                    lock,
                    output_limit,
                    self.catalog.limits.max_output_bytes,
                ),
                daemon=True,
            ),
        )
        writer = threading.Thread(
            target=_write_input,
            args=(process.stdin, prompt),
            daemon=True,
        )
        for reader in readers:
            reader.start()
        writer.start()

        terminal_reason: str | None = None
        try:
            while process.poll() is None:
                if cancel_event.is_set():
                    terminal_reason = "cancelled"
                    process.kill()
                    break
                if output_limit.is_set():
                    terminal_reason = "output_limit_exceeded"
                    process.kill()
                    break
                if _elapsed_ms(started) >= self.catalog.limits.timeout_ms:
                    terminal_reason = "execution_timeout"
                    process.kill()
                    break
                cancel_event.wait(self.catalog.limits.poll_interval_ms / 1000)
        except KeyboardInterrupt:
            terminal_reason = "cancelled"
            process.kill()
        finally:
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
            writer.join(timeout=1)
            for reader in readers:
                reader.join(timeout=1)
            for stream in (process.stdin, process.stdout, process.stderr):
                if stream is not None and not stream.closed:
                    stream.close()

        if output_limit.is_set():
            terminal_reason = "output_limit_exceeded"
        exit_code = process.returncode
        if terminal_reason == "cancelled":
            status = "cancelled"
        elif terminal_reason == "execution_timeout":
            status = "timed-out"
        elif terminal_reason == "output_limit_exceeded":
            status = "failed"
        elif exit_code == 0:
            status = "succeeded"
            terminal_reason = "local_execution_succeeded"
        else:
            status = "failed"
            terminal_reason = "process_nonzero_exit"
        return _ProcessOutcome(
            status=status,
            reason_code=terminal_reason,
            exit_code=exit_code,
            duration_ms=_elapsed_ms(started),
            input_bytes=len(prompt),
            stdout_bytes=observed["stdout"],
            stderr_bytes=observed["stderr"],
            stdout=bytes(stdout_buffer),
            stderr=bytes(stderr_buffer),
            timed_out=status == "timed-out",
            cancelled=status == "cancelled",
            output_limited=terminal_reason == "output_limit_exceeded",
        )


def current_git_branch(workspace_root: str | Path) -> str:
    """Read the active branch without invoking a shell or Git subprocess."""

    root = Path(workspace_root).resolve()
    git_entry = root / ".git"
    if git_entry.is_file():
        content = git_entry.read_text(encoding="utf-8").strip()
        if not content.startswith("gitdir: "):
            raise LocalExecutionError("invalid_git_state", "invalid .git file")
        git_dir = (root / content.removeprefix("gitdir: ")).resolve()
    else:
        git_dir = git_entry
    try:
        head = (git_dir / "HEAD").read_text(encoding="utf-8").strip()
    except OSError as error:
        raise LocalExecutionError(
            "invalid_git_state", "cannot read the active Git branch"
        ) from error
    prefix = "ref: refs/heads/"
    if not head.startswith(prefix):
        raise LocalExecutionError(
            "detached_head", "local execution requires an attached work branch"
        )
    return head.removeprefix(prefix)


def _read_bounded(
    stream: BinaryIO | None,
    buffer: bytearray,
    name: str,
    observed: dict[str, int],
    lock: threading.Lock,
    limit_event: threading.Event,
    maximum: int,
) -> None:
    if stream is None:
        return
    while not limit_event.is_set():
        chunk = stream.read(8192)
        if not chunk:
            break
        with lock:
            observed[name] += len(chunk)
            captured_total = len(buffer)
            other_total = sum(observed.values()) - observed[name]
            remaining = max(0, maximum - other_total - captured_total)
            if remaining:
                buffer.extend(chunk[:remaining])
            if sum(observed.values()) > maximum:
                limit_event.set()
                break


def _write_input(stream: BinaryIO | None, prompt: bytes) -> None:
    if stream is None:
        return
    try:
        stream.write(prompt)
        stream.flush()
    except (BrokenPipeError, OSError):
        pass
    finally:
        try:
            stream.close()
        except OSError:
            pass


def _sanitized_environment() -> dict[str, str]:
    environment = {
        "PYTHONIOENCODING": "utf-8",
        "PYTHONUTF8": "1",
    }
    for name in ("SYSTEMROOT", "WINDIR"):
        value = os.environ.get(name)
        if value:
            environment[name] = value
    return environment


def _elapsed_ms(started: float) -> int:
    return max(0, int((monotonic() - started) * 1000))


def _validate_safe_name(label: str, value: object) -> None:
    if (
        not isinstance(value, str)
        or not 1 <= len(value) <= 64
        or value[0] not in SAFE_NAME_CHARS
        or any(character not in SAFE_NAME_CHARS for character in value)
    ):
        raise LocalExecutionError(
            "unsafe_identifier", f"{label} must use 1-64 safe characters"
        )
