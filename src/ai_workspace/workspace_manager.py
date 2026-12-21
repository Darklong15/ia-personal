"""Manage project files and privacy policy in the local workspace store."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import date
import json
from pathlib import Path
import re
import stat
from tempfile import TemporaryDirectory

from .context_summaries import sanitize_text
from .local_memory import MARKDOWN_FILES, LocalMemory, LocalMemoryError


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
        memory_root: str | Path = ".ai-workspace",
        templates_dir: str | Path | None = None,
    ) -> None:
        self.memory_root = Path(memory_root).absolute()
        self.root = self.memory_root / "workspaces"
        self.templates_dir = (
            Path(__file__).resolve().parents[2] / "docs" / "templates"
            if templates_dir is None else Path(templates_dir)
        )

    def _workspace_dir(self, name: str) -> Path:
        _validate_name(name)
        path = self.root / name
        for parent in (*reversed(path.parents), path):
            _check_path(parent, directory=True)
        return path

    def list_workspaces(self) -> list[WorkspaceSettings]:
        try:
            for parent in (*reversed(self.root.parents), self.root):
                _check_path(parent, directory=True)
            names = sorted(entry.name for entry in self.root.iterdir())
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

    def create(
        self, name: str, tone: str, privacy_level: str, allow_remote: bool
    ) -> WorkspaceSettings:
        settings = WorkspaceSettings(name, tone, privacy_level, allow_remote)
        destination = self.root / name
        replacements = {
            "<nombre-del-proyecto>": settings.name,
            "<personal | academic | business>": settings.tone,
            "<public | internal | private-context | local-only>": settings.privacy_level,
            "<true | false>": str(settings.allow_remote).lower(),
            "<ruta-o-url-fuera-de-git>": "sin configurar",
        }
        try:
            for parent in (*reversed(self.root.parents), self.root):
                parent.mkdir(exist_ok=True)
                _check_path(parent, directory=True)
            if destination.exists() or destination.is_symlink():
                raise WorkspaceError("workspace_exists")
            with TemporaryDirectory(prefix=".new-", dir=self.root) as temporary:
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
            for filename in MARKDOWN_FILES:
                _check_path(path / filename, directory=False)
            memory = LocalMemory(self.memory_root, name)
            for suffix in ("", "-journal", "-shm", "-wal"):
                try:
                    _check_path(path / (memory.database_path.name + suffix), directory=False)
                except FileNotFoundError:
                    pass
            return memory.index_project_files(path)
        except (OSError, LocalMemoryError):
            raise WorkspaceError("workspace_reindex_failed") from None
