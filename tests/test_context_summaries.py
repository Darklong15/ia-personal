from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
import sqlite3
import stat
import tempfile
import unittest

from ai_workspace.cli import main
from ai_workspace.context_summaries import (
    ContextSummaryError,
    REQUIRED_SUMMARY_FIELDS,
    load_summary,
    save_summary,
    should_summarize,
    summary_from_mapping,
)
from ai_workspace.local_memory import LocalMemory, LocalMemoryError, MARKDOWN_FILES


ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / "config" / "automatic.toml"


def _summary(workspace: str = "personal", task_id: str = "task-001") -> dict[str, object]:
    return {
        "workspace": workspace,
        "task_id": task_id,
        "created_at": "2026-12-12T18:00:00Z",
        "objective": "Añadir memoria local rápida",
        "decisions": ["Usar SQLite FTS5"],
        "constraints": ["Solo biblioteca estándar"],
        "approvals": ["Aprobación humana registrada"],
        "modified_files": ["src/ai_workspace/local_memory.py"],
        "tests_run": ["python -m unittest tests.test_context_summaries"],
        "results": ["Búsqueda offline operativa"],
        "pending_items": ["Revisión humana"],
        "open_risks": ["FTS5 debe estar disponible"],
    }


class ContextSummaryTests(unittest.TestCase):
    def test_create_save_and_load_exact_structured_summary(self) -> None:
        summary = summary_from_mapping(_summary())
        self.assertEqual(set(REQUIRED_SUMMARY_FIELDS), set(summary.to_dict()))
        with tempfile.TemporaryDirectory() as directory:
            path = save_summary(summary, directory)
            recovered = load_summary(path)
            matches = LocalMemory(directory, "personal").search("SQLite")

        self.assertEqual(summary, recovered)
        self.assertEqual("task-001", matches[0]["task_id"])
        self.assertEqual("summary", matches[0]["source_type"])

    def test_summary_requires_exact_fields_and_rejects_private_transcripts(self) -> None:
        incomplete = _summary()
        incomplete.pop("open_risks")
        with self.assertRaises(ContextSummaryError):
            summary_from_mapping(incomplete)

        prohibited = _summary()
        prohibited["results"] = ["private prompt: complete confidential transcript"]
        with self.assertRaises(ContextSummaryError):
            summary_from_mapping(prohibited)

    def test_thresholds_come_from_each_automatic_mode(self) -> None:
        cases = {
            "fast": 7_800,
            "balanced": 24_000,
            "quality": 64_000,
        }
        for mode, threshold in cases.items():
            with self.subTest(mode=mode):
                self.assertFalse(should_summarize(threshold - 1, mode, CONFIG))
                self.assertTrue(should_summarize(threshold, mode, CONFIG))

    def test_credentials_hmac_and_personal_data_are_never_persisted(self) -> None:
        secret_values = (
            "sk-abcdefghijklmnopqrstuvwxyz123456",
            "hmac-super-secret-value",
            "Bearer abcdefghijklmnopqrstuvwxyz",
            "person@example.com",
            "-----BEGIN "
            + "PRIVATE KEY-----\nprivate-material\n-----END PRIVATE KEY-----",
        )
        payload = _summary()
        payload["objective"] = f"Token {secret_values[0]}"
        payload["decisions"] = [f"HMAC_KEY={secret_values[1]}"]
        payload["constraints"] = [secret_values[2]]
        payload["results"] = [f"Contacto {secret_values[3]}"]
        payload["open_risks"] = [secret_values[4]]

        with tempfile.TemporaryDirectory() as directory:
            path = save_summary(summary_from_mapping(payload), directory)
            database = LocalMemory(directory, "personal").database_path
            persisted = path.read_bytes() + database.read_bytes()

        for secret in secret_values:
            self.assertNotIn(secret.encode(), persisted)
        self.assertIn(b"[REDACTED]", persisted)

    def test_markdown_index_search_and_workspace_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            business_project = root / "business-project"
            personal_project = root / "personal-project"
            business_project.mkdir()
            personal_project.mkdir()
            for index, filename in enumerate(MARKDOWN_FILES):
                (business_project / filename).write_text(
                    f"# Business {index}\nProjectZephyr decision backlog lesson context\n",
                    encoding="utf-8",
                )
                (personal_project / filename).write_text(
                    f"# Personal {index}\nHomeGarden private workspace note\n",
                    encoding="utf-8",
                )

            business = LocalMemory(root / "memory", "business")
            personal = LocalMemory(root / "memory", "personal")
            self.assertEqual(4, len(business.index_markdown(business_project)))
            self.assertEqual(4, len(personal.index_markdown(personal_project)))

            business_hits = business.search('"ProjectZephyr"')
            crossed_hits = business.search('"HomeGarden"')
            personal_hits = personal.search('"HomeGarden"')

        self.assertEqual(4, len(business_hits))
        self.assertEqual([], crossed_hits)
        self.assertEqual(4, len(personal_hits))
        self.assertTrue(all(hit["workspace"] == "business" for hit in business_hits))

    def test_markdown_secrets_are_redacted_from_sqlite(self) -> None:
        secret = "ghp_" + "abcdefghijklmnopqrstuvwxyz123456"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            project = root / "project"
            project.mkdir()
            (project / "PROJECT_CONTEXT.md").write_text(
                f"# Context\nGITHUB_TOKEN={secret}\nSearchableSafeTerm\n",
                encoding="utf-8",
            )
            memory = LocalMemory(root / "memory", "business")
            memory.index_markdown(project)
            database_bytes = memory.database_path.read_bytes()
            hits = memory.search("SearchableSafeTerm")

        self.assertNotIn(secret.encode(), database_bytes)
        self.assertEqual(1, len(hits))

    def test_read_only_queries_do_not_create_an_index_or_initialize_schema(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "memory # prueba"
            memory = LocalMemory(root, "personal")
            self.assertEqual(memory.search("SQLite"), [])
            self.assertEqual(memory.resume(), {
                "workspace": "personal", "latest_summary": None, "indexed_files": [],
            })
            self.assertFalse(root.exists())

            database = memory.database_path
            database.parent.mkdir(parents=True)
            database.touch()
            with self.assertRaises(LocalMemoryError):
                memory.search("SQLite")
            with self.assertRaises(LocalMemoryError):
                memory.resume()
            self.assertEqual(database.read_bytes(), b"")
            self.assertEqual(list(database.parent.iterdir()), [database])

            save_summary(summary_from_mapping(_summary()), root)
            expected = database.read_bytes(), database.stat().st_mtime_ns
            database.chmod(stat.S_IREAD)
            try:
                with contextlib.closing(memory._connect(create=False)) as connection:
                    with self.assertRaisesRegex(sqlite3.OperationalError, "readonly"):
                        connection.execute("CREATE TABLE unexpected (id INTEGER)")
                self.assertEqual(memory.search("SQLite")[0]["task_id"], "task-001")
                self.assertEqual(memory.resume()["latest_summary"]["task_id"], "task-001")
                self.assertEqual((database.read_bytes(), database.stat().st_mtime_ns), expected)
                self.assertEqual({p.name for p in database.parent.iterdir()}, {
                    "memory.sqlite3", "summaries",
                })
            finally:
                database.chmod(stat.S_IREAD | stat.S_IWRITE)

    def test_reindex_with_no_markdown_purges_missing_summary_sources(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            obsolete = save_summary(summary_from_mapping(_summary()), root)
            retained = save_summary(summary_from_mapping(_summary(task_id="task-002")), root)
            unrelated = save_summary(summary_from_mapping(_summary("business")), root)
            obsolete.unlink()
            memory = LocalMemory(root, "personal")
            with contextlib.closing(sqlite3.connect(memory.database_path)) as connection, connection:
                connection.execute("ALTER TABLE documents DROP COLUMN file_backed")
            original = memory.database_path.read_bytes()
            self.assertEqual(len(memory.search("SQLite")), 2)
            self.assertEqual(memory.database_path.read_bytes(), original)
            self.assertEqual(memory.index_markdown(root), [])
            self.assertEqual([hit["source_path"] for hit in memory.search("SQLite")], [
                f"summaries/{retained.name}",
            ])
            self.assertEqual(memory.resume()["latest_summary"]["task_id"], "task-002")
            self.assertEqual(
                LocalMemory(root, "business").search("SQLite")[0]["source_path"],
                f"summaries/{unrelated.name}",
            )
            inline = summary_from_mapping(_summary(task_id="inline"))
            memory.index_summary(inline, "inline.json")
            memory.index_markdown(root)
            self.assertEqual(memory.resume()["latest_summary"]["task_id"], "inline")

    def test_complete_cli_flow(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            memory_root = root / "memory"
            project = root / "project"
            project.mkdir()
            for filename in MARKDOWN_FILES:
                (project / filename).write_text(
                    f"# {filename}\nOfflineNeedle\n", encoding="utf-8"
                )
            input_path = root / "summary.json"
            input_path.write_text(json.dumps(_summary()), encoding="utf-8")

            save_result = self._run_cli(
                "summary", "save", "--workspace", "personal",
                "--input", str(input_path), "--memory-root", str(memory_root),
            )
            index_result = self._run_cli(
                "memory", "index", "--workspace", "personal",
                "--project-dir", str(project), "--memory-root", str(memory_root),
            )
            search_result = self._run_cli(
                "memory", "search", "--workspace", "personal",
                "--query", "OfflineNeedle", "--memory-root", str(memory_root),
            )
            resume_result = self._run_cli(
                "resume", "--workspace", "personal",
                "--memory-root", str(memory_root),
            )

        self.assertTrue(save_result["saved"])
        self.assertEqual(4, index_result["indexed"])
        self.assertEqual(4, len(search_result["matches"]))
        self.assertEqual(
            "Añadir memoria local rápida",
            resume_result["latest_summary"]["objective"],
        )
        self.assertEqual(sorted(MARKDOWN_FILES), resume_result["indexed_files"])

    def _run_cli(self, *arguments: str) -> dict[str, object]:
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            exit_code = main(list(arguments))
        self.assertEqual(0, exit_code, output.getvalue())
        return json.loads(output.getvalue())


if __name__ == "__main__":
    unittest.main()
