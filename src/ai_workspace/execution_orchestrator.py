"""Operational multi-provider orchestration with fail-closed controls.

The orchestrator coordinates already-authorized provider adapters.  It stores
only bounded metadata and hashes; prompts and provider responses remain
ephemeral at the adapter boundary.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from hashlib import sha256
import json
from pathlib import Path
import threading
from typing import Callable, Mapping, Protocol

from .approval_records import ApprovalAuthority, ApprovalRecord, ApprovalScope
from .execution_audit import AuditEvent, AuditExecution, AuditUsage, ExecutionAuditLedger
from .execution_plan import ExecutionPlan, ExecutionPlanner, ExecutionRequirements
from .local_execution import current_git_branch
from .policy import AutomaticPolicy, BudgetUsage, TaskProfile
from .provider_adapters import ExecutionRequest
from .provider_registry import ProviderDescriptor, ProviderRegistry
from .sanitized_cache import CacheKeyContext, CacheUsage, SanitizedCache


RECOVERABLE_REASON_CODES = frozenset(
    {
        "chatgpt_network_error",
        "chatgpt_retry_exhausted",
        "chatgpt_timeout",
        "gemini_execution_timed_out",
        "gemini_process_failed",
        "local_execution_timed_out",
        "local_process_failed",
        "local_llm_network_error",
        "local_llm_retry_exhausted",
        "local_llm_timeout",
    }
)


class ExecutionOrchestratorError(ValueError):
    """Raised when orchestration configuration is malformed."""


@dataclass(frozen=True, slots=True)
class AttemptUsage:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cost_usd: Decimal = Decimal("0")

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens

    def __post_init__(self) -> None:
        for name in ("input_tokens", "output_tokens", "cache_read_tokens"):
            value = getattr(self, name)
            if type(value) is not int or value < 0:
                raise ExecutionOrchestratorError(
                    f"{name} must be a non-negative integer"
                )
        if not self.cost_usd.is_finite() or self.cost_usd < 0:
            raise ExecutionOrchestratorError(
                "cost_usd must be a finite non-negative decimal"
            )

    def to_dict(self) -> dict[str, object]:
        return {
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cache_read_tokens": self.cache_read_tokens,
            "total_tokens": self.total_tokens,
            "cost_usd": _decimal_text(self.cost_usd),
        }


@dataclass(frozen=True, slots=True)
class AdapterAttempt:
    """Sanitized evidence returned by one operational adapter call."""

    status: str
    reason_code: str
    usage: AttemptUsage = AttemptUsage()
    evidence_sha256: str | None = None
    retryable: bool = False
    cancelled: bool = False
    timed_out: bool = False

    def __post_init__(self) -> None:
        if self.status not in {"succeeded", "failed", "blocked", "cancelled", "timed-out"}:
            raise ExecutionOrchestratorError(f"unsupported adapter status: {self.status}")
        if self.status == "succeeded" and not _is_sha256(self.evidence_sha256):
            raise ExecutionOrchestratorError(
                "successful adapter attempts require SHA-256 evidence"
            )
        if self.evidence_sha256 is not None and not _is_sha256(self.evidence_sha256):
            raise ExecutionOrchestratorError("adapter evidence must be SHA-256")
        if self.cancelled and self.status != "cancelled":
            raise ExecutionOrchestratorError("cancelled evidence requires cancelled status")
        if self.timed_out and self.status != "timed-out":
            raise ExecutionOrchestratorError("timeout evidence requires timed-out status")


class OperationalAdapter(Protocol):
    def execute(
        self,
        provider: ProviderDescriptor,
        task: TaskProfile,
        usage: BudgetUsage,
        request: ExecutionRequest,
        *,
        approval_authority: ApprovalAuthority | None,
        approval_record: ApprovalRecord | None,
        capabilities: tuple[str, ...],
        allow_remote: bool,
        cancel_event: threading.Event,
    ) -> AdapterAttempt:
        """Execute once and return sanitized, truthful evidence."""


@dataclass(frozen=True, slots=True)
class OrchestrationRules:
    allow_fallback: bool = False
    max_attempts_per_provider: int = 1

    def __post_init__(self) -> None:
        if type(self.allow_fallback) is not bool:
            raise ExecutionOrchestratorError("allow_fallback must be a boolean")
        if (
            type(self.max_attempts_per_provider) is not int
            or self.max_attempts_per_provider < 1
        ):
            raise ExecutionOrchestratorError(
                "max_attempts_per_provider must be a positive integer"
            )


@dataclass(frozen=True, slots=True)
class OrchestrationAttempt:
    provider: str
    ordinal: int
    provider_attempt: int
    kind: str
    status: str
    reason_code: str
    retryable: bool
    usage: AttemptUsage
    evidence_sha256: str | None
    audit_sequence: int

    def to_dict(self) -> dict[str, object]:
        return {
            "provider": self.provider,
            "ordinal": self.ordinal,
            "provider_attempt": self.provider_attempt,
            "kind": self.kind,
            "status": self.status,
            "reason_code": self.reason_code,
            "retryable": self.retryable,
            "usage": self.usage.to_dict(),
            "evidence_sha256": self.evidence_sha256,
            "audit_sequence": self.audit_sequence,
        }


@dataclass(frozen=True, slots=True)
class OrchestrationResult:
    status: str
    reason_code: str
    mode: str
    provider: str | None
    attempts: tuple[OrchestrationAttempt, ...]
    usage: AttemptUsage
    evidence_sha256: str | None = None

    @property
    def succeeded(self) -> bool:
        return self.status == "succeeded" and self.evidence_sha256 is not None

    def to_dict(self) -> dict[str, object]:
        return {
            "status": self.status,
            "reason_code": self.reason_code,
            "mode": self.mode,
            "provider": self.provider,
            "attempts": [attempt.to_dict() for attempt in self.attempts],
            "usage": self.usage.to_dict(),
            "evidence_sha256": self.evidence_sha256,
        }


UsageEstimator = Callable[[ProviderDescriptor, int, AttemptUsage], BudgetUsage]
BranchReader = Callable[[Path], str]
InteractiveApprovalIssuer = Callable[[ApprovalScope, str], ApprovalRecord | None]


class ExecutionOrchestrator:
    """Run a bounded provider route without weakening policy or approval scope."""

    def __init__(
        self,
        *,
        policy: AutomaticPolicy,
        providers: ProviderRegistry,
        adapters: Mapping[str, OperationalAdapter],
        audit_ledger: ExecutionAuditLedger,
        workspace_root: str | Path,
        usage_estimator: UsageEstimator | None = None,
        branch_reader: BranchReader = current_git_branch,
        cache: SanitizedCache | None = None,
        model_programs: Mapping[str, str] | None = None,
    ) -> None:
        self.policy = policy
        self.providers = providers
        self.adapters = dict(adapters)
        self.audit_ledger = audit_ledger
        self.workspace_root = Path(workspace_root)
        self.usage_estimator = usage_estimator
        self.branch_reader = branch_reader
        self.cache = cache
        self.model_programs = dict(model_programs or {})

    def execute(
        self,
        *,
        task: TaskProfile,
        usage: BudgetUsage,
        request: ExecutionRequest,
        requirements: ExecutionRequirements | None = None,
        rules: OrchestrationRules | None = None,
        approval_authority: ApprovalAuthority | None = None,
        approval_records: Mapping[str, ApprovalRecord] | None = None,
        interactive_approval_issuer: InteractiveApprovalIssuer | None = None,
        cancel_event: threading.Event | None = None,
        use_cache: bool = False,
    ) -> OrchestrationResult:
        requirements = requirements or ExecutionRequirements()
        rules = rules or OrchestrationRules()
        approvals = dict(approval_records or {})
        cancel = cancel_event or threading.Event()
        planner = ExecutionPlanner(self.policy, self.providers)
        plan = planner.plan(task, usage, requirements=requirements)
        if plan.hard_stop or plan.primary_provider is None:
            provider = plan.primary_provider
            plan_reason = (
                "monthly_cost_hard_stop"
                if "monthly_cost_hard_stop" in plan.reasons
                else "plan_hard_stop"
                if plan.hard_stop
                else "no_provider_available"
            )
            return self._stopped(
                plan,
                request,
                provider,
                "blocked",
                plan_reason,
                (),
            )

        route = (plan.primary_provider, *plan.fallback_providers)
        accumulated = AttemptUsage()
        attempts: list[OrchestrationAttempt] = []
        last_provider: ProviderDescriptor | None = None
        last_reason = "no_provider_available"

        for route_index, provider in enumerate(route):
            is_fallback = route_index > 0
            if is_fallback and not rules.allow_fallback:
                break
            rejection = self._fallback_rejection(
                provider,
                previous=last_provider,
                requirements=requirements,
                is_fallback=is_fallback,
            )
            if rejection is not None:
                last_reason = rejection
                self._append_control_event(
                    plan, request, provider, "blocked", rejection, "required", None
                )
                continue

            for provider_attempt in range(1, rules.max_attempts_per_provider + 1):
                ordinal = len(attempts) + 1
                kind = (
                    "fallback"
                    if is_fallback and provider_attempt == 1
                    else "retry"
                    if provider_attempt > 1
                    else "primary"
                )
                branch_reason = self._branch_rejection(task.branch)
                if branch_reason is not None:
                    return self._stopped(
                        plan,
                        request,
                        provider,
                        "blocked",
                        branch_reason,
                        tuple(attempts),
                    )
                if cancel.is_set():
                    return self._stopped(
                        plan,
                        request,
                        provider,
                        "cancelled",
                        "orchestration_cancelled",
                        tuple(attempts),
                    )

                estimate = self._estimate(provider, ordinal, accumulated, usage)
                projected = AttemptUsage(
                    input_tokens=accumulated.input_tokens + estimate.estimated_input_tokens,
                    output_tokens=accumulated.output_tokens + estimate.estimated_output_tokens,
                    cache_read_tokens=accumulated.cache_read_tokens,
                    cost_usd=accumulated.cost_usd
                    + Decimal(str(estimate.estimated_cost_usd)),
                )
                limit_reason = self._limit_rejection(plan, usage, projected, ordinal)
                if limit_reason is not None:
                    return self._stopped(
                        plan,
                        request,
                        provider,
                        "blocked",
                        limit_reason,
                        tuple(attempts),
                    )

                approval, approval_status, approval_reference, approval_reason = (
                    self._authorize_provider(
                        plan,
                        provider,
                        task,
                        estimate,
                        request,
                        requirements,
                        approval_authority,
                        approvals.get(provider.name),
                        interactive_approval_issuer,
                        require_signed=is_fallback or plan.decision.approval_required,
                        approval_reason=(
                            "fallback_approval_required"
                            if is_fallback
                            else "approval_required"
                        ),
                    )
                )
                if approval_reason is not None:
                    self._append_control_event(
                        plan,
                        request,
                        provider,
                        "blocked",
                        approval_reason,
                        approval_status,
                        approval_reference,
                    )
                    return OrchestrationResult(
                        status="blocked",
                        reason_code=approval_reason,
                        mode=plan.decision.mode,
                        provider=provider.name,
                        attempts=tuple(attempts),
                        usage=accumulated,
                    )

                projected_policy_usage = BudgetUsage(
                    estimated_input_tokens=projected.input_tokens,
                    estimated_output_tokens=projected.output_tokens,
                    estimated_cost_usd=float(projected.cost_usd),
                    monthly_cost_to_date_usd=usage.monthly_cost_to_date_usd,
                )
                decision = self.policy.evaluate(
                    task,
                    projected_policy_usage,
                    human_approved=approval is not None
                    or not plan.decision.approval_required,
                )
                if not decision.execution_allowed:
                    reason = (
                        "monthly_cost_hard_stop"
                        if decision.hard_stop
                        else "execution_not_authorized"
                    )
                    return self._stopped(
                        plan,
                        request,
                        provider,
                        "blocked",
                        reason,
                        tuple(attempts),
                    )

                adapter = self.adapters.get(provider.name)
                if adapter is None:
                    return self._stopped(
                        plan,
                        request,
                        provider,
                        "blocked",
                        "adapter_unavailable",
                        tuple(attempts),
                    )
                cache_key = None
                cache_read = False
                if use_cache and self.cache is not None:
                    cache_read = True
                    cache_key = self._cache_key(
                        plan, provider, task, request, requirements
                    )
                    cached = self.cache.read(cache_key)
                    if cached is not None:
                        outcome = AdapterAttempt(
                            status="succeeded",
                            reason_code="cache_hit",
                            usage=AttemptUsage(
                                cache_read_tokens=cached.usage.total_tokens,
                            ),
                            evidence_sha256=cached.evidence_sha256,
                        )
                        accumulated = _add_usage(accumulated, outcome.usage)
                        audit_sequence = self._append_attempt_event(
                            plan,
                            request,
                            provider,
                            outcome,
                            approval_status,
                            approval_reference,
                            "cache",
                            None,
                            extra_reasons=("cache_read",),
                        )
                        attempts.append(
                            OrchestrationAttempt(
                                provider=provider.name,
                                ordinal=ordinal,
                                provider_attempt=provider_attempt,
                                kind="cache",
                                status=outcome.status,
                                reason_code=outcome.reason_code,
                                retryable=False,
                                usage=outcome.usage,
                                evidence_sha256=outcome.evidence_sha256,
                                audit_sequence=audit_sequence,
                            )
                        )
                        return OrchestrationResult(
                            status="succeeded",
                            reason_code="cache_hit",
                            mode=plan.decision.mode,
                            provider=provider.name,
                            attempts=tuple(attempts),
                            usage=accumulated,
                            evidence_sha256=cached.evidence_sha256,
                        )
                try:
                    outcome = adapter.execute(
                        provider,
                        task,
                        estimate,
                        request,
                        approval_authority=approval_authority,
                        approval_record=approval,
                        capabilities=tuple(sorted(plan.required_capabilities)),
                        allow_remote=provider.remote and plan.allow_remote,
                        cancel_event=cancel,
                    )
                except Exception as error:  # Adapters fail closed at this boundary.
                    code = getattr(error, "code", "adapter_execution_error")
                    retryable = bool(getattr(error, "retryable", False))
                    outcome = AdapterAttempt(
                        status="failed",
                        reason_code=code if _safe_reason(code) else "adapter_execution_error",
                        retryable=retryable,
                    )

                accumulated = _add_usage(accumulated, outcome.usage)
                has_retry = (
                    outcome.retryable
                    and provider_attempt < rules.max_attempts_per_provider
                    and ordinal < plan.decision.limits.max_rounds
                )
                has_fallback = (
                    outcome.retryable
                    and rules.allow_fallback
                    and route_index + 1 < len(route)
                    and ordinal < plan.decision.limits.max_rounds
                )
                transition = (
                    "retry_planned"
                    if has_retry
                    else "fallback_planned"
                    if has_fallback
                    else None
                )
                audit_sequence = self._append_attempt_event(
                    plan,
                    request,
                    provider,
                    outcome,
                    approval_status,
                    approval_reference,
                    kind,
                    transition,
                    extra_reasons=("cache_read", "cache_miss")
                    if cache_read
                    else (),
                )
                attempts.append(
                    OrchestrationAttempt(
                        provider=provider.name,
                        ordinal=ordinal,
                        provider_attempt=provider_attempt,
                        kind=kind,
                        status=outcome.status,
                        reason_code=outcome.reason_code,
                        retryable=outcome.retryable,
                        usage=outcome.usage,
                        evidence_sha256=outcome.evidence_sha256,
                        audit_sequence=audit_sequence,
                    )
                )
                last_provider = provider
                last_reason = outcome.reason_code
                if outcome.status == "succeeded":
                    if cache_key is not None and self.cache is not None:
                        self.cache.write(
                            cache_key,
                            evidence_sha256=outcome.evidence_sha256 or "",
                            output_sha256=outcome.evidence_sha256 or "",
                            usage=CacheUsage(
                                input_tokens=outcome.usage.input_tokens,
                                output_tokens=outcome.usage.output_tokens,
                                cache_read_tokens=outcome.usage.cache_read_tokens,
                                cost_usd=outcome.usage.cost_usd,
                            ),
                            ttl_seconds=plan.decision.limits.cache_ttl_seconds,
                        )
                    return OrchestrationResult(
                        status="succeeded",
                        reason_code=outcome.reason_code,
                        mode=plan.decision.mode,
                        provider=provider.name,
                        attempts=tuple(attempts),
                        usage=accumulated,
                        evidence_sha256=outcome.evidence_sha256,
                    )
                if outcome.cancelled or outcome.status == "cancelled":
                    return OrchestrationResult(
                        status="cancelled",
                        reason_code=outcome.reason_code,
                        mode=plan.decision.mode,
                        provider=provider.name,
                        attempts=tuple(attempts),
                        usage=accumulated,
                    )
                if not outcome.retryable:
                    return OrchestrationResult(
                        status=outcome.status,
                        reason_code=outcome.reason_code,
                        mode=plan.decision.mode,
                        provider=provider.name,
                        attempts=tuple(attempts),
                        usage=accumulated,
                    )
                if ordinal >= plan.decision.limits.max_rounds and (
                    provider_attempt < rules.max_attempts_per_provider
                    or (rules.allow_fallback and route_index + 1 < len(route))
                ):
                    return self._stopped(
                        plan,
                        request,
                        provider,
                        "blocked",
                        "round_limit_exceeded",
                        tuple(attempts),
                    )
                if has_retry:
                    continue
                break

        return OrchestrationResult(
            status="blocked" if not attempts else "failed",
            reason_code=last_reason,
            mode=plan.decision.mode,
            provider=last_provider.name if last_provider is not None else None,
            attempts=tuple(attempts),
            usage=accumulated,
        )

    def _cache_key(
        self,
        plan: ExecutionPlan,
        provider: ProviderDescriptor,
        task: TaskProfile,
        request: ExecutionRequest,
        requirements: ExecutionRequirements,
    ) -> str:
        capabilities = tuple(sorted(plan.required_capabilities))
        return CacheKeyContext(
            policy_version=str(self.policy.config["workspace"]["policy_version"]),
            policy_sha256=_config_sha256(self.policy.config),
            registry_version=plan.registry_version,
            catalog_sha256=_config_sha256(self.providers.config),
            provider=provider.name,
            model_program=self.model_programs.get(provider.name, provider.adapter),
            mode=plan.decision.mode,
            capabilities=capabilities,
            allow_remote=requirements.allow_remote,
            private_context="private-context" in capabilities,
            local_only=not requirements.allow_remote,
            external_write=task.external_write,
            destructive_action=task.destructive_action,
            secret_access=task.secret_access,
            branch=task.branch,
            prompt_sha256=request.prompt_sha256,
        ).key()

    def _estimate(
        self,
        provider: ProviderDescriptor,
        ordinal: int,
        accumulated: AttemptUsage,
        baseline: BudgetUsage,
    ) -> BudgetUsage:
        if self.usage_estimator is None:
            return BudgetUsage(
                estimated_input_tokens=baseline.estimated_input_tokens,
                estimated_output_tokens=baseline.estimated_output_tokens,
                estimated_cost_usd=baseline.estimated_cost_usd,
                monthly_cost_to_date_usd=baseline.monthly_cost_to_date_usd
                + float(accumulated.cost_usd),
            )
        estimate = self.usage_estimator(provider, ordinal, accumulated)
        if not isinstance(estimate, BudgetUsage):
            raise ExecutionOrchestratorError(
                "usage estimator must return BudgetUsage"
            )
        return estimate

    def _branch_rejection(self, expected: str) -> str | None:
        active = self.branch_reader(self.workspace_root)
        if active == "main":
            return "main_forbidden"
        if active != expected:
            return "branch_mismatch"
        return None

    @staticmethod
    def _fallback_rejection(
        provider: ProviderDescriptor,
        *,
        previous: ProviderDescriptor | None,
        requirements: ExecutionRequirements,
        is_fallback: bool,
    ) -> str | None:
        if not is_fallback:
            return None
        private_context = "private-context" in requirements.capabilities
        if provider.remote and (private_context or not requirements.allow_remote):
            return "remote_fallback_forbidden"
        if previous is not None and not previous.remote and provider.remote:
            return "local_to_remote_fallback_forbidden"
        return None

    def _authorize_provider(
        self,
        plan: ExecutionPlan,
        provider: ProviderDescriptor,
        task: TaskProfile,
        usage: BudgetUsage,
        request: ExecutionRequest,
        requirements: ExecutionRequirements,
        authority: ApprovalAuthority | None,
        record: ApprovalRecord | None,
        interactive_approval_issuer: InteractiveApprovalIssuer | None,
        *,
        require_signed: bool,
        approval_reason: str,
    ) -> tuple[ApprovalRecord | None, str, str | None, str | None]:
        if not require_signed and record is None:
            return None, "not-required", None, None
        if authority is None:
            return None, "required", None, approval_reason
        scope = ApprovalScope(
            task_id=request.task_id,
            task_sha256=request.prompt_sha256,
            branch=task.branch,
            provider=provider.name,
            mode=plan.decision.mode,
            policy_version=str(self.policy.config["workspace"]["policy_version"]),
            registry_version=plan.registry_version,
            capabilities=_provider_capabilities(
                provider, tuple(sorted(plan.required_capabilities))
            ),
            allow_remote=provider.remote and requirements.allow_remote,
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
        if record is None and interactive_approval_issuer is not None:
            record = interactive_approval_issuer(scope, approval_reason)
        if record is None:
            return None, "required", None, approval_reason
        verification = authority.verify(record, scope)
        if not verification.valid:
            return None, "denied", record.approval_id, "approval_invalid"
        return record, "approved", record.approval_id, None

    def _limit_rejection(
        self,
        plan: ExecutionPlan,
        baseline: BudgetUsage,
        projected: AttemptUsage,
        ordinal: int,
    ) -> str | None:
        limits = plan.decision.limits
        if ordinal > limits.max_rounds:
            return "round_limit_exceeded"
        if projected.input_tokens > limits.max_input_tokens:
            return "input_token_limit_exceeded"
        if projected.output_tokens > limits.max_output_tokens:
            return "output_token_limit_exceeded"
        if projected.total_tokens > limits.max_total_tokens:
            return "total_token_limit_exceeded"
        if projected.cost_usd > Decimal(str(limits.max_cost_usd)):
            return "run_cost_limit_exceeded"
        workspace = self.policy.config["workspace"]
        hard_stop = Decimal(str(workspace["monthly_cost_limit_usd"])) * Decimal(
            str(workspace["hard_stop_ratio"])
        )
        monthly = Decimal(str(baseline.monthly_cost_to_date_usd)) + projected.cost_usd
        if monthly >= hard_stop:
            return "monthly_cost_hard_stop"
        return None

    def _append_attempt_event(
        self,
        plan: ExecutionPlan,
        request: ExecutionRequest,
        provider: ProviderDescriptor,
        outcome: AdapterAttempt,
        approval_status: str,
        approval_reference: str | None,
        kind: str,
        transition: str | None,
        extra_reasons: tuple[str, ...] = (),
    ) -> int:
        reasons = [outcome.reason_code, f"{kind}_attempt", *extra_reasons]
        if transition is not None:
            reasons.append(transition)
        record = self.audit_ledger.append(
            AuditEvent(
                task_id=request.task_id,
                task_sha256=request.prompt_sha256,
                policy_version=str(self.policy.config["workspace"]["policy_version"]),
                provider=provider.name,
                mode=plan.decision.mode,
                status=outcome.status,
                approval_status=approval_status,
                approval_reference=approval_reference,
                usage=AuditUsage(
                    input_tokens=outcome.usage.input_tokens,
                    output_tokens=outcome.usage.output_tokens,
                    cache_read_tokens=outcome.usage.cache_read_tokens,
                    cost_usd=outcome.usage.cost_usd,
                    rounds=1,
                    agents=1,
                ),
                reason_codes=tuple(reasons),
                summary_sha256=outcome.evidence_sha256,
                execution=AuditExecution(
                    exit_code=0 if outcome.status == "succeeded" else None,
                    timed_out=outcome.timed_out,
                    cancelled=outcome.cancelled,
                    stdout_sha256=outcome.evidence_sha256,
                ),
            )
        )
        return int(record["sequence"])

    def _append_control_event(
        self,
        plan: ExecutionPlan,
        request: ExecutionRequest,
        provider: ProviderDescriptor,
        status: str,
        reason: str,
        approval_status: str,
        approval_reference: str | None,
    ) -> int:
        record = self.audit_ledger.append(
            AuditEvent(
                task_id=request.task_id,
                task_sha256=request.prompt_sha256,
                policy_version=str(self.policy.config["workspace"]["policy_version"]),
                provider=provider.name,
                mode=plan.decision.mode,
                status=status,
                approval_status=approval_status,
                approval_reference=approval_reference,
                usage=AuditUsage(),
                reason_codes=(reason,),
                execution=AuditExecution(cancelled=status == "cancelled"),
            )
        )
        return int(record["sequence"])

    def _stopped(
        self,
        plan: ExecutionPlan,
        request: ExecutionRequest,
        provider: ProviderDescriptor | None,
        status: str,
        reason: str,
        attempts: tuple[OrchestrationAttempt, ...],
    ) -> OrchestrationResult:
        selected = provider or plan.primary_provider
        if selected is not None:
            self._append_control_event(
                plan,
                request,
                selected,
                status,
                reason,
                "required" if plan.decision.approval_required else "not-required",
                None,
            )
        return OrchestrationResult(
            status=status,
            reason_code=reason,
            mode=plan.decision.mode,
            provider=selected.name if selected is not None else None,
            attempts=attempts,
            usage=_sum_attempts(attempts),
        )


def adapter_attempt_from_result(
    result: object, estimated_usage: BudgetUsage
) -> AdapterAttempt:
    """Normalize one existing adapter result without exposing its response."""

    status = str(getattr(result, "status"))
    reason = str(getattr(result, "reason_code"))
    raw_usage = getattr(result, "usage", None)
    usage = AttemptUsage(
        input_tokens=int(
            getattr(raw_usage, "input_tokens", estimated_usage.estimated_input_tokens)
        ),
        output_tokens=int(
            getattr(raw_usage, "output_tokens", estimated_usage.estimated_output_tokens)
        ),
        cache_read_tokens=int(getattr(raw_usage, "cache_read_tokens", 0)),
        cost_usd=Decimal(
            str(getattr(raw_usage, "cost_usd", estimated_usage.estimated_cost_usd))
        ),
    )
    evidence = getattr(result, "output_sha256", None) or getattr(
        result, "stdout_sha256", None
    )
    return AdapterAttempt(
        status=status,
        reason_code=reason if _safe_reason(reason) else "adapter_execution_error",
        usage=usage,
        evidence_sha256=evidence,
        retryable=reason in RECOVERABLE_REASON_CODES,
        cancelled=bool(getattr(result, "cancelled", False)),
        timed_out=bool(getattr(result, "timed_out", False)),
    )


def _add_usage(left: AttemptUsage, right: AttemptUsage) -> AttemptUsage:
    return AttemptUsage(
        input_tokens=left.input_tokens + right.input_tokens,
        output_tokens=left.output_tokens + right.output_tokens,
        cache_read_tokens=left.cache_read_tokens + right.cache_read_tokens,
        cost_usd=left.cost_usd + right.cost_usd,
    )


def _sum_attempts(attempts: tuple[OrchestrationAttempt, ...]) -> AttemptUsage:
    total = AttemptUsage()
    for attempt in attempts:
        total = _add_usage(total, attempt.usage)
    return total


def _provider_capabilities(
    provider: ProviderDescriptor, capabilities: tuple[str, ...]
) -> tuple[str, ...]:
    if provider.remote:
        return capabilities
    return tuple(sorted(set((*capabilities, "private-context"))))


def _decimal_text(value: Decimal) -> str:
    normalized = format(value, "f")
    if "." in normalized:
        normalized = normalized.rstrip("0").rstrip(".")
    return normalized or "0"


def _config_sha256(value: Mapping[str, object]) -> str:
    payload = json.dumps(
        value, ensure_ascii=True, separators=(",", ":"), sort_keys=True
    ).encode("utf-8")
    return sha256(payload).hexdigest()


def _is_sha256(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(character in "0123456789abcdef" for character in value)
    )


def _safe_reason(value: object) -> bool:
    return (
        isinstance(value, str)
        and 1 <= len(value) <= 64
        and value[0].islower()
        and all(character.islower() or character.isdigit() or character in "._-" for character in value)
    )


def evidence_for_bytes(value: bytes) -> str:
    """Return safe success evidence for custom adapters."""

    return sha256(value).hexdigest()
