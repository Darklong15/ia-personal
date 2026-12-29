"""Command-line interface for policy, skills, and provider planning."""

from __future__ import annotations

import argparse
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from dataclasses import replace
from decimal import Decimal, InvalidOperation
from functools import partial
from importlib.util import find_spec
from io import StringIO
import json
from pathlib import Path
import sys
from threading import Event
import tomllib
from typing import Sequence
from uuid import uuid4

from .api_server import (
    ApiConfigurationError,
    ApiDependencyError,
    ApiServerConfig,
    build_api_core,
    create_fastapi_app,
    evaluate_api_configuration,
    run_uvicorn,
)
from .approval_records import (
    ApprovalAuthority,
    ApprovalRecordError,
    ApprovalScope,
    create_approval_key,
    read_approval_record,
    write_approval_record,
)
from .chatgpt_execution import (
    ChatGptConfig,
    ChatGptExecutionBoundary,
    ChatGptExecutionError,
)
from .conversation_bridge import (
    ConversationBridgeError,
    build_live_bridge,
    run_interactive_session,
    validate_live_configuration,
)
from .daily_brief import (
    DailyBriefError, build_daily_brief, build_focus_rescue, format_daily_brief,
    format_focus_rescue,
)
from .doctor import DoctorReport, run_doctor
from .execution_audit import (
    APPROVAL_VALUES,
    STATUS_VALUES,
    AuditEvent,
    AuditLedgerError,
    AuditUsage,
    ExecutionAuditLedger,
)
from .execution_plan import ExecutionPlan, ExecutionPlanner, ExecutionRequirements
from .file_organizer import (
    DEFAULT_MANIFESTS_DIR,
    DEFAULT_ORGANIZE_CONFIG,
    FileOrganizerError,
    apply_organization_plan,
    audit_directory,
    format_audit_report,
    plan_organization,
    review_plan_interactively,
    undo_organization_batch,
)
from .execution_orchestrator import (
    AdapterAttempt,
    ExecutionOrchestrator,
    OperationalAdapter,
    OrchestrationRules,
    adapter_attempt_from_result,
)
from .interactive_approval import InteractiveApproval
from .gemini_cli_execution import (
    GeminiCliConfig,
    GeminiCliExecutionBoundary,
    GeminiCliExecutionError,
)
from .lip_sync import wav_envelope
from .local_execution import (
    LocalExecutionBoundary,
    LocalExecutionCatalog,
    LocalExecutionError,
    current_git_branch,
)
from .local_llm_execution import (
    LocalLlmConfig,
    LocalLlmExecutionBoundary,
    LocalLlmExecutionError,
)
from .context_summaries import ContextSummaryError, load_summary, save_summary
from .local_memory import DEFAULT_MEMORY_ROOT, LocalMemory, LocalMemoryError
from .policy import AutomaticPolicy, BudgetUsage, MODE_VALUES, TaskProfile
from .provider_adapters import (
    AdapterBoundaryError,
    DryRunExecutionBoundary,
    ExecutionRequest,
)
from .provider_registry import ProviderConfigError, ProviderRegistry
from .sanitized_cache import SanitizedCache, SanitizedCacheError
from .skill_registry import SkillRegistry, SkillRegistryError
from .face_simulator import (
    DEFAULT_FACE_HOST,
    DEFAULT_FACE_PORT,
    FaceSimulatorConfig,
    FaceSimulatorError,
    FaceSimulatorServer,
)
from .face_style import CharacterPackRegistry, FACE_STYLE_PRESETS, FaceStyleError
from .launcher import (
    DEFAULT_HOST, DEFAULT_PORT, LauncherError, open_app_window, prepare_launch_plan, validate_desktop_address,
)
from .desktop_instance import DesktopRegistry
from .web_chat_ui import WebChatServer, WebChatSession
from .workspace_manager import WorkspaceError, WorkspaceManager
from .voice_emotion import (
    EMOTION_CATALOG,
    EMOTION_CONTRACT_VERSION,
    OPERATIONAL_STATES,
    VoiceEmotionContractError,
    create_expression_state,
)
from .voice_pipeline import (
    InMemoryVoiceAuditRecorder,
    QwenTtsError,
    VoiceConfig,
    VoiceConfigurationError,
    VoicePipeline,
    VoiceValidationError,
    build_tts_engine,
    checked_local_voice_path,
    prepare_local_v14,
)


ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG = ROOT / "config" / "automatic.toml"
DEFAULT_PROVIDERS_CONFIG = ROOT / "config" / "providers.toml"
DEFAULT_AUDIT_LEDGER = ROOT / ".ai-workspace" / "audit.jsonl"
DEFAULT_APPROVAL_KEY = ROOT / ".ai-workspace" / "approval.key"
DEFAULT_LOCAL_CONFIG = ROOT / "config" / "local_execution.toml"
DEFAULT_GEMINI_CONFIG = ROOT / "config" / "gemini_cli.toml"
DEFAULT_CHATGPT_CONFIG = ROOT / "config" / "chatgpt.toml"
DEFAULT_LOCAL_LLM_CONFIG = ROOT / "config" / "local_llm.toml"
DEFAULT_CACHE_DIR = ROOT / ".ai-workspace" / "cache"
DEFAULT_API_CONFIG = ROOT / "config" / "api_server.toml"
DEFAULT_VOICE_CONFIG = ROOT / "config" / "voice.toml"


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
    dry_run.add_argument("--approval-file", type=Path)
    dry_run.add_argument(
        "--approval-key-file", type=Path, default=DEFAULT_APPROVAL_KEY
    )

    local_run = subparsers.add_parser(
        "local-run", help="ejecuta un programa local autorizado y auditado"
    )
    _add_policy_arguments(local_run)
    local_run.add_argument(
        "--providers-config", type=Path, default=DEFAULT_PROVIDERS_CONFIG
    )
    local_run.add_argument(
        "--local-config", type=Path, default=DEFAULT_LOCAL_CONFIG
    )
    local_run.add_argument("--program", default="builtin_worker")
    local_run.add_argument("--task-id", required=True)
    local_run.add_argument("--prompt-file", type=Path, required=True)
    local_run.add_argument("--approval-file", type=Path)
    local_run.add_argument(
        "--approval-key-file", type=Path, default=DEFAULT_APPROVAL_KEY
    )
    local_run.add_argument(
        "--audit-ledger", type=Path, default=DEFAULT_AUDIT_LEDGER
    )
    local_run.add_argument("--simulate", action="store_true")

    gemini_run = subparsers.add_parser(
        "gemini-run", help="ejecuta Gemini CLI con autorización y auditoría"
    )
    _add_policy_arguments(gemini_run)
    _add_routing_arguments(gemini_run)
    gemini_run.add_argument(
        "--gemini-config", type=Path, default=DEFAULT_GEMINI_CONFIG
    )
    gemini_run.add_argument("--gemini-executable", type=Path)
    gemini_run.add_argument("--task-id", required=True)
    gemini_run.add_argument("--prompt-file", type=Path, required=True)
    gemini_run.add_argument("--approval-file", type=Path)
    gemini_run.add_argument(
        "--approval-key-file", type=Path, default=DEFAULT_APPROVAL_KEY
    )
    gemini_run.add_argument(
        "--audit-ledger", type=Path, default=DEFAULT_AUDIT_LEDGER
    )

    chatgpt_run = subparsers.add_parser(
        "chatgpt-run", help="ejecuta la API Responses con autorización y auditoría"
    )
    _add_policy_arguments(chatgpt_run)
    _add_routing_arguments(chatgpt_run)
    chatgpt_run.add_argument(
        "--chatgpt-config", type=Path, default=DEFAULT_CHATGPT_CONFIG
    )
    chatgpt_run.add_argument("--task-id", required=True)
    chatgpt_run.add_argument("--prompt-file", type=Path, required=True)
    chatgpt_run.add_argument("--approval-file", type=Path)
    chatgpt_run.add_argument(
        "--approval-key-file", type=Path, default=DEFAULT_APPROVAL_KEY
    )
    chatgpt_run.add_argument(
        "--audit-ledger", type=Path, default=DEFAULT_AUDIT_LEDGER
    )

    local_llm_run = subparsers.add_parser(
        "local-llm-run",
        help="ejecuta un LLM OpenAI-compatible limitado a loopback",
    )
    _add_policy_arguments(local_llm_run)
    _add_routing_arguments(local_llm_run)
    local_llm_run.add_argument(
        "--local-llm-config", type=Path, default=DEFAULT_LOCAL_LLM_CONFIG
    )
    local_llm_run.add_argument("--task-id", required=True)
    local_llm_run.add_argument("--prompt-file", type=Path, required=True)
    local_llm_run.add_argument("--approval-file", type=Path)
    local_llm_run.add_argument(
        "--approval-key-file", type=Path, default=DEFAULT_APPROVAL_KEY
    )
    local_llm_run.add_argument(
        "--audit-ledger", type=Path, default=DEFAULT_AUDIT_LEDGER
    )

    orchestrate = subparsers.add_parser(
        "orchestrate-run",
        help="coordina proveedores con reintentos y fallback gobernados",
    )
    _add_policy_arguments(orchestrate)
    _add_routing_arguments(orchestrate)
    orchestrate.add_argument("--task-id", required=True)
    orchestrate.add_argument("--prompt-file", type=Path, required=True)
    orchestrate.add_argument("--approval-file", type=Path, action="append", default=[])
    orchestrate.add_argument(
        "--approval-key-file", type=Path, default=DEFAULT_APPROVAL_KEY
    )
    orchestrate.add_argument(
        "--interactive-approval",
        action="store_true",
        help="solicita confirmación terminal y emite una aprobación HMAC efímera",
    )
    orchestrate.add_argument(
        "--audit-ledger", type=Path, default=DEFAULT_AUDIT_LEDGER
    )
    orchestrate.add_argument("--allow-fallback", action="store_true")
    orchestrate.add_argument("--max-attempts-per-provider", type=int, default=1)
    orchestrate.add_argument("--program", default="builtin_worker")
    orchestrate.add_argument("--simulate-local", action="store_true")
    orchestrate.add_argument(
        "--local-config", type=Path, default=DEFAULT_LOCAL_CONFIG
    )
    orchestrate.add_argument(
        "--local-llm-config", type=Path, default=DEFAULT_LOCAL_LLM_CONFIG
    )
    orchestrate.add_argument(
        "--gemini-config", type=Path, default=DEFAULT_GEMINI_CONFIG
    )
    orchestrate.add_argument("--gemini-executable", type=Path)
    orchestrate.add_argument(
        "--chatgpt-config", type=Path, default=DEFAULT_CHATGPT_CONFIG
    )
    cache_mode = orchestrate.add_mutually_exclusive_group()
    cache_mode.add_argument(
        "--use-cache",
        action="store_true",
        help="activa la caché local sanitizada para esta ejecución",
    )
    cache_mode.add_argument(
        "--no-cache",
        action="store_false",
        dest="use_cache",
        help="desactiva explícitamente la caché local (predeterminado)",
    )
    orchestrate.set_defaults(use_cache=False)
    orchestrate.add_argument("--cache-dir", type=Path, default=DEFAULT_CACHE_DIR)

    cache = subparsers.add_parser(
        "cache", help="consulta o limpia la caché local sanitizada"
    )
    cache_commands = cache.add_subparsers(dest="cache_command", required=True)
    for command in ("stats", "clear"):
        cache_command = cache_commands.add_parser(command)
        cache_command.add_argument("--cache-dir", type=Path, default=DEFAULT_CACHE_DIR)

    summary = subparsers.add_parser(
        "summary", help="guarda resúmenes estructurados y sanitizados"
    )
    summary_commands = summary.add_subparsers(
        dest="summary_command", required=True
    )
    summary_save = summary_commands.add_parser("save")
    summary_save.add_argument("--workspace", required=True)
    summary_save.add_argument("--input", type=Path, required=True)
    summary_save.add_argument(
        "--memory-root", type=Path, default=DEFAULT_MEMORY_ROOT
    )

    workspaces = subparsers.add_parser("workspaces", help="administra proyectos locales")
    workspace_commands = workspaces.add_subparsers(dest="workspace_command", required=True)
    create_workspace = workspace_commands.add_parser("create", help="crea un workspace local")
    create_workspace.add_argument("name")
    create_workspace.add_argument("--tone", choices=("work", "academic", "personal"), default="work")
    create_workspace.add_argument(
        "--privacy-level", choices=("public", "internal", "private-context", "local-only"),
        default="local-only",
    )
    create_workspace.add_argument("--allow-remote", action="store_true")
    create_workspace.add_argument("--repo-path", type=Path)
    set_workspace_repo = workspace_commands.add_parser("set-repo", help="actualiza el repositorio local")
    set_workspace_repo.add_argument("name")
    repo_option = set_workspace_repo.add_mutually_exclusive_group(required=True)
    repo_option.add_argument("--repo-path", type=Path)
    repo_option.add_argument("--clear", action="store_true")

    memory = subparsers.add_parser(
        "memory", help="indexa y busca memoria local sanitizada"
    )
    memory_commands = memory.add_subparsers(dest="memory_command", required=True)
    memory_index = memory_commands.add_parser("index")
    memory_index.add_argument("--workspace", required=True)
    memory_index.add_argument("--project-dir", type=Path, required=True)
    memory_index.add_argument("--memory-root", type=Path, default=DEFAULT_MEMORY_ROOT)
    memory_search = memory_commands.add_parser("search")
    memory_search.add_argument("--workspace", required=True)
    memory_search.add_argument("--query", required=True)
    memory_search.add_argument("--limit", type=int, default=10)
    memory_search.add_argument("--memory-root", type=Path, default=DEFAULT_MEMORY_ROOT)

    resume = subparsers.add_parser(
        "resume", help="muestra un panorama conciso del workspace"
    )
    resume.add_argument("--workspace", required=True)
    resume.add_argument("--memory-root", type=Path, default=DEFAULT_MEMORY_ROOT)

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

    approvals = subparsers.add_parser(
        "approvals", help="crea y verifica aprobaciones humanas firmadas"
    )
    approval_commands = approvals.add_subparsers(
        dest="approval_command", required=True
    )
    keygen = approval_commands.add_parser(
        "keygen", help="crea una clave local sin mostrarla"
    )
    keygen.add_argument("--key-file", type=Path, default=DEFAULT_APPROVAL_KEY)
    issue = approval_commands.add_parser(
        "issue", help="emite una aprobación para un contrato exacto"
    )
    issue.add_argument("--key-file", type=Path, default=DEFAULT_APPROVAL_KEY)
    issue.add_argument("--output", type=Path, required=True)
    issue.add_argument("--approver-reference", required=True)
    issue.add_argument("--expires-in-minutes", type=int, default=60)
    _add_approval_scope_arguments(issue)
    verify = approval_commands.add_parser(
        "verify", help="verifica firma, vigencia y alcance"
    )
    verify.add_argument("--key-file", type=Path, default=DEFAULT_APPROVAL_KEY)
    verify.add_argument("--record", type=Path, required=True)
    _add_approval_scope_arguments(verify)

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

    organize = subparsers.add_parser(
        "organize",
        help="organiza archivos locales con vista previa y reversión",
        description=(
            "La vista previa es el modo predeterminado. Para escanear, indica "
            "--source y --target como directorios existentes."
        ),
    )
    organize.add_argument("--source", type=Path, help="carpeta de entrada, sin recursión")
    organize.add_argument("--target", type=Path, help="carpeta raíz de destino existente")
    organize.add_argument("--config", type=Path, default=DEFAULT_ORGANIZE_CONFIG)
    organize.add_argument("--manifests-dir", type=Path, default=DEFAULT_MANIFESTS_DIR)
    organize.add_argument("--batch-id", help="identificador del lote para --undo")
    organize.add_argument("--json", action="store_true", help="emite el resultado como JSON")
    organize.add_argument("--profile", choices=("auto", "inbox", "media", "workspace", "project"), default="auto")
    organize.add_argument("--max-depth", type=int, default=3, help="positive audit depth")
    organize.add_argument("--clean-project-noise", action="store_true", help="opt in to root project noise cleanup")
    organize.add_argument("--smart", action="store_true", help="local-only semantic grouping or audit advice")
    organize.add_argument("--local-llm-config", type=Path, default=DEFAULT_LOCAL_LLM_CONFIG)
    organize.add_argument("--model", help="in-memory local LLM model override")
    organize_mode = organize.add_mutually_exclusive_group()
    organize_mode.add_argument("--audit", action="store_true", help="read-only directory audit")
    organize_mode.add_argument("--dry-run", action="store_true", help="muestra el plan sin escribir")
    organize_mode.add_argument("--apply", action="store_true", help="aplica sin pedir confirmación")
    organize_mode.add_argument("--interactive", action="store_true", help="revisa el plan antes de aplicar")
    organize_mode.add_argument("--undo", action="store_true", help="revierte el lote indicado o el último activo")

    brief = subparsers.add_parser("brief", help="read-only daily executive brief")
    rescue = subparsers.add_parser("rescue", help="read-only focus rescue plan")
    for command in (brief, rescue):
        command.add_argument("--workspace")
        command.add_argument("--workspaces-root", type=Path)
        command.add_argument("--memory-root", type=Path)
        command.add_argument("--troko-file", type=Path, default=Path(".ai-workspace/troko_state.json"))
        command.add_argument("--smart", action="store_true")
        command.add_argument("--local-llm-config", type=Path, default=Path("config/local_llm.toml"))
        command.add_argument("--model")
        command.add_argument("--json", action="store_true")
    brief.add_argument("--all", action="store_true")
    rescue.add_argument("--blocker")
    rescue.add_argument("--minutes", type=int, default=15)

    skills = subparsers.add_parser("skills", help="descubre y valida Agent Skills")
    skill_commands = skills.add_subparsers(dest="skills_command", required=True)
    for command in ("list", "validate", "show"):
        skill_command = skill_commands.add_parser(command)
        skill_command.add_argument(
            "--root", type=Path, default=Path(".agents") / "skills"
        )
        if command == "show":
            skill_command.add_argument("name")

    doctor = subparsers.add_parser(
        "doctor", help="diagnostica el entorno en modo de solo lectura"
    )
    doctor.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    doctor.add_argument(
        "--providers-config", type=Path, default=DEFAULT_PROVIDERS_CONFIG
    )
    doctor.add_argument(
        "--skills-root", type=Path, default=ROOT / ".agents" / "skills"
    )
    doctor.add_argument(
        "--local-llm-config", type=Path, default=DEFAULT_LOCAL_LLM_CONFIG
    )
    doctor.add_argument(
        "--gemini-config", type=Path, default=DEFAULT_GEMINI_CONFIG
    )
    doctor.add_argument(
        "--audit-ledger", type=Path, default=DEFAULT_AUDIT_LEDGER
    )
    doctor.add_argument("--gemini-executable", type=Path)
    doctor.add_argument("--check-live", action="store_true")

    api_serve = subparsers.add_parser(
        "api-serve", help="inicia la API local opcional con enlace fail-safe"
    )
    api_serve.add_argument("--config", type=Path, default=DEFAULT_API_CONFIG)
    api_serve.add_argument(
        "--audit-ledger", type=Path, default=DEFAULT_AUDIT_LEDGER
    )
    api_serve.add_argument(
        "--dry-run",
        action="store_true",
        help="evalúa configuración y enlace efectivo sin abrir sockets",
    )

    voice_status = subparsers.add_parser(
        "voice-status", help="valida la configuración de voz local opcional"
    )
    voice_status.add_argument("--voice-config", "--config", dest="config", type=Path)
    voice_status.add_argument(
        "--probe-v14", action="store_true", help="sintetiza una frase de prueba en RAM para comprobar V14",
    )

    voice_expression = subparsers.add_parser(
        "voice-expression", help="genera un contrato de expresión de voz sanitizado"
    )
    voice_expression.add_argument("--state", required=True)
    voice_expression.add_argument("--emotion", default="neutral")
    voice_expression.add_argument("--intensity", type=float, default=0.5)
    voice_expression.add_argument("--transition-ms", type=int, default=250)
    voice_expression.add_argument("--speaking", action="store_true")

    voice_simulate = subparsers.add_parser(
        "voice-simulate", help="simula STT y TTS en memoria sin dependencias"
    )
    voice_simulate.add_argument("--config", type=Path, default=DEFAULT_VOICE_CONFIG)

    face_simulate = subparsers.add_parser(
        "face-simulate", help="simula ojos digitales en una pantalla local de 240 x 240"
    )
    face_simulate.add_argument("--host", default=DEFAULT_FACE_HOST)
    face_simulate.add_argument("--port", default=DEFAULT_FACE_PORT)
    face_simulate.add_argument("--state", default="idle")
    face_simulate.add_argument("--emotion", default="neutral")
    face_simulate.add_argument("--preset", default="cyber_cyan", help="estilo visual inicial")
    face_simulate.add_argument("--shape", help="forma de ojos que sustituye la del preset")
    face_simulate.add_argument("--eyewear", help="lentes que sustituyen los del preset")
    face_simulate.add_argument("--headwear", help="accesorio superior que sustituye el del preset")
    face_simulate.add_argument(
        "--blush", dest="show_blush", action=argparse.BooleanOptionalAction,
        help="activa o desactiva el rubor del preset",
    )
    face_simulate.add_argument(
        "--mouth", dest="show_mouth", action=argparse.BooleanOptionalAction,
        help="activa o desactiva la boca del preset",
    )
    face_simulate.add_argument(
        "--packs-dir", type=Path,
        help="directorio de Character Packs (por defecto: packs locales o de referencia del proyecto)",
    )
    face_simulate.add_argument("--avatar-state-dir", type=Path, help="directorio local de estado de Avatar Studio")
    face_simulate.add_argument("--dry-run", action="store_true")
    face_simulate.add_argument("--no-browser", action="store_true")

    face_packs = subparsers.add_parser("face-packs", help="valida Character Packs locales")
    face_pack_commands = face_packs.add_subparsers(dest="face_packs_command", required=True)
    validate_packs = face_pack_commands.add_parser("validate", help="valida packs sin modificar archivos")
    validate_packs.add_argument("--packs-dir", type=Path,
                                help="directorio local de packs (por defecto: el del proyecto)")

    chat_live = subparsers.add_parser(
        "chat-live",
        help="inicia una conversación local con memoria, voz y rostro opcionales",
    )
    chat_live.add_argument(
        "--local-llm-config", type=Path, default=DEFAULT_LOCAL_LLM_CONFIG
    )
    chat_live.add_argument("--voice-config", type=Path)
    chat_live.add_argument("--model")
    chat_live.add_argument("--stt-model")
    chat_live.add_argument("--stt-device")
    chat_live.add_argument("--workspace")
    chat_live.add_argument("--skill", help="activa una skill al iniciar")
    chat_live.add_argument(
        "--skills-root", type=Path, help="directorio de skills (por defecto .agents/skills)"
    )
    chat_live.add_argument(
        "--profile", type=Path, help="perfil local (por defecto .ai-workspace/USER_PROFILE.md)"
    )
    chat_live.add_argument(
        "--notes-file", type=Path, help="notas locales (por defecto .ai-workspace/chat_memory.json)"
    )
    chat_live.add_argument(
        "--memory-root", type=Path, default=DEFAULT_MEMORY_ROOT
    )
    chat_live.add_argument(
        "--voice", choices=("off", "piper", "v14"), default="off"
    )
    chat_live.add_argument("--face-url", default="http://127.0.0.1:8766")
    chat_live.add_argument("--no-face", action="store_true")
    chat_live.add_argument("--dry-run", action="store_true")

    chat_ui = subparsers.add_parser("chat-ui", help="abre la consola web de chat local")
    chat_ui.add_argument("--host", default=DEFAULT_FACE_HOST)
    chat_ui.add_argument("--port", default=DEFAULT_FACE_PORT)
    chat_ui.add_argument("--no-browser", action="store_true")
    chat_ui.add_argument("--dry-run", action="store_true")
    chat_ui.add_argument("--model")
    chat_ui.add_argument("--voice", choices=("off", "piper", "v14"), default="off")
    chat_ui.add_argument("--stt-model")
    chat_ui.add_argument("--stt-device")
    chat_ui.add_argument("--skill")
    chat_ui.add_argument("--skills-root", type=Path)
    chat_ui.add_argument("--profile", type=Path)
    chat_ui.add_argument("--notes-file", type=Path)
    chat_ui.add_argument("--workspace")
    chat_ui.add_argument("--preset", default="cyber_cyan")
    chat_ui.add_argument("--shape")
    chat_ui.add_argument("--packs-dir", type=Path,
                         help="directorio local de packs (por defecto: el del proyecto)")
    chat_ui.add_argument("--avatar-state-dir", type=Path, help="directorio local de estado de Avatar Studio")
    chat_ui.add_argument("--local-llm-config", type=Path, default=DEFAULT_LOCAL_LLM_CONFIG)
    chat_ui.add_argument("--voice-config", type=Path)
    launch = subparsers.add_parser("launch", help="inicia IA Personal y detecta Ollama local")
    launch.add_argument("--host", default=DEFAULT_HOST)
    launch.add_argument("--port", type=int, default=DEFAULT_PORT)
    launch.add_argument("--model")
    launch.add_argument("--voice", choices=("off", "piper", "v14"), default="off")
    launch.add_argument("--window-mode", choices=("app", "tab"), default="app")
    launch.add_argument("--no-browser", action="store_true")
    launch.add_argument("--no-auto-ollama", action="store_true")
    launch.add_argument("--dry-run", action="store_true")
    launch.add_argument("--json", action="store_true")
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


