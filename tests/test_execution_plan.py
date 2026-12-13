from __future__ import annotations

from pathlib import Path
import unittest

from ai_workspace.execution_plan import ExecutionPlanner, ExecutionRequirements
from ai_workspace.policy import AutomaticPolicy, BudgetUsage, TaskProfile
from ai_workspace.provider_registry import ProviderRegistry


ROOT = Path(__file__).resolve().parents[1]


class ExecutionPlannerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.planner = ExecutionPlanner(
            AutomaticPolicy.from_file(ROOT / "config" / "automatic.toml"),
            ProviderRegistry.from_file(ROOT / "config" / "providers.toml"),
        )

    def test_quality_task_routes_to_chatgpt_but_waits_for_approval(self) -> None:
        plan = self.planner.plan(
            TaskProfile(
                "high",
                "large",
                "advanced",
                critical=True,
                branch="feature/provider-orchestration",
            )
        )
        self.assertEqual("quality", plan.decision.mode)
        self.assertEqual("chatgpt", plan.primary_provider.name)
        self.assertFalse(plan.execution_allowed)
        self.assertFalse(plan.hard_stop)

    def test_approved_quality_task_can_execute(self) -> None:
        plan = self.planner.plan(
            TaskProfile(
                "high",
                "large",
                "advanced",
                critical=True,
                branch="feature/provider-orchestration",
            ),
            human_approved=True,
        )
        self.assertTrue(plan.execution_allowed)
        self.assertEqual(
            ["gemini_cli", "local_llm", "local"],
            [item.name for item in plan.fallback_providers],
        )

    def test_local_only_private_task_routes_to_local_llm(self) -> None:
        plan = self.planner.plan(
            TaskProfile(
                "low", "small", "basic", branch="feature/provider-orchestration"
            ),
            requirements=ExecutionRequirements(
                capabilities=("private-context",), allow_remote=False
            ),
        )
        self.assertTrue(plan.execution_allowed)
        self.assertEqual("local_llm", plan.primary_provider.name)
        self.assertEqual(["local"], [item.name for item in plan.fallback_providers])

    def test_missing_capability_is_a_hard_stop(self) -> None:
        plan = self.planner.plan(
            TaskProfile(
                "low", "small", "basic", branch="feature/provider-orchestration"
            ),
            requirements=ExecutionRequirements(capabilities=("audio",)),
        )
        self.assertTrue(plan.hard_stop)
        self.assertFalse(plan.execution_allowed)
        self.assertIsNone(plan.primary_provider)
        self.assertIn("no_provider_matches_requirements", plan.reasons)

    def test_context_limit_can_remove_local_candidate(self) -> None:
        plan = self.planner.plan(
            TaskProfile(
                "medium", "large", "advanced", branch="feature/provider-orchestration"
            ),
            BudgetUsage(estimated_input_tokens=35000, estimated_output_tokens=5000),
            requirements=ExecutionRequirements(
                capabilities=("private-context",), allow_remote=False
            ),
            human_approved=True,
        )
        self.assertTrue(plan.hard_stop)
        self.assertIsNone(plan.primary_provider)

    def test_required_provider_selects_compatible_remote_adapter(self) -> None:
        plan = self.planner.plan(
            TaskProfile(
                risk="medium",
                scope="medium",
                depth="standard",
                branch="feature/gemini-cli-execution",
            ),
            requirements=ExecutionRequirements(provider="gemini_cli"),
        )

        self.assertEqual("gemini_cli", plan.primary_provider.name)
        self.assertEqual((), plan.fallback_providers)

    def test_required_remote_provider_respects_local_only(self) -> None:
        plan = self.planner.plan(
            TaskProfile(
                risk="low",
                scope="small",
                depth="basic",
                branch="feature/gemini-cli-execution",
            ),
            requirements=ExecutionRequirements(
                provider="gemini_cli", allow_remote=False
            ),
        )

        self.assertTrue(plan.hard_stop)
        self.assertIsNone(plan.primary_provider)

    def test_blank_capability_is_rejected(self) -> None:
        with self.assertRaisesRegex(ValueError, "blank"):
            self.planner.plan(
                TaskProfile("low", "small", "basic"),
                requirements=ExecutionRequirements(capabilities=(" ",)),
            )


if __name__ == "__main__":
    unittest.main()
