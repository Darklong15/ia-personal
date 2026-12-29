"""Offline browser companion for the local chat, face and auditable notes."""

from __future__ import annotations

from collections import deque
from concurrent.futures import Future
from dataclasses import asdict, dataclass, field, replace
from importlib.util import find_spec
import json
import os
from pathlib import Path, PureWindowsPath
import re
import select
import signal
import socket
from threading import Event, Lock, Thread, current_thread, main_thread
from typing import Callable
from uuid import uuid4

from .chat_actions import ChatAction, ChatActionError, PendingActionStore, detect_chat_action, execute_chat_action
from .code_context import CodeContextError, MAX_ATTACHMENTS, build_code_context_block, list_repo_files
from .code_patches import (
    MAX_REPLY_BYTES, PendingPatchStore, apply_patch_proposal, build_patch_proposal,
    extract_patch_edits_from_reply, undo_last_patch,
)
from .code_test_runner import detect_test_runners, run_repo_tests
from .conversation_bridge import (
    PRIVATE_KEY_HEADER,
    VOICE_MODES,
    ConversationBridgeError,
    ConversationTurn,
    LiveConversationBridge,
    sanitize_text,
)
from .daily_brief import (
    DEFAULT_LOCAL_LLM_CONFIG,
    DailyBriefError,
    build_daily_brief,
    build_focus_rescue,
    format_daily_brief,
    format_focus_rescue,
)
from .desktop_instance import DesktopInstance, INSTANCE_PATH, INSTANCE_SERVICE
from .face_simulator import (
    FaceSimulatorConfig,
    FaceSimulatorServer,
    _FaceRequestHandler,
    _STYLE_POSTS,
    _unique_fields,
    _web_asset,
    render_face_controls,
    render_face_script,
    render_face_screen,
)
from .face_style import FaceStyleConfig
from .file_organizer import FileOrganizerError, audit_directory, format_audit_report, plan_organization
from .lip_sync import LIP_SYNC_PLAYBACK_PATH, LIP_SYNC_WAV_PATH, MAX_DURATION_MS, valid_playback_id
from .local_llm_execution import LocalLlmConfig, LocalLlmTransport
from .troko_views import MAX_TITLE, VIEWS, TrokoStore, summarize_today
from .voice_emotion import ExpressionStateContract, create_expression_state
from .workspace_manager import WorkspaceError, WorkspaceManager


MAX_REQUEST_BYTES = 16 * 1024
_TROKO_POSTS = {"/api/troko/" + section: section for section in (
    "view", "pomodoro", "habits", "reminders",
)}
_TOOL_FIELDS = {
    "/api/brief": {"workspace", "all"},
    "/api/rescue": {"workspace", "blocker", "minutes"},
    "/api/organize/audit": {"source", "max_depth"},
    "/api/organize/preview": {"source", "target", "profile", "clean_project_noise"},
}
_TOOL_ERRORS = {
    "invalid_minutes": "El bloque debe durar entre 5 y 60 minutos.",
    "unsafe_blocker": "Introduce un bloqueo breve y sin información privada.",
    "workspace_and_all_conflict": "Elige un workspace o todos.",
}
_MODEL_NAME = re.compile(r"[\w.-]+(?::[\w.-]+)?(?:/[\w.-]+(?::[\w.-]+)?)*", re.ASCII)
_ABSOLUTE_PATH = re.compile(
    r"""(?<![\w:/<])(?:[A-Za-z]:[/\\]|\\\\|/(?!/))(?!\s)[^\s`"'<>|,;()]+"""
)
_VOICE_WARNINGS = {
    "piper": (
        "Falló la voz local con Piper (CPU). Verifica el extra [voice], "
        "el modelo ONNX local y su configuración."
    ),
    "v14": (
        "Falló la voz local con V14 (GPU). Verifica el extra [voice-gpu], el modelo "
        "y la referencia de voz locales, y la VRAM libre. Si usas qwen2.5:7b, "
        "prueba Piper en CPU."
    ),
}
_V14_VOICE_WARNINGS = {
    "invalid_voice_config": "Revisa el archivo de configuración local de voz.",
    "invalid_v14_profile": "Falta el perfil de voz V14 en la configuración local.",
    "invalid_v14_dsp": "Activa el procesamiento DSP de V14.",
    "invalid_v14_integrity": "Configura el SHA-256 de la referencia de clonación.",
    "reference_unavailable": "Falta el WAV local de referencia o no se puede leer de forma segura.",
    "reference_hash_mismatch": "El SHA-256 del WAV de referencia no coincide con la configuración.",
    "reference_text_unavailable": "Falta la transcripción local de la referencia o no se puede leer.",
    "reference_text_conflict": "Configura una sola transcripción para la referencia de clonación.",
    "local_voice_model_required": "Falta un modelo Qwen3-TTS local completo con su tokenizador de voz.",
    "qwen_backend_unavailable": "Revisa la instalación del extra [voice-gpu].",
    "dsp_unavailable": "El DSP requiere NumPy del extra [voice-gpu].",
    "qwen_model_load_failed": "Qwen3-TTS no pudo cargar el modelo local.",
    "clone_prompt_failed": "Qwen3-TTS no pudo procesar la referencia de clonación.",
    "qwen_synthesis_failed": "Qwen3-TTS no pudo sintetizar el audio.",
    "cuda_out_of_memory": "CUDA agotó la VRAM durante la síntesis o la carga del modelo.",
}
_LOCAL_CHAT_ERRORS = {
    "local_llm_unavailable": (
        "No se pudo conectar con Ollama. Verifica que esté en ejecución y accesible "
        "en la dirección configurada (por defecto, 127.0.0.1:11434)."
    ),
    "local_llm_model_not_found": (
        "Ollama no encontró el modelo seleccionado. Instálalo con ollama pull "
        "o selecciona uno que ya esté instalado."
    ),
    "local_llm_rejected": (
        "Ollama rechazó el turno. Revisa que el modelo esté disponible y que el "
        "servicio admita la API de chat."
    ),
}


def _public_text(text: str, *, preserve_coordinates: bool = False) -> str:
    text = sanitize_text(text, preserve_coordinates=preserve_coordinates)
    if PRIVATE_KEY_HEADER.search(text):
        return "[redacted]"
    return _ABSOLUTE_PATH.sub("[redacted path]", text)



