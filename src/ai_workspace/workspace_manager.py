"""Manage project files and privacy policy in the local workspace store."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import date
import json
import os
from pathlib import Path
import re
import stat
from tempfile import NamedTemporaryFile, TemporaryDirectory
from threading import Lock
from uuid import uuid4

from .code_context import CodeContextError, normalize_repo_path
from .context_summaries import sanitize_text
from .local_memory import (
    DEFAULT_MEMORY_ROOT, MARKDOWN_FILES, WORKSPACES_DIRECTORY, LocalMemory, LocalMemoryError,
)
from .local_paths import UnsafePathError, canonical_unredirected_path


NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,47}")
TONES = ("work", "academic", "personal")
PRIVATE_LEVELS = ("private-context", "local-only")
PRIVACY_LEVELS = ("public", "internal", *PRIVATE_LEVELS)
_DEVICE_NAMES = {
    "con", "prn", "aux", "nul",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
}
_PATH = re.compile(r"""(?<![\w/])(?:file://|[A-Za-z]:[/\\]|\\\\|~/|/(?!/))\S""")
_PRIVATE_KEY = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")
_REPO_METADATA = "code-repo.json"
_MAX_FILE_BYTES = 128_000
_EXCERPT_CHARS = 1_000


class WorkspaceError(ValueError):
    """Workspace error safe to report without filesystem details."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _validate_name(name: str) -> None:
    if type(name) is not str or not NAME.fullmatch(name) or name in _DEVICE_NAMES:
        raise WorkspaceError("invalid_workspace_name")


@dataclass(frozen=True, slots=True)
class WorkspaceSettings:
    name: str
    tone: str
    privacy_level: str
    allow_remote: bool

    def __post_init__(self) -> None:
        _validate_name(self.name)
        if (
            self.tone not in TONES
            or self.privacy_level not in PRIVACY_LEVELS
            or type(self.allow_remote) is not bool
        ):
            raise WorkspaceError("invalid_workspace_policy")
        if self.privacy_level in PRIVATE_LEVELS or self.name in PRIVATE_LEVELS:
            object.__setattr__(self, "allow_remote", False)

    @property
    def remote_allowed(self) -> bool:
        return self.allow_remote is True and self.privacy_level not in PRIVATE_LEVELS and (
            self.name not in PRIVATE_LEVELS
        )


@dataclass(frozen=True, slots=True)
class WorkspaceContext:
    settings: WorkspaceSettings
    excerpt: str


def _check_path(path: Path, *, directory: bool) -> None:
    status = path.lstat()
    expected_type = stat.S_ISDIR if directory else stat.S_ISREG
    if (
        not expected_type(status.st_mode)
        or getattr(status, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    ):
        raise WorkspaceError("unsafe_workspace_path")


def _read(path: Path, limit: int = _MAX_FILE_BYTES) -> str:
    _check_path(path, directory=False)
    with path.open("rb") as stream:
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise WorkspaceError("workspace_file_too_large")
    return raw.decode("utf-8-sig")


def _unique_manifest(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise WorkspaceError("invalid_workspace_policy")
    return result


class WorkspaceManager:
    """Manage Markdown and SQLite files beneath one memory root."""

    def __init__(
        self,
        memory_root: str | Path = DEFAULT_MEMORY_ROOT,
        templates_dir: str | Path | None = None,
        *,
        workspaces_root: str | Path | None = None,
    ) -> None:
        self.memory_root = Path(memory_root).absolute()
        self.root = Path(workspaces_root).absolute() if workspaces_root is not None else (
            self.memory_root / WORKSPACES_DIRECTORY
        )
        self._task_lock = Lock()
        self.templates_dir = (
            Path(__file__).resolve().parents[2] / "docs" / "templates"
            if templates_dir is None else Path(templates_dir)
        )

    def _workspace_dir(self, name: str) -> Path:
        _validate_name(name)
        path = self._canonical_directory(self.root / name)
        _check_path(path, directory=True)
        return path

    @staticmethod
    def _canonical_directory(path: Path, *, allow_missing: bool = False) -> Path:
        try:
            return canonical_unredirected_path(path, allow_missing=allow_missing)
        except UnsafePathError:
            raise WorkspaceError("unsafe_workspace_path") from None

    def list_workspaces(self) -> list[WorkspaceSettings]:
        try:
            root = self._canonical_directory(self.root)
            _check_path(root, directory=True)
            names = sorted(entry.name for entry in root.iterdir())
        except FileNotFoundError:
            return []
        except OSError:
            raise WorkspaceError("workspace_read_failed") from None
        settings = []
        for name in names:
            try:
                settings.append(self.read_settings(name))
            except WorkspaceError:
                continue
        return settings

    def read_settings(self, name: str) -> WorkspaceSettings:
        try:
            path = self._workspace_dir(name)
            try:
                raw = _read(path / "workspace.json", 4096)
            except FileNotFoundError:
                # Existing LocalMemory workspaces have no explicit remote consent.
                return WorkspaceSettings(name, "work", "local-only", False)
            data = json.loads(raw, object_pairs_hook=_unique_manifest)
            if type(data) is not dict or data.keys() != {
                "name", "tone", "privacy_level", "allow_remote",
            } or data["name"] != name:
                raise WorkspaceError("invalid_workspace_policy")
            return WorkspaceSettings(**data)
        except FileNotFoundError:
            raise WorkspaceError("workspace_not_found") from None
        except WorkspaceError:
            raise
        except (OSError, ValueError, RecursionError):
            raise WorkspaceError("invalid_workspace_policy") from None

    def read_context(self, name: str) -> WorkspaceContext:
        settings = self.read_settings(name)
        sections = []
        try:
            path = self._workspace_dir(name)
            for filename in MARKDOWN_FILES:
                try:
                    raw = _read(path / filename)
                except FileNotFoundError:
                    continue
                safe = sanitize_text(raw)
                if _PRIVATE_KEY.search(safe):
                    safe = "[redacted]"
                safe = "\n".join(
                    "[redacted path]" if _PATH.search(line) else line
                    for line in safe.splitlines()
                ).strip()
                if len(safe) > _EXCERPT_CHARS:
                    half = (_EXCERPT_CHARS - len("\n[…]\n")) // 2
                    safe = f"{safe[:half]}\n[…]\n{safe[-half:]}"
                sections.append(f"{filename}\n{safe}")
        except WorkspaceError:
            raise
        except (OSError, ValueError):
            raise WorkspaceError("workspace_context_unavailable") from None
        return WorkspaceContext(settings, "\n\n".join(sections))

    def read_tasks(self, name: str) -> str | None:
        """Read the selected project's bounded TASKS.md, if available."""
        try:
            return _read(self._workspace_dir(name) / "TASKS.md")
        except (OSError, ValueError):
            return None

    def add_task(self, name: str, title: str) -> None:
        """Append a single safe checkbox with an atomic replacement."""
        from .troko_views import REDACTED, _title

        if _title(title) != title or title == REDACTED:
            raise WorkspaceError("unsafe_task_title")
        with self._task_lock:
            temporary = None
            try:
                directory = self._workspace_dir(name)
                path = directory / "TASKS.md"
                before = path.lstat()
                _check_path(path, directory=False)
                if before.st_nlink != 1:
                    raise WorkspaceError("unsafe_workspace_path")
                flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
                with os.fdopen(os.open(path, flags), "rb") as stream:
                    opened = os.fstat(stream.fileno())
                    if (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino):
                        raise WorkspaceError("unsafe_workspace_path")
                    raw = stream.read(_MAX_FILE_BYTES + 1)
                raw.decode("utf-8-sig")
                newline = b"\r\n" if b"\r\n" in raw else b"\n"
                updated = raw + (newline if raw and not raw.endswith(b"\n") else b"")
                updated += ("- [ ] " + title).encode("utf-8") + newline
                if len(updated) > _MAX_FILE_BYTES:
                    raise WorkspaceError("workspace_file_too_large")
                with NamedTemporaryFile(dir=directory, prefix=".tasks-", delete=False) as stream:
                    temporary = Path(stream.name)
                    stream.write(updated)
                    stream.flush()
                    os.fsync(stream.fileno())
                self._workspace_dir(name)
                _check_path(path, directory=False)
                current = path.lstat()
                if (current.st_dev, current.st_ino, current.st_size, current.st_mtime_ns) != (
                    before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns
                ) or current.st_nlink != 1:
                    raise WorkspaceError("unsafe_workspace_path")
                os.replace(temporary, path)
            except (OSError, UnicodeError):
                raise WorkspaceError("workspace_task_write_failed") from None
            finally:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)

    def _repo_metadata(self, repo_path: str | Path) -> dict[str, str]:
        if self.memory_root.name != ".ai-workspace":
            raise WorkspaceError("repo_metadata_requires_local_workspace")
        try:
            path = str(normalize_repo_path(repo_path))
            metadata = {"repo_path": path, "revision": uuid4().hex}
            if len(json.dumps(metadata).encode("utf-8")) > _MAX_FILE_BYTES:
                raise CodeContextError("invalid_repo_path")
            return metadata
        except (CodeContextError, UnicodeError):
            raise WorkspaceError("invalid_repo_path") from None

    def read_repo(self, name: str) -> tuple[str, str] | None:
        """Read the local association and its revision for one workspace."""
        try:
            directory = self._workspace_dir(name)
            if self.memory_root.name != ".ai-workspace":
                return None
            raw = _read(directory / _REPO_METADATA)
            data = json.loads(raw, object_pairs_hook=_unique_manifest)
            if (
                type(data) is not dict or data.keys() != {"repo_path", "revision"}
                or type(data["repo_path"]) is not str or not Path(data["repo_path"]).is_absolute()
                or type(data["revision"]) is not str or not re.fullmatch(r"[0-9a-f]{32}", data["revision"])
            ):
                raise ValueError
            return data["repo_path"], data["revision"]
        except FileNotFoundError:
            return None
        except (OSError, ValueError, RecursionError):
            raise WorkspaceError("workspace_repo_unavailable") from None

    def set_repo_path(self, name: str, repo_path: str | Path | None) -> None:
        """Atomically replace or remove the local repository association."""
        self.read_settings(name)
        destination = self._workspace_dir(name) / _REPO_METADATA
        try:
            if repo_path is None:
                if self.memory_root.name != ".ai-workspace":
                    raise WorkspaceError("repo_metadata_requires_local_workspace")
                destination.unlink(missing_ok=True)
                return
            data = self._repo_metadata(repo_path)
            with TemporaryDirectory(prefix=".repo-", dir=destination.parent) as temporary:
                pending = Path(temporary) / _REPO_METADATA
                pending.write_text(json.dumps(data) + "\n", encoding="utf-8")
                pending.replace(destination)
        except OSError:
            raise WorkspaceError("workspace_repo_update_failed") from None

    def create(
        self, name: str, tone: str, privacy_level: str, allow_remote: bool,
        repo_path: str | Path | None = None,
    ) -> WorkspaceSettings:
        settings = WorkspaceSettings(name, tone, privacy_level, allow_remote)
        repo = self._repo_metadata(repo_path) if repo_path is not None else None
        replacements = {
            "<nombre-del-proyecto>": settings.name,
            "<personal | academic | business>": settings.tone,
            "<public | internal | private-context | local-only>": settings.privacy_level,
            "<true | false>": str(settings.allow_remote).lower(),
            "<ruta-o-url-fuera-de-git>": "sin configurar",
        }
        try:
            root = self._canonical_directory(self.root, allow_missing=True)
            root.mkdir(parents=True, exist_ok=True)
            destination = root / name
            if destination.exists() or destination.is_symlink():
                raise WorkspaceError("workspace_exists")
            with TemporaryDirectory(prefix=".new-", dir=root) as temporary:
                staging_root = Path(temporary)
                memory = LocalMemory(staging_root, name)
                staging = memory.workspace_dir
                staging.mkdir(parents=True)
                for filename in MARKDOWN_FILES:
                    content = _read(self.templates_dir / filename)
                    for marker, value in replacements.items():
                        content = content.replace(marker, value)
                    content = content.replace("YYYY-MM-DD", date.today().isoformat(), 1)
                    (staging / filename).write_text(content, encoding="utf-8", newline="\n")
                (staging / "workspace.json").write_text(
                    json.dumps(asdict(settings), indent=2) + "\n", encoding="utf-8", newline="\n"
                )
                if repo is not None:
                    (staging / _REPO_METADATA).write_text(json.dumps(repo) + "\n", encoding="utf-8")
                memory.index_project_files(staging)
                staging.rename(destination)
        except FileExistsError:
            raise WorkspaceError("workspace_exists") from None
        except WorkspaceError:
            raise
        except (OSError, ValueError):
            raise WorkspaceError("workspace_creation_failed") from None
        return settings

    def reindex(self, name: str) -> list[dict[str, str]]:
        try:
            path = self._workspace_dir(name)
            memory = LocalMemory(self.memory_root, name, workspaces_root=self.root)
            return memory.index_project_files(path)
        except (OSError, LocalMemoryError):
            raise WorkspaceError("workspace_reindex_failed") from None
