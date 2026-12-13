from __future__ import annotations

from pathlib import Path
import unittest

from ai_workspace.execution_plan import ExecutionPlanner, ExecutionRequirements
from ai_workspace.policy import AutomaticPolicy, TaskProfile
from ai_workspace.provider_adapters import (
    AdapterBoundaryError,
    AdapterRegistry,
    DryRunExecutionBoundary,
    ExecutionRequest,
    MetadataOnlyAdapter,
)
from ai_workspace.provider_registry import ProviderRegistry


ROOT = Path(__file__).resolve().parents[1]


class ProviderAdapterTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.planner = ExecutionPlanner(
            AutomaticPolicy.from_file(ROOT / "config" / "automatic.toml"),
            ProviderRegistry.from_file(ROOT / "config" / "providers.toml"),
        )
        cls.boundary = DryRunExecutionBoundary()

    def test_builtin_registry_contains_expected_adapters(self) -> None:
        self.assertEqual(
            ("chatgpt", "gemini-cli", "local", "local-llm"),
            AdapterRegistry().names(),
        )

    def test_approved_plan_prepares_sanitized_chatgpt_invocation(self) -> None:
        plan = self.planner.plan(
            TaskProfile(
                "high",
                "large",
                "advanced",
                critical=True,
                branch="feature/provider-adapters",
            ),
            human_approved=True,
        )
        prompt = "Contenido privado de prueba"
        invocation = self.boundary.prepare(
            plan, ExecutionRequest("task-001", prompt)
        )
        payload = invocation.to_dict()
        self.assertEqual("chatgpt", payload["provider"])
        self.assertEqual("responses.create", payload["operation"])
        self.assertTrue(payload["dry_run"])
        self.assertNotIn(prompt, str(payload))
        self.assertEqual(64, len(payload["prompt_sha256"]))

    def test_pending_approval_is_rejected(self) -> None:
        plan = self.planner.plan(
            TaskProfile(
                "high",
                "large",
                "advanced",
                branch="feature/provider-adapters",
            )
        )
        with self.assertRaisesRegex(AdapterBoundaryError, "not authorized"):
            self.boundary.prepare(plan, ExecutionRequest("task-002", "test"))

    def test_local_only_plan_prepares_local_runtime(self) -> None:
        plan = self.planner.plan(
            TaskProfile(
                "low", "small", "basic", branch="feature/provider-adapters"
            ),
            requirements=ExecutionRequirements(
                capabilities=("private-context",), allow_remote=False
            ),
        )
        invocation = self.boundary.prepare(
            plan, ExecutionRequest("local-001", "private")
        )
        self.assertEqual("local_llm", invocation.provider)
        self.assertEqual("loopback-http", invocation.transport)
        self.assertFalse(invocation.remote)

    def test_blank_prompt_is_rejected(self) -> None:
        with self.assertRaisesRegex(AdapterBoundaryError, "blank"):
            ExecutionRequest("task-003", "  ")

    def test_request_repr_never_exposes_prompt(self) -> None:
        prompt = "secreto temporal"
        request = ExecutionRequest("task-005", prompt)
        self.assertNotIn(prompt, repr(request))

    def test_unsafe_task_id_is_rejected(self) -> None:
        with self.assertRaisesRegex(AdapterBoundaryError, "task_id"):
            ExecutionRequest("../escape", "test")

    def test_duplicate_adapter_is_rejected(self) -> None:
        adapter = MetadataOnlyAdapter("local", "local-runtime", "generate")
        with self.assertRaisesRegex(AdapterBoundaryError, "duplicate"):
            AdapterRegistry((adapter, adapter))

    def test_adapter_mismatch_is_rejected(self) -> None:
        provider = ProviderRegistry.from_file(
            ROOT / "config" / "providers.toml"
        ).get("local")
        adapter = MetadataOnlyAdapter("chatgpt", "https-api", "responses.create")
        with self.assertRaisesRegex(AdapterBoundaryError, "expects adapter"):
            adapter.prepare(
                provider,
                ExecutionRequest("task-004", "test"),
                mode="fast",
            )


if __name__ == "__main__":
    unittest.main()