# Hold ambiguous prefixes until the complete reply can be sanitized. Digits can
# begin multi-token personal identifiers; credential labels can span whitespace.
_PREVIEW_HOLD = re.compile(
    r"(?i)\d|-----|\b(?:bearer|password|secret|api|access|auth|hmac|client|"
    r"aws|openai|anthropic|gemini|github|sk|ghp|xox|aiza|eyj)"
)
_JSON_CHAR = re.compile(r'[^"\\\x00-\x1f]|\\(?:["\\/bfnrt]|u[0-9a-fA-F]{4})')


def _reply_prefix(raw: str) -> str:
    """Extract only a top-level reply string, tolerating incomplete JSON escapes."""
    text = raw.lstrip()
    if not text or text.startswith(chr(96)):
        return ""
    if not text.startswith("{"):
        return text
    decoder = json.JSONDecoder()
    pos = 1
    try:
        while True:
            while pos < len(text) and text[pos].isspace():
                pos += 1
            key, pos = decoder.raw_decode(text, pos)
            if not isinstance(key, str):
                return ""
            while pos < len(text) and text[pos].isspace():
                pos += 1
            if text[pos:pos + 1] != ":":
                return ""
            pos += 1
            while pos < len(text) and text[pos].isspace():
                pos += 1
            if key == "reply":
                if text[pos:pos + 1] != '"':
                    return ""
                start = pos + 1
                pos = start
                while match := _JSON_CHAR.match(text, pos):
                    pos = match.end()
                value = json.loads('"' + text[start:pos] + '"')
                # A high surrogate may be waiting for its low surrogate.
                return value.encode("utf-8", errors="ignore").decode("utf-8")
            _, pos = decoder.raw_decode(text, pos)
            while pos < len(text) and text[pos].isspace():
                pos += 1
            if text[pos:pos + 1] != ",":
                return ""
            pos += 1
    except (ValueError, RecursionError):
        return ""


class _ChatPreview:
    """Only publish sanitized stable prefixes; the final result is authoritative."""

    def __init__(self, emit: Callable[[str, dict], None]) -> None:
        self.emit = emit
        self.raw = ""
        self.sent = ""
        self.started = False

    def _publish(self, text: str) -> None:
        if not self.started:
            self.emit("activity", {"phase": "streaming"})
            self.started = True
        if text.startswith(self.sent) and len(text) > len(self.sent):
            self.emit("delta", {"text": text[len(self.sent):]})
            self.sent = text

    def fragment(self, fragment: str) -> None:
        if len(self.raw) + len(fragment) > 2 * 1024 * 1024:
            raise ConversationBridgeError("local_response_too_large", "local response exceeded its size limit")
        self.raw += fragment
        if len(self.raw) > 64 * 1024:
            return  # Complete, larger replies are still flushed after validation.
        text = _reply_prefix(self.raw)
        # Do not expose unfinished words, credential labels or possible PII.
        hold = _PREVIEW_HOLD.search(text)
        if hold:
            text = text[:hold.start()]
        boundary = max(text.rfind(" "), text.rfind("\n"), text.rfind("\t"))
        if boundary >= 0:
            self._publish(_public_text(text[:boundary + 1], preserve_coordinates=True))
        elif not self.started:
            self._publish("")

    def finish(self, reply: str) -> None:
        self._publish(_public_text(reply, preserve_coordinates=True))

def _model_name(value: object) -> str:
    if (
        type(value) is not str
        or not 1 <= len(value) <= 128
        or not _MODEL_NAME.fullmatch(value)
        or _public_text(value) != value
    ):
        raise ValueError("invalid model")
    return value


def _available(module: str) -> bool:
    try:
        return find_spec(module) is not None
    except (ImportError, ValueError):
        return False


class _RequestError(ValueError):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


@dataclass(slots=True)
class _Capture:
    ready: Event = field(default_factory=Event)
    stop: Event = field(default_factory=Event)
    submitted: Event = field(default_factory=Event)
    cancel: Event = field(default_factory=Event)
    done: Event = field(default_factory=Event)
    result: Future[dict[str, object]] = field(default_factory=Future)


