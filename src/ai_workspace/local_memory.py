"""Offline SQLite/FTS5 index for sanitized workspace memory."""

from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import stat
from typing import Any

from .context_summaries import (
    ContextSummary,
    ContextSummaryError,
    _safe_id,
    sanitize_text,
    summary_from_mapping,
)
from .local_paths import UnsafePathError, canonical_unredirected_path, is_link


DEFAULT_MEMORY_ROOT = Path(__file__).resolve().parents[2] / ".ai-workspace"
WORKSPACES_DIRECTORY = "workspaces"
MARKDOWN_FILES = (
    "PROJECT_CONTEXT.md",
    "DECISIONS.md",
    "TASKS.md",
    "LESSONS.md",
)


class LocalMemoryError(ValueError):
    """Raised when local memory cannot be indexed or queried safely."""


def _checked_file(path: Path, *, allow_missing: bool = False) -> Path:
    safe = canonical_unredirected_path(path, allow_missing=allow_missing)
    try:
        info = safe.lstat()
    except FileNotFoundError:
        if allow_missing:
            return safe
        raise
    if is_link(info) or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise UnsafePathError("unsafe memory file")
    return safe


class LocalMemory:
    """A physically isolated FTS5 database for one named workspace."""

    def __init__(
        self, memory_root: str | Path, workspace: str, *, workspaces_root: Path | None = None
    ) -> None:
        try:
            self.workspace = _safe_id("workspace", workspace)
        except ContextSummaryError as error:
            raise LocalMemoryError(str(error)) from error
        root = Path(memory_root)
        self.workspace_dir = (
            root / WORKSPACES_DIRECTORY if workspaces_root is None else workspaces_root
        ) / self.workspace
        self.database_path = self.workspace_dir / "memory.sqlite3"
        self._legacy_root = (
            root / "memory" if workspaces_root is None and root.name == ".ai-workspace" else None
        )

    def index_markdown(self, project_dir: str | Path) -> list[dict[str, str]]:
        return self.index_project_files(project_dir)

    def index_project_files(self, project_dir: str | Path) -> list[dict[str, str]]:
        try:
            root = canonical_unredirected_path(Path(project_dir))
            if not root.is_dir():
                raise LocalMemoryError("project directory does not exist")
        except (OSError, UnsafePathError) as error:
            raise LocalMemoryError("cannot safely access the project directory") from error
        records: list[dict[str, str]] = []
        documents = []
        for filename in MARKDOWN_FILES:
            try:
                raw = _checked_file(root / filename).read_text(encoding="utf-8")
                content = sanitize_text(raw)
            except FileNotFoundError:
                continue
            except (OSError, UnicodeError, UnsafePathError, ContextSummaryError) as error:
                raise LocalMemoryError(f"cannot safely index {filename}") from error
            title = sanitize_text(_markdown_title(content, filename))
            documents.append((filename, None, title, content))
            records.append({"source_path": filename, "title": title})
        self._upsert_documents("markdown", documents, reindex_project=True)
        return records

    def summary_path(self, filename: str, *, allow_missing: bool = True) -> Path:
        if not filename or filename in (".", "..") or any(c in filename for c in "/\\:"):
            raise LocalMemoryError("unsafe summary filename")
        try:
            return _checked_file(
                self.workspace_dir / "summaries" / filename, allow_missing=allow_missing
            )
        except FileNotFoundError:
            raise
        except (OSError, UnsafePathError) as error:
            raise LocalMemoryError("cannot safely access the summary file") from error

    def index_summary(self, summary: ContextSummary, path: str | Path) -> None:
        validated = summary_from_mapping(summary.to_dict())
        if validated.workspace != self.workspace:
            raise LocalMemoryError("summary workspace does not match memory workspace")
        filename = Path(path).name
        try:
            self.summary_path(filename, allow_missing=False)
        except FileNotFoundError:
            file_backed = False
        else:
            file_backed = True
        content = json.dumps(
            validated.to_dict(), ensure_ascii=False, separators=(",", ":"), sort_keys=True
        )
        self._upsert_documents(
            "summary",
            [(f"summaries/{filename}", validated.task_id, validated.objective, content)],
            file_backed=file_backed,
        )

    def search(self, query: str, *, limit: int = 10) -> list[dict[str, Any]]:
        if not isinstance(query, str) or not query.strip() or len(query) > 500:
            raise LocalMemoryError("query must contain 1-500 characters")
        if type(limit) is not int or not 1 <= limit <= 100:
            raise LocalMemoryError("limit must be between 1 and 100")
        try:
            sanitized_query = sanitize_text(query)
        except ContextSummaryError as error:
            raise LocalMemoryError(str(error)) from error
        if sanitized_query != query:
            raise LocalMemoryError("sensitive search queries are not allowed")
        try:
            with closing(self._connect(create=False)) as connection:
                rows = connection.execute(
                    """
                    SELECT d.source_type, d.source_path, d.task_id, d.title,
                           snippet(documents_fts, 5, '[', ']', '…', 24) AS match
                    FROM documents_fts
                    JOIN documents AS d ON d.id = documents_fts.rowid
                    WHERE documents_fts MATCH ? AND d.workspace = ?
                    ORDER BY bm25(documents_fts), d.source_path
                    LIMIT ?
                    """,
                    (sanitized_query, self.workspace, limit),
                ).fetchall()
        except FileNotFoundError:
            return []
        except (OSError, sqlite3.Error) as error:
            raise LocalMemoryError("invalid or unavailable FTS5 search") from error
        return [
            {
                "workspace": self.workspace,
                "source_type": row[0],
                "source_path": row[1],
                "task_id": row[2],
                "title": sanitize_text(row[3]),
                "match": sanitize_text(row[4]),
            }
            for row in rows
        ]

    def resume(self) -> dict[str, Any]:
        row, files = self._read_snapshot()
        if row is None and self._legacy_root is not None:
            legacy = LocalMemory(self._legacy_root, self.workspace)
            row, _ = legacy._read_snapshot()
        latest = None
        if row is not None:
            try:
                if len(row[1]) > 1_000_000:
                    raise ContextSummaryError("indexed summary is too large")
                summary = summary_from_mapping(json.loads(row[1]))
                if summary.workspace != self.workspace or summary.task_id != row[0]:
                    raise ContextSummaryError("indexed summary does not match its index entry")
            except (TypeError, ValueError, RecursionError) as error:
                raise LocalMemoryError("indexed summary is invalid") from error
            latest = {
                "task_id": row[0],
                "created_at": summary.created_at,
                "objective": summary.objective,
                "decisions": list(summary.decisions),
                "pending_items": list(summary.pending_items),
                "open_risks": list(summary.open_risks),
            }
        return {
            "workspace": self.workspace,
            "latest_summary": latest,
            "indexed_files": files,
        }

    def _read_snapshot(self) -> tuple[tuple[str, str] | None, list[str]]:
        try:
            with closing(self._connect(create=False)) as connection:
                # Hold one rollback-mode read transaction across both queries.
                connection.execute("BEGIN")
                row = connection.execute(
                    """
                    SELECT task_id, content FROM documents
                    WHERE workspace = ? AND source_type = 'summary'
                    ORDER BY indexed_at DESC, id DESC LIMIT 1
                    """,
                    (self.workspace,),
                ).fetchone()
                files = connection.execute(
                    """
                    SELECT source_path FROM documents
                    WHERE workspace = ? AND source_type = 'markdown'
                    ORDER BY source_path
                    """,
                    (self.workspace,),
                ).fetchall()
        except FileNotFoundError:
            return None, []
        except (OSError, sqlite3.Error) as error:
            raise LocalMemoryError("unable to read workspace memory") from error
        return row, [item[0] for item in files]

    def _upsert_documents(
        self,
        source_type: str,
        documents: list[tuple[str, str | None, str, str]],
        *,
        reindex_project: bool = False,
        file_backed: bool = True,
    ) -> None:
        timestamp = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        try:
            if not documents:
                try:
                    _checked_file(self.database_path)
                except FileNotFoundError:
                    return
            with closing(self._connect(create=True)) as connection:
                with connection:
                    self._purge_missing(connection, documents, reindex_project)
                    connection.executemany(
                        """
                        INSERT INTO documents (
                            workspace, source_type, source_path, task_id, title, content, indexed_at,
                            file_backed
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(workspace, source_path) DO UPDATE SET
                            source_type = excluded.source_type,
                            task_id = excluded.task_id,
                            title = excluded.title,
                            content = excluded.content,
                            indexed_at = excluded.indexed_at,
                            file_backed = excluded.file_backed
                        """,
                        ((self.workspace, source_type, *document, timestamp, file_backed)
                         for document in documents),
                    )
        except (OSError, UnsafePathError, sqlite3.Error) as error:
            raise LocalMemoryError("unable to update the local FTS5 index") from error

    def _purge_missing(
        self,
        connection: sqlite3.Connection,
        documents: list[tuple[str, str | None, str, str]],
        reindex_project: bool,
    ) -> None:
        incoming = {document[0] for document in documents}
        rows = connection.execute(
            "SELECT source_type, source_path FROM documents WHERE workspace = ? AND file_backed = 1",
            (self.workspace,),
        ).fetchall()
        for kind, source in rows:
            if source in incoming:
                continue
            if kind == "markdown":
                missing = reindex_project
            else:
                prefix, separator, filename = source.partition("/")
                if (prefix, separator) != ("summaries", "/"):
                    raise LocalMemoryError("invalid indexed summary path")
                try:
                    self.summary_path(filename, allow_missing=False)
                except FileNotFoundError:
                    missing = True
                else:
                    missing = False
            if missing:
                connection.execute(
                    "DELETE FROM documents WHERE workspace = ? AND source_path = ?",
                    (self.workspace, source),
                )

    def _connect(self, *, create: bool) -> sqlite3.Connection:
        try:
            database = _checked_file(self.database_path, allow_missing=create)
            for suffix in ("-journal", "-shm", "-wal"):
                sibling = database.with_name(database.name + suffix)
                try:
                    _checked_file(sibling)
                except FileNotFoundError:
                    continue
                if not create:
                    raise LocalMemoryError("workspace memory has SQLite sidecar files")
            if create:
                database.parent.mkdir(parents=True, exist_ok=True)
            else:
                # SQLite may initialize WAL sidecars even with mode=ro.
                with database.open("rb") as stream:
                    header = stream.read(20)
                if header[18:20] == b"\x02\x02":
                    raise LocalMemoryError("workspace memory uses WAL mode")
        except UnsafePathError as error:
            raise LocalMemoryError("unsafe workspace memory path") from error
        mode = "rwc" if create else "ro"
        connection = sqlite3.connect(f"{database.as_uri()}?mode={mode}", uri=True)
        if not create:
            return connection
        try:
            connection.executescript(
                """
                BEGIN IMMEDIATE;
                CREATE TABLE IF NOT EXISTS documents (
                    id INTEGER PRIMARY KEY,
                    workspace TEXT NOT NULL,
                    source_type TEXT NOT NULL CHECK(source_type IN ('markdown', 'summary')),
                    source_path TEXT NOT NULL,
                    task_id TEXT,
                    title TEXT NOT NULL,
                    content TEXT NOT NULL,
                    indexed_at TEXT NOT NULL,
                    file_backed INTEGER NOT NULL DEFAULT 1 CHECK(file_backed IN (0, 1)),
                    UNIQUE(workspace, source_path)
                );
                CREATE VIRTUAL TABLE IF NOT EXISTS documents_fts USING fts5(
                    workspace UNINDEXED,
                    source_type,
                    source_path UNINDEXED,
                    task_id UNINDEXED,
                    title,
                    content,
                    content='documents',
                    content_rowid='id',
                    tokenize='unicode61'
                );
                CREATE TRIGGER IF NOT EXISTS documents_ai AFTER INSERT ON documents BEGIN
                    INSERT INTO documents_fts(rowid, workspace, source_type, source_path, task_id, title, content)
                    VALUES (new.id, new.workspace, new.source_type, new.source_path, new.task_id, new.title, new.content);
                END;
                CREATE TRIGGER IF NOT EXISTS documents_ad AFTER DELETE ON documents BEGIN
                    INSERT INTO documents_fts(documents_fts, rowid, workspace, source_type, source_path, task_id, title, content)
                    VALUES ('delete', old.id, old.workspace, old.source_type, old.source_path, old.task_id, old.title, old.content);
                END;
                CREATE TRIGGER IF NOT EXISTS documents_au AFTER UPDATE ON documents BEGIN
                    INSERT INTO documents_fts(documents_fts, rowid, workspace, source_type, source_path, task_id, title, content)
                    VALUES ('delete', old.id, old.workspace, old.source_type, old.source_path, old.task_id, old.title, old.content);
                    INSERT INTO documents_fts(rowid, workspace, source_type, source_path, task_id, title, content)
                    VALUES (new.id, new.workspace, new.source_type, new.source_path, new.task_id, new.title, new.content);
                END;
                """
            )
            # Older indexes recorded source paths for all summaries. Direct callers
            # can still index a summary without a JSON file in the workspace.
            columns = {row[1] for row in connection.execute("PRAGMA table_info(documents)")}
            if "file_backed" not in columns:
                connection.execute(
                    "ALTER TABLE documents ADD COLUMN file_backed INTEGER NOT NULL DEFAULT 1 "
                    "CHECK(file_backed IN (0, 1))"
                )
        except BaseException:
            connection.close()
            raise
        return connection


def _markdown_title(content: str, fallback: str) -> str:
    for line in content.splitlines():
        candidate = line.strip()
        if candidate.startswith("#"):
            title = candidate.lstrip("#").strip()
            if title:
                return title[:200]
    return fallback
