"""Deterministic local chat proposals; no LLM or mutation during detection."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
import re
from threading import Lock
from time import monotonic
from uuid import uuid4

from .file_organizer import audit_directory
from .troko_views import REDACTED, TrokoStore, _title
from .workspace_manager import WorkspaceManager


class ChatActionError(ValueError):
    """Public, fixed-message failure for a chat action."""


@dataclass(frozen=True, slots=True)
class ChatAction:
    kind: str
    summary: str
    title: str | None = None
    minutes: int | None = None
    time: str | None = None
    path: str | None = None


def _safe_title(value: str | None) -> str:
    try:
        if type(value) is not str:
            raise ValueError("invalid title")
        title = _title(value.strip())
    except ValueError:
        raise ChatActionError("Usa un título válido de hasta 120 caracteres.") from None
    if title != value.strip() or title == REDACTED:
        raise ChatActionError("El título contiene información privada o no permitida.")
    return title


def _audit_path(value: str | None) -> str:
    if type(value) is not str:
        raise ChatActionError("Ruta de auditoría no válida.")
    value = value.strip()
    if len(value) > 1024 or not value or any(ord(c) < 32 for c in value):
        raise ChatActionError("Ruta de auditoría no válida.")
    if value[0] in "\"'" and value[-1:] == value[0]:
        value = value[1:-1]
    spelling = value.replace("\\", "/").casefold()
    win = PureWindowsPath(value)
    if (
        not value or spelling.startswith("//") or ".." in win.parts
        or (win.drive and not Path(value).is_absolute())
        or any(part.casefold().rstrip(" .") in {
            ".git", ".venv", ".ai-workspace", ".ssh", ".aws", ".gnupg",
            ".codex", ".credentials", ".env",
        } for part in win.parts)
    ):
        raise ChatActionError("Ruta de auditoría no permitida.")
    return value


def detect_chat_action(message: str) -> ChatAction | None:
    """Recognize explicit Spanish commands, not conversational mentions."""
    text = message.strip()
    if "\n" in text or "\r" in text:
        return None
    match = re.fullmatch(r"(?:inicia(?: el)? )?pomodoro(?: ([0-9]{1,3})(?: minutos)?)?", text, re.I)
    if match:
        minutes = int(match[1] or 25)
        if not 1 <= minutes <= 90:
            raise ChatActionError("El Pomodoro debe durar entre 1 y 90 minutos.")
        return ChatAction("pomodoro_start", f"Iniciar Pomodoro de {minutes} minutos", minutes=minutes)
    for pattern, kind, summary in (
        (r"pausa(?: el)? pomodoro", "pomodoro_pause", "Pausar Pomodoro"),
        (r"reinicia(?: el)? pomodoro", "pomodoro_reset", "Reiniciar Pomodoro"),
    ):
        if re.fullmatch(pattern, text, re.I):
            return ChatAction(kind, summary)
    match = re.fullmatch(r"recu[eé]rdame(?: a las ([0-9]{2}:[0-9]{2}))?\s+(.+)", text, re.I)
    if match:
        if match[1] and not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", match[1]):
            raise ChatActionError("Usa una hora válida HH:MM.")
        if not match[1] and match[2].casefold().startswith("a las "):
            raise ChatActionError("Usa una hora válida HH:MM.")
        title = _safe_title(match[2])
        return ChatAction("reminder_add", "Añadir recordatorio: " + title
                          + (" · " + match[1] if match[1] else ""), title=title, time=match[1])
    for pattern, kind, label in (
        (r"anota tarea:\s*(.+)", "task_add", "Añadir tarea"),
        (r"agrega h[aá]bito:\s*(.+)", "habit_add", "Añadir hábito"),
        (r"marca h[aá]bito:\s*(.+)", "habit_toggle", "Alternar hábito"),
    ):
        match = re.fullmatch(pattern, text, re.I)
        if match:
            title = _safe_title(match[1])
            return ChatAction(kind, f"{label}: {title}", title=title)
    match = re.fullmatch(r"audita\s+(.+)", text, re.I)
    if match:
        return ChatAction("organize_audit", "Auditar la carpeta indicada (solo lectura)",
                          path=_audit_path(match[1]))
    return None


class PendingActionStore:
    """Bounded, expiring, single-use proposals; consume before execution."""

    def __init__(self, execute: Callable[[ChatAction], dict], *, ttl: float = 120,
                 clock: Callable[[], float] = monotonic) -> None:
        if not 0 < ttl <= 300:
            raise ValueError("invalid action TTL")
        self.execute = execute
        self.ttl = ttl
        self.clock = clock
        self._pending: dict[str, tuple[float, ChatAction]] = {}
        self._lock = Lock()

    def propose(self, action: ChatAction) -> dict:
        with self._lock:
            now = self.clock()
            self._prune(now)
            if len(self._pending) >= 32:
                raise ChatActionError("Cancela o confirma una propuesta pendiente primero.")
            action_id = uuid4().hex
            self._pending[action_id] = (now + self.ttl, action)
        return {"action_id": action_id, "type": action.kind, "summary": action.summary,
                "expires_in": self.ttl}

    def _prune(self, now: float) -> None:
        for key, (expiry, _) in list(self._pending.items()):
            if expiry <= now:
                del self._pending[key]

    def _consume(self, action_id: str) -> ChatAction:
        with self._lock:
            self._prune(self.clock())
            action = self._pending.pop(action_id, None) if type(action_id) is str else None
        if action is None:
            raise ChatActionError("La propuesta no existe, caducó o ya se utilizó.")
        return action[1]

    def confirm(self, action_id: str) -> dict:
        return self.execute(self._consume(action_id))

    def cancel(self, action_id: str) -> dict:
        self._consume(action_id)
        return {"cancelled": True, "summary": "Acción cancelada."}

    def clear(self) -> None:
        with self._lock:
            self._pending.clear()


def execute_chat_action(action: ChatAction, troko: TrokoStore,
                        manager: WorkspaceManager, workspace: str | None) -> dict:
    """Execute only the closed catalog; never apply or undo organizer plans."""
    kind = action.kind
    try:
        if kind == "task_add":
            if workspace is None:
                raise ChatActionError("Selecciona un workspace antes de añadir una tarea.")
            manager.add_task(workspace, _safe_title(action.title))
            return {"summary": "Tarea añadida.", "view": "today"}
        if kind == "organize_audit":
            report = audit_directory(_audit_path(action.path))
            return {
                "summary": f"Auditoría de solo lectura: {report.total_files} archivos, "
                           f"{report.total_directories} carpetas y "
                           f"{len(report.duplicate_groups)} grupos duplicados. Nada se modificó.",
                "view": "face", "read_only": True,
                "commands": [
                    'python -m ai_workspace.cli organize --interactive --source "ORIGEN" --target "DESTINO"',
                    'python -m ai_workspace.cli organize --undo --batch-id ID_DEL_LOTE',
                ],
            }
        if kind == "pomodoro_start":
            view, data = "pomodoro", {"action": "start", "minutes": action.minutes}
        elif kind in ("pomodoro_pause", "pomodoro_reset"):
            view, data = "pomodoro", {"action": kind.removeprefix("pomodoro_")}
        elif kind == "habit_add":
            view, data = "habits", {"action": "add", "title": _safe_title(action.title)}
        elif kind == "habit_toggle":
            view, data = "habits", {"action": "toggle_name", "title": _safe_title(action.title)}
        elif kind == "reminder_add":
            view, data = "reminders", {
                "action": "add", "title": _safe_title(action.title), "time": action.time,
            }
        else:
            raise ChatActionError("Acción no soportada.")
        snapshot = troko.update(view, data, chat_action=True)
        return {"summary": "Acción confirmada.", "view": view, "troko": snapshot}
    except ChatActionError:
        raise
    except (ValueError, OSError):
        raise ChatActionError("No se pudo completar la acción. Revisa los datos y permisos.") from None