class WebChatSession:
    """An in-process expression sink and one serialized local conversation."""

    def __init__(
        self,
        bridge: LiveConversationBridge,
        *,
        model: str,
        expression: ExpressionStateContract,
        workspace_manager: WorkspaceManager | None = None,
    ) -> None:
        self.bridge = bridge
        self.model = _model_name(model)
        self.workspace_manager = workspace_manager or WorkspaceManager()
        self.troko = TrokoStore(self.workspace_manager.memory_root)
        self.actions = PendingActionStore(self.execute_action)
        self.patches = PendingPatchStore()
        self._expressions = deque([(0, expression)], maxlen=24)
        self._expression_lock = Lock()
        self.operation = Lock()
        self._stream_lock = Lock()
        self._active_stream: tuple[Event, Event] | None = None
        self._code_test_epoch = 0
        self._capture_lock = Lock()
        self._capture: _Capture | None = None
        self._closed = Event()
        self.sounddevice_available = _available("sounddevice")
        self.faster_whisper_available = _available("faster_whisper")
        bridge.face_client = self
        bridge.set_face_enabled(True)

    def acquire_chat_operation(self, stream: tuple[Event, Event] | None = None) -> bool:
        # A browser abort and its next request can arrive before the socket
        # watcher sees EOF. Give only that stream a bounded cancellation grace;
        # never unlock another handler's operation or queue a live turn.
        with self._stream_lock:
            if self._closed.is_set():
                return False
            if self.operation.acquire(blocking=False):
                self._active_stream = stream
                return True
            active = self._active_stream
        if active is None:
            return False
        cancel, done = active
        if not cancel.wait(.25) and not done.is_set():
            return False
        if not done.wait(2):
            return False
        with self._stream_lock:
            if self._closed.is_set() or not self.operation.acquire(blocking=False):
                return False
            self._active_stream = stream
            return True

    def finish_stream(self, done: Event) -> None:
        with self._stream_lock:
            self._active_stream = None
            self.operation.release()
            done.set()

    @property
    def expression(self) -> ExpressionStateContract:
        with self._expression_lock:
            return self._expressions[-1][1]

    def send(self, contract: ExpressionStateContract) -> bool:
        with self._expression_lock:
            sequence = self._expressions[-1][0] + 1
            self._expressions.append((sequence, contract))
        return True

    def expression_events(self) -> dict[str, object]:
        with self._expression_lock:
            return {
                "events": [
                    {"sequence": sequence, "expression": expression.to_dict()}
                    for sequence, expression in self._expressions
                ],
            }

    def state(self) -> dict[str, object]:
        with self._capture_lock:
            capture = self._capture
            recording = bool(
                capture and capture.ready.is_set() and not capture.stop.is_set()
                and not capture.result.done()
            )
        return {
            "expression": self.expression.to_dict(),
            "skill": self.bridge.active_skill,
            "skills": [
                {"name": skill["name"], "description": _public_text(skill["description"])}
                for skill in self.bridge.list_skills()
            ],
            "voice": self.bridge.voice_mode,
            "model": self.model if self.bridge.active_provider == "local_llm" else None,
            "mic": {
                "recording": recording,
                "sounddevice_available": self.sounddevice_available,
                "faster_whisper_available": self.faster_whisper_available,
            },
            "profile": self.profile,
            "notes_count": len(self.bridge.notes_store.list_notes()),
        }

    @property
    def profile(self) -> dict[str, bool]:
        return {"loaded": self.bridge.profile_context is not None}

    def memory(self) -> dict[str, object]:
        snapshot = self.bridge.memory_snapshot()
        return {
            "profile": self.profile,
            "notes": [
                {**note, "text": _public_text(note["text"])} for note in snapshot["notes"]
            ],
            "notes_in_prompt": snapshot["notes_in_prompt"],
        }

    def workspaces(self) -> dict[str, object]:
        active = self.bridge.active_workspace
        try:
            repo = self.workspace_manager.read_repo(active.settings.name) if active is not None else None
        except WorkspaceError:
            repo = None
        return {
            "workspaces": [asdict(item) for item in self.workspace_manager.list_workspaces()],
            "active_workspace": asdict(active.settings) if active is not None else None,
            "active_provider": self.bridge.active_provider,
            "remote_allowed": self.bridge.remote_allowed,
            "repo_revision": repo[1] if repo else None,
            "model": self.model if self.bridge.active_provider == "local_llm" else None,
        }

    def select_workspace(self, name: str | None) -> dict[str, object]:
        workspace = self.workspace_manager.read_context(name) if name is not None else None
        self.actions.clear()
        self.patches.invalidate()
        self.bridge.set_workspace(workspace)
        self._code_test_epoch += 1
        return self.workspaces()

    def _active_repo(self) -> tuple[str, str]:
        workspace = self.bridge.active_workspace
        repo = self.workspace_manager.read_repo(workspace.settings.name) if workspace else None
        if repo is None:
            raise CodeContextError("repo_not_configured")
        return repo

    def code_files(self) -> dict[str, object]:
        if not self.operation.acquire(blocking=False):
            raise _RequestError(409, "Ya hay una operación en curso.")
        try:
            repo, revision = self._active_repo()
            return {"files": list_repo_files(repo), "repo_revision": revision}
        finally:
            self.operation.release()

    def _test_scope(self) -> tuple[str, str, str, int]:
        repo, revision = self._active_repo()
        workspace = self.bridge.active_workspace
        if workspace is None:
            raise CodeContextError("repo_not_configured")
        return workspace.settings.name, repo, revision, self._code_test_epoch

    def code_test_runners(self) -> dict[str, object]:
        if not self.operation.acquire(blocking=False):
            raise _RequestError(409, "Ya hay una operación en curso.")
        try:
            try:
                workspace, repo, revision, _ = self._test_scope()
                runners = detect_test_runners(repo)
            except (CodeContextError, WorkspaceError):
                return {"runners": [], "repo_revision": None, "workspace": None,
                        "message": "No hay un repositorio disponible."}
            return {"runners": runners, "repo_revision": revision, "workspace": workspace}
        finally:
            self.operation.release()

    def code_test_run(self, data: dict[str, object]) -> dict[str, object]:
        required = {"runner_id", "workspace", "repo_revision"}
        if not required <= data.keys() or data.keys() - required - {"target_file", "timeout_s"}:
            raise CodeContextError("invalid_test_request")
        if not self.operation.acquire(blocking=False):
            raise _RequestError(409, "Ya hay una operación en curso.")
        try:
            scope = self._test_scope()
            workspace, repo, revision, _ = scope
            if data["workspace"] != workspace or data["repo_revision"] != revision:
                raise _RequestError(409, "El repositorio cambió. Vuelve a detectar las pruebas.")
        finally:
            self.operation.release()
        # The test runner has its own nonblocking process gate. The chat and
        # project selection remain responsive while the child is running.
        try:
            result = run_repo_tests(repo, data["runner_id"], timeout_s=data.get("timeout_s", 30),
                                    target_file=data.get("target_file"))
        except CodeContextError as error:
            if str(error) == "test_runner_busy":
                raise _RequestError(409, "Ya se están ejecutando pruebas.") from None
            raise
        if not self.operation.acquire(blocking=False):
            raise _RequestError(409, "No se pudo verificar el proyecto. Resultado descartado.")
        try:
            try:
                current = self._test_scope()
            except (CodeContextError, WorkspaceError):
                current = None
            if current != scope:
                raise _RequestError(409, "El proyecto cambió. Resultado descartado.")
            return result | {"workspace": workspace, "repo_revision": revision}
        finally:
            self.operation.release()

    def _patch_scope(self):
        return self._test_scope() + (self.bridge.active_provider,)

    def propose_patch(self, data):
        if data.keys() not in ({"edits"}, {"edits", "title"}):
            raise CodeContextError("invalid_patch_request")
        scope = self._patch_scope()
        proposal = build_patch_proposal(scope[1], data["edits"], title=data.get("title", "Parche de código"))
        return self.patches.propose(proposal, scope=scope)

    def code_patch_request(self, operation, data):
        if not self.operation.acquire(blocking=False):
            raise _RequestError(409, "Ya hay una operación en curso.")
        try:
            if operation == "propose":
                return self.propose_patch(data)
            if operation == "undo":
                if data.keys() not in (set(), {"patch_id"}) or ("patch_id" in data and type(data["patch_id"]) is not str):
                    raise CodeContextError("invalid_patch_request")
                result = undo_last_patch(self._active_repo()[0], patch_id=data.get("patch_id"))
            else:
                if data.keys() != {"patch_id"} or type(data["patch_id"]) is not str:
                    raise CodeContextError("invalid_patch_request")
                scope = self._patch_scope()
                if operation == "cancel":
                    result = self.patches.cancel(data["patch_id"], scope=scope)
                    self.send(create_expression_state(emotion="empathetic", operational_state="idle"))
                    return result
                result = apply_patch_proposal(self.patches.confirm(data["patch_id"], scope=scope))
            self.patches.invalidate()
            self._code_test_epoch += 1
            self.send(create_expression_state(emotion="happy", operational_state="completed"))
            return result
        except (CodeContextError, WorkspaceError):
            self.send(create_expression_state(emotion="concerned", operational_state="error"))
            raise
        finally:
            self.operation.release()

    def prepare_code_context(self, selection: object, route: object) -> str:
        if selection is None:
            return ""
        self.check_route(route)
        if type(selection) is not dict or selection.keys() != {"files", "include_git", "repo_revision"}:
            raise CodeContextError("invalid_code_selection")
        files = selection["files"]
        include_git = selection["include_git"]
        if (
            type(files) is not list or len(files) > MAX_ATTACHMENTS
            or any(type(name) is not str for name in files) or len(set(files)) != len(files)
            or type(include_git) is not bool or not (files or include_git)
        ):
            raise CodeContextError("invalid_code_selection")
        repo, revision = self._active_repo()
        if selection["repo_revision"] != revision:
            raise _RequestError(409, "El repositorio cambió. Revisa los adjuntos.")
        return build_code_context_block(repo, files, include_git=include_git)

    def troko_snapshot(self, section: str | None = None, data: dict | None = None) -> dict:
        snapshot = self.troko.update(section, data)
        active = self.bridge.active_workspace
        tasks = self.workspace_manager.read_tasks(active.settings.name) if active else None
        return snapshot | {"today": summarize_today(tasks, selected=active is not None)}

    def execute_action(self, action: ChatAction) -> dict:
        active = self.bridge.active_workspace
        name = active.settings.name if active else None
        result = execute_chat_action(action, self.troko, self.workspace_manager, name)
        if result["view"] == "today":
            try:
                result["troko"] = self.troko_snapshot("view", {"view": "today"})
            except (OSError, ValueError):
                result["summary"] += " No se pudo actualizar la vista de Troko."
        elif "troko" in result:
            tasks = self.workspace_manager.read_tasks(name) if name else None
            result["troko"]["today"] = summarize_today(tasks, selected=active is not None)
        return result

    def reindex_workspace(self) -> dict[str, object]:
        workspace = self.bridge.active_workspace
        if workspace is None:
            raise WorkspaceError("no_active_workspace")
        name = workspace.settings.name
        indexed = self.workspace_manager.reindex(name)
        return self.select_workspace(name) | {"indexed": len(indexed)}

    def check_route(self, route: object) -> None:
        workspace = self.bridge.active_workspace
        if route != {
            "workspace": workspace.settings.name if workspace is not None else None,
            "provider": self.bridge.active_provider,
        }:
            raise _RequestError(409, "El proyecto o proveedor cambió. Revisa la selección.")

    def configure(self, change: dict[str, object]) -> dict[str, object]:
        if not change or change.keys() - {"skill", "model", "voice"}:
            raise ValueError("invalid configuration keys")
        skill = change.get("skill")
        voice = change.get("voice", self.bridge.voice_mode)
        local = self.bridge.active_provider == "local_llm"
        if "model" in change and not local:
            raise _RequestError(400, "El proveedor remoto usa el modelo de su configuración.")
        model = _model_name(change.get("model", self.model))
        if skill is not None and type(skill) is not str:
            raise ValueError("invalid skill")
        if type(voice) is not str or voice not in VOICE_MODES:
            raise ValueError("invalid voice")
        if model != self.model:
            self.bridge.chat_client.set_model(model)
        try:
            if "skill" in change:
                if skill in (None, "off"):
                    self.bridge.deactivate_skill()
                else:
                    self.bridge.activate_skill(skill)
        except ConversationBridgeError:
            if model != self.model:
                self.bridge.chat_client.set_model(self.model)
            raise
        self.model = model
        self.bridge.set_voice_mode(voice)
        return {"skill": self.bridge.active_skill, "voice": voice, "model": self.model if local else None}

    def turn_payload(self, turn: ConversationTurn) -> dict[str, object]:
        expression = self.expression
        voice_warning = None
        voice_error = turn.voice_error if turn.voice_error in _V14_VOICE_WARNINGS else None
        if not turn.voice_played and turn.playback is None:
            voice_warning = _VOICE_WARNINGS.get(self.bridge.voice_mode)
            if voice_error is not None:
                voice_warning = "Falló la voz local con V14 (GPU). " + _V14_VOICE_WARNINGS[voice_error]
        result: dict[str, object] = {
            "reply": _public_text(turn.reply, preserve_coordinates=True),
            "emotion": turn.emotion,
            "operational_state": expression.operational_state,
            "voice_played": turn.voice_played,
            "voice_warning": voice_warning,
            "expression": expression.to_dict(),
        }
        if voice_error is not None:
            result["voice_error"] = voice_error
        if turn.playback is not None:
            result["playback"] = turn.playback
        return result

    def text_turn(
        self, prompt: str, *, code_context: str = "",
        preview: _ChatPreview | None = None,
        on_activity: Callable[[str], None] | None = None, cancel: Event | None = None,
    ) -> dict[str, object]:
        if code_context:
            code_context += (
                '\nUsa Markdown dentro de reply para explicar el código y cercas con el lenguaje '
                'para los ejemplos. Si el usuario solicita editar código, propone exclusivamente archivos existentes '
                'mediante un bloque JSON cercado con {"code_patch":{"title":"...","edits":'
                '[{"path":"rel/file.py","old_text":"...","new_text":"..."}]}}. '
                'No afirmes que se aplicó: requiere confirmación humana.'
            )
        self.send(create_expression_state(operational_state="listening", emotion="curious"))
        if preview is None:
            turn = self.bridge.process_turn(prompt, code_context=code_context, cancel=cancel, browser_audio=True)
        else:
            turn = self.bridge.process_turn(
                prompt, code_context=code_context, on_fragment=preview.fragment,
                on_reply=preview.finish, on_activity=on_activity, cancel=cancel, browser_audio=True,
            )
        if cancel is not None and cancel.is_set():
            if turn.playback is not None:
                self.bridge.cancel_browser_voice(turn.playback["playback_id"])
            raise ConversationBridgeError("chat_cancelled", "chat cancelled")
        result = self.turn_payload(turn)
        edits = extract_patch_edits_from_reply(turn.reply)
        if edits is not None:
            try:
                result["pending_patch"] = self.propose_patch(edits)
            except (CodeContextError, WorkspaceError):
                pass  # A model reply never grants file access or write permission.
        return result

    def start_mic(self, *, route: object = None, selection: object = None) -> dict[str, bool]:
        with self._capture_lock:
            if self._closed.is_set() or not self.operation.acquire(blocking=False):
                raise _RequestError(409, "Ya hay una operación en curso.")
            try:
                if route is not None:
                    self.check_route(route)
                code_context = self.prepare_code_context(selection, route)
            except Exception:
                self.operation.release()
                raise
            capture = self._capture = _Capture()
            try:
                Thread(target=self._voice_turn, args=(capture, code_context), daemon=True).start()
            except RuntimeError:
                self.operation.release()
                self._capture = None
                raise _RequestError(503, "No se pudo iniciar el micrófono.") from None
        if not capture.ready.wait(2):
            capture.cancel.set()
            capture.stop.set()
            raise _RequestError(503, "No se pudo iniciar el micrófono.")
        if capture.result.done():
            capture.result.result()  # Surface an immediate device failure.
            raise _RequestError(400, "La captura ya terminó.")
        return {"recording": True}

    def _voice_turn(self, capture: _Capture, code_context: str) -> None:
        transcript = ""

        def accept_output(line: str) -> None:
            nonlocal transcript
            if line.startswith("Tú (mic)> "):
                transcript = line.removeprefix("Tú (mic)> ")

        try:
            turn = self.bridge.process_voice_turn(
                stop=capture.stop, cancel=capture.cancel, on_started=capture.ready.set,
                before_transcription=capture.submitted.is_set, output_func=accept_output,
                code_context=code_context, browser_audio=True,
            )
            result = self.turn_payload(turn) if turn is not None else {
                "reply": "", "emotion": self.expression.emotion,
                "operational_state": self.expression.operational_state,
                "voice_played": False, "expression": self.expression.to_dict(),
            }
            capture.result.set_result({**result, "transcript": _public_text(transcript)})
        except Exception as error:
            capture.result.set_exception(error)
        finally:
            capture.stop.set()
            self.operation.release()
            capture.ready.set()
            capture.done.set()

    def stop_mic(self) -> dict[str, object]:
        with self._capture_lock:
            capture = self._capture
            if capture is None or capture.submitted.is_set():
                raise _RequestError(400, "No hay una captura activa.")
            capture.submitted.set()
            capture.stop.set()
        try:
            return capture.result.result()
        finally:
            with self._capture_lock:
                if self._capture is capture:
                    self._capture = None

    def close(self) -> None:
        with self._capture_lock:
            if self._closed.is_set():
                return
            self._closed.set()
            capture = self._capture
            self._capture = None
            if capture is not None:
                capture.cancel.set()
                capture.stop.set()
        with self._stream_lock:
            active_turn = self._active_stream
            if active_turn is not None:
                active_turn[0].set()
        self.bridge.cancel_browser_voice()
        self.actions.clear()
        self.patches.invalidate()
        # Only one chat or capture can own the operation lock. Allow its
        # cooperative cancellation to close the device/upstream connection.
        if capture is not None:
            capture.done.wait(1)
        if active_turn is not None:
            active_turn[1].wait(1)


