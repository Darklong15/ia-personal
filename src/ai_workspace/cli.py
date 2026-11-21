"""Command-line interface for the automatic policy."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Sequence

from .policy import AutomaticPolicy, BudgetUsage, TaskProfile


DEFAULT_CONFIG = Path(__file__).resolve().parents[2] / "config" / "automatic.toml"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ai-workspace")
    subparsers = parser.add_subparsers(dest="command", required=True)
    classify = subparsers.add_parser(
        "classify", help="clasifica una tarea y evalúa sus límites"
    )
    classify.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    classify.add_argument("--risk", choices=("low", "medium", "high", "critical"), required=True)
    classify.add_argument("--scope", choices=("small", "medium", "large"), required=True)
    classify.add_argument("--depth", choices=("basic", "standard", "advanced"), required=True)
    classify.add_argument("--critical", action="store_true")
    classify.add_argument("--branch", default="develob")
    classify.add_argument("--external-write", action="store_true")
    classify.add_argument("--destructive-action", action="store_true")
    classify.add_argument("--secret-access", action="store_true")
    classify.add_argument("--estimated-input-tokens", type=int, default=0)
    classify.add_argument("--estimated-output-tokens", type=int, default=0)
    classify.add_argument("--estimated-cost-usd", type=float, default=0.0)
    classify.add_argument("--monthly-cost-to-date-usd", type=float, default=0.0)
    classify.add_argument("--human-approved", action="store_true")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    policy = AutomaticPolicy.from_file(args.config)
    task = TaskProfile(
        risk=args.risk,
        scope=args.scope,
        depth=args.depth,
        critical=args.critical,
        branch=args.branch,
        external_write=args.external_write,
        destructive_action=args.destructive_action,
        secret_access=args.secret_access,
    )
    usage = BudgetUsage(
        estimated_input_tokens=args.estimated_input_tokens,
        estimated_output_tokens=args.estimated_output_tokens,
        estimated_cost_usd=args.estimated_cost_usd,
        monthly_cost_to_date_usd=args.monthly_cost_to_date_usd,
    )
    decision = policy.evaluate(task, usage, human_approved=args.human_approved)
    print(json.dumps(decision.to_dict(), indent=2, sort_keys=True))
    return 0 if decision.execution_allowed else 2


if __name__ == "__main__":
    raise SystemExit(main())
