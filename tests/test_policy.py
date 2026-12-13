from __future__ import annotations

from itertools import product
from pathlib import Path
import unittest

from ai_workspace.policy import AutomaticPolicy, BudgetUsage, TaskProfile


ROOT = Path(__file__).resolve().parents[1]


class AutomaticPolicyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.policy = AutomaticPolicy.from_file(ROOT / "config" / "automatic.toml")

    def test_requested_high_large_advanced_critical_case_is_quality(self) -> None:
        decision = self.policy.evaluate(
            TaskProfile(
                risk="high",
                scope="large",
                depth="advanced",
                critical=True,
            )
        )
        self.assertEqual("quality", decision.mode)
        self.assertTrue(decision.approval_required)
        self.assertFalse(decision.execution_allowed)
        self.assertFalse(decision.hard_stop)

    def test_human_approval_unlocks_critical_case(self) -> None:
        decision = self.policy.evaluate(
            TaskProfile("high", "large", "advanced", critical=True),
            human_approved=True,
        )
        self.assertTrue(decision.execution_allowed)
        self.assertIn("human_approval_recorded", decision.reasons)

    def test_small_low_basic_task_is_fast(self) -> None:
        decision = self.policy.evaluate(TaskProfile("low", "small", "basic"))
        self.assertEqual("fast", decision.mode)
        self.assertTrue(decision.execution_allowed)

    def test_typical_medium_task_is_balanced(self) -> None:
        decision = self.policy.evaluate(TaskProfile("medium", "medium", "standard"))
        self.assertEqual("balanced", decision.mode)

    def test_classification_is_monotonic(self) -> None:
        ranks = {"fast": 0, "balanced": 1, "quality": 2}
        risks = ("low", "medium", "high", "critical")
        scopes = ("small", "medium", "large")
        depths = ("basic", "standard", "advanced")
        for risk_index, scope_index, depth_index in product(
            range(len(risks)), range(len(scopes)), range(len(depths))
        ):
            baseline = self.policy.evaluate(
                TaskProfile(risks[risk_index], scopes[scope_index], depths[depth_index])
            )
            if risk_index + 1 < len(risks):
                higher = self.policy.evaluate(
                    TaskProfile(risks[risk_index + 1], scopes[scope_index], depths[depth_index])
                )
                self.assertGreaterEqual(ranks[higher.mode], ranks[baseline.mode])

    def test_run_limit_excess_needs_approval(self) -> None:
        decision = self.policy.evaluate(
            TaskProfile("low", "small", "basic"),
            BudgetUsage(estimated_input_tokens=9000),
        )
        self.assertTrue(decision.approval_required)
        self.assertFalse(decision.execution_allowed)
        self.assertIn("input_token_limit_exceeded", decision.reasons)

    def test_monthly_hard_limit_cannot_be_overridden(self) -> None:
        decision = self.policy.evaluate(
            TaskProfile("low", "small", "basic"),
            BudgetUsage(estimated_cost_usd=2.0, monthly_cost_to_date_usd=99.0),
            human_approved=True,
        )
        self.assertTrue(decision.hard_stop)
        self.assertFalse(decision.execution_allowed)
        self.assertIn("monthly_cost_hard_stop", decision.reasons)

    def test_main_is_blocked_even_with_human_approval(self) -> None:
        decision = self.policy.evaluate(
            TaskProfile("low", "small", "basic", branch="main"),
            human_approved=True,
        )
        self.assertTrue(decision.hard_stop)
        self.assertFalse(decision.execution_allowed)
        self.assertIn("branch_not_allowed=main", decision.reasons)

    def test_governed_work_branch_is_allowed(self) -> None:
        decision = self.policy.evaluate(
            TaskProfile("low", "small", "basic", branch="feature/add-provider")
        )
        self.assertFalse(decision.hard_stop)
        self.assertTrue(decision.execution_allowed)

    def test_unknown_branch_prefix_is_blocked(self) -> None:
        decision = self.policy.evaluate(
            TaskProfile("low", "small", "basic", branch="random-work")
        )
        self.assertTrue(decision.hard_stop)
        self.assertIn("branch_not_allowed=random-work", decision.reasons)

    def test_unknown_classification_is_rejected(self) -> None:
        with self.assertRaisesRegex(ValueError, "unknown risk"):
            self.policy.evaluate(TaskProfile("unknown", "small", "basic"))

    def test_negative_usage_is_rejected(self) -> None:
        with self.assertRaisesRegex(ValueError, "cannot be negative"):
            self.policy.evaluate(
                TaskProfile("low", "small", "basic"),
                BudgetUsage(estimated_cost_usd=-1),
            )


if __name__ == "__main__":
    unittest.main()
