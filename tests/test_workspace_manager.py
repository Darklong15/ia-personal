from contextlib import closing
from dataclasses import asdict
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from ai_workspace.local_memory import MARKDOWN_FILES, LocalMemory
from ai_workspace.workspace_manager import WorkspaceError, WorkspaceManager


class WorkspaceManagerTests(unittest.TestCase):
    def setUp(self):
        temporary = self.enterContext(TemporaryDirectory())
        self.root = Path(temporary)
        self.manager = WorkspaceManager(self.root)

    def test_create_from_templates_and_index_in_the_shared_memory_layout(self):
        settings = self.manager.create("mi-proyecto_1", "academic", "internal", True)
        project = self.root / "workspaces" / settings.name
        self.assertEqual(
            json.loads((project / "workspace.json").read_text(encoding="utf-8")),
            asdict(settings),
        )
        memory = LocalMemory(self.root, settings.name)
        self.assertEqual(memory.workspace_dir, project)
        self.assertEqual(memory.resume()["indexed_files"], sorted(MARKDOWN_FILES))
        self.assertEqual(self.manager.list_workspaces(), [settings])
        for filename in MARKDOWN_FILES:
            with self.subTest(filename=filename):
                content = (project / filename).read_text(encoding="utf-8")
                self.assertIn(settings.name, content)
                self.assertNotIn("<nombre-del-proyecto>", content)
                self.assertNotIn(str(self.root), content)
                self.assertTrue(content.endswith("\n"))
        context = (project / "PROJECT_CONTEXT.md").read_text(encoding="utf-8")
        for value in ("academic", "internal", "true"):
            self.assertIn(f"`{value}`", context)
        with self.assertRaisesRegex(WorkspaceError, "^workspace_exists$"):
            self.manager.create(settings.name, "personal", "public", False)
        self.assertEqual(self.manager.read_settings(settings.name), settings)

    def test_invalid_names_and_policy_cannot_create_directories(self):
        for name in ("", ".", "..", "../other", "a/b", "a\\b", "DEMO", "_demo",
                     "a" * 49, "demo\n", "c:drive", "aux", "com2"):
            with self.subTest(name=name), self.assertRaisesRegex(
                WorkspaceError, "^invalid_workspace_name$"
            ):
                self.manager.create(name, "work", "public", True)
        for tone, privacy, remote in (
            ("business", "public", True), ("work", "unknown", True),
            ("personal", "internal", "false"), ("personal", "internal", 0),
        ):
            with self.subTest(tone=tone, privacy=privacy, remote=remote), self.assertRaisesRegex(
                WorkspaceError, "^invalid_workspace_policy$"
            ):
                self.manager.create("proyecto", tone, privacy, remote)
        self.assertFalse(self.manager.root.exists())

    def test_remote_consent_is_forced_off_even_if_the_manifest_is_edited(self):
        for name, privacy in (
            ("private", "private-context"), ("offline", "local-only"),
            ("private-context", "public"), ("local-only", "internal"),
        ):
            with self.subTest(name=name, privacy=privacy):
                settings = self.manager.create(name, "personal", privacy, True)
                manifest = self.manager.root / settings.name / "workspace.json"
                self.assertFalse(settings.allow_remote)
                self.assertFalse(json.loads(manifest.read_text(encoding="utf-8"))["allow_remote"])
                manifest.write_text(
                    json.dumps(asdict(settings) | {"allow_remote": True}), encoding="utf-8"
                )
                self.assertFalse(self.manager.read_context(name).settings.allow_remote)
        legacy = self.manager.root / "legacy"
        legacy.mkdir()
        self.assertFalse(self.manager.read_context("legacy").settings.remote_allowed)

    def test_reindex_updates_fts_and_context_is_sanitized(self):
        settings = self.manager.create("demo", "work", "internal", False)
        project = self.manager.root / settings.name
        heading = "hitoalicante"
        fake_value = "fixture" + "0123456789"
        (project / "TASKS.md").write_text(
            f"# {heading}\nAPI_" + f"KEY: {fake_value}\n"
            "Ubicación C:\\Users\\demo\\Private Folder\\archivo.md\n"
            "Directorio /home/demo/archivo-local\n",
            encoding="utf-8",
        )
        memory = LocalMemory(self.root, settings.name)
        self.assertEqual(memory.search(heading), [])
        self.assertEqual(len(self.manager.reindex(settings.name)), 4)
        self.assertEqual(memory.search(heading)[0]["source_path"], "TASKS.md")
        context = self.manager.read_context(settings.name)
        self.assertIn(heading, context.excerpt)
        for private in (fake_value, "Private Folder", "/home/demo", str(self.root)):
            self.assertNotIn(private, context.excerpt)
        self.assertFalse(context.settings.remote_allowed)

    def test_failed_reindex_keeps_the_previous_fts_snapshot(self):
        info = self.manager.create("demo", "work", "local-only", False)
        project = self.manager.root / info.name
        (project / "PROJECT_CONTEXT.md").write_text("# pruebalote", encoding="utf-8")
        (project / "LESSONS.md").write_bytes(b"\xff")
        with self.assertRaisesRegex(WorkspaceError, "^workspace_reindex_failed$"):
            self.manager.reindex(info.name)
        self.assertEqual(LocalMemory(self.root, info.name).search("pruebalote"), [])

    def test_reindex_purges_deleted_markdown_only_in_the_selected_workspace(self):
        for name in ("actual", "otro"):
            self.manager.create(name, "work", "internal", False)
            (self.manager.root / name / "TASKS.md").write_text("# HitoLince", encoding="utf-8")
            self.manager.reindex(name)

        current = LocalMemory(self.root, "actual")
        other = LocalMemory(self.root, "otro")
        self.assertEqual(current.database_path.parent, self.manager.root / "actual")
        self.assertEqual(len(current.search("HitoLince")), 1)
        (current.workspace_dir / "TASKS.md").unlink()

        self.assertEqual(len(self.manager.reindex("actual")), 3)
        self.assertEqual(current.search("HitoLince"), [])
        self.assertNotIn("TASKS.md", current.resume()["indexed_files"])
        self.assertEqual(other.search("HitoLince")[0]["source_path"], "TASKS.md")

        for filename in current.resume()["indexed_files"]:
            (current.workspace_dir / filename).unlink()
        self.assertEqual(self.manager.reindex("actual"), [])
        self.assertEqual(current.resume()["indexed_files"], [])

    def test_sqlite_write_failure_rolls_back_purge_and_updates(self):
        self.manager.create("demo", "work", "internal", False)
        memory = LocalMemory(self.root, "demo")
        project = memory.workspace_dir
        (project / "TASKS.md").write_text("# HitoLince", encoding="utf-8")
        self.manager.reindex("demo")
        (project / "TASKS.md").unlink()
        (project / "DECISIONS.md").write_text("# CambioTemporal", encoding="utf-8")
        with closing(sqlite3.connect(memory.database_path)) as connection, connection:
            connection.execute("""
                CREATE TRIGGER fail_reindex BEFORE UPDATE ON documents
                WHEN new.source_path = 'LESSONS.md' BEGIN
                    SELECT RAISE(ABORT, 'test index write failure');
                END
            """)

        with self.assertRaisesRegex(WorkspaceError, "^workspace_reindex_failed$"):
            self.manager.reindex("demo")
        self.assertEqual(memory.search("HitoLince")[0]["source_path"], "TASKS.md")
        self.assertEqual(memory.search("CambioTemporal"), [])
        self.assertEqual(memory.resume()["indexed_files"], sorted(MARKDOWN_FILES))