def _add_approval_scope_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--task-id", required=True)
    parser.add_argument("--task-sha256", required=True)
    parser.add_argument("--branch", required=True)
    parser.add_argument("--provider", required=True)
    parser.add_argument("--mode", choices=MODE_VALUES, required=True)
    parser.add_argument("--policy-version", default="1.0")
    parser.add_argument("--registry-version", default="1.1")
    parser.add_argument("--capability", action="append", default=[])
    parser.add_argument("--local-only", action="store_true")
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
    parser.add_argument("--external-write", action="store_true")
    parser.add_argument("--destructive-action", action="store_true")
    parser.add_argument("--secret-access", action="store_true")
    parser.add_argument("--estimated-input-tokens", type=int, default=0)
    parser.add_argument("--estimated-output-tokens", type=int, default=0)
    parser.add_argument("--estimated-cost-usd", default="0")


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "chat-live":
        return _run_chat_live(args)
    if args.command == "launch":
        return _run_launch(args)
    if args.command == "chat-ui":
        return _run_chat_ui(args)
    if args.command == "face-simulate":
        return _run_face_simulate(args)
    if args.command == "face-packs":
        result = CharacterPackRegistry(args.packs_dir).validate()
        print(json.dumps(result, indent=2, sort_keys=True))
        if result["valid"]:
            return 0
        if any(issue["code"] == "packs_directory_missing" for issue in result["issues"]):
            return 1
        return 2
    if args.command == "voice-status":
        return _run_voice_status(args)
    if args.command == "voice-expression":
        return _run_voice_expression(args)
    if args.command == "voice-simulate":
        return _run_voice_simulate(args)
    if args.command == "api-serve":
        return _run_api_serve(args)
    if args.command == "doctor":
        return _run_doctor(args)
    if args.command == "cache":
        return _run_cache(args)
    if args.command == "summary":
        return _run_summary(args)
    if args.command == "workspaces":
        return _run_workspaces(args)
    if args.command == "memory":
        return _run_memory(args)
    if args.command == "resume":
        return _run_resume(args)
    if args.command == "orchestrate-run":
        return _run_orchestrate(args)
    if args.command == "local-llm-run":
        return _run_local_llm(args)
    if args.command == "chatgpt-run":
        return _run_chatgpt(args)
    if args.command == "gemini-run":
        return _run_gemini(args)
    if args.command == "local-run":
        return _run_local(args)
    if args.command == "approvals":
        return _run_approvals(args)
    if args.command == "audit":
        return _run_audit(args)
    if args.command in {"brief", "rescue"}:
        return _run_daily_planning(args)
    if args.command == "organize":
        return _run_organize(args)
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
        planner = ExecutionPlanner(policy, registry)
        execution_plan = planner.plan(
            task,
            usage,
            requirements=ExecutionRequirements(
                capabilities=tuple(args.capability),
                allow_remote=not args.local_only,
            ),
            human_approved=args.human_approved if args.command == "plan" else False,
        )
        if args.command == "plan":
            print(json.dumps(execution_plan.to_dict(), indent=2, sort_keys=True))
            return 0 if execution_plan.execution_allowed else 2
        try:
            prompt = _read_prompt(args.prompt_file)
            request = ExecutionRequest(task_id=args.task_id, prompt=prompt)
            if execution_plan.decision.approval_required:
                if args.approval_file is None:
                    raise ApprovalRecordError(
                        "a signed approval record is required for this dry run"
                    )
                _verify_execution_approval(
                    args,
                    execution_plan,
                    request,
                    task,
                    usage,
                    policy_version=str(policy.config["workspace"]["policy_version"]),
                )
                execution_plan = planner.plan(
                    task,
                    usage,
                    requirements=ExecutionRequirements(
                        capabilities=tuple(args.capability),
                        allow_remote=not args.local_only,
                    ),
                    human_approved=True,
                )
            elif args.approval_file is not None:
                _verify_execution_approval(
                    args,
                    execution_plan,
                    request,
                    task,
                    usage,
                    policy_version=str(policy.config["workspace"]["policy_version"]),
                )
            invocation = DryRunExecutionBoundary().prepare(execution_plan, request)
        except (
            OSError,
            UnicodeDecodeError,
            AdapterBoundaryError,
            ApprovalRecordError,
        ) as error:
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


