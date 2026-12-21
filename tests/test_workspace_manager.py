from dataclasses import asdict
import json
from pathlib import Path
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
