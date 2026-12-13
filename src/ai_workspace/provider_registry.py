"""Validated provider catalog used by the execution planner.

The registry contains metadata only. Loading it never authenticates with a
provider, starts a subprocess, or sends content over the network.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from pathlib import Path
import tomllib
from typing import Any, Iterable, Mapping


PROVIDER_ADAPTERS = ("chatgpt", "gemini-cli", "local", "local-llm")
MODE_VALUES = ("fast", "balanced", "quality")
ACCOUNTING_VALUES = (
    "provider-reported",
    "estimated-energy-and-runtime",
    "local-zero-cost",
)


class ProviderConfigError(ValueError):
    """Raised when provider configuration is incomplete or unsafe."""


@dataclass(frozen=True, slots=True)
class ProviderDescriptor:
    """Sanitized provider capabilities and operating constraints."""

    name: str
    adapter: str
    enabled: bool
    remote: bool
    requires_network: bool
    cost_accounting: str
    capabilities: tuple[str, ...]
    supported_modes: tuple[str, ...]
    max_context_tokens: int

    def to_dict(self) -> dict[str, Any]:
        result = asdict(self)
        result["capabilities"] = list(self.capabilities)
        result["supported_modes"] = list(self.supported_modes)
        return result


class ProviderRegistry:
    """Load, validate, and query the configured execution providers."""

    def __init__(self, config: Mapping[str, Any]) -> None:
        self.config = config
        self._providers = self._validate_and_build()

    @classmethod
    def from_file(cls, path: str | Path) -> "ProviderRegistry":
        with Path(path).open("rb") as stream:
            return cls(tomllib.load(stream))

    @property
    def version(self) -> str:
        return str(self.config["registry"]["version"])

    def catalog(self, *, include_disabled: bool = False) -> tuple[ProviderDescriptor, ...]:
        providers = self._providers.values()
        if not include_disabled:
            providers = (provider for provider in providers if provider.enabled)
        return tuple(sorted(providers, key=lambda provider: provider.name))

    def get(self, name: str) -> ProviderDescriptor:
        try:
            return self._providers[name]
        except KeyError as error:
            raise KeyError(f"unknown provider: {name}") from error

    def candidates(
        self,
        mode: str,
        *,
        required_capabilities: Iterable[str] = (),
        allow_remote: bool = True,
    ) -> tuple[ProviderDescriptor, ...]:
        if mode not in MODE_VALUES:
            raise ValueError(f"unknown mode: {mode!r}; expected one of {MODE_VALUES}")
        required = frozenset(required_capabilities)
        priority = self.config["routing"][mode]["priority"]
        matches: list[ProviderDescriptor] = []
        for name in priority:
            provider = self._providers[name]
            if not provider.enabled or mode not in provider.supported_modes:
                continue
            if provider.remote and not allow_remote:
                continue
            if not required.issubset(provider.capabilities):
                continue
            matches.append(provider)
        return tuple(matches)

    def _validate_and_build(self) -> dict[str, ProviderDescriptor]:
        if set(self.config) != {"registry", "providers", "routing"}:
            raise ProviderConfigError(
                "provider config must contain exactly registry, providers, and routing"
            )
        version = self.config["registry"].get("version")
        if not isinstance(version, str) or not version.strip():
            raise ProviderConfigError("registry.version must be a non-empty string")
        raw_providers = self.config["providers"]
        if not isinstance(raw_providers, Mapping) or not raw_providers:
            raise ProviderConfigError("at least one provider is required")

        providers: dict[str, ProviderDescriptor] = {}
        for name, raw in raw_providers.items():
            if not isinstance(name, str) or not name or not name.replace("_", "").isalnum():
                raise ProviderConfigError(f"invalid provider name: {name!r}")
            if not isinstance(raw, Mapping):
                raise ProviderConfigError(f"provider {name} must be a table")
            providers[name] = self._build_provider(name, raw)

        routing = self.config["routing"]
        if set(routing) != set(MODE_VALUES):
            raise ProviderConfigError(f"routing modes must be exactly {MODE_VALUES}")
        for mode in MODE_VALUES:
            priority = routing[mode].get("priority")
            if not isinstance(priority, list) or not priority:
                raise ProviderConfigError(f"routing.{mode}.priority cannot be empty")
            if len(priority) != len(set(priority)):
                raise ProviderConfigError(f"routing.{mode}.priority contains duplicates")
            unknown = set(priority).difference(providers)
            if unknown:
                raise ProviderConfigError(
                    f"routing.{mode}.priority references unknown providers: {sorted(unknown)}"
                )
            enabled_for_mode = [
                providers[name]
                for name in priority
                if providers[name].enabled and mode in providers[name].supported_modes
            ]
            if not enabled_for_mode:
                raise ProviderConfigError(f"routing.{mode} has no enabled provider")
        return providers

    @staticmethod
    def _build_provider(name: str, raw: Mapping[str, Any]) -> ProviderDescriptor:
        required = {
            "adapter",
            "enabled",
            "remote",
            "requires_network",
            "cost_accounting",
            "capabilities",
            "supported_modes",
            "max_context_tokens",
        }
        missing = required.difference(raw)
        unknown = set(raw).difference(required)
        if missing or unknown:
            raise ProviderConfigError(
                f"provider {name} fields invalid; missing={sorted(missing)}, "
                f"unknown={sorted(unknown)}"
            )
        adapter = raw["adapter"]
        if adapter not in PROVIDER_ADAPTERS:
            raise ProviderConfigError(f"provider {name} has unknown adapter {adapter!r}")
        for field in ("enabled", "remote", "requires_network"):
            if not isinstance(raw[field], bool):
                raise ProviderConfigError(f"provider {name}.{field} must be boolean")
        if not raw["remote"] and raw["requires_network"]:
            raise ProviderConfigError(
                f"provider {name} cannot require network when remote is false"
            )
        accounting = raw["cost_accounting"]
        if accounting not in ACCOUNTING_VALUES:
            raise ProviderConfigError(
                f"provider {name} has unknown cost accounting {accounting!r}"
            )
        capabilities = ProviderRegistry._string_tuple(
            name, "capabilities", raw["capabilities"]
        )
        modes = ProviderRegistry._string_tuple(
            name, "supported_modes", raw["supported_modes"]
        )
        unknown_modes = set(modes).difference(MODE_VALUES)
        if unknown_modes:
            raise ProviderConfigError(
                f"provider {name} has unknown modes: {sorted(unknown_modes)}"
            )
        context = raw["max_context_tokens"]
        if not isinstance(context, int) or isinstance(context, bool) or context <= 0:
            raise ProviderConfigError(
                f"provider {name}.max_context_tokens must be a positive integer"
            )
        return ProviderDescriptor(
            name=name,
            adapter=adapter,
            enabled=raw["enabled"],
            remote=raw["remote"],
            requires_network=raw["requires_network"],
            cost_accounting=accounting,
            capabilities=capabilities,
            supported_modes=modes,
            max_context_tokens=context,
        )

    @staticmethod
    def _string_tuple(name: str, field: str, value: Any) -> tuple[str, ...]:
        if (
            not isinstance(value, list)
            or not value
            or any(not isinstance(item, str) or not item.strip() for item in value)
        ):
            raise ProviderConfigError(
                f"provider {name}.{field} must be a non-empty string list"
            )
        if len(value) != len(set(value)):
            raise ProviderConfigError(f"provider {name}.{field} contains duplicates")
        return tuple(value)