class _TransientAuditLedger:
    """Satisfy inner adapter contracts while the orchestrator owns persistence."""

    def __init__(self) -> None:
        self.sequence = 0

    def append(self, event: AuditEvent) -> dict[str, int]:
        del event
        self.sequence += 1
        return {"sequence": self.sequence}


class _BoundaryOperationalAdapter:
    def __init__(
        self,
        boundary: object,
        *,
        provider: str,
        program: str = "builtin_worker",
        simulate_local: bool = False,
        executable: Path | None = None,
    ) -> None:
        self.boundary = boundary
        self.provider = provider
        self.program = program
        self.simulate_local = simulate_local
        self.executable = executable

    def execute(
        self,
        provider: object,
        task: TaskProfile,
        usage: BudgetUsage,
        request: ExecutionRequest,
        *,
        approval_authority: ApprovalAuthority | None,
        approval_record: object | None,
        capabilities: tuple[str, ...],
        allow_remote: bool,
        cancel_event: object,
    ) -> AdapterAttempt:
        del provider
        common = {
            "approval_authority": approval_authority,
            "approval_record": approval_record,
            "capabilities": capabilities,
            "cancel_event": cancel_event,
        }
        if self.provider == "local":
            result = self.boundary.execute(
                task,
                usage,
                request,
                program_name=self.program,
                simulate=self.simulate_local,
                **common,
            )
        elif self.provider == "gemini_cli":
            result = self.boundary.execute(
                task,
                usage,
                request,
                allow_remote=allow_remote,
                executable=self.executable,
                **common,
            )
        else:
            result = self.boundary.execute(
                task,
                usage,
                request,
                allow_remote=allow_remote,
                **common,
            )
        return adapter_attempt_from_result(result, usage)


