"""Compose policy decisions and provider capabilities into an execution plan.

Planning is intentionally side-effect free: it neither authenticates with a
provider nor invokes an adapter.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable

from .policy import AutomaticPolicy, BudgetUsage, Decision, TaskProfile
from .provider_registry import ProviderDescriptor, ProviderRegistry


@dataclass(frozen=True, slots=True)
class ExecutionRequirements:
    """Capabilities and data-boundary rules for one task."""

    capabilities: tuple[str, ...] = ()
    allow_remote: bool = True
    provider: str | None = None


@dataclass(frozen=True, slots=True)
class ExecutionPlan:
    """Auditable provider route combined with the automatic policy result."""

    decision: Decision
    registry_version: str
    primary_provider: ProviderDescriptor | None
    fallback_providers: tuple[ProviderDescriptor, ...]
    required_capabilities: tuple[str, ...]
    allow_remote: bool
    execution_allowed: bool
    hard_stop: bool
    reasons: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.decision.mode,
            "score": self.decision.score,
            "approval_required": self.decision.approval_required,
            "execution_allowed": self.execution_allowed,
            "hard_stop": self.hard_stop,
            "reasons": list(self.reasons),
            "limits": self.decision.to_dict()["limits"],
            "routing": {
                "registry_version": self.registry_version,
                "required_capabilities": list(self.required_capabilities),
                "allow_remote": self.allow_remote,
                "primary": (
                    self.primary_provider.to_dict()
                    if self.primary_provider is not None
                    else None
                ),
                "fallbacks": [
                    provider.to_dict() for provider in self.fallback_providers
                ],
            },
        }


class ExecutionPlanner:
    """Select a compatible provider without weakening policy controls."""

    def __init__(self, policy: AutomaticPolicy, providers: ProviderRegistry) -> None:
        self.policy = policy
        self.providers = providers

    def plan(
        self,
        task: TaskProfile,
        usage: BudgetUsage | None = None,
        *,
        requirements: ExecutionRequirements | None = None,
        human_approved: bool = False,
    ) -> ExecutionPlan:
        usage = usage or BudgetUsage()
        requirements = requirements or ExecutionRequirements()
        capabilities = self._normalize_capabilities(requirements.capabilities)
        decision = self.policy.evaluate(task, usage, human_approved=human_approved)
        candidates = self.providers.candidates(
            decision.mode,
            required_capabilities=capabilities,
            allow_remote=requirements.allow_remote,
        )
        candidates = tuple(
            provider
            for provider in candidates
            if usage.estimated_total_tokens <= provider.max_context_tokens
        )
        if requirements.provider is not None:
            candidates = tuple(
                provider
                for provider in candidates
                if provider.name == requirements.provider
            )
        reasons = list(decision.reasons)
        hard_stop = decision.hard_stop
        if not candidates:
            reasons.append("no_provider_matches_requirements")
            hard_stop = True
        execution_allowed = decision.execution_allowed and not hard_stop
        primary = candidates[0] if candidates else None
        fallbacks = candidates[1:] if candidates else ()
        return ExecutionPlan(
            decision=decision,
            registry_version=self.providers.version,
            primary_provider=primary,
            fallback_providers=fallbacks,
            required_capabilities=capabilities,
            allow_remote=requirements.allow_remote,
            execution_allowed=execution_allowed,
            hard_stop=hard_stop,
            reasons=tuple(reasons),
        )

    @staticmethod
    def _normalize_capabilities(capabilities: Iterable[str]) -> tuple[str, ...]:
        result: list[str] = []
        for capability in capabilities:
            normalized = capability.strip()
            if not normalized:
                raise ValueError("capabilities cannot contain blank values")
            if normalized not in result:
                result.append(normalized)
        return tuple(result)