class _WebChatHandler(_FaceRequestHandler):
    server: WebChatServer
    external_page_assets = True

    def _style_payload(self, style: FaceStyleConfig) -> dict[str, object]:
        payload = super()._style_payload(style)
        for pack in payload["packs"]:
            pack["name"] = _public_text(pack["name"])
        return payload

    def _read_object(self, *, optional: bool = False, max_bytes: int = MAX_REQUEST_BYTES) -> dict[str, object]:
        origins = self.headers.get_all("Origin")
        lengths = self.headers.get_all("Content-Length", [])
        if (
            (origins is not None and origins != [self.server.url])
            or self.headers.get_all("Transfer-Encoding") is not None
        ):
            raise ValueError("invalid headers")
        content_types = self.headers.get_all("Content-Type", [])
        json_content = len(content_types) == 1 and self.headers.get_content_type() == "application/json"
        if optional and lengths in ([], ["0"]) and (not content_types or json_content):
            return {}
        if (
            not json_content
            or len(lengths) != 1
            or not lengths[0].isascii()
            or not lengths[0].isdecimal()
            or len(lengths[0]) > len(str(max_bytes))
        ):
            raise ValueError("invalid headers")
        size = int(lengths[0])
        if not 0 < size <= max_bytes:
            raise ValueError("invalid length")
        body = self._read_post_body(size)
        if len(body) != size:
            raise ValueError("incomplete body")
        data = json.loads(body.decode("utf-8"), object_pairs_hook=_unique_fields)
        if type(data) is not dict:
            raise ValueError("expected an object")
        return data

    def _run(self, action: Callable[[], dict[str, object] | None]) -> None:
        try:
            result = action()
        except ChatActionError as error:
            self._json(400, {"error": str(error)})
        except _RequestError as error:
            self._json(error.status, {"error": str(error)})
        except CodeContextError as error:
            self._json(400, {"error": str(error), "message": {
                "unsafe_repo_file": "Un archivo no es seguro, no está disponible o no es texto UTF-8.",
                "invalid_repo_path": "La carpeta del repositorio no está disponible.",
                "git_context_unavailable": "No se pudo consultar el repositorio.",
            }.get(str(error), "Revisa la selección de contexto de código.")})
        except WorkspaceError as error:
            status = {"workspace_exists": 409, "workspace_not_found": 404}.get(error.code, 400)
            self._json(status, {"error": error.code})
        except ConversationBridgeError as error:
            if error.code == "remote_provider_blocked":
                self._json(403, {
                    "error": error.code,
                    "message": "Este proyecto bloquea proveedores remotos. Usa Ollama.",
                })
                return
            if error.code in _LOCAL_CHAT_ERRORS:
                self._json(503, {"error": _LOCAL_CHAT_ERRORS[error.code], "code": error.code})
                return
            if error.code in {
                "remote_provider_unavailable", "remote_provider_unconfigured",
                "remote_provider_main_forbidden", "remote_provider_policy_denied",
                "chatgpt_credential_missing", "gemini_executable_not_found",
                "gemini_version_too_old", "gemini_version_check_failed", "gemini_execution_failed",
            }:
                self._json(503, {"error": str(error), "code": error.code})
                return
            unavailable = {"mic_unavailable", "stt_unavailable"}
            self._json(
                503 if error.code in unavailable else 400,
                {"error": "El servicio local no está disponible." if error.code in unavailable
                 else "La operación no es válida."},
            )
        except (ValueError, RecursionError, TimeoutError):
            self.send_error(400)
        except Exception:
            self._json(500, {"error": "Error interno del servicio local."})
        else:
            if result is not None:
                try:
                    self._json(200, result)
                except OSError:
                    if "playback" in result:
                        self.server.session.bridge.cancel_browser_voice(result["playback"]["playback_id"])
                    raise

    def _state(self) -> dict[str, object]:
        with self.server.style_lock:
            style = self._style_payload(self.server.style)
        return self.server.session.state() | {
            key: style[key] for key in ("style", "packs", "layer_overrides")
        }

    def do_GET(self) -> None:
        if not self._valid_authority():
            self.send_error(400)
        elif self.path == INSTANCE_PATH:
            self._json(200, {"service": INSTANCE_SERVICE, "instance_id": self.server.instance.instance_id})
        elif self.path == "/":
            page = _HTML.replace(b"__DESKTOP_INSTANCE_ID__", self.server.instance.instance_id.encode("ascii"))
            self._send(200, "text/html; charset=utf-8", page)
        elif self.path in _WEB_ROUTES:
            content_type, body = _WEB_ROUTES[self.path]
            self._send(200, content_type, body)
        elif self.path.partition("?")[0] == LIP_SYNC_WAV_PATH:
            self._browser_wav()
        elif self.path == "/api/state":
            self._run(self._state)
        elif self.path == "/api/expression/events":
            self._run(self.server.session.expression_events)
        elif self.path == "/api/memory":
            self._run(self.server.session.memory)
        elif self.path == "/api/workspaces":
            self._run(self.server.session.workspaces)
        elif self.path == "/api/code-context":
            self._run(self.server.session.code_files)
        elif self.path == "/api/code-tests/runners":
            origins = self.headers.get_all("Origin")
            if origins is not None and origins != [self.server.url]:
                self.send_error(400)
            else:
                self._run(self.server.session.code_test_runners)
        elif self.path == "/api/troko":
            self._run(self.server.session.troko_snapshot)
        else:
            super().do_GET()

    def _browser_wav(self) -> None:
        _, _, query = self.path.partition("?")
        playback_id = query.removeprefix("playback_id=")
        if not query.startswith("playback_id=") or not valid_playback_id(playback_id):
            self.send_error(400)
            return
        if (self.headers.get_all("Origin") not in (None, [self.server.url])
            or self.headers.get_all("Sec-Fetch-Site") not in (None, ["same-origin"])):
            self.send_error(403)
            return
        bridge = self.server.session.bridge
        audio = bridge.take_browser_wav(playback_id)
        if audio is None:
            self.send_error(404)
            return
        try:
            self._send(200, "audio/wav", audio)
        except OSError:
            bridge.cancel_browser_voice(playback_id)

    def _browser_playback(self) -> dict[str, object]:
        data = self._read_object(max_bytes=1024)
        playback_id = data.get("playback_id")
        if not valid_playback_id(playback_id):
            raise ValueError("invalid playback id")
        bridge = self.server.session.bridge
        if data.keys() == {"playback_id"}:
            bridge.cancel_browser_voice(playback_id)
        elif data.keys() == {"playback_id", "elapsed_ms"}:
            elapsed = data["elapsed_ms"]
            if type(elapsed) not in (int, float) or not 0 <= elapsed < MAX_DURATION_MS:
                raise ValueError("invalid elapsed time")
            if not bridge.start_browser_voice(playback_id, elapsed):
                raise _RequestError(404, "La reproducción ya no está disponible.")
        else:
            raise ValueError("invalid playback fields")
        return {"ok": True}

    def do_POST(self) -> None:
        if not self._valid_authority():
            self.send_error(400)
            return
        if self.path == "/api/shutdown":
            self._run(self._shutdown_post)
            return
        if self.path == "/api/chat/stream":
            if self.headers.get_all("Origin") != [self.server.url]:
                self.send_error(400)
                return
            self._run(self._stream_post)
            return
        if self.path == LIP_SYNC_PLAYBACK_PATH:
            if self.headers.get_all("Origin") != [self.server.url]:
                self.send_error(403)
                return
            self._run(self._browser_playback)
            return
        if self.path in {"/api/expression", *_STYLE_POSTS}:
            super().do_POST()
            return
        if self.path in {"/api/code-patches/" + action for action in ("propose", "apply", "cancel", "undo")}:
            if self.headers.get_all("Origin") != [self.server.url]:
                self.send_error(400)
                return
            action = self.path.rsplit("/", 1)[1]
            limit = MAX_REPLY_BYTES if action == "propose" else MAX_REQUEST_BYTES
            self._run(lambda: self.server.session.code_patch_request(action, self._read_object(max_bytes=limit)))
            return
        if self.path == "/api/code-tests/run":
            if self.headers.get_all("Origin") != [self.server.url]:
                self.send_error(400)
                return
            self._run(lambda: self.server.session.code_test_run(self._read_object()))
            return
        if self.path in _TOOL_FIELDS:
            self._run(self._read_only_tool)
            return
        if self.path in _TROKO_POSTS:
            self._run(lambda: self.server.session.troko_snapshot(
                _TROKO_POSTS[self.path], self._read_object(),
            ))
            return
        if self.path not in {
            "/api/chat", "/api/chat/reset", "/api/config", "/api/memory/remember",
            "/api/memory/forget", "/api/mic/start", "/api/mic/stop",
            "/api/workspaces", "/api/workspaces/select", "/api/workspaces/reindex",
            "/api/provider", "/api/workspaces/repo", "/api/actions/confirm", "/api/actions/cancel",
        }:
            self.send_error(404)
            return
        self._run(self._post)

    def _shutdown_post(self) -> None:
        if (self.headers.get_all("Origin") != [self.server.url]
                or self.headers.get_all("Sec-Fetch-Site") not in (None, ["same-origin"])):
            raise _RequestError(403, "Origen no permitido.")
        data = self._read_object(max_bytes=128)
        if data != {"instance_id": self.server.instance.instance_id}:
            raise _RequestError(403, "La instancia del servidor cambió.")
        try:
            self._json(200, {"stopping": True})
        finally:
            self.server.request_stop()

    @staticmethod
    def _tool_path(value: object) -> str:
        if type(value) is not str or not value.strip() or any(ord(char) < 32 for char in value):
            raise FileOrganizerError("invalid path")
        value.encode("utf-8")
        windows_path = PureWindowsPath(value)
        # Block network shares, device paths and drive-relative lookups before filesystem access.
        spelling = value.replace("\\", "/").casefold()
        if (
            spelling.startswith(("//", "/etc/")) or spelling == "/etc"
            or ".." in windows_path.parts
            or (windows_path.drive and not Path(value).is_absolute())
        ):
            raise FileOrganizerError("invalid path")
        return value

    def _read_only_tool(self) -> dict[str, object]:
        try:
            is_brief = self.path == "/api/brief"
            is_rescue = self.path == "/api/rescue"
            data = self._read_object(optional=is_brief or is_rescue)
            if data.keys() - (_TOOL_FIELDS[self.path] | {"smart", "model"}):
                raise ValueError("unexpected fields")
            for flag in ("all", "smart", "clean_project_noise"):
                if flag in data and type(data[flag]) is not bool:
                    raise ValueError("invalid flag")
            session = self.server.session
            model = _model_name(data["model"]) if "model" in data else None
            local_config = getattr(session.bridge.chat_client, "config", None)
            llm_options = {
                "smart": data.get("smart", False),
                "model_override": model,
                "local_llm_config": (
                    local_config if isinstance(local_config, LocalLlmConfig) else DEFAULT_LOCAL_LLM_CONFIG
                ),
                "transport": self.server.transport,
            }
            if is_brief or is_rescue:
                workspace = data.get("workspace")
                include_all = data.get("all", False)
                if workspace is not None:
                    if type(workspace) is not str:
                        raise ValueError("invalid workspace")
                    workspace.encode("utf-8")
                elif not include_all:
                    active = session.bridge.active_workspace
                    workspace = active.settings.name if active is not None else None
                manager = session.workspace_manager
                options = dict(
                    workspace=workspace, workspaces_root=manager.root,
                    memory_root=manager.memory_root, troko_file=session.troko.path,
                    **llm_options,
                )
                if is_brief:
                    brief = build_daily_brief(include_all=include_all or workspace is None, **options)
                    return {"brief": brief.to_dict(), "formatted": format_daily_brief(brief)}
                rescue = build_focus_rescue(
                    blocker=data.get("blocker"), minutes=data.get("minutes", 15), **options,
                )
                return {"rescue": rescue.to_dict(), "formatted": format_focus_rescue(rescue)}

            source = self._tool_path(data.get("source"))
            if self.path == "/api/organize/audit":
                audit = audit_directory(source, max_depth=data.get("max_depth", 3), **llm_options)
                audit = replace(audit, source_dir=Path(audit.source_dir).name)
                return {"audit": audit.to_dict(), "formatted": format_audit_report(audit)}
            target = self._tool_path(data.get("target"))
            profile = data.get("profile", "auto")
            if type(profile) is not str:
                raise ValueError("invalid profile")
            plan = plan_organization(
                source, target, profile=profile,
                clean_project_noise=data.get("clean_project_noise", False), **llm_options,
            )
            preview = plan.to_dict()
            source_dir, target_root = Path(plan.source_dir), Path(plan.target_root)
            preview.update(source_dir=source_dir.name, target_root=target_root.name)
            for operation in preview["operations"]:
                operation["source"] = Path(operation["source"]).relative_to(source_dir).as_posix()
                operation["destination"] = Path(operation["destination"]).relative_to(target_root).as_posix()
            return {"plan": preview, "formatted": plan.to_table(), "read_only": True}
        except DailyBriefError as error:
            raise _RequestError(400, _TOOL_ERRORS.get(str(error), "La solicitud no es válida.")) from None
        except (FileOrganizerError, OSError):
            raise _RequestError(400, "Revisa las carpetas y las opciones de organización.") from None
        except (ValueError, RecursionError):
            raise _RequestError(400, "La solicitud no es válida.") from None

    def _prepare_chat(self, data: dict, route: object, selection: object) -> tuple:
        session = self.server.session
        if route is not None:
            session.check_route(route)
        prompt = self._required_text(data, "text")
        action = detect_chat_action(prompt)
        if action is not None:
            if action.kind == "task_add" and session.bridge.active_workspace is None:
                raise ChatActionError("Selecciona un workspace antes de añadir una tarea.")
            if selection is not None:
                raise ChatActionError("Retira los adjuntos antes de proponer una acción.")
            return prompt, action, ""
        return prompt, None, session.prepare_code_context(selection, route)

    def _chat_action_payload(self, action: ChatAction) -> dict:
        self.server.session.bridge.cancel_browser_voice()
        return {
            "reply": "Confirma o cancela la acción propuesta.",
            "pending_action": self.server.session.actions.propose(action),
        }

    def _stream_post(self) -> None:
        data = self._read_object()
        route, selection = data.pop("route", None), data.pop("code_context", None)
        session = self.server.session
        cancel, finished, released = Event(), Event(), Event()
        if not session.acquire_chat_operation((cancel, released)):
            raise _RequestError(409, "Ya hay una operación en curso.")
        watcher = None
        try:
            prompt, action, context = self._prepare_chat(data, route, selection)
            self.send_response(200)
            self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            self.connection.settimeout(5)

            def watch_client() -> None:
                # The request body is consumed. EOF or unexpected extra bytes mean
                # this one-shot stream no longer has a valid receiving client.
                while not finished.wait(.05):
                    try:
                        readable, _, _ = select.select([self.connection], [], [], 0)
                        if readable:
                            self.connection.recv(1, socket.MSG_PEEK)
                            cancel.set()
                            return
                    except OSError:
                        cancel.set()
                        return

            def emit(kind: str, fields: dict) -> None:
                if cancel.is_set():
                    raise ConversationBridgeError("chat_cancelled", "chat cancelled")
                try:
                    self.wfile.write((json.dumps(
                        {"type": kind, **fields}, ensure_ascii=False, separators=(",", ":"),
                    ) + "\n").encode("utf-8"))
                    self.wfile.flush()
                except OSError:
                    cancel.set()
                    raise ConversationBridgeError("chat_cancelled", "chat cancelled") from None

            watcher = Thread(target=watch_client, daemon=True)
            watcher.start()
            result = None
            delivered = False
            try:
                if action is not None:
                    result = self._chat_action_payload(action)
                else:
                    result = session.text_turn(
                        prompt, code_context=context, preview=_ChatPreview(emit),
                        on_activity=lambda phase: emit("activity", {"phase": phase}),
                        cancel=cancel,
                    )
                emit("activity", {"phase": "done"})
                emit("final", {**result, "activity": "done"})
                delivered = True
            except Exception as error:
                if not cancel.is_set():
                    code = getattr(error, "code", "")
                    message = _LOCAL_CHAT_ERRORS.get(code, "No se pudo completar la respuesta.")
                    if code == "remote_provider_blocked":
                        message = "Este proyecto bloquea proveedores remotos. Usa Ollama."
                    try:
                        emit("activity", {"phase": "error"})
                        emit("error", {"message": message})
                    except ConversationBridgeError:
                        pass
            finally:
                if not delivered and result is not None and "playback" in result:
                    session.bridge.cancel_browser_voice(result["playback"]["playback_id"])
                if cancel.is_set():
                    session.send(create_expression_state(operational_state="idle", emotion="neutral"))
        finally:
            finished.set()
            if watcher is not None:
                watcher.join(.3)
            session.finish_stream(released)

    def _post(self) -> dict[str, object]:
        data = self._read_object()
        session = self.server.session
        route = data.pop("route", None) if self.path in {"/api/chat", "/api/mic/start"} else None
        selection = data.pop("code_context", None) if self.path in {"/api/chat", "/api/mic/start"} else None
        if self.path in {
            "/api/chat/reset", "/api/mic/start", "/api/mic/stop", "/api/workspaces/reindex",
        } and data:
            raise ValueError("expected an empty object")
        if self.path == "/api/mic/start":
            return session.start_mic(route=route, selection=selection)
        if self.path == "/api/mic/stop":
            return session.stop_mic()
        turn = (Event(), Event()) if self.path == "/api/chat" else None
        if not session.acquire_chat_operation(turn):
            raise _RequestError(409, "Ya hay una operación en curso.")
        try:
            if self.path == "/api/workspaces":
                required = {"name", "tone", "privacy_level", "allow_remote"}
                if not required <= data.keys() or data.keys() - required - {"repo_path"}:
                    raise WorkspaceError("invalid_workspace_policy")
                workspace = session.workspace_manager.create(**data)
                return session.workspaces() | {"created": asdict(workspace)}
            if self.path == "/api/workspaces/select":
                if data.keys() != {"name"}:
                    raise WorkspaceError("invalid_workspace_name")
                return session.select_workspace(data["name"])
            if self.path == "/api/workspaces/repo":
                active = session.bridge.active_workspace
                if data.keys() != {"name", "repo_path"} or active is None or data["name"] != active.settings.name:
                    raise _RequestError(409, "El proyecto activo cambió. Revisa la selección.")
                session.workspace_manager.set_repo_path(active.settings.name, data["repo_path"])
                session._code_test_epoch += 1
                session.patches.invalidate()
                return session.workspaces()
            if self.path == "/api/workspaces/reindex":
                return session.reindex_workspace()
            if self.path == "/api/provider":
                session.bridge.set_provider(self._required_text(data, "provider"))
                session.actions.clear()
                session.patches.invalidate()
                return session.workspaces()
            if self.path == "/api/config":
                return session.configure(data)
            if self.path == "/api/chat/reset":
                session.actions.clear()
                session.patches.invalidate()
                session.bridge.reset()
                return {"reset": True}
            if self.path == "/api/chat":
                prompt, action, context = self._prepare_chat(data, route, selection)
                if action is not None:
                    return self._chat_action_payload(action)
                return session.text_turn(prompt, code_context=context, cancel=turn[0])
            if self.path in {"/api/actions/confirm", "/api/actions/cancel"}:
                action_id = self._required_text(data, "action_id")
                if self.path.endswith("/confirm"):
                    return session.actions.confirm(action_id)
                return session.actions.cancel(action_id)
            if self.path == "/api/memory/remember":
                note = asdict(session.bridge.notes_store.remember(self._required_text(data, "text")))
                note["text"] = _public_text(note["text"])
                return {"note": note}
            return {"removed": session.bridge.notes_store.forget(self._required_text(data, "id"))}
        finally:
            if turn is not None:
                session.finish_stream(turn[1])
            else:
                session.operation.release()

    @staticmethod
    def _required_text(data: dict[str, object], key: str) -> str:
        value = data.get(key)
        if data.keys() != {key} or type(value) is not str or not value.strip() or "\0" in value:
            raise ValueError("invalid text")
        value.encode("utf-8")
        return value.strip()


