"""Command-line interface for policy, skills, and provider planning."""

from __future__ import annotations

import argparse
from decimal import Decimal, InvalidOperation
import json
from pathlib import Path
import tomllib
from typing import Sequence

from .execution_audit import (
    APPROVAL_VALUES,
    STATUS_VALUES,
    AuditEvent,
    AuditLedgerError,
    AuditUsage,
    ExecutionAuditLedger,
)
from .execution_plan import ExecutionPlanner, ExecutionRequirements
from .policy import AutomaticPolicy, BudgetUsage, MODE_VALUES, TaskProfile
from .provider_adapters import (
    AdapterBoundaryError,
    DryRunExecutionBoundary,
    ExecutionRequest,
)
from .provider_registry import ProviderConfigError, ProviderRegistry
from .skill_registry import SkillRegistry, SkillRegistryError


ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG = ROOT / "config" / "automatic.toml"
DEFAULT_PROVIDERS_CONFIG = ROOT / "config" / "providers.toml"
DEFAULT_AUDIT_LEDGER = ROOT / ".ai-workspace" / "audit.jsonl"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ai-workspace")
    subparsers = parser.add_subparsers(dest="command", required=True)

    classify = subparsers.add_parser(
        "classify", help="clasifica una tarea y evalúa sus límites"
    )
    _add_policy_arguments(classify)

    plan = subparsers.add_parser(
        "plan", help="clasifica una tarea y selecciona proveedores compatibles"
    )
    _add_policy_arguments(plan)
    _add_routing_arguments(plan)

    dry_run = subparsers.add_parser(
        "dry-run", help="prepara una invocación sanitizada sin ejecutarla"
    )
    _add_policy_arguments(dry_run)
    _add_routing_arguments(dry_run)
    dry_run.add_argument("--task-id", required=True)
    dry_run.add_argument("--prompt-file", type=Path, required=True)

    audit = subparsers.add_parser(
        "audit", help="registra y verifica metadatos sanitizados de ejecución"
    )
    audit_commands = audit.add_subparsers(dest="audit_command", required=True)
    record = audit_commands.add_parser(
        "record", help="añade un evento sanitizado a la bitácora"
    )
    record.add_argument("--ledger", type=Path, default=DEFAULT_AUDIT_LEDGER)
    record.add_argument("--task-id", required=True)
    record.add_argument("--task-sha256", required=True)
    record.add_argument("--policy-version", default="1.0")
    record.add_argument("--provider", required=True)
    record.add_argument("--mode", choices=MODE_VALUES, required=True)
    record.add_argument("--status", choices=STATUS_VALUES, required=True)
    record.add_argument(
        "--approval-status", choices=APPROVAL_VALUES, default="not-required"
    )
    record.add_argument("--approval-reference")
    record.add_argument("--input-tokens", type=int, default=0)
    record.add_argument("--output-tokens", type=int, default=0)
    record.add_argument("--cache-read-tokens", type=int, default=0)
    record.add_argument("--cost-usd", default="0")
    record.add_argument("--rounds", type=int, default=0)
    record.add_argument("--agents", type=int, default=1)
    record.add_argument("--reason-code", action="append", default=[])
    record.add_argument("--summary-sha256")
    for command in ("verify", "summary"):
        audit_command = audit_commands.add_parser(command)
        audit_command.add_argument(
            "--ledger", type=Path, default=DEFAULT_AUDIT_LEDGER
        )
        if command == "summary":
            audit_command.add_argument("--month", required=True)

    providers = subparsers.add_parser(
        "providers", help="lista y valida proveedores de ejecución"
    )
    provider_commands = providers.add_subparsers(
        dest="providers_command", required=True
    )
    for command in ("list", "validate"):
        provider_command = provider_commands.add_parser(command)
        provider_command.add_argument(
            "--config", type=Path, default=DEFAULT_PROVIDERS_CONFIG
        )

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


def _add_policy_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument(
        "--risk", choices=("low", "medium", "high", "critical"), required=True
    )
    parser.add_argument(
        "--scope", choices=("small", "medium", "large"), required=True
    )
    parser.add_argument(
        "--depth", choices=("basic", "standard", "advanced"), required=True
    )
    parser.add_argument("--critical", action="store_true")
    parser.add_argument("--branch", default="develob")
    parser.add_argument("--external-write", action="store_true")
    parser.add_argument("--destructive-action", action="store_true")
    parser.add_argument("--secret-access", action="store_true")
    parser.add_argument("--estimated-input-tokens", type=int, default=0)
    parser.add_argument("--estimated-output-tokens", type=int, default=0)
    parser.add_argument("--estimated-cost-usd", type=float, default=0.0)
    parser.add_argument("--monthly-cost-to-date-usd", type=float, default=0.0)
    parser.add_argument("--human-approved", action="store_true")


