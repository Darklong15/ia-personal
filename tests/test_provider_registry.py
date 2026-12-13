from __future__ import annotations

from copy import deepcopy
from pathlib import Path
import tomllib
import unittest

from ai_workspace.provider_registry import ProviderConfigError, ProviderRegistry


ROOT = Path(__file__).resolve().parents[1]


class ProviderRegistryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.config_path = ROOT / "config" / "providers.toml"
        cls.registry = ProviderRegistry.from_file(cls.config_path)
        with cls.config_path.open("rb") as stream:
            cls.config = tomllib.load(stream)

    def test_catalog_contains_four_enabled_providers(self) -> None:
        self.assertEqual(
            ["chatgpt", "gemini_cli", "local", "local_llm"],
            [provider.name for provider in self.registry.catalog()],
        )

    def test_quality_routing_prefers_chatgpt(self) -> None:
        candidates = self.registry.candidates("quality", required_capabilities=["vision"])
        self.assertEqual(["chatgpt", "gemini_cli"], [item.name for item in candidates])

    def test_remote_providers_can_be_excluded(self) -> None:
        candidates = self.registry.candidates(
            "fast", required_capabilities=["private-context"], allow_remote=False
        )
        self.assertEqual(
            ["local_llm", "local"], [item.name for item in candidates]
        )

    def test_unknown_capability_returns_no_candidate(self) -> None:
        self.assertEqual((), self.registry.candidates("balanced", required_capabilities=["audio"]))

    def test_unknown_provider_is_rejected(self) -> None:
        with self.assertRaisesRegex(KeyError, "unknown provider"):
            self.registry.get("missing")

    def test_unknown_route_provider_is_rejected(self) -> None:
        config = deepcopy(self.config)
        config["routing"]["fast"]["priority"].append("missing")
        with self.assertRaisesRegex(ProviderConfigError, "unknown providers"):
            ProviderRegistry(config)

    def test_local_provider_cannot_require_network(self) -> None:
        config = deepcopy(self.config)
        config["providers"]["local"]["requires_network"] = True
        with self.assertRaisesRegex(ProviderConfigError, "cannot require network"):
            ProviderRegistry(config)

    def test_route_requires_enabled_provider(self) -> None:
        config = deepcopy(self.config)
        for provider in config["providers"].values():
            provider["enabled"] = False
        with self.assertRaisesRegex(ProviderConfigError, "has no enabled provider"):
            ProviderRegistry(config)


if __name__ == "__main__":
    unittest.main()
