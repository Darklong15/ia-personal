"""Side-effect-free provider adapter boundary.

Adapters in this module prepare sanitized invocation metadata only. They do not
authenticate, start subprocesses, open sockets, or transmit prompt content.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from hashlib import sha256
import re
from typing import Any, Protocol

from .execution_plan import ExecutionPlan
from .provider_registry import ProviderDescriptor


TASK_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


class AdapterBoundaryError(ValueError):
    """Raised when a request cannot cross the provider boundary safely."""


@dataclass(frozen=True, slots=True)
class ExecutionRequest:
    """Ephemeral task content passed to an adapter preparation boundary."""

    task_id: str
    prompt: str = field(repr=False)

    def __post_init__(self) -> None:
        if not TASK_ID_PATTERN.fullmatch(self.task_id):
            raise AdapterBoundaryError(
                "task_id must be 1-64 safe characters and start with a letter or digit"
            )
        if not self.prompt.strip():
            raise AdapterBoundaryError("prompt cannot be blank")

    @property
    def prompt_sha256(self) -> str:
        return sha256(self.prompt.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class AdapterInvocation:
    """Sanitized dry-run description of a future provider call."""

    task_id: str
    provider: str
    adapter: str
    transport: str
    operation: str
    mode: str
    remote: bool
    requires_network: bool
    prompt_sha256: str
    prompt_bytes: int
    dry_run: bool = True

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class ProviderAdapter(Protocol):
    """Prepare one invocation without performing it."""

    name: str

    def prepare(
        self,
        provider: ProviderDescriptor,
        request: ExecutionRequest,
        *,
        mode: str,
    ) -> AdapterInvocation:
        """Return sanitized invocation metadata for a validated request."""


@dataclass(frozen=True, slots=True)
class MetadataOnlyAdapter:
    """Common implementation for adapters that only describe an invocation."""

    name: str
    transport: str
    operation: str

    def prepare(
        self,
        provider: ProviderDescriptor,
        request: ExecutionRequest,
        *,
        mode: str,
    ) -> AdapterInvocation:
        if provider.adapter != self.name:
            raise AdapterBoundaryError(
                f"provider {provider.name} expects adapter {provider.adapter}, not {self.name}"
            )
        if mode not in provider.supported_modes:
            raise AdapterBoundaryError(
                f"provider {provider.name} does not support mode {mode}"
            )
        return AdapterInvocation(
            task_id=request.task_id,
            provider=provider.name,
            adapter=self.name,
            transport=self.transport,
            operation=self.operation,
            mode=mode,
            remote=provider.remote,
            requires_network=provider.requires_network,
            prompt_sha256=request.prompt_sha256,
            prompt_bytes=len(request.prompt.encode("utf-8")),
        )


class AdapterRegistry:
    """Closed registry for supported provider adapters."""

    def __init__(self, adapters: tuple[ProviderAdapter, ...] | None = None) -> None:
        adapters = adapters or (
            MetadataOnlyAdapter("chatgpt", "https-api", "responses.create"),
            MetadataOnlyAdapter("gemini-cli", "subprocess", "gemini"),
            MetadataOnlyAdapter("local", "local-runtime", "generate"),
            MetadataOnlyAdapter(
                "local-llm", "loopback-http", "chat.completions.create"
            ),
        )
        self._adapters: dict[str, ProviderAdapter] = {}
        for adapter in adapters:
            if adapter.name in self._adapters:
                raise AdapterBoundaryError(f"duplicate adapter: {adapter.name}")
            self._adapters[adapter.name] = adapter

    def names(self) -> tuple[str, ...]:
        return tuple(sorted(self._adapters))

    def get(self, name: str) -> ProviderAdapter:
        try:
            return self._adapters[name]
        except KeyError as error:
            raise AdapterBoundaryError(f"unknown adapter: {name}") from error


class DryRunExecutionBoundary:
    """Enforce an execution plan before preparing provider metadata."""

    def __init__(self, adapters: AdapterRegistry | None = None) -> None:
        self.adapters = adapters or AdapterRegistry()

    def prepare(
        self, plan: ExecutionPlan, request: ExecutionRequest
    ) -> AdapterInvocation:
        if not plan.execution_allowed:
            raise AdapterBoundaryError("execution plan is not authorized")
        provider = plan.primary_provider
        if provider is None:
            raise AdapterBoundaryError("execution plan has no primary provider")
        if provider.remote and not plan.allow_remote:
            raise AdapterBoundaryError("remote provider is forbidden by the plan")
        adapter = self.adapters.get(provider.adapter)
        return adapter.prepare(provider, request, mode=plan.decision.mode)
