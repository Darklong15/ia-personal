"""Deterministic classification, budget and approval policy.

This module deliberately does not call a model or execute tools. It produces an
auditable decision that an orchestrator must enforce before starting work.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from fnmatch import fnmatchcase
from pathlib import Path
import tomllib
from typing import Any, Mapping


RISK_VALUES = ("low", "medium", "high", "critical")
SCOPE_VALUES = ("small", "medium", "large")
DEPTH_VALUES = ("basic", "standard", "advanced")
MODE_VALUES = ("fast", "balanced", "quality")


class PolicyConfigError(ValueError):
    """Raised when policy configuration is incomplete or unsafe."""


@dataclass(frozen=True, slots=True)
class TaskProfile:
    risk: str
    scope: str
    depth: str
    critical: bool = False
    branch: str = "develob"
    external_write: bool = False
    destructive_action: bool = False
    secret_access: bool = False


@dataclass(frozen=True, slots=True)
class BudgetUsage:
    estimated_input_tokens: int = 0
    estimated_output_tokens: int = 0
    estimated_cost_usd: float = 0.0
    monthly_cost_to_date_usd: float = 0.0

    @property
    def estimated_total_tokens(self) -> int:
        return self.estimated_input_tokens + self.estimated_output_tokens


@dataclass(frozen=True, slots=True)
class ModeLimits:
    max_input_tokens: int
    max_output_tokens: int
    max_total_tokens: int
    max_cost_usd: float
    max_rounds: int
    max_parallel_agents: int
    summary_trigger_ratio: float
    cache_ttl_seconds: int


@dataclass(frozen=True, slots=True)
class Decision:
    mode: str
    score: int
    approval_required: bool
    execution_allowed: bool
    hard_stop: bool
    reasons: tuple[str, ...]
    limits: ModeLimits

    def to_dict(self) -> dict[str, Any]:
        result = asdict(self)
        result["reasons"] = list(self.reasons)
        return result


class AutomaticPolicy:
    """Load and evaluate the versioned automatic-mode configuration."""

    def __init__(self, config: Mapping[str, Any]) -> None:
        self.config = config
        self._validate_config()

    @classmethod
    def from_file(cls, path: str | Path) -> "AutomaticPolicy":
        with Path(path).open("rb") as stream:
            return cls(tomllib.load(stream))

    def evaluate(
        self,
        task: TaskProfile,
        usage: BudgetUsage | None = None,
        *,
        human_approved: bool = False,
    ) -> Decision:
        usage = usage or BudgetUsage()
        self._validate_task(task)
        self._validate_usage(usage)

        score = self._score(task)
        mode = self._select_mode(score, task.critical)
        limits = self._limits(mode)
        reasons = [f"classification_score={score}"]

        approval_reasons = self._approval_reasons(task)
        budget_reasons, hard_stop = self._budget_reasons(usage, limits)
        reasons.extend(approval_reasons)
        reasons.extend(budget_reasons)

        branch_allowed = any(
            fnmatchcase(task.branch, pattern)
            for pattern in self.config["workspace"]["allowed_branch_patterns"]
        )
        if not branch_allowed:
            hard_stop = True
            reasons.append(f"branch_not_allowed={task.branch}")

        approval_required = bool(approval_reasons or budget_reasons)
        execution_allowed = not hard_stop and (
            not approval_required or human_approved
        )
        if approval_required and not human_approved:
            reasons.append("waiting_for_human_approval")
        if human_approved and approval_required and not hard_stop:
            reasons.append("human_approval_recorded")

        return Decision(
            mode=mode,
            score=score,
            approval_required=approval_required,
            execution_allowed=execution_allowed,
            hard_stop=hard_stop,
            reasons=tuple(reasons),
            limits=limits,
        )

    def _score(self, task: TaskProfile) -> int:
        weights = self.config["weights"]
        score = (
            weights["risk"][task.risk]
            + weights["scope"][task.scope]
            + weights["depth"][task.depth]
        )
        if task.critical:
            score += weights["critical_bonus"]
        return score

    def _select_mode(self, score: int, critical: bool) -> str:
        classification = self.config["classification"]
        if critical and classification["critical_forces_quality"]:
            return "quality"
        if score >= classification["quality_min_score"]:
            return "quality"
        if score >= classification["balanced_min_score"]:
            return "balanced"
        return "fast"

    def _approval_reasons(self, task: TaskProfile) -> list[str]:
        approval = self.config["approval"]
        reasons: list[str] = []
        if task.risk in approval["risks"]:
            reasons.append(f"risk_requires_approval={task.risk}")
        if task.critical and approval["critical_always"]:
            reasons.append("critical_task")
        if task.scope == "large" and task.depth == "advanced" and approval["large_advanced"]:
            reasons.append("large_advanced_task")
        if task.external_write and approval["external_writes"]:
            reasons.append("external_write")
        if task.destructive_action and approval["destructive_actions"]:
            reasons.append("destructive_action")
        if task.secret_access and approval["secret_access"]:
            reasons.append("secret_access")
        return reasons

    def _budget_reasons(
        self, usage: BudgetUsage, limits: ModeLimits
    ) -> tuple[list[str], bool]:
        reasons: list[str] = []
        hard_stop = False
        if usage.estimated_input_tokens > limits.max_input_tokens:
            reasons.append("input_token_limit_exceeded")
        if usage.estimated_output_tokens > limits.max_output_tokens:
            reasons.append("output_token_limit_exceeded")
        if usage.estimated_total_tokens > limits.max_total_tokens:
            reasons.append("total_token_limit_exceeded")
        if usage.estimated_cost_usd > limits.max_cost_usd:
            reasons.append("run_cost_limit_exceeded")

        workspace = self.config["workspace"]
        projected_monthly = (
            usage.monthly_cost_to_date_usd + usage.estimated_cost_usd
        )
        monthly_limit = workspace["monthly_cost_limit_usd"]
        warning_at = monthly_limit * workspace["monthly_warning_ratio"]
        hard_stop_at = monthly_limit * workspace["hard_stop_ratio"]
        if projected_monthly >= warning_at:
            reasons.append("monthly_cost_warning")
        if projected_monthly >= hard_stop_at:
            reasons.append("monthly_cost_hard_stop")
            hard_stop = True
        return reasons, hard_stop

    def _limits(self, mode: str) -> ModeLimits:
        return ModeLimits(**self.config["modes"][mode])

    def _validate_task(self, task: TaskProfile) -> None:
        accepted = (
            ("risk", task.risk, RISK_VALUES),
            ("scope", task.scope, SCOPE_VALUES),
            ("depth", task.depth, DEPTH_VALUES),
        )
        for name, value, allowed in accepted:
            if value not in allowed:
                raise ValueError(f"unknown {name}: {value!r}; expected one of {allowed}")

    @staticmethod
    def _validate_usage(usage: BudgetUsage) -> None:
        if (
            usage.estimated_input_tokens < 0
            or usage.estimated_output_tokens < 0
            or usage.estimated_cost_usd < 0
            or usage.monthly_cost_to_date_usd < 0
        ):
            raise ValueError("budget usage values cannot be negative")

    def _validate_config(self) -> None:
        required = {
            "workspace",
            "classification",
            "weights",
            "modes",
            "approval",
            "security",
        }
        missing = required.difference(self.config)
        if missing:
            raise PolicyConfigError(f"missing configuration sections: {sorted(missing)}")

        modes = self.config["modes"]
        if set(modes) != set(MODE_VALUES):
            raise PolicyConfigError(f"modes must be exactly {MODE_VALUES}")
        balanced = self.config["classification"]["balanced_min_score"]
        quality = self.config["classification"]["quality_min_score"]
        if not 0 < balanced < quality:
            raise PolicyConfigError("classification thresholds must increase")
        if "main" not in self.config["workspace"]["protected_branches"]:
            raise PolicyConfigError("main must remain protected")
        allowed_patterns = self.config["workspace"]["allowed_branch_patterns"]
        if not allowed_patterns:
            raise PolicyConfigError("at least one execution branch pattern is required")
        if any(fnmatchcase("main", pattern) for pattern in allowed_patterns):
            raise PolicyConfigError("main cannot match an execution branch pattern")

        previous_tokens = previous_cost = -1
        for mode in MODE_VALUES:
            limits = self._limits(mode)
            if limits.max_total_tokens < (
                limits.max_input_tokens + limits.max_output_tokens
            ):
                raise PolicyConfigError(
                    f"{mode}.max_total_tokens cannot be smaller than input + output"
                )
            if not 0 < limits.summary_trigger_ratio < 1:
                raise PolicyConfigError(
                    f"{mode}.summary_trigger_ratio must be between 0 and 1"
                )
            if limits.max_total_tokens <= previous_tokens:
                raise PolicyConfigError("token limits must increase with mode quality")
            if limits.max_cost_usd <= previous_cost:
                raise PolicyConfigError("cost limits must increase with mode quality")
            previous_tokens = limits.max_total_tokens
            previous_cost = limits.max_cost_usd