def _run_orchestrate(args: argparse.Namespace) -> int:
    try:
        policy = AutomaticPolicy.from_file(args.config)
        providers = ProviderRegistry.from_file(args.providers_config)
        prompt = _read_prompt(args.prompt_file)
        task, usage = _policy_inputs(args)
        request = ExecutionRequest(task_id=args.task_id, prompt=prompt)
        authority = (
            ApprovalAuthority.from_key_file(args.approval_key_file)
            if args.approval_file or args.interactive_approval
            else None
        )
        interactive_approval = (
            InteractiveApproval(authority).request
            if args.interactive_approval and authority is not None
            else None
        )
        approvals = {}
        for path in args.approval_file:
            record = read_approval_record(path)
            provider_name = record.scope.provider
            if provider_name in approvals:
                raise ApprovalRecordError(
                    f"duplicate approval for provider: {provider_name}"
                )
            approvals[provider_name] = record

        transient = _TransientAuditLedger()
        local_llm_config = LocalLlmConfig.from_file(
            args.local_llm_config, workspace_root=ROOT
        )
        local_llm_config = replace(
            local_llm_config,
            limits=replace(local_llm_config.limits, max_retries=0),
        )
        chatgpt_config = ChatGptConfig.from_file(
            args.chatgpt_config, workspace_root=ROOT
        )
        chatgpt_config = replace(
            chatgpt_config,
            limits=replace(chatgpt_config.limits, max_retries=0),
        )
        gemini_config = GeminiCliConfig.from_file(
            args.gemini_config, workspace_root=ROOT
        )
        adapters: dict[str, OperationalAdapter] = {
            "local": _BoundaryOperationalAdapter(
                LocalExecutionBoundary(
                    policy=policy,
                    providers=providers,
                    catalog=LocalExecutionCatalog.from_file(
                        args.local_config, workspace_root=ROOT
                    ),
                    audit_ledger=transient,
                ),
                provider="local",
                program=args.program,
                simulate_local=args.simulate_local,
            ),
            "local_llm": _BoundaryOperationalAdapter(
                LocalLlmExecutionBoundary(
                    policy=policy,
                    providers=providers,
                    config=local_llm_config,
                    audit_ledger=transient,
                ),
                provider="local_llm",
            ),
            "gemini_cli": _BoundaryOperationalAdapter(
                GeminiCliExecutionBoundary(
                    policy=policy,
                    providers=providers,
                    config=gemini_config,
                    audit_ledger=transient,
                ),
                provider="gemini_cli",
                executable=args.gemini_executable,
            ),
            "chatgpt": _BoundaryOperationalAdapter(
                ChatGptExecutionBoundary(
                    policy=policy,
                    providers=providers,
                    config=chatgpt_config,
                    audit_ledger=transient,
                ),
                provider="chatgpt",
            ),
        }
        result = ExecutionOrchestrator(
            policy=policy,
            providers=providers,
            adapters=adapters,
            audit_ledger=ExecutionAuditLedger(args.audit_ledger),
            workspace_root=ROOT,
            cache=SanitizedCache(args.cache_dir) if args.use_cache else None,
            model_programs={
                "local": f"program:{args.program}",
                "local_llm": f"model:{local_llm_config.model}",
                "gemini_cli": "program:"
                + (
                    str(args.gemini_executable.resolve())
                    if args.gemini_executable is not None
                    else "gemini-cli"
                ),
                "chatgpt": f"model:{chatgpt_config.model}",
            },
        ).execute(
            task=task,
            usage=usage,
            request=request,
            requirements=ExecutionRequirements(
                capabilities=tuple(args.capability),
                allow_remote=not args.local_only,
            ),
            rules=OrchestrationRules(
                allow_fallback=args.allow_fallback,
                max_attempts_per_provider=args.max_attempts_per_provider,
            ),
            approval_authority=authority,
            approval_records=approvals,
            interactive_approval_issuer=interactive_approval,
            use_cache=args.use_cache,
        )
    except (
        AdapterBoundaryError,
        ApprovalRecordError,
        AuditLedgerError,
        ChatGptExecutionError,
        GeminiCliExecutionError,
        LocalExecutionError,
        LocalLlmExecutionError,
        OSError,
        ProviderConfigError,
        SanitizedCacheError,
        UnicodeDecodeError,
        ValueError,
        tomllib.TOMLDecodeError,
    ) as error:
        code = getattr(error, "code", "orchestration_error")
        print(
            json.dumps(
                {"error": str(error), "error_code": code},
                indent=2,
                sort_keys=True,
            )
        )
        return 2
    print(json.dumps(result.to_dict(), indent=2, sort_keys=True))
    return 0 if result.succeeded else 2


def _run_cache(args: argparse.Namespace) -> int:
    cache = SanitizedCache(args.cache_dir)
    try:
        if args.cache_command == "stats":
            result: dict[str, object] = cache.stats()
        else:
            result = {"removed": cache.clear()}
    except SanitizedCacheError as error:
        print(json.dumps({"error": str(error)}, indent=2, sort_keys=True))
        return 2
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


def _run_summary(args: argparse.Namespace) -> int:
    try:
        summary = load_summary(args.input)
        if summary.workspace != args.workspace:
            raise ContextSummaryError(
                "input workspace does not match --workspace"
            )
        path = save_summary(summary, args.memory_root)
    except (ContextSummaryError, LocalMemoryError, OSError) as error:
        print(json.dumps({"error": str(error)}, indent=2, sort_keys=True))
        return 2
    print(
        json.dumps(
            {
                "saved": True,
                "workspace": summary.workspace,
                "task_id": summary.task_id,
                "path": str(path),
            },
            indent=2,
            sort_keys=True,
        )
    )
    return 0


def _run_memory(args: argparse.Namespace) -> int:
    try:
        memory = LocalMemory(args.memory_root, args.workspace)
        if args.memory_command == "index":
            files = memory.index_markdown(args.project_dir)
            payload = {
                "workspace": args.workspace,
                "indexed": len(files),
                "files": files,
            }
        else:
            matches = memory.search(args.query, limit=args.limit)
            payload = {
                "workspace": args.workspace,
                "matches": matches,
            }
    except (LocalMemoryError, ContextSummaryError, OSError) as error:
        print(json.dumps({"error": str(error)}, indent=2, sort_keys=True))
        return 2
    print(json.dumps(payload, indent=2, sort_keys=True))
    return 0


