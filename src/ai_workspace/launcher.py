"""Safe, local-only preparation for the desktop launcher."""

from __future__ import annotations

from dataclasses import dataclass
import errno
from http.client import HTTPConnection, HTTPException
import json
import math
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
from threading import Timer
import time
from typing import Iterable
import webbrowser

from .local_llm_execution import MODEL_PATTERN
from .desktop_instance import LOOPBACK_HOSTS, loopback_url
from .web_chat_ui import _model_name


DEFAULT_MODEL_PREFERENCE = ("qwen2.5-coder:7b", "qwen2.5:7b", "llama3.2:3b", "llama3.2")
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8766
DEFAULT_OLLAMA_PORT = 11434
MAX_TAGS_BYTES = 1024 * 1024


class LauncherError(ValueError):
    """A fixed, sanitized launcher failure."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def validate_desktop_address(host: str, port: int) -> None:
    if host not in LOOPBACK_HOSTS:
        raise LauncherError("invalid_host", "Solo se permite 127.0.0.1 o ::1.")
    if type(port) is not int or not 1 <= port <= 65535:
        raise LauncherError("invalid_port", "El puerto debe estar entre 1 y 65535.")


def _validate_ollama_address(host: str, port: int) -> None:
    if host != DEFAULT_HOST:
        raise LauncherError("invalid_host", "Configura Ollama en 127.0.0.1.")
    validate_desktop_address(host, port)


def find_app_browser() -> Path | None:
    """Find an installed Chromium-based browser without executing discovery commands."""
    windows = os.name == "nt"
    # Ignore relative PATH entries (including implicit current-directory lookup).
    path_dirs = [
        Path(entry) for entry in os.environ.get("PATH", os.defpath).split(os.pathsep)
        if Path(entry).is_absolute() and Path(entry) != Path.cwd()
    ]
    search_path = os.pathsep.join(map(str, path_dirs))
    if windows:
        roots = [
            Path(value) for key in ("ProgramW6432", "ProgramFiles", "ProgramFiles(x86)")
            if (value := os.environ.get(key)) and Path(value).is_absolute()
        ]
        browsers = (
            (("msedge.exe",), Path("Microsoft/Edge/Application/msedge.exe")),
            (("chrome.exe",), Path("Google/Chrome/Application/chrome.exe")),
            (("chromium.exe",), Path("Chromium/Application/chrome.exe")),
        )
    else:
        roots = []
        browsers = (
            (("msedge", "microsoft-edge"), None),
            (("chrome", "google-chrome"), None),
            (("chromium", "chromium-browser"), None),
        )
    for names, relative in browsers:
        if relative is not None:
            for root in roots:
                candidate = root / relative
                if candidate.is_file():
                    return candidate
        if search_path:
            for name in names:
                found = shutil.which(name, path=search_path)
                if found:
                    candidate = Path(found)
                    if (candidate.is_absolute() and candidate.parent in path_dirs
                            and candidate.suffix.lower() not in {".cmd", ".bat"}
                            and (not windows or candidate.suffix.lower() == ".exe")
                            and candidate.is_file()):
                        return candidate
    return None


def open_app_window(url: str, *, browser_finder=None, popen=None, fallback_opener=None) -> None:
    """Open only a literal loopback origin in a detached app window, or a normal tab."""
    if not isinstance(url, str) or not (
        match := re.fullmatch(r"http://(127\.0\.0\.1|\[::1\])(?::([0-9]{1,5}))?", url)
    ):
        raise LauncherError("invalid_url", "Solo se permite una URL HTTP local con puerto.")
    validate_desktop_address(match.group(1).strip("[]"), int(match.group(2) or 80))
    browser_finder = browser_finder if browser_finder is not None else find_app_browser
    popen = popen if popen is not None else subprocess.Popen
    fallback_opener = fallback_opener if fallback_opener is not None else webbrowser.open
    detached = (
        {"creationflags": subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP}
        if os.name == "nt" else {"start_new_session": True}
    )
    try:
        executable = browser_finder()
        if executable is not None:
            popen(
                [str(executable), f"--app={url}"], shell=False,
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                **detached,
            )
            return
    except (OSError, ValueError):
        pass
    try:
        fallback_opener(url)
    except (OSError, webbrowser.Error):
        # The CLI has already printed the URL for manual use.
        pass


def _valid_model(value: object) -> bool:
    try:
        return bool(MODEL_PATTERN.fullmatch(_model_name(value)))
    except ValueError:
        return False


def _safe_models(values: Iterable[object]) -> list[str]:
    return list(dict.fromkeys(value for value in values if _valid_model(value)))


def _shutdown_socket(connection_socket: socket.socket) -> None:
    try:
        connection_socket.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass


def probe_ollama(
    host: str = DEFAULT_HOST, port: int = DEFAULT_OLLAMA_PORT, timeout_s: float = 1.5,
) -> tuple[bool, list[str]]:
    """GET /api/tags directly, rejecting redirects and limiting time and body size."""
    _validate_ollama_address(host, port)
    if not math.isfinite(timeout_s) or timeout_s <= 0:
        raise LauncherError("invalid_timeout", "El tiempo de espera debe ser positivo.")
    deadline = time.monotonic() + timeout_s
    connection = HTTPConnection(host, port, timeout=timeout_s)
    timer = None
    response = None
    try:
        connection.connect()
        remaining = deadline - time.monotonic()
        if remaining <= 0 or connection.sock is None:
            return False, []
        # An absolute deadline also interrupts a slow/drip-fed HTTP response.
        connection.sock.settimeout(remaining)
        timer = Timer(remaining, _shutdown_socket, args=(connection.sock,))
        timer.daemon = True
        timer.start()
        connection.request("GET", "/api/tags", headers={"Accept": "application/json"})
        response = connection.getresponse()
        if response.status != 200:
            return False, []
        body = response.read(MAX_TAGS_BYTES + 1)
        if len(body) > MAX_TAGS_BYTES or time.monotonic() >= deadline:
            return False, []
        document = json.loads(body)
        if not isinstance(document, dict) or not isinstance(document.get("models"), list):
            return False, []
        models = _safe_models(
            entry.get("name") for entry in document["models"] if isinstance(entry, dict)
        )
        return True, models
    except (OSError, HTTPException, ValueError, RecursionError):
        return False, []
    finally:
        if timer is not None:
            timer.cancel()
        if response is not None:
            response.close()
        connection.close()


def _match_model(name: str, installed: list[str]) -> str | None:
    if name in installed:
        return name
    # An omitted tag (or :latest) denotes the family; never substitute a
    # different size/version for an explicit tag.
    family, separator, tag = name.rpartition(":")
    if not separator:
        family = name
    elif tag != "latest":
        return None
    for candidate in (family, family + ":latest"):
        if candidate in installed:
            return candidate
    return next((model for model in installed if model.startswith(family + ":")), None)


def select_best_model(
    installed_models: Iterable[str], preferred: str | None = None,
    fallback: str = "qwen2.5:7b",
) -> tuple[str, bool]:
    installed = _safe_models(installed_models)
    if preferred is not None and not _valid_model(preferred):
        raise LauncherError("invalid_model", "El identificador de modelo no es válido.")
    if not _valid_model(fallback):
        raise LauncherError("invalid_model", "El modelo alternativo no es válido.")
    preferences = ((preferred,) if preferred is not None else ()) + DEFAULT_MODEL_PREFERENCE
    for name in preferences:
        match = _match_model(name, installed)
        if match is not None:
            return match, True
    return (installed[0], True) if installed else (fallback, False)


@dataclass(frozen=True, slots=True)
class OllamaStatus:
    ready: bool
    started: bool
    models: tuple[str, ...] = ()
    warning: str | None = None


def ensure_ollama_running(
    host: str = DEFAULT_HOST, port: int = DEFAULT_OLLAMA_PORT, *,
    auto_start: bool = True, timeout_s: float = 1.5, startup_timeout_s: float = 15.0,
    probe=None, which=None, popen=None, monotonic=None, sleep=None,
) -> OllamaStatus:
    """Reuse Ollama or start a detached local instance, never download a model."""
    _validate_ollama_address(host, port)
    if not math.isfinite(timeout_s) or timeout_s <= 0:
        raise LauncherError("invalid_timeout", "El tiempo de espera debe ser positivo.")
    if not math.isfinite(startup_timeout_s) or not 0 < startup_timeout_s <= 15:
        raise LauncherError("invalid_timeout", "El arranque debe esperar como máximo 15 segundos.")
    probe = probe if probe is not None else probe_ollama
    which = which if which is not None else shutil.which
    popen = popen if popen is not None else subprocess.Popen
    monotonic = monotonic if monotonic is not None else time.monotonic
    sleep = sleep if sleep is not None else time.sleep
    ready, models = probe(host, port, timeout_s=timeout_s)
    if ready:
        return OllamaStatus(True, False, tuple(_safe_models(models)))
    if not auto_start:
        return OllamaStatus(False, False, warning="Ollama no está disponible; el chat abre en modo local sin modelo.")
    try:
        executable = which("ollama")
    except OSError:
        executable = None
    if not executable or Path(executable).suffix.lower() in {".cmd", ".bat"}:
        return OllamaStatus(False, False, warning="No se encontró un ejecutable de Ollama; las vistas locales siguen disponibles.")
    env = {
        key: value for key, value in os.environ.items()
        if key.upper() not in {"HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "OLLAMA_HOST"}
    }
    env["OLLAMA_HOST"] = f"{DEFAULT_HOST}:{port}"
    detached = (
        {"creationflags": subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP}
        if os.name == "nt" else {"start_new_session": True}
    )
    try:
        process = popen(
            [executable, "serve"], shell=False, env=env,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            **detached,
        )
    except (OSError, ValueError):
        return OllamaStatus(False, False, warning="No se pudo iniciar Ollama; las vistas locales siguen disponibles.")
    deadline = monotonic() + startup_timeout_s
    while (remaining := deadline - monotonic()) > 0:
        ready, models = probe(host, port, timeout_s=min(timeout_s, remaining))
        if ready:
            return OllamaStatus(True, True, tuple(_safe_models(models)))
        if process.poll() is not None:
            return OllamaStatus(False, True, warning="Ollama terminó antes de estar listo; las vistas locales siguen disponibles.")
        remaining = deadline - monotonic()
        if remaining > 0:
            sleep(min(0.25, remaining))
    return OllamaStatus(False, True, warning="Ollama no respondió a tiempo; las vistas locales siguen disponibles.")


def check_port_available(host: str = DEFAULT_HOST, port: int = DEFAULT_PORT) -> bool:
    """Probe whether a loopback port can be bound without listening."""
    validate_desktop_address(host, port)
    try:
        family = socket.AF_INET6 if host == "::1" else socket.AF_INET
        with socket.socket(family, socket.SOCK_STREAM) as probe:
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            else:
                probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            probe.bind((host, port))
            return True
    except OSError:
        return False


def prepare_launch_plan(
    host: str = DEFAULT_HOST, port: int = DEFAULT_PORT, *,
    model: str | None = None, voice: str = "off", auto_start: bool = True,
    dry_run: bool = False, ollama_port: int = DEFAULT_OLLAMA_PORT,
) -> dict[str, object]:
    validate_desktop_address(host, port)
    _validate_ollama_address(DEFAULT_HOST, ollama_port)
    if voice not in ("off", "piper", "v14"):
        raise LauncherError("invalid_voice", "El modo de voz no es válido.")
    if model is not None and not _valid_model(model):
        raise LauncherError("invalid_model", "El identificador de modelo no es válido.")
    selected_port = port if dry_run else next(
        (candidate for candidate in range(port, min(port + 10, 65536))
         if (host != DEFAULT_HOST or candidate != ollama_port) and check_port_available(host, candidate)),
        None,
    )
    if selected_port is None:
        raise LauncherError("port_in_use", "No se encontró un puerto local disponible en el rango solicitado.")
    status = (
        OllamaStatus(False, False) if dry_run
        else ensure_ollama_running(DEFAULT_HOST, ollama_port, auto_start=auto_start)
    )
    warnings = [status.warning] if status.warning else []
    selected_model, installed = select_best_model(status.models, preferred=model)
    if dry_run:
        warnings.append("Simulación: disponibilidad de Ollama, modelos y puerto sin comprobar.")
    elif not installed:
        warnings.append("No hay modelos instalados disponibles; el modelo alternativo no se descargará.")
    elif model is not None and _match_model(model, list(status.models)) is None:
        warnings.append("El modelo solicitado no está instalado; se utilizará otro modelo disponible.")
    if selected_port != port:
        warnings.append("port_in_use: se seleccionó un puerto local alternativo.")
    return {
        "url": loopback_url(host, selected_port),
        "host": host,
        "port": selected_port,
        "ollama_ready": status.ready,
        "ollama_started": status.started,
        "selected_model": selected_model,
        "model_installed": installed,
        "voice": voice,
        "warnings": warnings,
    }
