from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from ai_workspace.chat_actions import (
    ChatActionError, PendingActionStore, detect_chat_action, execute_chat_action,
)
from ai_workspace.troko_views import TrokoStore
from ai_workspace.workspace_manager import WorkspaceManager, WorkspaceError


class ChatActionTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.manager = WorkspaceManager(self.root)
        self.troko = TrokoStore(self.root)
        self.manager.create(name="demo", tone="work", privacy_level="local-only", allow_remote=False)
        self.tasks = self.manager.root / "demo" / "TASKS.md"

    def execute(self, message, workspace="demo"):
        return execute_chat_action(detect_chat_action(message), self.troko, self.manager, workspace)

    def test_detection(self):
        for message, kind in (
            ("pomodoro 25", "pomodoro_start"), ("inicia pomodoro", "pomodoro_start"),
            ("pausa pomodoro", "pomodoro_pause"), ("reinicia pomodoro", "pomodoro_reset"),
            ("recuérdame a las 18:00 revisar PR", "reminder_add"),
            ("recuérdame revisar PR", "reminder_add"),
            ("anota tarea: revisar pruebas", "task_add"), ("agrega hábito: tomar agua", "habit_add"),
            ("marca hábito: tomar agua", "habit_toggle"), ("audita carpeta", "organize_audit"),
        ):
            with self.subTest(message=message):
                self.assertEqual(detect_chat_action(message).kind, kind)
        for message in ("¿Qué es pomodoro?", "Hola", "Explícame cómo auditar una ruta"):
            self.assertIsNone(detect_chat_action(message))
        for message in ("pomodoro 91", "pomodoro 0", "recuérdame a las 25:00 revisar",
                        "anota tarea: " + "x" * 121, "anota tarea: prueba@example.test"):
            with self.subTest(message=message), self.assertRaises(ChatActionError):
                detect_chat_action(message)

    def test_pending_expiration_cancel_and_replay(self):
        clock = Mock(return_value=0)
        execute = Mock(return_value={"summary": "ok"})
        store = PendingActionStore(execute, ttl=30, clock=clock)
        action = detect_chat_action("pomodoro")
        first = store.propose(action)["action_id"]
        execute.assert_not_called()
        self.assertEqual(store.confirm(first), {"summary": "ok"})
        with self.assertRaises(ChatActionError):
            store.confirm(first)
        self.assertEqual(execute.call_count, 1)
        second = store.propose(action)["action_id"]
        store.cancel(second)
        with self.assertRaises(ChatActionError):
            store.confirm(second)
        third = store.propose(action)["action_id"]
        clock.return_value = 30
        with self.assertRaises(ChatActionError):
            store.confirm(third)
        self.assertEqual(execute.call_count, 1)

    def test_task_atomic_and_safe(self):
        original = self.tasks.read_bytes()
        self.execute("anota tarea: revisar pruebas")
        self.assertEqual(self.tasks.read_bytes().count(b"- [ ] revisar pruebas"), 1)
        latest = self.tasks.read_bytes()
        with self.assertRaises(ChatActionError):
            self.execute("anota tarea: otra", workspace=None)
        with self.assertRaises(WorkspaceError):
            self.manager.add_task("../demo", "otra")
        with self.assertRaises(ChatActionError):
            self.execute("anota tarea: /home/private")
        with patch("ai_workspace.workspace_manager.os.replace", side_effect=OSError):
            with self.assertRaises(ChatActionError):
                self.execute("anota tarea: otra")
        self.assertNotEqual(original, latest)
        self.assertEqual(self.tasks.read_bytes(), latest)
        self.assertEqual(list(self.tasks.parent.glob(".tasks-*")), [])

    def test_refuses_task_symlink(self):
        outside = self.root / "outside.md"
        outside.write_text("original", encoding="utf-8")
        self.tasks.unlink()
        try:
            self.tasks.symlink_to(outside)
        except OSError:
            self.skipTest("symlinks unavailable")
        with self.assertRaises(ChatActionError):
            self.execute("anota tarea: otra")
        self.assertEqual(outside.read_text(encoding="utf-8"), "original")

    def test_organize_read_only(self):
        source = self.root / "source"
        source.mkdir()
        (source / "a.txt").write_text("original", encoding="utf-8")
        before = {p.name: p.read_bytes() for p in source.iterdir()}
        result = self.execute("audita " + str(source))
        self.assertTrue(result["read_only"])
        self.assertNotIn(str(source), str(result))
        self.assertIn("--interactive", result["commands"][0])
        self.assertIn("--undo", result["commands"][1])
        self.assertEqual({p.name: p.read_bytes() for p in source.iterdir()}, before)
        with self.assertRaises(ChatActionError):
            self.execute("audita " + str(source / ".git"))

    def test_troko_actions(self):
        result = self.execute("pomodoro 40")
        self.assertEqual(result["troko"]["pomodoro"]["work_minutes"], 40)
        self.assertEqual(result["troko"]["view"], "pomodoro")
        self.assertEqual(self.execute("pausa pomodoro")["troko"]["pomodoro"]["state"], "paused")
        self.assertEqual(self.execute("reinicia pomodoro")["troko"]["pomodoro"]["state"], "idle")
        self.execute("agrega hábito: tomar agua")
        self.assertTrue(self.execute("marca hábito: agua")["troko"]["habits"][0]["completed"])
        self.execute("agrega hábito: beber agua")
        with self.assertRaises(ChatActionError):
            self.execute("marca hábito: agua")
        self.assertEqual(self.execute("recuérdame a las 18:00 revisar PR")["troko"]["reminders"][0]["time"], "18:00")