def _run_resume(args: argparse.Namespace) -> int:
    try:
        payload = LocalMemory(args.memory_root, args.workspace).resume()
    except (LocalMemoryError, ContextSummaryError, OSError) as error:
        print(json.dumps({"error": str(error)}, indent=2, sort_keys=True))
        return 2
    print(json.dumps(payload, indent=2, sort_keys=True))
    return 0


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


def _run_doctor(args: argparse.Namespace) -> int:
    report: DoctorReport = run_doctor(
        workspace_root=ROOT,
        policy_config=args.config,
        providers_config=args.providers_config,
        skills_root=args.skills_root,
        local_llm_config=args.local_llm_config,
        gemini_config=args.gemini_config,
        audit_ledger=args.audit_ledger,
        check_live=args.check_live,
        gemini_executable=args.gemini_executable,
    )
    print(json.dumps(report.to_dict(), indent=2, sort_keys=True))
    return report.exit_code


def _run_api_serve(args: argparse.Namespace) -> int:
    try:
        config = ApiServerConfig.from_file(args.config, workspace_root=ROOT)
        decision, token_configured = evaluate_api_configuration(config)
        if args.dry_run:
            payload = config.sanitized(
                decision, token_configured=token_configured
            )
            payload["dry_run"] = True
            print(json.dumps(payload, indent=2, sort_keys=True))
            return 0
        ledger = ExecutionAuditLedger(args.audit_ledger)
        core = build_api_core(
            config,
            workspace_root=ROOT,
            audit_ledger=ledger,
        )
        app = create_fastapi_app(core, enable_docs=config.enable_docs)
        payload = config.sanitized(
            core.bind_decision, token_configured=True
        )
        payload["dry_run"] = False
        print(json.dumps(payload, indent=2, sort_keys=True))
        run_uvicorn(
            app,
            host=core.bind_decision.effective_host,
            port=config.port,
        )
        return 0
    except (ApiConfigurationError, ApiDependencyError, OSError) as error:
        print(
            json.dumps(
                {"error": str(error), "started": False},
                indent=2,
                sort_keys=True,
            )
        )
        return 2


def _run_chat_live(args: argparse.Namespace) -> int:
    options = dict(
        local_llm_config=args.local_llm_config,
        **_desktop_voice_options(args.voice_config),
        model_override=args.model,
        stt_model_override=args.stt_model,
        stt_device_override=args.stt_device,
        workspace=args.workspace,
        memory_root=args.memory_root,
        voice_mode=args.voice,
        face_url=args.face_url,
        face_enabled=not args.no_face,
        workspace_root=ROOT,
        skills_root=args.skills_root,
        skill_name=args.skill,
        profile_path=args.profile,
        notes_file=args.notes_file,
    )
    try:
        if args.dry_run:
            result = validate_live_configuration(**options)
            print(json.dumps(result, indent=2, sort_keys=True))
            return 0
        bridge = build_live_bridge(**options)
        return run_interactive_session(bridge)
    except ConversationBridgeError as error:
        print(
            json.dumps(
                {"error": str(error), "error_code": error.code},
                indent=2,
                sort_keys=True,
            )
        )
        return 2


def _chat_remote_turn(
    provider: str, system: str, prompt: str, *, cancel: Event | None = None,
) -> str:
    label = {"gemini_cli": "Gemini CLI", "chatgpt": "ChatGPT"}[provider]
    if cancel is not None and cancel.is_set():
        raise ConversationBridgeError("chat_cancelled", "chat cancelled")
    try:
        branch = current_git_branch(ROOT)
        if branch == "main":
            raise ConversationBridgeError(
                "remote_provider_main_forbidden",
                f"{label} está bloqueado en la rama main.",
            )
        policy = AutomaticPolicy.from_file(DEFAULT_CONFIG)
        providers = ProviderRegistry.from_file(DEFAULT_PROVIDERS_CONFIG)
        ledger = ExecutionAuditLedger(DEFAULT_AUDIT_LEDGER)
        if provider == "gemini_cli":
            config = GeminiCliConfig.from_file(DEFAULT_GEMINI_CONFIG, workspace_root=ROOT)
            boundary = GeminiCliExecutionBoundary(
                policy=policy, providers=providers, config=config, audit_ledger=ledger
            )
            output_tokens = 512
        else:
            config = ChatGptConfig.from_file(DEFAULT_CHATGPT_CONFIG, workspace_root=ROOT)
            # A low/small/basic chat runs in fast mode. Budget and request the
            # same output cap so provider defaults cannot exceed that policy.
            output_tokens = min(
                config.limits.max_output_tokens, policy.config["modes"]["fast"]["max_output_tokens"]
            )
            config = replace(config, limits=replace(config.limits, max_output_tokens=output_tokens))
            boundary = ChatGptExecutionBoundary(
                policy=policy, providers=providers, config=config, audit_ledger=ledger
            )
        text = f"{system}\n\nMensaje del usuario:\n{prompt}"
        result = boundary.execute(
            task=TaskProfile(risk="low", scope="small", depth="basic", branch=branch),
            usage=BudgetUsage(
                estimated_input_tokens=len(text.encode("utf-8")),
                estimated_output_tokens=output_tokens,
                estimated_cost_usd=0.10 if provider == "chatgpt" else 0.0,
            ),
            request=ExecutionRequest(task_id=f"chat-{uuid4().hex}", prompt=text),
            capabilities=(),
            allow_remote=True,
            cancel_event=cancel,
        )
        if cancel is not None and cancel.is_set():
            raise ConversationBridgeError("chat_cancelled", "chat cancelled")
        if result.succeeded and result.response is not None:
            return result.response
        reason = result.reason_code
    except (ChatGptExecutionError, GeminiCliExecutionError) as error:
        reason = error.code
    except (OSError, ValueError, LocalExecutionError):
        reason = "invalid_configuration"

    if reason == "main_forbidden":
        raise ConversationBridgeError(
            "remote_provider_main_forbidden", f"{label} está bloqueado en la rama main."
        )
    if reason in {
        "approval_invalid", "approval_required", "branch_mismatch", "no_chatgpt_provider",
        "no_gemini_provider", "plan_hard_stop", "adapter_mismatch", "remote_required",
    }:
        raise ConversationBridgeError(
            "remote_provider_policy_denied", f"La política de ejecución bloqueó {label}."
        )
    if reason == "credential_missing":
        raise ConversationBridgeError(
            "chatgpt_credential_missing", "Falta OPENAI_API_KEY. Configúrala antes de iniciar chat-ui."
        )
    if reason in {"credential_invalid", "credential_rejected"}:
        raise ConversationBridgeError(
            "remote_provider_unconfigured", "Revisa que OPENAI_API_KEY sea válida y esté activa."
        )
    if reason == "executable_not_found":
        raise ConversationBridgeError(
            "gemini_executable_not_found",
            "No se encontró el ejecutable gemini. Instala Gemini CLI o configura executable_paths.",
        )
    if reason == "version_too_old":
        raise ConversationBridgeError(
            "gemini_version_too_old",
            "La versión de Gemini CLI es insuficiente. Actualízala a minimum_version o posterior.",
        )
    if reason in {"invalid_version", "version_check_failed"}:
        raise ConversationBridgeError(
            "gemini_version_check_failed",
            "No se pudo verificar la versión de Gemini CLI. Comprueba que gemini --version funcione.",
        )
    if reason in {
        "invalid_chatgpt_config", "invalid_configuration", "invalid_gemini_config",
        "unsafe_executable", "unsafe_workdir",
    }:
        raise ConversationBridgeError(
            "remote_provider_unconfigured", f"Revisa la configuración de {label}."
        )
    if provider == "gemini_cli":
        raise ConversationBridgeError(
            "gemini_execution_failed",
            "Gemini CLI falló durante el turno. Verifica la autenticación y que la ejecución "
            "en modo no interactivo funcione.",
        )
    raise ConversationBridgeError(
        "remote_provider_unavailable",
        f"{label} no completó el turno. Revisa su configuración o sesión de acceso.",
    )


def _run_workspaces(args: argparse.Namespace) -> int:
    manager = WorkspaceManager(DEFAULT_MEMORY_ROOT, ROOT / "docs" / "templates")
    try:
        if args.workspace_command == "create":
            manager.create(args.name, args.tone, args.privacy_level, args.allow_remote, args.repo_path)
        else:
            manager.set_repo_path(args.name, args.repo_path)
        print(json.dumps({"name": args.name, "repo_configured": args.repo_path is not None}))
    except WorkspaceError as error:
        print(json.dumps({"error": error.code}))
        return 2
    return 0


def _desktop_launch_plan(args: argparse.Namespace) -> tuple[dict, int]:
    llm_config = LocalLlmConfig.from_file(DEFAULT_LOCAL_LLM_CONFIG, workspace_root=ROOT)
    if llm_config.host != DEFAULT_HOST:
        raise LauncherError("invalid_host", "Configura Ollama en 127.0.0.1.")
    plan = prepare_launch_plan(
        host=args.host, port=args.port, model=args.model, voice=args.voice,
        auto_start=not args.no_auto_ollama, dry_run=args.dry_run,
        ollama_port=llm_config.port,
    )
    plan["window_mode"] = args.window_mode
    return plan, llm_config.port


