from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
import tempfile
import unittest

from ai_workspace.policy import AutomaticPolicy
from ai_workspace.sanitized_cache import CacheKeyContext, CacheUsage, SanitizedCache


ROOT = Path(__file__).resolve().parents[1]
EVIDENCE = sha256(b"sanitized evidence").hexdigest()
OUTPUT = sha256(b"private response that is never persisted").hexdigest()


class SanitizedCacheTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.now = datetime(2026, 12, 12, 12, 0, tzinfo=timezone.utc)
        self.cache = SanitizedCache(
            Path(self.temp.name) / ".ai-workspace" / "cache",
            clock=lambda: self.now,
        )
        self.policy = AutomaticPolicy.from_file(ROOT / "config" / "automatic.toml")
        self.context = CacheKeyContext(
            policy_version="1.0",
            policy_sha256=sha256(b"policy content").hexdigest(),
            registry_version="1.1",
            catalog_sha256=sha256(b"catalog content").hexdigest(),
            provider="local_llm",
            model_program="model:private-model",
            mode="fast",
            capabilities=("private-context",),
            allow_remote=False,
            private_context=True,
            local_only=True,
            external_write=False,
            destructive_action=False,
            secret_access=False,
            branch="feature/sanitized-cache",
            prompt_sha256=sha256(b"private prompt sentinel").hexdigest(),
        )

    def write(self, context: CacheKeyContext, ttl: int) -> str:
        key = context.key()
        self.cache.write(
            key,
            evidence_sha256=EVIDENCE,
            output_sha256=OUTPUT,
            usage=CacheUsage(
                input_tokens=12,
                output_tokens=5,
                cost_usd=Decimal("0.01"),
            ),
            ttl_seconds=ttl,
        )
        return key

    def test_mode_ttls_hit_then_expire_automatically(self) -> None:
        expected = {"fast": 3600, "balanced": 14400, "quality": 86400}
        for mode, ttl in expected.items():
            with self.subTest(mode=mode):
                self.now = datetime(2026, 12, 12, 12, 0, tzinfo=timezone.utc)
                context = replace(self.context, mode=mode)
                policy_ttl = self.policy.config["modes"][mode]["cache_ttl_seconds"]
                self.assertEqual(ttl, policy_ttl)
                key = self.write(context, policy_ttl)
                self.now += timedelta(seconds=ttl - 1)
                self.assertIsNotNone(self.cache.read(key))
                self.now += timedelta(seconds=1)
                self.assertIsNone(self.cache.read(key))

    def test_key_isolates_policy_provider_model_permissions_capabilities_and_content(self) -> None:
        original = self.context.key()
        variants = (
            replace(self.context, policy_version="1.1"),
            replace(self.context, policy_sha256=sha256(b"changed policy").hexdigest()),
            replace(self.context, registry_version="1.2"),
            replace(self.context, catalog_sha256=sha256(b"changed catalog").hexdigest()),
            replace(self.context, provider="chatgpt"),
            replace(self.context, model_program="model:other"),
            replace(
                self.context,
                allow_remote=True,
                local_only=False,
                private_context=False,
                capabilities=(),
            ),
            replace(self.context, external_write=True),
            replace(self.context, destructive_action=True),
            replace(self.context, secret_access=True),
            replace(self.context, capabilities=("private-context", "code")),
            replace(self.context, branch="feature/other"),
            replace(self.context, prompt_sha256=sha256(b"changed").hexdigest()),
        )
        keys = {variant.key() for variant in variants}
        self.assertEqual(len(variants), len(keys))
        self.assertNotIn(original, keys)

    def test_disk_entry_contains_no_prompt_response_secret_or_key_context(self) -> None:
        prompt = "private prompt sentinel"
        response = "private response that is never persisted"
        secret = "OPENAI_API_KEY=super-secret-value"
        key = self.write(self.context, 3600)
        payload = (self.cache.directory / f"{key}.json").read_text(encoding="utf-8")
        self.assertNotIn(prompt, payload)
        self.assertNotIn(response, payload)
        self.assertNotIn(secret, payload)
        self.assertNotIn(self.context.model_program, payload)
        self.assertNotIn(self.context.branch, payload)
        self.assertIn(EVIDENCE, payload)
        self.assertIn(OUTPUT, payload)

    def test_stats_and_clear_remove_only_cache_entry_files(self) -> None:
        self.write(self.context, 3600)
        unrelated = self.cache.directory / "keep.txt"
        unrelated.write_text("keep", encoding="utf-8")
        self.assertEqual(1, self.cache.stats()["entries"])
        self.assertEqual(1, self.cache.clear())
        self.assertTrue(unrelated.exists())
        self.assertEqual(0, self.cache.stats()["entries"])


if __name__ == "__main__":
    unittest.main()
