"""Offline SQLite/FTS5 index for sanitized workspace memory."""

from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
from typing import Any

from .context_summaries import (
    ContextSummary,
    ContextSummaryError,
    _safe_id,
    sanitize_text,
    summary_from_mapping,
)


MARKDOWN_FILES = (
    "PROJECT_CONTEXT.md",
    "DECISIONS.md",
    "TASKS.md",
    "LESSONS.md",
)


class LocalMemoryError(ValueError):
    """Raised when local memory cannot be indexed or queried safely."""


class LocalMemory:
    """A physically isolated FTS5 database for one named workspace."""

    def __init__(self, memory_root: str | Path, workspace: str) -> None:
        try:
            self.workspace = _safe_id("workspace", workspace)
        except ContextSummaryError as error:
            raise LocalMemoryError(str(error)) from error
        self.workspace_dir = Path(memory_root) / "workspaces" / self.workspace
        self.database_path = self.workspace_dir / "memory.sqlite3"

    def index_markdown(self, project_dir: str | Path) -> list[dict[str, str]]:
        root = Path(project_dir)
        if not root.is_dir():
            raise LocalMemoryError("project directory does not exist")
        records: list[dict[str, str]] = []
        for filename in MARKDOWN_FILES:
            path = root / filename
            if not path.is_file():
                continue
            try:
                raw = path.read_text(encoding="utf-8")
                content = sanitize_text(raw)
            except (OSError, UnicodeDecodeError, ContextSummaryError) as error:
                raise LocalMemoryError(f"cannot safely index {filename}") from error
            title = sanitize_text(_markdown_title(content, filename))
            self._upsert(
                source_type="markdown",
                source_path=filename,
                task_id=None,
                title=title,
                content=content,
            )
            records.append({"source_path": filename, "title": title})
        return records

    def index_summary(self, summary: ContextSummary, path: str | Path) -> None:
        validated = summary_from_mapping(summary.to_dict())
        if validated.workspace != self.workspace:
            raise LocalMemoryError("summary workspace does not match memory workspace")
        content = json.dumps(
            validated.to_dict(), ensure_ascii=False, separators=(",", ":"), sort_keys=True
        )
        self._upsert(
            source_type="summary",
            source_path=f"summaries/{Path(path).name}",
            task_id=validated.task_id,
            title=validated.objective,
            content=content,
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
        if not self.database_path.exists():
            return []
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
        except sqlite3.Error as error:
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
        if not self.database_path.exists():
            return {
                "workspace": self.workspace,
                "latest_summary": None,
                "indexed_files": [],
            }
        try:
            with closing(self._connect(create=False)) as connection:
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
        except sqlite3.Error as error:
            raise LocalMemoryError("unable to read workspace memory") from error
        latest = None
        if row is not None:
            try:
                summary = summary_from_mapping(json.loads(row[1]))
            except (json.JSONDecodeError, ContextSummaryError) as error:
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
            "indexed_files": [item[0] for item in files],
        }

    def _upsert(
        self,
        *,
        source_type: str,
        source_path: str,
        task_id: str | None,
        title: str,
        content: str,
    ) -> None:
        self.workspace_dir.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        try:
            with closing(self._connect(create=True)) as connection:
                with connection:
                    connection.execute(
                        """
                        INSERT INTO documents (
                            workspace, source_type, source_path, task_id, title, content, indexed_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(workspace, source_path) DO UPDATE SET
                            source_type = excluded.source_type,
                            task_id = excluded.task_id,
                            title = excluded.title,
                            content = excluded.content,
                            indexed_at = excluded.indexed_at
                        """,
                        (
                            self.workspace,
                            source_type,
                            source_path,
                            task_id,
                            title,
                            content,
                            timestamp,
                        ),
                    )
        except sqlite3.Error as error:
            raise LocalMemoryError("unable to update the local FTS5 index") from error

    def _connect(self, *, create: bool) -> sqlite3.Connection:
        if not create and not self.database_path.exists():
            raise LocalMemoryError("workspace memory index does not exist")
        connection = sqlite3.connect(self.database_path)
        try:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS documents (
                    id INTEGER PRIMARY KEY,
                    workspace TEXT NOT NULL,
                    source_type TEXT NOT NULL CHECK(source_type IN ('markdown', 'summary')),
                    source_path TEXT NOT NULL,
                    task_id TEXT,
                    title TEXT NOT NULL,
                    content TEXT NOT NULL,
                    indexed_at TEXT NOT NULL,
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
        except sqlite3.Error:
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