def _run_launch(args: argparse.Namespace) -> int:
    try:
        if args.dry_run:
            plan, _ = _desktop_launch_plan(args)
            print(json.dumps(plan, indent=2, ensure_ascii=False))
            return 0
        validate_desktop_address(args.host, args.port)
        chat_args = build_parser().parse_args([
            "chat-ui", "--host", args.host, "--port", str(args.port),
            "--voice", args.voice,
            *(["--no-browser"] if args.no_browser else []),
        ])
        return _run_chat_ui(chat_args, launch_args=args)
    except LauncherError as error:
        if args.json or args.dry_run:
            print(json.dumps({"error": error.code, "message": str(error)}, ensure_ascii=False))
        else:
            print(str(error))
        return 2
    except LocalLlmExecutionError:
        print(json.dumps({"error": "invalid_local_llm_config", "message": "Revisa la configuración local de Ollama."}))
        return 2
    except KeyboardInterrupt:
        return 0


def _open_desktop_browser(url: str, launch_args: argparse.Namespace | None, *, background: bool) -> None:
    opener = open_app_window if launch_args is not None and launch_args.window_mode == "app" else _open_face_browser
    if background:
        from threading import Thread

        Thread(target=opener, args=(url,), daemon=True).start()
    else:
        opener(url)


def _build_desktop_server(
    config: FaceSimulatorConfig, options: dict[str, object], workspace: str | None,
    launch_llm_port: int | None = None,
) -> WebChatServer:
    manager = WorkspaceManager(DEFAULT_MEMORY_ROOT, ROOT / "docs" / "templates")
    # Managed context follows workspace selection rather than the original local client.
    bridge = build_live_bridge(
        **(options | {"workspace": None}),
        provider_executors={
            provider: partial(_chat_remote_turn, provider) for provider in ("gemini_cli", "chatgpt")
        },
        workspace_policy=manager.read_settings,
    )
    if launch_llm_port is not None and (
        bridge.chat_client.config.host != DEFAULT_HOST
        or bridge.chat_client.config.port != launch_llm_port
    ):
        raise ValueError("local LLM address changed")
    if workspace is not None:
        bridge.set_workspace(manager.read_context(workspace))
    session = WebChatSession(
        bridge, model=bridge.chat_client.config.model, expression=config.expression,
        workspace_manager=manager,
    )
    return WebChatServer(config, session)


def _run_chat_ui(
    args: argparse.Namespace, *, launch_args: argparse.Namespace | None = None,
) -> int:
    from .web_chat_ui import _model_name

    try:
        style = FACE_STYLE_PRESETS[args.preset]
        if args.shape is not None and args.shape != style.shape:
            style = replace(style, preset="custom", shape=args.shape)
        config = FaceSimulatorConfig(
            host=args.host, port=int(args.port), style=style, packs_dir=args.packs_dir,
            state_dir=getattr(args, "avatar_state_dir", None)
        )
        options = dict(
            local_llm_config=args.local_llm_config,
            **_desktop_voice_options(args.voice_config),
            model_override=None if args.model is None else _model_name(args.model),
            stt_model_override=args.stt_model,
            stt_device_override=args.stt_device,
            workspace=args.workspace,
            memory_root=DEFAULT_MEMORY_ROOT,
            voice_mode=args.voice,
            face_enabled=True,
            workspace_root=ROOT,
            skills_root=args.skills_root,
            skill_name=None if args.skill == "off" else args.skill,
            profile_path=args.profile,
            notes_file=args.notes_file,
        )
        if args.dry_run:
            result = validate_live_configuration(
                **options, face_url="http://127.0.0.1:8766"
            )
            result["local_llm"]["model"] = _model_name(result["local_llm"]["model"])
            result["web"] = config.to_dict()
            result["browser_opened"] = False
            print(json.dumps(result, indent=2, sort_keys=True))
            return 0
        registry = DesktopRegistry(DEFAULT_MEMORY_ROOT)
        launch_plan = None
        with ExitStack() as lifetime:
            with registry.locked():
                active = registry.find_active()
                if active is None:
                    launch_llm_port = None
                    if launch_args is not None:
                        launch_plan, launch_llm_port = _desktop_launch_plan(launch_args)
                        config = replace(config, port=launch_plan["port"])
                        options["model_override"] = launch_plan["selected_model"]
                    server = _build_desktop_server(config, options, args.workspace, launch_llm_port)
                    lifetime.callback(registry.remove, server.instance)
                    lifetime.enter_context(server)
                    registry.publish(server.instance)
            if active is not None:
                if launch_args is not None and not launch_args.json:
                    print(f"IA Personal ya está activa en {active.url}", flush=True)
                else:
                    result = {"url": active.url, "reused": True}
                    if launch_args is not None:
                        result.update(host=active.host, port=active.port, window_mode=launch_args.window_mode)
                    print(json.dumps(result), flush=True)
                if not args.no_browser:
                    _open_desktop_browser(active.url, launch_args, background=False)
                return 0
            if launch_plan is None:
                print(json.dumps({"url": server.url}), flush=True)
            elif launch_args.json:
                print(json.dumps(launch_plan | {"url": server.url, "reused": False}, ensure_ascii=False), flush=True)
            else:
                print(f"IA Personal lista en {server.url}", flush=True)
                print(f"Modelo: {launch_plan['selected_model']} | Voz: {launch_plan['voice']}", flush=True)
                for warning in launch_plan["warnings"]:
                    print(f"Aviso: {warning}", flush=True)
            if not args.no_browser:
                _open_desktop_browser(server.url, launch_args, background=True)
            server.serve_forever()
    except FaceSimulatorError as error:
        if str(error) == "could not bind the local simulator":
            print(json.dumps({"error": "port_in_use", "message": "No se pudo reservar el puerto local."}))
        else:
            print(json.dumps({"error": "No se pudo iniciar el chat local."}))
        return 2
    except ConversationBridgeError as error:
        print(json.dumps({"error": "No se pudo iniciar el chat local.", "error_code": error.code}))
        return 2
    except (LauncherError, LocalLlmExecutionError):
        raise
    except (OSError, KeyError, ValueError):
        print(json.dumps({"error": "No se pudo iniciar el chat local."}))
        return 2
    except KeyboardInterrupt:
        pass
    return 0


def _resolve_voice_config(explicit: Path | None) -> Path:
    if explicit is not None:
        return explicit
    local = DEFAULT_MEMORY_ROOT / "voice.local.toml"
    try:
        checked_local_voice_path(local)
    except FileNotFoundError:
        return DEFAULT_VOICE_CONFIG
    except (OSError, ValueError):
        pass  # Let the local config check report an inaccessible file.
    return local


def _desktop_voice_options(explicit: Path | None) -> dict[str, object]:
    return {
        "voice_config": _resolve_voice_config(explicit),
        "offline_voice": True,
        "piper_model_path": (explicit or DEFAULT_VOICE_CONFIG).parent / "piper.onnx",
    }


def _run_voice_status(args: argparse.Namespace) -> int:
    contract_metadata = {
        "emotion_contract_version": EMOTION_CONTRACT_VERSION,
        "emotions_count": len(EMOTION_CATALOG),
        "operational_states_count": len(OPERATIONAL_STATES),
    }
    dependencies = {
        "faster_whisper": _optional_module_available("faster_whisper"),
        "piper": _optional_module_available("piper"),
    }
    availability = {
        "qwen_tts": _optional_module_available("qwen_tts"),
        "dsp_numpy": _optional_module_available("numpy"),
        "cuda": _passive_cuda_available(),
    }
    try:
        path = checked_local_voice_path(_resolve_voice_config(args.config))
        config = VoiceConfig.from_file(path)
    except (OSError, ValueError) as error:
        code = error.code if isinstance(error, VoiceConfigurationError) else "invalid_voice_config"
        print(
            json.dumps(
                {
                    "valid": False,
                    "error": code,
                    "dependencies": dependencies,
                    "availability": availability,
                    **contract_metadata,
                },
                indent=2,
                sort_keys=True,
            )
        )
        return 2
    payload = config.sanitized()
    for key, public_values in {
        "language": {"es", "en"},
        "stt_model": {"tiny", "base", "small", "medium", "large", "large-v2", "large-v3", "turbo"},
        "stt_device": {"auto", "cpu", "cuda"},
        "tts_device": {"auto", "cpu", "cuda"},
        "tts_profile": {None, "jarvis_clasico", "v14_fusion_equilibrada"},
    }.items():
        if payload[key] not in public_values:
            payload[key] = "custom"
    v14, issues = prepare_local_v14(config, path, ROOT)
    if not availability["qwen_tts"]:
        issues.append("qwen_backend_unavailable")
    if not availability["dsp_numpy"]:
        issues.append("dsp_unavailable")
    if config.qwen_tts and config.qwen_tts.device.startswith("cuda") and not availability["cuda"]:
        issues.append("cuda_unavailable")
    probe = "not_requested"
    if args.probe_v14:
        probe = "blocked" if v14 is None or issues else _probe_local_v14(v14)
    payload.update(
        {
            "valid": True,
            "dependencies": dependencies,
            "availability": availability,
            "v14": {"issues": issues, "probe": probe},
            **contract_metadata,
        }
    )
    print(json.dumps(payload, indent=2, sort_keys=True))
    return 2 if args.probe_v14 and probe != "ok" else 0


