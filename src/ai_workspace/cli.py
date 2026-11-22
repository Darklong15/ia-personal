"""Command-line interface for the automatic policy."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Sequence

from .policy import AutomaticPolicy, BudgetUsage, TaskProfile
from .skill_registry import SkillRegistry, SkillRegistryError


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
    skills = subparsers.add_parser("skills", help="descubre y valida Agent Skills")
    skill_commands = skills.add_subparsers(dest="skills_command", required=True)
    for command in ("list", "validate", "show"):
        skill_command = skill_commands.add_parser(command)
        skill_command.add_argument(
            "--root", type=Path, default=Path(".agents") / "skills"
        )
        if command == "show":
            skill_command.add_argument("name")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "skills":
        return _run_skills(args)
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


def _run_skills(args: argparse.Namespace) -> int:
    registry = SkillRegistry([args.root])
    if args.skills_command == "validate":
        issues = registry.validate()
        errors = tuple(issue for issue in issues if issue.severity == "error")
        print(
            json.dumps(
                {
                    "valid": not errors,
                    "issues": [issue.to_dict() for issue in issues],
                },
                indent=2,
                sort_keys=True,
            )
        )
        return 0 if not errors else 2
    try:
        if args.skills_command == "list":
            payload = [metadata.to_dict() for metadata in registry.catalog()]
        else:
            payload = registry.load(args.name).to_dict()
    except (KeyError, SkillRegistryError) as error:
        print(json.dumps({"error": str(error)}, indent=2, sort_keys=True))
        return 2
    print(json.dumps(payload, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
