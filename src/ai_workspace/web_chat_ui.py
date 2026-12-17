"""Offline browser companion for the local chat, face and auditable notes."""

from __future__ import annotations

from collections import deque
from concurrent.futures import Future
from dataclasses import asdict, dataclass, field
from importlib.util import find_spec
import json
import re
from threading import Event, Lock, Thread
from typing import Callable

from .conversation_bridge import (
    PRIVATE_KEY_HEADER,
    VOICE_MODES,
    ConversationBridgeError,
    ConversationTurn,
    LiveConversationBridge,
    sanitize_text,
)
from .face_simulator import (
    FaceSimulatorConfig,
    FaceSimulatorError,
    FaceSimulatorServer,
    _FaceRequestHandler,
    _unique_fields,
    render_face_page,
)
from .face_style import FaceStyleConfig
from .voice_emotion import ExpressionStateContract, create_expression_state
from .workspace_manager import WorkspaceError, WorkspaceManager


MAX_REQUEST_BYTES = 16 * 1024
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
        self._expressions = deque([(0, expression)], maxlen=24)
        self._expression_lock = Lock()
        self.operation = Lock()
        self._capture_lock = Lock()
        self._capture: _Capture | None = None
        self._closed = False
        self.sounddevice_available = _available("sounddevice")
        self.faster_whisper_available = _available("faster_whisper")
        bridge.face_client = self
        bridge.set_face_enabled(True)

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
            "model": self.model,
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
        return {
            "workspaces": [asdict(item) for item in self.workspace_manager.list_workspaces()],
            "active_workspace": asdict(active.settings) if active is not None else None,
            "active_provider": self.bridge.active_provider,
            "remote_allowed": self.bridge.remote_allowed,
        }

    def select_workspace(self, name: str | None) -> dict[str, object]:
        workspace = self.workspace_manager.read_context(name) if name is not None else None
        self.bridge.set_workspace(workspace)
        return self.workspaces()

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
        return {"skill": self.bridge.active_skill, "voice": voice, "model": self.model}

    def turn_payload(self, turn: ConversationTurn) -> dict[str, object]:
        expression = self.expression
        voice_warning = None if turn.voice_played else _VOICE_WARNINGS.get(self.bridge.voice_mode)
        return {
            "reply": _public_text(turn.reply, preserve_coordinates=True),
            "emotion": turn.emotion,
            "operational_state": expression.operational_state,
            "voice_played": turn.voice_played,
            "voice_warning": voice_warning,
            "expression": expression.to_dict(),
        }

    def text_turn(self, prompt: str) -> dict[str, object]:
        self.send(create_expression_state(operational_state="listening", emotion="curious"))
        return self.turn_payload(self.bridge.process_turn(prompt))

    def start_mic(self, *, route: object = None) -> dict[str, bool]:
        with self._capture_lock:
            if self._closed or not self.operation.acquire(blocking=False):
                raise _RequestError(409, "Ya hay una operación en curso.")
            if route is not None:
                try:
                    self.check_route(route)
                except _RequestError:
                    self.operation.release()
                    raise
            capture = self._capture = _Capture()
            try:
                Thread(target=self._voice_turn, args=(capture,), daemon=True).start()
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

    def _voice_turn(self, capture: _Capture) -> None:
        transcript = ""

        def accept_output(line: str) -> None:
            nonlocal transcript
            if line.startswith("Tú (mic)> "):
                transcript = line.removeprefix("Tú (mic)> ")

        try:
            turn = self.bridge.process_voice_turn(
                stop=capture.stop, cancel=capture.cancel, on_started=capture.ready.set,
                before_transcription=capture.submitted.is_set, output_func=accept_output,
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
            self._closed = True
            if self._capture is not None:
                self._capture.cancel.set()
                self._capture.stop.set()


class _WebChatHandler(_FaceRequestHandler):
    server: WebChatServer

    def _style_payload(self, style: FaceStyleConfig) -> dict[str, object]:
        payload = super()._style_payload(style)
        for pack in payload["packs"]:
            pack["name"] = _public_text(pack["name"])
        return payload

    def _read_object(self) -> dict[str, object]:
        origins = self.headers.get_all("Origin")
        lengths = self.headers.get_all("Content-Length", [])
        if (
            (origins is not None and origins != [self.server.url])
            or self.headers.get_all("Transfer-Encoding") is not None
            or len(self.headers.get_all("Content-Type", [])) != 1
            or self.headers.get_content_type() != "application/json"
            or len(lengths) != 1
            or not lengths[0].isascii()
            or not lengths[0].isdecimal()
            or len(lengths[0]) > len(str(MAX_REQUEST_BYTES))
        ):
            raise ValueError("invalid headers")
        size = int(lengths[0])
        if not 0 < size <= MAX_REQUEST_BYTES:
            raise ValueError("invalid length")
        body = self.rfile.read(size)
        if len(body) != size:
            raise ValueError("incomplete body")
        data = json.loads(body.decode("utf-8"), object_pairs_hook=_unique_fields)
        if type(data) is not dict:
            raise ValueError("expected an object")
        return data

    def _run(self, action: Callable[[], dict[str, object]]) -> None:
        try:
            result = action()
        except _RequestError as error:
            self._json(error.status, {"error": str(error)})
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
            self._json(200, result)

    def _state(self) -> dict[str, object]:
        style = self._style_payload(self.server.style)
        return self.server.session.state() | {"style": style["style"], "packs": style["packs"]}

    def do_GET(self) -> None:
        if not self._valid_authority():
            self.send_error(400)
        elif self.path == "/":
            self._send(200, "text/html; charset=utf-8", _HTML)
        elif self.path == "/api/state":
            self._run(self._state)
        elif self.path == "/api/expression/events":
            self._run(self.server.session.expression_events)
        elif self.path == "/api/memory":
            self._run(self.server.session.memory)
        elif self.path == "/api/workspaces":
            self._run(self.server.session.workspaces)
        else:
            super().do_GET()

    def do_POST(self) -> None:
        if not self._valid_authority():
            self.send_error(400)
            return
        if self.path in {"/api/style", "/api/expression"}:
            super().do_POST()
            return
        if self.path not in {
            "/api/chat", "/api/chat/reset", "/api/config", "/api/memory/remember",
            "/api/memory/forget", "/api/mic/start", "/api/mic/stop",
            "/api/workspaces", "/api/workspaces/select", "/api/workspaces/reindex",
            "/api/provider",
        }:
            self.send_error(404)
            return
        self._run(self._post)

    def _post(self) -> dict[str, object]:
        data = self._read_object()
        session = self.server.session
        route = data.pop("route", None) if self.path in {"/api/chat", "/api/mic/start"} else None
        if self.path in {
            "/api/chat/reset", "/api/mic/start", "/api/mic/stop", "/api/workspaces/reindex",
        } and data:
            raise ValueError("expected an empty object")
        if self.path == "/api/mic/start":
            return session.start_mic(route=route)
        if self.path == "/api/mic/stop":
            return session.stop_mic()
        if not session.operation.acquire(blocking=False):
            raise _RequestError(409, "Ya hay una operación en curso.")
        try:
            if self.path == "/api/workspaces":
                if data.keys() != {"name", "tone", "privacy_level", "allow_remote"}:
                    raise WorkspaceError("invalid_workspace_policy")
                workspace = session.workspace_manager.create(**data)
                return session.workspaces() | {"created": asdict(workspace)}
            if self.path == "/api/workspaces/select":
                if data.keys() != {"name"}:
                    raise WorkspaceError("invalid_workspace_name")
                return session.select_workspace(data["name"])
            if self.path == "/api/workspaces/reindex":
                return session.reindex_workspace()
            if self.path == "/api/provider":
                session.bridge.set_provider(self._required_text(data, "provider"))
                return session.workspaces()
            if self.path == "/api/config":
                return session.configure(data)
            if self.path == "/api/chat/reset":
                session.bridge.reset()
                return {"reset": True}
            if self.path == "/api/chat":
                if route is not None:
                    session.check_route(route)
                prompt = self._required_text(data, "text")
                return session.text_turn(prompt)
            if self.path == "/api/memory/remember":
                note = asdict(session.bridge.notes_store.remember(self._required_text(data, "text")))
                note["text"] = _public_text(note["text"])
                return {"note": note}
            return {"removed": session.bridge.notes_store.forget(self._required_text(data, "id"))}
        finally:
            session.operation.release()

    @staticmethod
    def _required_text(data: dict[str, object], key: str) -> str:
        value = data.get(key)
        if data.keys() != {key} or type(value) is not str or not value.strip() or "\0" in value:
            raise ValueError("invalid text")
        value.encode("utf-8")
        return value.strip()


class WebChatServer(FaceSimulatorServer):
    """Serve the chat UI and simulator API from one literal loopback address."""

    request_handler = _WebChatHandler

    def __init__(self, config: FaceSimulatorConfig, session: WebChatSession) -> None:
        if config.host != "127.0.0.1":
            raise FaceSimulatorError("chat-ui requires 127.0.0.1")
        self.session = session
        super().__init__(config)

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
        self.session.close()
        super().server_close()


_CSS = """
:root { color: #e9edf5; --surface: #151b28; --edge: #323d50; --muted: #aab7cc; }
body { background: #0d111a; }
main { max-width: 1260px; padding: 28px 20px; }
h1 { font-size: 1.65rem; letter-spacing: -.025em; }
.layout { display: grid; grid-template-columns: auto minmax(0, 1fr); gap: 20px; }
.avatar, .conversation, .memory { background: var(--surface); border: 1px solid var(--edge);
  border-radius: 14px; padding: 16px; }
.avatar { width: 330px; max-width: calc(100vw - 75px); }
.avatar:has(canvas.zoom) { width: 488px; }
.avatar aside > section:not(:last-child) { display: none; }
.avatar section { margin: 16px 0 0; }
.avatar .viewport { max-width: calc(100% - 8px); margin: auto; }
.avatar .style-grid { grid-template-columns: 1fr; }
.badges { display: flex; flex-wrap: wrap; gap: 6px; margin: 0 0 12px; }
.badge { border: 1px solid #42617b; background: #1d3046; border-radius: 100px;
  padding: 4px 10px; font: 13px system-ui, sans-serif; }
.chat-column { min-width: 0; display: grid; gap: 12px; }
.conversation { min-width: 0; display: flex; flex-direction: column; gap: 12px; }
.chat-controls { display: flex; align-items: end; flex-wrap: wrap; gap: 8px; }
.chat-controls label { display: grid; gap: 4px; color: var(--muted); font-size: 13px; }
.chat-controls input:not([type]) { width: 150px; }
#workspace-fields { margin: 8px 0 0; padding: 8px; border: 1px solid var(--edge); }
#workspace-fields .remote-consent { display: flex; align-items: center; }
input:not([type]), textarea { color: inherit; background: #101622; border: 1px solid #4b586f;
  border-radius: 7px; font: inherit; padding: 7px 9px; box-sizing: border-box; }
button { border-radius: 7px; min-height: 30px; }
button:disabled, select:disabled { opacity: .6; cursor: default; }
textarea:focus-visible, select:focus-visible { outline: 2px solid #38F2FF; }
#messages { min-height: 240px; height: min(54vh, 560px); overflow: auto;
  padding: 12px; background: #101622; border: 1px solid var(--edge); border-radius: 9px; }
.message { width: fit-content; max-width: 90%; margin: 0 0 10px; padding: 10px 12px;
  border: 1px solid var(--edge); border-radius: 10px; overflow-wrap: anywhere; }
.message.user { margin-left: auto; background: #1b304a; }
.message.assistant { background: #1d2535; }
.message p { white-space: pre-wrap; }
.message p, .message ul, .message ol { margin: 6px 0; }
.code-toolbar { display: flex; color: var(--muted); justify-content: space-between;
  align-items: center; gap: 8px; margin-top: 8px; }
.message pre { margin-top: 4px; white-space: pre; overflow-wrap: normal; }
#composer { display: grid; grid-template-columns: 1fr auto; gap: 7px; }
#prompt { grid-column: 1 / -1; resize: vertical; min-height: 52px; }
#send { justify-self: end; background: #8fddf3; color: #10202d; border-color: #8fddf3; }
#mic[aria-pressed="true"] { background: #702d40; border-color: #f895ad; }
#chat-status, #memory-status { margin: 0; color: #ffbcaa; min-height: 1.2em; }
.memory summary { cursor: pointer; }
.memory ul { padding: 0; list-style-type: none; }
.memory li { border-top: 1px solid var(--edge); padding: 8px 0; overflow-wrap: anywhere; }
.memory li code { display: block; color: var(--muted); margin-bottom: 4px; }
.memory li p { white-space: pre-wrap; margin: 4px 0; }
#memory-form { display: flex; flex-wrap: wrap; gap: 8px; }
#note { flex: 1 1 180px; min-width: 0; }
@media (max-width: 880px) {
  .layout { grid-template-columns: minmax(0, 1fr); }
  .avatar { width: auto; max-width: none; }
  .avatar:has(canvas.zoom) { width: auto; }
  .avatar .style-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}
"""

_AVATAR_START = """
<div class="avatar">
<div class="badges" aria-label="Estado del avatar">
<span class="badge" id="live-state"></span><span class="badge" id="live-emotion"></span>
</div>
"""

_AVATAR_END = """
</div>
<div class="chat-column">
<section class="conversation" aria-label="Conversación">
<div class="chat-controls">
  <label>Proyecto <select id="chat-workspace"><option value="">Sin proyecto</option></select></label>
  <button type="button" id="workspace-reindex" disabled>Reindexar</button>
  <label>Proveedor <select id="chat-provider">
    <option value="local_llm">Ollama local ($0)</option>
    <option value="gemini_cli">Gemini CLI</option>
    <option value="chatgpt">ChatGPT</option>
  </select></label>
  <span class="badge" id="workspace-badge" aria-live="polite"></span>
</div>
<details id="workspace-new">
  <summary>+ Nuevo</summary>
  <form id="workspace-form">
    <fieldset id="workspace-fields" class="chat-controls">
      <legend>Nuevo proyecto</legend>
      <label>Nombre <input id="workspace-name" required pattern="[a-z0-9][a-z0-9_&#92;-]{0,47}"
        maxlength="48" placeholder="mi-proyecto" autocomplete="off"></label>
      <label>Tono <select id="workspace-tone"><option>work</option><option>academic</option>
        <option>personal</option></select></label>
      <label>Privacidad <select id="workspace-privacy">
        <option>local-only</option><option>private-context</option>
        <option>internal</option><option>public</option>
      </select></label>
      <label class="remote-consent"><input type="checkbox" id="workspace-remote" disabled>
        Permitir proveedores remotos</label>
      <button type="submit">Crear y activar</button>
    </fieldset>
  </form>
</details>
<div class="chat-controls">
  <label>Skill <select id="chat-skill"><option value="">Off</option></select></label>
  <label>Voz <select id="chat-voice"><option>off</option><option>piper</option><option>v14</option></select></label>
  <form id="model-form" class="chat-controls">
    <label>Modelo <input id="chat-model" required maxlength="128" autocomplete="off"></label>
    <button type="submit">Aplicar</button>
  </form>
  <button id="chat-reset">Limpiar chat</button>
</div>
<div id="messages" role="log" aria-label="Mensajes"></div>
<p id="chat-status" role="status"></p>
<form id="composer">
  <textarea id="prompt" rows="2" maxlength="4000" aria-label="Mensaje"
    placeholder="Escribe un mensaje"></textarea>
  <button type="button" id="mic" aria-pressed="false">Micrófono PTT</button>
  <button type="submit" id="send">Enviar</button>
</form>
</section>
<details class="memory" id="memory">
  <summary>Memoria y perfil <span id="memory-count"></span></summary>
  <p id="profile-status"></p>
  <ul id="notes"></ul>
  <form id="memory-form">
    <input id="note" aria-label="Nueva nota" placeholder="Nueva nota" required maxlength="300" autocomplete="off">
    <button type="submit">Guardar nota</button>
    <button type="button" id="forget-all">Limpiar todas</button>
  </form>
  <p id="memory-status" role="status"></p>
</details>
</div>
"""

_SCRIPT = r"""
const chatControls = ["chat-skill", "chat-voice", "chat-model", "chat-reset", "send",
  "chat-workspace", "chat-provider", "workspace-fields"];
let chatBusy = false;
let micActive = false;
let workspaceState = null;
let lastSequence = null;
const animations = [];
let animating = false;

async function api(path, data) {
  const response = await fetch(path, {
    cache: "no-store",
    ...(data === undefined ? {} : {
      method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(data)
    })
  });
  const result = await response.json();
  if (!response.ok) throw new Error(result.message || result.error || "La operación falló.");
  return result;
}

function showExpression(expression) {
  apply(expression);
  $("live-state").textContent = expression.operational_state;
  $("live-emotion").textContent = expression.emotion;
}

function animateExpressions() {
  const next = animations.shift();
  animating = Boolean(next);
  if (!next) return;
  showExpression(next);
  setTimeout(animateExpressions, animations.length ? 130 : 35);
}

async function chatFacePoll() {
  try {
    const {events} = await api("/api/expression/events");
    if (lastSequence === null) {
      showExpression(events.at(-1).expression);
    } else {
      animations.push(...events.filter(event => event.sequence > lastSequence)
        .map(event => event.expression));
      if (!animating) animateExpressions();
    }
    lastSequence = events.at(-1).sequence;
  } catch {
    $("live-state").textContent = "sin conexión";
  } finally {
    setTimeout(chatFacePoll, 150);
  }
}

function element(tag, value) {
  const node = document.createElement(tag);
  if (value !== undefined) node.textContent = value;
  return node;
}

function codeBlock(lines, language) {
  const section = element("div");
  const toolbar = element("div");
  toolbar.className = "code-toolbar";
  const copy = element("button", "Copiar");
  copy.type = "button";
  const value = lines.join("\n");
  copy.onclick = async () => {
    try {
      await navigator.clipboard.writeText(value);
      copy.textContent = "Copiado";
    } catch {
      copy.textContent = "Copia no disponible";
    }
  };
  toolbar.append(element("span", language || "Código"), copy);
  const block = element("pre");
  block.append(element("code", value));
  section.append(toolbar, block);
  return section;
}

function renderReply(target, text) {
  const lines = text.split(/\r\n|\n|\r/);
  const fence = /^\s*\x60{3}([\w.+-]*)\s*$/;
  const bullet = /^\s*(?:([-+*])|(\d+)[.)])\s+(.+)$/;
  let paragraph = [];
  let list = null;
  const flush = () => {
    if (paragraph.length) target.append(element("p", paragraph.join("\n")));
    paragraph = [];
    list = null;
  };
  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];
    const opening = line.match(fence);
    const entry = line.match(bullet);
    if (opening) {
      flush();
      const code = [];
      while (++i < lines.length && !/^\s*\x60{3}\s*$/.test(lines[i])) code.push(lines[i]);
      target.append(codeBlock(code, opening[1]));
    } else if (entry) {
      if (paragraph.length) flush();
      const tag = entry[2] ? "ol" : "ul";
      if (list?.localName !== tag) {
        list = element(tag);
        if (entry[2]) list.start = Number(entry[2]);
        target.append(list);
      }
      list.append(element("li", entry[3]));
    } else if (!line.trim()) {
      flush();
    } else {
      list = null;
      paragraph.push(line);
    }
  }
  flush();
}

function message(role, text) {
  const article = element("article");
  article.classList.add("message", role);
  article.append(element("strong", role === "user" ? "Tú" : "Asistente"));
  if (role === "user") article.append(element("p", text));
  else renderReply(article, text);
  $("messages").append(article);
  $("messages").scrollTop = $("messages").scrollHeight;
}

function syncControls() {
  for (const id of chatControls) $(id).disabled = chatBusy || micActive;
  $("chat-provider").disabled ||= !workspaceState;
  $("chat-workspace").disabled ||= !workspaceState;
  $("workspace-reindex").disabled = chatBusy || micActive || !workspaceState?.active_workspace;
  $("model-form").querySelector("button").disabled = chatBusy || micActive;
  $("mic").disabled = chatBusy;
  $("mic").textContent = micActive ? "Detener y enviar" : "Micrófono PTT";
  $("mic").setAttribute("aria-pressed", String(micActive));
}

async function chatAction(action) {
  if (chatBusy) return;
  chatBusy = true;
  syncControls();
  $("chat-status").textContent = "";
  try {
    await action();
  } catch (error) {
    $("chat-status").textContent = error.message;
    try { workspaceFields(await api("/api/workspaces")); } catch { /* Keep the original error. */ }
  } finally {
    chatBusy = false;
    syncControls();
  }
}

function configFields(data) {
  $("chat-skill").value = data.skill || "";
  $("chat-voice").value = data.voice;
  $("chat-model").value = data.model;
}

function activeRoute() {
  return {
    workspace: workspaceState?.active_workspace?.name ?? null,
    provider: workspaceState?.active_provider ?? "local_llm"
  };
}

function workspaceFields(data) {
  const before = activeRoute().workspace;
  workspaceState = data;
  const active = data.active_workspace;
  $("chat-workspace").replaceChildren(option("", "Sin proyecto"),
    ...data.workspaces.map(workspace => option(workspace.name)));
  if (active && !data.workspaces.some(workspace => workspace.name === active.name)) {
    $("chat-workspace").append(option(active.name));
  }
  $("chat-workspace").value = active?.name ?? "";
  for (const entry of $("chat-provider").options) {
    entry.disabled = entry.value !== "local_llm" && !data.remote_allowed;
  }
  $("chat-provider").value = data.active_provider;
  const provider = $("chat-provider").selectedOptions[0].textContent;
  $("workspace-badge").textContent = (active?.privacy_level ?? "Sin proyecto") + " · " + provider;
  if (before !== activeRoute().workspace) {
    $("messages").replaceChildren();
    $("prompt").value = "";
  }
}

function syncRemoteConsent() {
  const limited = ["private-context", "local-only"].includes($("workspace-privacy").value);
  $("workspace-remote").disabled = limited;
  if (limited) $("workspace-remote").checked = false;
}

$("workspace-privacy").onchange = syncRemoteConsent;
$("workspace-form").onsubmit = event => {
  event.preventDefault();
  chatAction(async () => {
    const data = await api("/api/workspaces", {
      name: $("workspace-name").value,
      tone: $("workspace-tone").value,
      privacy_level: $("workspace-privacy").value,
      allow_remote: $("workspace-remote").checked
    });
    workspaceFields(data);
    workspaceFields(await api("/api/workspaces/select", {name: data.created.name}));
    event.target.reset();
    syncRemoteConsent();
    $("workspace-new").open = false;
  });
};
$("chat-workspace").onchange = event => chatAction(async () => {
  workspaceFields(await api("/api/workspaces/select", {name: event.target.value || null}));
});
$("workspace-reindex").onclick = () => chatAction(async () => {
  const data = await api("/api/workspaces/reindex", {});
  workspaceFields(data);
  $("chat-status").textContent = "Archivos indexados: " + data.indexed;
});
$("chat-provider").onchange = event => chatAction(async () => {
  workspaceFields(await api("/api/provider", {provider: event.target.value}));
});

async function configure(change) {
  const before = await api("/api/state");
  try {
    configFields(await api("/api/config", change));
  } catch (error) {
    configFields(before);
    throw error;
  }
}

$("chat-skill").onchange = event => chatAction(() => configure({skill: event.target.value || null}));
$("chat-voice").onchange = event => chatAction(() => configure({voice: event.target.value}));
$("model-form").onsubmit = event => {
  event.preventDefault();
  chatAction(() => configure({model: $("chat-model").value.trim()}));
};
$("chat-reset").onclick = () => chatAction(async () => {
  await api("/api/chat/reset", {});
  $("messages").replaceChildren();
});
$("composer").onsubmit = event => {
  event.preventDefault();
  const text = $("prompt").value.trim();
  if (!text || micActive) return;
  chatAction(async () => {
    $("prompt").value = "";
    message("user", text);
    const turn = await api("/api/chat", {text, route: activeRoute()});
    message("assistant", turn.reply);
    if (turn.voice_warning) {
      $("chat-status").textContent = turn.voice_warning;
    }
  });
};
$("prompt").onkeydown = event => {
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
    event.preventDefault();
    $("composer").requestSubmit();
  }
};
$("mic").onclick = () => chatAction(async () => {
  if (!micActive) {
    await api("/api/mic/start", {route: activeRoute()});
    micActive = true;
    return;
  }
  try {
    const turn = await api("/api/mic/stop", {});
    if (turn.transcript) message("user", turn.transcript);
    if (turn.reply) {
      message("assistant", turn.reply);
      if (turn.voice_warning) {
        $("chat-status").textContent = turn.voice_warning;
      }
    } else {
      $("chat-status").textContent = "No se detectó voz o terminó el tiempo de captura.";
    }
  } finally {
    micActive = false;
  }
});

async function refreshMemory() {
  const data = await api("/api/memory");
  $("profile-status").textContent = data.profile.loaded
    ? "USER_PROFILE.md cargado" : "USER_PROFILE.md sin cargar";
  $("memory-count").textContent = "(" + data.notes.length + ")";
  $("forget-all").disabled = !data.notes.length;
  $("notes").replaceChildren(...data.notes.map(note => {
    const item = element("li");
    const forget = element("button", "Olvidar");
    forget.onclick = () => memoryAction(() => api("/api/memory/forget", {id: note.id}));
    item.append(element("code", note.id), element("p", note.text), forget);
    return item;
  }));
}

let memoryBusy = false;
async function memoryAction(action) {
  if (memoryBusy) return;
  memoryBusy = true;
  $("memory-status").textContent = "";
  try {
    await action();
    await refreshMemory();
  } catch (error) {
    $("memory-status").textContent = error.message;
  } finally {
    memoryBusy = false;
  }
}

$("memory").ontoggle = () => { if ($("memory").open) memoryAction(async () => {}); };
$("memory-form").onsubmit = event => {
  event.preventDefault();
  memoryAction(async () => {
    await api("/api/memory/remember", {text: $("note").value});
    $("note").value = "";
  });
};
$("forget-all").onclick = () => {
  if (window.confirm("¿Olvidar todas las notas?")) {
    memoryAction(() => api("/api/memory/forget", {id: "all"}));
  }
};

chatAction(async () => {
  workspaceFields(await api("/api/workspaces"));
  const data = await api("/api/state");
  $("chat-skill").replaceChildren(option("", "Off"),
    ...data.skills.map(skill => option(skill.name)));
  configFields(data);
  $("memory-count").textContent = "(" + data.notes_count + ")";
  if (!data.mic.sounddevice_available || !data.mic.faster_whisper_available) {
    $("mic").title = "El micrófono necesita sounddevice y faster_whisper instalados localmente.";
  }
});
"""

_HTML = render_face_page(
    title="Chat local", css=_CSS, avatar_start=_AVATAR_START, avatar_end=_AVATAR_END,
    script=_SCRIPT, start_poll="document.documentElement.lang = 'es'; chatFacePoll();",
)