def _probe_local_v14(config: VoiceConfig) -> str:
    try:
        # Third-party diagnostics can contain absolute paths. Keep stdout JSON-only.
        with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
            audio = build_tts_engine(config, local_files_only=True).synthesize("Prueba de voz local.")
        return "ok" if wav_envelope(audio) is not None else "invalid_audio"
    except QwenTtsError as error:
        return error.code
    except Exception:
        return "qwen_synthesis_failed"


def _open_face_browser(url: str) -> None:
    import webbrowser

    try:
        webbrowser.open(url)
    except (OSError, webbrowser.Error):
        # The CLI already printed the URL for manual use.
        pass


def _run_face_simulate(args: argparse.Namespace) -> int:
    try:
        try:
            port = int(args.port)
        except ValueError:
            raise FaceSimulatorError("port must be an integer") from None
        style = FACE_STYLE_PRESETS.get(args.preset)
        if style is None:
            raise FaceStyleError("preset is invalid")
        overrides = {
            field: value
            for field in ("shape", "eyewear", "headwear", "show_blush", "show_mouth")
            if (value := getattr(args, field)) is not None and value != getattr(style, field)
        }
        if overrides:
            style = replace(style, preset="custom", **overrides)
        config = FaceSimulatorConfig(
            style=style,
            packs_dir=args.packs_dir,
            state_dir=getattr(args, "avatar_state_dir", None),
            host=args.host,
            port=port,
            expression=create_expression_state(
                operational_state=args.state, emotion=args.emotion
            ),
        )
        if args.dry_run:
            print(json.dumps(config.to_dict(), indent=2, sort_keys=True))
            return 0
        with FaceSimulatorServer(config) as server:
            print(json.dumps({"url": server.url}), flush=True)
            if not args.no_browser:
                from threading import Thread

                Thread(target=_open_face_browser, args=(server.url,), daemon=True).start()
            server.serve_forever()
    except (FaceSimulatorError, FaceStyleError, VoiceEmotionContractError) as error:
        print(json.dumps({"error": str(error)}, indent=2, sort_keys=True))
        return 2
    except KeyboardInterrupt:
        pass
    return 0


def _run_voice_expression(args: argparse.Namespace) -> int:
    try:
        contract = create_expression_state(
            operational_state=args.state,
            emotion=args.emotion,
            intensity=args.intensity,
            transition_ms=args.transition_ms,
            speaking=args.speaking,
        )
    except VoiceEmotionContractError as error:
        print(json.dumps({"error": str(error)}, indent=2, sort_keys=True))
        return 2
    print(json.dumps(contract.to_dict(), indent=2, sort_keys=True))
    return 0


def _optional_module_available(name: str) -> bool:
    try:
        return find_spec(name) is not None
    except (ImportError, ModuleNotFoundError, ValueError):
        return False


def _passive_cuda_available() -> bool:
    if not _optional_module_available("torch"):
        return False
    try:
        import torch

        return bool(torch.cuda.is_available())
    except (AttributeError, ImportError, RuntimeError):
        return False


def _run_voice_simulate(args: argparse.Namespace) -> int:
    class SimulatedSttEngine:
        backend = "simulated_stt"

        def transcribe(self, audio_bytes: bytes, *, language: str) -> str:
            return "ciclo local determinista"

    class SimulatedTtsEngine:
        backend = "simulated_tts"

        def synthesize(self, text: str) -> bytes:
            return b"SIMULATED-WAV:" + text.encode("utf-8")

    try:
        config = VoiceConfig.from_file(args.config)
        audit = InMemoryVoiceAuditRecorder()
        pipeline = VoicePipeline(
            config,
            SimulatedSttEngine(),
            SimulatedTtsEngine(),
            audit,
        )
        stt = pipeline.transcribe_bytes(
            b"SIMULATED-PCM-VOICE", duration_ms=750
        )
        tts = pipeline.synthesize_text(stt.transcript)
    except (
        OSError,
        VoiceConfigurationError,
        VoiceValidationError,
        tomllib.TOMLDecodeError,
    ) as error:
        print(json.dumps({"error": str(error)}, indent=2, sort_keys=True))
        return 2
    print(
        json.dumps(
            {
                "simulated": True,
                "storage": "memory_only",
                "stt": stt.sanitized(),
                "tts": tts.sanitized(),
                "audit_events": [event.to_dict() for event in audit.events],
            },
            indent=2,
            sort_keys=True,
        )
    )
    return 0


def _run_daily_planning(args: argparse.Namespace) -> int:
    options = dict(
        workspace=args.workspace, workspaces_root=args.workspaces_root,
        memory_root=(DEFAULT_MEMORY_ROOT if args.memory_root is None and args.workspaces_root is None
                     else args.memory_root),
        troko_file=args.troko_file, smart=args.smart,
        local_llm_config=args.local_llm_config, model_override=args.model,
    )
    try:
        if args.command == "brief":
            result = build_daily_brief(include_all=args.all, **options)
            formatted = format_daily_brief(result)
        else:
            result = build_focus_rescue(blocker=args.blocker, minutes=args.minutes, **options)
            formatted = format_focus_rescue(result)
    except DailyBriefError as error:
        if args.json:
            print(json.dumps({"status": "error", "error": str(error)}))
        else:
            print(str(error), file=sys.stderr)
        return 2
    print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2) if args.json else formatted)
    return 0


