"""Explicit, bounded test execution for trusted local repositories only."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
from threading import Lock, Thread
from time import monotonic
import unicodedata

from .code_context import CodeContextError, _file_path, _linked, _parts, normalize_repo_path
from .conversation_bridge import PRIVATE_KEY_HEADER, sanitize_text


RUNNER_IDS = ("python_unittest", "pytest", "node_test", "npm_test")
MAX_OUTPUT_BYTES = 16 * 1024
_MAX_MANIFEST_BYTES = 64 * 1024
_ENV_NAMES = {
    "PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "TEMP", "TMP", "TMPDIR",
    "LANG", "LC_ALL", "LC_CTYPE", "SYSTEMDRIVE",
}
_ABSOLUTE_PATH = re.compile(
    r"""(?<![\w:/<])(?:[A-Za-z]:[/\\]|\\\\|/(?!/))(?!\s)[^\s`"'<>|,;()]+"""
)
_QUOTED_PATH = re.compile(r"""(["'])(?:[A-Za-z]:[/\\]|\\\\|/)[^\r\n]*?\1""")
_ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_RUN_LOCK = Lock()
_pending_reader: Thread | None = None


def _root(repo_path: str | Path) -> Path:
    root = normalize_repo_path(repo_path)
    try:
        original = Path(repo_path).absolute()
        if any(_linked(path.lstat()) for path in (original, *original.parents)):
            raise ValueError
        if root == Path(root.anchor) or root == Path.home().resolve():
            raise ValueError
        if os.name == "nt":
            system = Path(os.environ.get("SystemRoot", root.anchor + "Windows")).resolve()
            if root == system or system in root.parents:
                raise ValueError
            if len(root.parts) == 2 and root.name.casefold() in {
                "users", "program files", "program files (x86)", "programdata",
            }:
                raise ValueError
        else:
            protected = ("/bin", "/sbin", "/etc", "/usr", "/lib", "/lib64", "/proc",
                         "/sys", "/dev", "/boot", "/run")
            if any(root == Path(path) or Path(path) in root.parents for path in protected):
                raise ValueError
            if str(root) in {"/home", "/tmp", "/var", "/opt", "/private", "/Users"}:
                raise ValueError
        return root
    except (OSError, ValueError, RuntimeError):
        raise CodeContextError("invalid_repo_path") from None


def _inside(root: Path, relative: str, *, directory: bool = False) -> Path | None:
    """Check regular internal entries, including explicitly permitted venv executables."""
    path = root / relative
    try:
        for parent in (path, *path.parents):
            if parent == root:
                break
            info = parent.lstat()
            expected = stat.S_ISDIR if parent != path or directory else stat.S_ISREG
            if _linked(info) or not expected(info.st_mode):
                return None
        if not path.resolve(strict=True).is_relative_to(root):
            return None
        return path
    except (OSError, RuntimeError):
        return None


def _environment() -> dict[str, str]:
    env = {key.upper(): value for key, value in os.environ.items() if key.upper() in _ENV_NAMES}
    # Never inherit PYTHONPATH, NODE_OPTIONS, npm config, credentials or proxies.
    env.update(PYTHONIOENCODING="utf-8", PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1",
               PYTHONNOUSERSITE="1", CI="true", NO_COLOR="1",
               NPM_CONFIG_OFFLINE="true", NPM_CONFIG_USERCONFIG=os.devnull,
               NPM_CONFIG_GLOBALCONFIG=os.devnull, NPM_CONFIG_UPDATE_NOTIFIER="false")
    env["PATH"] = os.pathsep.join(
        part for part in env.get("PATH", "").split(os.pathsep) if Path(part).is_absolute()
    )
    return env


def _command(name: str) -> Path | None:
    found = shutil.which(name, path=_environment()["PATH"])
    if not found:
        return None
    path = Path(found)
    try:
        return path.resolve(strict=True) if path.is_absolute() and path.is_file() else None
    except (OSError, RuntimeError):
        return None


def _venv(root: Path, name: str) -> Path | None:
    locations = (f".venv/Scripts/{name}.exe", f".venv/bin/{name}")
    for location in locations:
        path = _inside(root, location)
        if path is not None and os.access(path, os.X_OK):
            return path
    return None


def _manifest_has_test(root: Path) -> bool:
    path = _inside(root, "package.json")
    if path is None:
        return False
    try:
        with path.open("rb") as stream:
            raw = stream.read(_MAX_MANIFEST_BYTES + 1)
        if len(raw) > _MAX_MANIFEST_BYTES:
            return False
        manifest = json.loads(raw)
        return (isinstance(manifest, dict) and isinstance(manifest.get("scripts"), dict)
                and isinstance(manifest["scripts"].get("test"), str)
                and bool(manifest["scripts"]["test"].strip()))
    except (OSError, ValueError, RecursionError):
        return False


def _has_tests(root: Path, suffixes: tuple[str, ...]) -> bool:
    tests = _inside(root, "tests", directory=True)
    if tests is None:
        return False
    try:
        with os.scandir(tests) as entries:
            for index, entry in enumerate(entries):
                if index >= 8192:
                    break
                if entry.name.endswith(suffixes) and _inside(
                    root, "tests/" + entry.name,
                ) is not None:
                    return True
    except OSError:
        pass
    return False


def _npm_command(node: Path | None) -> list[str] | None:
    npm = _command("npm")
    if npm is None:
        return None
    if os.name == "nt" and npm.suffix.casefold() in {".cmd", ".bat", ".ps1"}:
        # Never pass a Windows batch launcher to subprocess, even with shell=False.
        if node is None or node.suffix.casefold() in {".cmd", ".bat", ".ps1"}:
            return None
        for directory in (npm.parent, node.parent):
            entry = directory / "node_modules" / "npm" / "bin" / "npm-cli.js"
            if entry.is_file():
                return [str(node), str(entry.resolve())]
        return None
    return [str(npm)]


def _catalog(root: Path) -> dict[str, list[str]]:
    commands = {}
    tests = _inside(root, "tests", directory=True)
    python_config = any(_inside(root, name) for name in (
        "pyproject.toml", "pytest.ini", "setup.cfg", "tox.ini",
    ))
    python = _venv(root, "python") or Path(sys.executable)
    # If tests is a link or non-directory, never discover through it.
    if tests or (_inside(root, "pyproject.toml") and not os.path.lexists(root / "tests")):
        commands["python_unittest"] = [str(python), "-m", "unittest", "discover", "-s", "tests", "-v"]
    pytest = _venv(root, "pytest") or _command("pytest")
    if pytest and (python_config or _has_tests(root, (".py",))):
        if pytest.suffix.casefold() not in {".cmd", ".bat", ".ps1"}:
            commands["pytest"] = [str(pytest)]
    node = _command("node")
    if node and (_inside(root, "package.json") or _has_tests(root, (".test.js", ".test.mjs"))):
        if node.suffix.casefold() not in {".cmd", ".bat", ".ps1"}:
            commands["node_test"] = [str(node), "--test"]
    npm = _npm_command(node) if _manifest_has_test(root) else None
    if npm:
        commands["npm_test"] = [*npm, "test"]
    return commands


def detect_test_runners(repo_path: str | Path) -> list[str]:
    """Return only IDs; no commands or private executable paths are exposed."""
    return list(_catalog(_root(repo_path)))


def _target(root: Path, runner_id: str, relative: str) -> Path:
    parts = _parts(relative)
    if runner_id == "npm_test" or any(part.startswith("-") for part in parts):
        raise CodeContextError("unsafe_repo_file")
    path, _ = _file_path(root, relative)
    suffixes = (".js", ".mjs", ".cjs") if runner_id == "node_test" else (".py",)
    if path.suffix.lower() not in suffixes:
        raise CodeContextError("unsafe_repo_file")
    return path


def _sanitize(raw: bytes, root: Path) -> str:
    text = _ANSI.sub("", raw.decode("utf-8", "replace"))
    text = "".join(char for char in text if char in "\n\r\t" or not unicodedata.category(char).startswith("C"))
    if PRIVATE_KEY_HEADER.search(text):
        return "[redacted]"
    for path in {str(root), root.as_posix(), str(root).replace("\\", "\\\\")}:
        text = re.sub(re.escape(path), "[repo]", text, flags=re.I if os.name == "nt" else 0)
    text = _QUOTED_PATH.sub("[redacted path]", sanitize_text(text))
    text = _ABSOLUTE_PATH.sub("[redacted path]", text)
    return text


def _result(runner_id: str, status: str, started: float, *, exit_code: int | None = None,
            output: str = "", truncated: bool = False) -> dict[str, object]:
    summaries = {
        "passed": "Pruebas completadas correctamente.",
        "failed": "Las pruebas fallaron. Revisa el extracto.",
        "timeout": "Se agotó el tiempo de ejecución.",
        "unavailable": "El ejecutor no está disponible.",
    }
    summary = summaries[status]
    if status == "failed":
        failures = [line.strip()[:180] for line in output.splitlines()
                    if re.match(r"^(?:FAIL:|ERROR:|FAILED\s|not ok\s)", line.strip())]
        if failures:
            summary += " " + " · ".join(failures[:2])
    return {"runner_id": runner_id, "status": status, "exit_code": exit_code,
            "duration_ms": round((monotonic() - started) * 1000),
            "summary": summary, "output_excerpt": output, "truncated": truncated}


def run_repo_tests(repo_path: str | Path, runner_id: str, *, timeout_s: int = 30,
                   target_file: str | None = None, runner_exec=subprocess.run) -> dict[str, object]:
    """Run only the selected catalogue command; tests themselves are not sandboxed."""
    global _pending_reader
    if type(runner_id) is not str or runner_id not in RUNNER_IDS:
        raise CodeContextError("invalid_test_runner")
    if type(timeout_s) is not int or not 1 <= timeout_s <= 60:
        raise CodeContextError("invalid_test_timeout")
    root = _root(repo_path)
    target = _target(root, runner_id, target_file) if target_file is not None else None
    started = monotonic()
    if not _RUN_LOCK.acquire(blocking=False):
        raise CodeContextError("test_runner_busy")
    try:
        if _pending_reader is not None and _pending_reader.is_alive():
            raise CodeContextError("test_runner_busy")
        command = _catalog(root).get(runner_id)
        if command is None:
            return _result(runner_id, "unavailable", started)
        if target is not None:
            relative = target.relative_to(root)
            if runner_id == "python_unittest":
                command = [*command[:3], "discover", "-s", relative.parent.as_posix(),
                           "-p", relative.name, "-v"]
            else:
                command = [*command, "--", relative.as_posix()]
        # A draining pipe never accumulates the child's complete stdout/stderr in
        # memory. Keep the last bounded window (usually the failure traceback).
        read_fd, write_fd = os.pipe()
        tail = bytearray()
        truncated = False
        private_key_seen = False

        def drain() -> None:
            nonlocal truncated, private_key_seen
            overlap = b""
            try:
                while chunk := os.read(read_fd, 4096):
                    sample = overlap + chunk
                    if PRIVATE_KEY_HEADER.search(sample.decode("utf-8", "replace")):
                        private_key_seen = True
                    overlap = sample[-128:]
                    excess = len(tail) + len(chunk) - MAX_OUTPUT_BYTES
                    if excess > 0:
                        del tail[:excess]
                        truncated = True
                    tail.extend(chunk)
            finally:
                os.close(read_fd)

        reader = Thread(target=drain, daemon=True)
        _pending_reader = reader
        reader.start()
        exit_code = None
        try:
            completed = runner_exec(command, shell=False, cwd=root, env=_environment(),
                                    timeout=timeout_s, stdin=subprocess.DEVNULL,
                                    stdout=write_fd, stderr=subprocess.STDOUT)
            exit_code = completed.returncode
            status = "passed" if exit_code == 0 else "failed"
        except subprocess.TimeoutExpired:
            status = "timeout"
        except (OSError, subprocess.SubprocessError):
            status = "unavailable"
        finally:
            os.close(write_fd)
            reader.join(timeout=.5)
        if reader.is_alive():
            # A descendant may retain the pipe. Do not wait indefinitely or
            # start another execution until that pipe is closed.
            return _result(runner_id, "timeout" if status == "timeout" else "unavailable",
                           started, truncated=True)
        raw = bytes(tail)
        if truncated:
            # Never expose a potentially partial first line.
            raw = raw.partition(b"\n")[2]
        output = "[redacted]" if private_key_seen else _sanitize(raw, root)
        encoded = output.encode("utf-8")
        if len(encoded) > MAX_OUTPUT_BYTES:
            truncated = True
            output = encoded[:MAX_OUTPUT_BYTES].decode("utf-8", "ignore")
        return _result(runner_id, status, started, exit_code=exit_code, output=output, truncated=truncated)
    finally:
        _RUN_LOCK.release()