def _add_routing_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--providers-config", type=Path, default=DEFAULT_PROVIDERS_CONFIG
    )
    parser.add_argument("--capability", action="append", default=[])
    parser.add_argument(
        "--local-only",
        action="store_true",
        help="prohíbe proveedores remotos para esta planificación",
    )


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "audit":
        return _run_audit(args)
    if args.command == "skills":
        return _run_skills(args)
    if args.command == "providers":
        return _run_providers(args)

    policy = AutomaticPolicy.from_file(args.config)
    task, usage = _policy_inputs(args)
    if args.command in {"plan", "dry-run"}:
        try:
            registry = ProviderRegistry.from_file(args.providers_config)
        except (OSError, ProviderConfigError, tomllib.TOMLDecodeError) as error:
            print(json.dumps({"error": str(error)}, indent=2, sort_keys=True))
            return 2
        execution_plan = ExecutionPlanner(policy, registry).plan(
            task,
            usage,
            requirements=ExecutionRequirements(
                capabilities=tuple(args.capability),
                allow_remote=not args.local_only,
            ),
            human_approved=args.human_approved,
        )
        if args.command == "plan":
            print(json.dumps(execution_plan.to_dict(), indent=2, sort_keys=True))
            return 0 if execution_plan.execution_allowed else 2
        try:
            prompt = _read_prompt(args.prompt_file)
            invocation = DryRunExecutionBoundary().prepare(
                execution_plan,
                ExecutionRequest(task_id=args.task_id, prompt=prompt),
            )
        except (OSError, UnicodeDecodeError, AdapterBoundaryError) as error:
            print(
                json.dumps(
                    {"error": str(error), "plan": execution_plan.to_dict()},
                    indent=2,
                    sort_keys=True,
                )
            )
            return 2
        print(
            json.dumps(
                {
                    "status": "prepared",
                    "executed": False,
                    "plan": execution_plan.to_dict(),
                    "invocation": invocation.to_dict(),
                },
                indent=2,
                sort_keys=True,
            )
        )
        return 0

    decision = policy.evaluate(task, usage, human_approved=args.human_approved)
    print(json.dumps(decision.to_dict(), indent=2, sort_keys=True))
    return 0 if decision.execution_allowed else 2


def _policy_inputs(args: argparse.Namespace) -> tuple[TaskProfile, BudgetUsage]:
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
    return task, usage


def _read_prompt(path: Path, *, max_bytes: int = 1_000_000) -> str:
    if not path.is_file():
        raise OSError(f"prompt file does not exist: {path}")
    if path.stat().st_size > max_bytes:
        raise AdapterBoundaryError(
            f"prompt file exceeds the {max_bytes}-byte dry-run limit"
        )
    return path.read_text(encoding="utf-8")


def _run_providers(args: argparse.Namespace) -> int:
    try:
        registry = ProviderRegistry.from_file(args.config)
    except (OSError, ProviderConfigError, tomllib.TOMLDecodeError) as error:
        print(
            json.dumps(
                {"valid": False, "error": str(error)}, indent=2, sort_keys=True
            )
        )
        return 2
    if args.providers_command == "validate":
        payload: object = {
            "valid": True,
            "registry_version": registry.version,
            "providers": len(registry.catalog(include_disabled=True)),
        }
    else:
        payload = [provider.to_dict() for provider in registry.catalog()]
    print(json.dumps(payload, indent=2, sort_keys=True))
    return 0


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


def _run_audit(args: argparse.Namespace) -> int:
    ledger = ExecutionAuditLedger(args.ledger)
    try:
        if args.audit_command == "verify":
            verification = ledger.verify()
            print(json.dumps(verification.to_dict(), indent=2, sort_keys=True))
            return 0 if verification.valid else 2
        if args.audit_command == "summary":
            payload = ledger.summary(args.month)
            print(json.dumps(payload, indent=2, sort_keys=True))
            return 0

        event = AuditEvent(
            task_id=args.task_id,
            task_sha256=args.task_sha256,
            policy_version=args.policy_version,
            provider=args.provider,
            mode=args.mode,
            status=args.status,
            approval_status=args.approval_status,
            approval_reference=args.approval_reference,
            usage=AuditUsage(
                input_tokens=args.input_tokens,
                output_tokens=args.output_tokens,
                cache_read_tokens=args.cache_read_tokens,
                cost_usd=Decimal(args.cost_usd),
                rounds=args.rounds,
                agents=args.agents,
            ),
            reason_codes=tuple(args.reason_code),
            summary_sha256=args.summary_sha256,
        )
        record = ledger.append(event)
    except (AuditLedgerError, InvalidOperation, OSError) as error:
        print(json.dumps({"error": str(error)}, indent=2, sort_keys=True))
        return 2
    print(
        json.dumps(
            {
                "recorded": True,
                "sequence": record["sequence"],
                "record_hash": record["record_hash"],
                "ledger": str(args.ledger),
            },
            indent=2,
            sort_keys=True,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