def _run_organize(args: argparse.Namespace) -> int:
    preview = None
    report = None
    try:
        if args.smart and args.undo:
            raise FileOrganizerError("--smart cannot be combined with --undo")
        if args.clean_project_noise and (args.audit or args.undo):
            raise FileOrganizerError("--clean-project-noise cannot be combined with --audit or --undo")
        if args.audit:
            if args.source is None or args.batch_id is not None:
                raise FileOrganizerError("--audit requires --source and does not accept --batch-id")
            report = audit_directory(args.source, args.config, max_depth=args.max_depth, smart=args.smart,
                                     local_llm_config=args.local_llm_config, model_override=args.model)
            result = {"status": "audit", **report.to_dict()}
        elif args.undo:
            if args.source is not None or args.target is not None:
                raise FileOrganizerError("--undo obtiene el origen y destino del manifiesto")
            result = undo_organization_batch(args.manifests_dir, args.batch_id)
        else:
            if args.batch_id is not None:
                raise FileOrganizerError("--batch-id requiere --undo")
            if args.source is None or args.target is None:
                raise FileOrganizerError("El escaneo requiere --source y --target existentes")
            plan = plan_organization(args.source, args.target, args.config, profile=args.profile,
                                     clean_project_noise=args.clean_project_noise, smart=args.smart,
                                     local_llm_config=args.local_llm_config, model_override=args.model)
            if args.interactive:
                plan = review_plan_interactively(
                    plan, input_fn=input, output_stream=sys.stderr if args.json else sys.stdout
                )
            if plan is None:
                result = {"status": "cancelled"}
            elif args.apply or args.interactive:
                result = apply_organization_plan(plan, args.manifests_dir)
            else:
                preview = plan
                result = {"status": "preview", **plan.to_dict()}
    except FileOrganizerError as error:
        if args.json:
            print(json.dumps({"status": "error", "error": str(error)}, indent=2))
        else:
            print(f"Error de organización. {str(error)!r}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(result, indent=2))
    elif report is not None:
        print(format_audit_report(report))
    elif preview is not None:
        print(preview.to_table())
    else:
        print(f"Estado del organizador: {result['status']}")
        if result.get("batch_id"):
            print(f"Lote: {result['batch_id']}")
        if "operations" in result:
            print(f"Archivos movidos: {len(result['operations'])}")
        if "restored" in result:
            print(f"Archivos restaurados: {len(result['restored'])}")
        if "smart_reason" in result:
            print("Smart:", {key: result[key] for key in
                             ("smart_used", "smart_model", "smart_fallback", "smart_reason")})
        for warning in result.get("warnings", []):
            print(warning)
        for name in result.get("skipped_sensitive", []):
            print(f"Sensible omitido: {name!r}")
        for operation in result.get("skipped", []):
            print(f"Omitido {operation['destination']!r}. {operation['reason']!r}")
        if "error" in result:
            print(f"Error de organización. {result['error']!r}", file=sys.stderr)
    return int(result["status"] in {"apply_partial", "undo_partial", "cancelled"})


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


def _run_local(args: argparse.Namespace) -> int:
    try:
        policy = AutomaticPolicy.from_file(args.config)
        providers = ProviderRegistry.from_file(args.providers_config)
        catalog = LocalExecutionCatalog.from_file(
            args.local_config, workspace_root=ROOT
        )
        prompt = _read_prompt(args.prompt_file)
        task, usage = _policy_inputs(args)
        approval_record = (
            read_approval_record(args.approval_file)
            if args.approval_file is not None
            else None
        )
        approval_authority = (
            ApprovalAuthority.from_key_file(args.approval_key_file)
            if args.approval_file is not None
            else None
        )
        result = LocalExecutionBoundary(
            policy=policy,
            providers=providers,
            catalog=catalog,
            audit_ledger=ExecutionAuditLedger(args.audit_ledger),
        ).execute(
            task=task,
            usage=usage,
            request=ExecutionRequest(task_id=args.task_id, prompt=prompt),
            program_name=args.program,
            approval_authority=approval_authority,
            approval_record=approval_record,
            simulate=args.simulate,
        )
    except (
        AdapterBoundaryError,
        ApprovalRecordError,
        AuditLedgerError,
        LocalExecutionError,
        OSError,
        ProviderConfigError,
        UnicodeDecodeError,
        tomllib.TOMLDecodeError,
    ) as error:
        code = error.code if isinstance(error, LocalExecutionError) else "local_error"
        print(
            json.dumps(
                {"error": str(error), "error_code": code},
                indent=2,
                sort_keys=True,
            )
        )
        return 2
    print(json.dumps(result.to_dict(), indent=2, sort_keys=True))
    return 0 if result.succeeded else 2


def _run_gemini(args: argparse.Namespace) -> int:
    try:
        policy = AutomaticPolicy.from_file(args.config)
        providers = ProviderRegistry.from_file(args.providers_config)
        config = GeminiCliConfig.from_file(
            args.gemini_config, workspace_root=ROOT
        )
        prompt = _read_prompt(
            args.prompt_file, max_bytes=config.limits.max_input_bytes
        )
        task, usage = _policy_inputs(args)
        approval_record = (
            read_approval_record(args.approval_file)
            if args.approval_file is not None
            else None
        )
        approval_authority = (
            ApprovalAuthority.from_key_file(args.approval_key_file)
            if args.approval_file is not None
            else None
        )
        result = GeminiCliExecutionBoundary(
            policy=policy,
            providers=providers,
            config=config,
            audit_ledger=ExecutionAuditLedger(args.audit_ledger),
        ).execute(
            task=task,
            usage=usage,
            request=ExecutionRequest(task_id=args.task_id, prompt=prompt),
            approval_authority=approval_authority,
            approval_record=approval_record,
            capabilities=tuple(args.capability),
            allow_remote=not args.local_only,
            executable=args.gemini_executable,
        )
    except GeminiCliExecutionError as error:
        print(
            json.dumps(
                {"error": str(error), "error_code": error.code},
                indent=2,
                sort_keys=True,
            )
        )
        return 2
    except (
        AdapterBoundaryError,
        ApprovalRecordError,
        AuditLedgerError,
        OSError,
        ProviderConfigError,
        UnicodeDecodeError,
        tomllib.TOMLDecodeError,
    ):
        print(
            json.dumps(
                {
                    "error": "Gemini CLI execution could not be prepared",
                    "error_code": "gemini_execution_error",
                },
                indent=2,
                sort_keys=True,
            )
        )
        return 2
    print(json.dumps(result.to_dict(), indent=2, sort_keys=True))
    return 0 if result.succeeded else 2


def _run_chatgpt(args: argparse.Namespace) -> int:
    try:
        policy = AutomaticPolicy.from_file(args.config)
        providers = ProviderRegistry.from_file(args.providers_config)
        config = ChatGptConfig.from_file(
            args.chatgpt_config, workspace_root=ROOT
        )
        prompt = _read_prompt(
            args.prompt_file, max_bytes=config.limits.max_input_bytes
        )
        task, usage = _policy_inputs(args)
        approval_record = (
            read_approval_record(args.approval_file)
            if args.approval_file is not None
            else None
        )
        approval_authority = (
            ApprovalAuthority.from_key_file(args.approval_key_file)
            if args.approval_file is not None
            else None
        )
        result = ChatGptExecutionBoundary(
            policy=policy,
            providers=providers,
            config=config,
            audit_ledger=ExecutionAuditLedger(args.audit_ledger),
        ).execute(
            task=task,
            usage=usage,
            request=ExecutionRequest(task_id=args.task_id, prompt=prompt),
            approval_authority=approval_authority,
            approval_record=approval_record,
            capabilities=tuple(args.capability),
            allow_remote=not args.local_only,
        )
    except ChatGptExecutionError as error:
        print(
            json.dumps(
                {"error": str(error), "error_code": error.code},
                indent=2,
                sort_keys=True,
            )
        )
        return 2
    except (
        AdapterBoundaryError,
        ApprovalRecordError,
        AuditLedgerError,
        OSError,
        ProviderConfigError,
        UnicodeDecodeError,
        tomllib.TOMLDecodeError,
    ):
        print(
            json.dumps(
                {
                    "error": "ChatGPT execution could not be prepared",
                    "error_code": "chatgpt_execution_error",
                },
                indent=2,
                sort_keys=True,
            )
        )
        return 2
    print(json.dumps(result.to_dict(), indent=2, sort_keys=True))
    return 0 if result.succeeded else 2


def _run_local_llm(args: argparse.Namespace) -> int:
    try:
        policy = AutomaticPolicy.from_file(args.config)
        providers = ProviderRegistry.from_file(args.providers_config)
        config = LocalLlmConfig.from_file(
            args.local_llm_config, workspace_root=ROOT
        )
        prompt = _read_prompt(
            args.prompt_file, max_bytes=config.limits.max_input_bytes
        )
        task, usage = _policy_inputs(args)
        approval_record = (
            read_approval_record(args.approval_file)
            if args.approval_file is not None
            else None
        )
        approval_authority = (
            ApprovalAuthority.from_key_file(args.approval_key_file)
            if args.approval_file is not None
            else None
        )
        result = LocalLlmExecutionBoundary(
            policy=policy,
            providers=providers,
            config=config,
            audit_ledger=ExecutionAuditLedger(args.audit_ledger),
        ).execute(
            task=task,
            usage=usage,
            request=ExecutionRequest(task_id=args.task_id, prompt=prompt),
            approval_authority=approval_authority,
            approval_record=approval_record,
            capabilities=tuple(args.capability),
            allow_remote=False,
        )
    except LocalLlmExecutionError as error:
        print(
            json.dumps(
                {"error": str(error), "error_code": error.code},
                indent=2,
                sort_keys=True,
            )
        )
        return 2
    except (
        AdapterBoundaryError,
        ApprovalRecordError,
        AuditLedgerError,
        OSError,
        ProviderConfigError,
        UnicodeDecodeError,
        tomllib.TOMLDecodeError,
    ):
        print(
            json.dumps(
                {
                    "error": "local LLM execution could not be prepared",
                    "error_code": "local_llm_execution_error",
                },
                indent=2,
                sort_keys=True,
            )
        )
        return 2
    print(json.dumps(result.to_dict(), indent=2, sort_keys=True))
    return 0 if result.succeeded else 2


def _run_approvals(args: argparse.Namespace) -> int:
    try:
        if args.approval_command == "keygen":
            path = create_approval_key(args.key_file)
            payload: object = {"created": True, "key_file": str(path)}
        else:
            authority = ApprovalAuthority.from_key_file(args.key_file)
            scope = _approval_scope_from_args(args)
            if args.approval_command == "issue":
                record = authority.issue(
                    scope,
                    args.approver_reference,
                    expires_in_minutes=args.expires_in_minutes,
                )
                path = write_approval_record(args.output, record)
                payload = {
                    "issued": True,
                    "approval_id": record.approval_id,
                    "expires_at": record.expires_at,
                    "record": str(path),
                }
            else:
                record = read_approval_record(args.record)
                verification = authority.verify(record, scope)
                payload = verification.to_dict()
                print(json.dumps(payload, indent=2, sort_keys=True))
                return 0 if verification.valid else 2
    except (ApprovalRecordError, InvalidOperation, OSError) as error:
        print(json.dumps({"error": str(error)}, indent=2, sort_keys=True))
        return 2
    print(json.dumps(payload, indent=2, sort_keys=True))
    return 0


def _approval_scope_from_args(args: argparse.Namespace) -> ApprovalScope:
    return ApprovalScope(
        task_id=args.task_id,
        task_sha256=args.task_sha256,
        branch=args.branch,
        provider=args.provider,
        mode=args.mode,
        policy_version=args.policy_version,
        registry_version=args.registry_version,
        capabilities=tuple(sorted(set(args.capability))),
        allow_remote=not args.local_only,
        risk=args.risk,
        scope=args.scope,
        depth=args.depth,
        critical=args.critical,
        external_write=args.external_write,
        destructive_action=args.destructive_action,
        secret_access=args.secret_access,
        estimated_input_tokens=args.estimated_input_tokens,
        estimated_output_tokens=args.estimated_output_tokens,
        estimated_cost_usd=Decimal(args.estimated_cost_usd),
    )


def _verify_execution_approval(
    args: argparse.Namespace,
    execution_plan: ExecutionPlan,
    request: ExecutionRequest,
    task: TaskProfile,
    usage: BudgetUsage,
    *,
    policy_version: str,
) -> None:
    provider = execution_plan.primary_provider
    if provider is None:
        raise ApprovalRecordError("cannot approve a plan without a provider")
    authority = ApprovalAuthority.from_key_file(args.approval_key_file)
    record = read_approval_record(args.approval_file)
    expected = ApprovalScope(
        task_id=request.task_id,
        task_sha256=request.prompt_sha256,
        branch=task.branch,
        provider=provider.name,
        mode=execution_plan.decision.mode,
        policy_version=policy_version,
        registry_version=execution_plan.registry_version,
        capabilities=tuple(sorted(execution_plan.required_capabilities)),
        allow_remote=execution_plan.allow_remote,
        risk=task.risk,
        scope=task.scope,
        depth=task.depth,
        critical=task.critical,
        external_write=task.external_write,
        destructive_action=task.destructive_action,
        secret_access=task.secret_access,
        estimated_input_tokens=usage.estimated_input_tokens,
        estimated_output_tokens=usage.estimated_output_tokens,
        estimated_cost_usd=Decimal(str(usage.estimated_cost_usd)),
    )
    verification = authority.verify(record, expected)
    if not verification.valid:
        raise ApprovalRecordError(
            "approval record is invalid: " + ", ".join(verification.reasons)
        )


if __name__ == "__main__":
    raise SystemExit(main())