class _StopServing(Exception):
    pass


class WebChatServer(FaceSimulatorServer):
    """Serve the chat UI and simulator API from one literal loopback address."""

    request_handler = _WebChatHandler
    allow_reuse_address = os.name != "nt"
    allow_reuse_port = False

    def __init__(
        self, config: FaceSimulatorConfig, session: WebChatSession, *,
        transport: LocalLlmTransport | None = None,
    ) -> None:
        self.session = session
        self.transport = transport
        self._stopping = Event()
        super().__init__(config, mouth_tracks=session.bridge.mouth_tracks)
        self.instance = DesktopInstance(config.host, self.server_port, uuid4().hex)

    def server_bind(self) -> None:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def request_stop(self) -> None:
        self._stopping.set()

    def service_actions(self) -> None:
        if self._stopping.is_set():
            raise _StopServing

    def serve_forever(self, poll_interval: float = .1) -> None:
        previous = {}

        def stop_on_signal(signum, frame):
            self.request_stop()

        try:
            if current_thread() is main_thread():
                for signum in (signal.SIGINT, signal.SIGTERM):
                    previous[signum] = signal.signal(signum, stop_on_signal)
            super().serve_forever(poll_interval)
        except (_StopServing, KeyboardInterrupt):
            pass
        finally:
            for signum, handler in previous.items():
                signal.signal(signum, handler)

    @property
    def expression(self) -> ExpressionStateContract:
        return self.session.expression

    @expression.setter
    def expression(self, contract: ExpressionStateContract) -> None:
        if contract != self.session.expression:
            self.session.send(contract)

    def handle_error(self, request, client_address) -> None:
        # The stdlib default emits a traceback with local filesystem paths.
        pass

    def server_close(self) -> None:
        try:
            self.session.close()
        finally:
            super().server_close()


# The request path is matched exactly; no untrusted input reaches resource lookup.
_TROKO_LABELS = ("Rostro", "Pomodoro", "Hoy", "Hábitos", "Recordatorios")
_HTML = (
    _web_asset("index.html")
    .replace("__FACE_SCREEN__", render_face_screen())
    .replace("__FACE_CONTROLS__", render_face_controls())
    .replace("__TROKO_OPTIONS__", "".join(
        f'<option value="{view}">{label}</option>' for view, label in zip(VIEWS, _TROKO_LABELS)
    ))
    .replace("__MAX_TITLE__", str(MAX_TITLE))
    .encode("utf-8")
)
_WEB_ROUTES = {
    "/assets/face.css": ("text/css; charset=utf-8", _web_asset("face.css").encode("utf-8")),
    "/assets/design-system.css": ("text/css; charset=utf-8", _web_asset("design-system.css").encode("utf-8")),
    "/assets/app.js": ("text/javascript; charset=utf-8", _web_asset("app.js").encode("utf-8")),
    "/assets/canvas.js": (
        "text/javascript; charset=utf-8",
        render_face_script(
            before_face="  previewOnly = companion.hidden || renderTroko();",
            start=False,
        ).encode("utf-8"),
    ),
}
