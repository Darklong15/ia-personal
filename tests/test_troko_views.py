from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from ai_workspace.troko_views import (
    MAX_HABITS, MAX_REMINDERS, MAX_TITLE, VIEWS, TrokoStore, summarize_today,
)
from ai_workspace.workspace_manager import WorkspaceManager


class TrokoStoreTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.now = datetime(2026, 5, 9, 12).timestamp()
        self.store = TrokoStore(self.root, clock=lambda: self.now)

    def change(self, section, action, **fields):
        return self.store.update(section, {"action": action, **fields})[section]

    def test_pomodoro_counts_down_pauses_and_persists_across_restarts(self):
        default = self.store.update()["pomodoro"]
        self.assertEqual(default, {
            "work_minutes": 25, "break_minutes": 5, "state": "idle", "phase": "work",
            "remaining_seconds": 1500, "completed_sessions": 0,
        })
        self.assertFalse(self.store.path.exists())
        self.change("pomodoro", "configure", work_minutes=1, break_minutes=1)
        self.assertEqual(self.change("pomodoro", "start")["state"], "running")
        self.now += 17
        paused = self.change("pomodoro", "pause")
        self.assertEqual((paused["state"], paused["remaining_seconds"]), ("paused", 43))
        self.now += 93
        self.store = TrokoStore(self.root, clock=lambda: self.now)
        self.assertEqual(self.store.update()["pomodoro"], paused)
        self.change("pomodoro", "start")
        self.now += 48
        timer = self.store.update()["pomodoro"]
        self.assertEqual((timer["state"], timer["remaining_seconds"]), ("break", 55))
        self.assertEqual(timer["completed_sessions"], 1)
        self.assertEqual(self.change("pomodoro", "pause")["phase"], "break")
        self.now += 1
        self.assertEqual(self.change("pomodoro", "start")["state"], "break")
        self.now += 55
        self.assertEqual(self.store.update()["pomodoro"]["state"], "idle")
        self.change("pomodoro", "start")
        reset = self.change("pomodoro", "reset")
        self.assertEqual((reset["remaining_seconds"], reset["completed_sessions"]), (60, 1))
        self.assertEqual(reset["state"], "idle")

    def test_pomodoro_reconciles_entire_elapsed_cycle_once(self):
        self.change("pomodoro", "configure", work_minutes=1, break_minutes=1)
        self.change("pomodoro", "start")
        self.now += 121
        for _ in range(2):
            timer = self.store.update()["pomodoro"]
            self.assertEqual((timer["state"], timer["completed_sessions"]), ("idle", 1))

    def test_habit_marks_dates_and_keeps_yesterdays_streak_until_today_is_done(self):
        habit, = self.change("habits", "add", title="  Caminar  ")
        self.assertEqual((habit["title"], habit["completed"], habit["streak"]), ("Caminar", False, 0))
        marked, = self.change("habits", "toggle", id=habit["id"])
        self.assertEqual((marked["completed"], marked["streak"]), (True, 1))
        state = json.loads(self.store.path.read_text(encoding="utf-8"))
        self.assertEqual(state["habits"][0]["dates"], ["2026-05-09"])
        self.now = datetime(2026, 5, 10, 12).timestamp()
        pending, = self.store.update()["habits"]
        self.assertEqual((pending["completed"], pending["streak"]), (False, 1))
        second, = self.change("habits", "toggle", id=habit["id"])
        self.assertEqual(second["streak"], 2)
        unmarked, = self.change("habits", "toggle", id=habit["id"])
        self.assertEqual((unmarked["completed"], unmarked["streak"]), (False, 1))
        self.now = datetime(2026, 5, 11, 12).timestamp()
        self.assertEqual(self.store.update()["habits"][0]["streak"], 0)
        self.assertEqual(self.change("habits", "delete", id=habit["id"]), [])

    def test_reminders_support_optional_time_and_completion(self):
        first, = self.change("reminders", "add", title="Comprar fruta")
        self.assertIsNone(first["time"])
        first, second = self.change("reminders", "add", title="Llamada", time="00:30")
        self.assertEqual(second["time"], "00:30")
        marked, _ = self.change("reminders", "toggle", id=first["id"])
        self.assertTrue(marked["completed"])
        self.assertEqual(self.change("reminders", "delete", id=first["id"]), [second])

    def test_limits_and_invalid_fields_leave_state_intact(self):
        for section, limit in (("habits", MAX_HABITS), ("reminders", MAX_REMINDERS)):
            for _ in range(limit):
                self.change(section, "add", title="Elemento")
            with self.assertRaises(ValueError):
                self.change(section, "add", title="Uno de más")
        for view in VIEWS:
            self.assertEqual(self.store.update("view", {"view": view})["view"], view)
        original = self.store.path.read_bytes()
        for work, rest in ((0, 5), (91, 5), (1, 0), (1, 31), (True, 1), (1.5, 5)):
            with self.subTest(work=work, rest=rest), self.assertRaises(ValueError):
                self.change("pomodoro", "configure", work_minutes=work, break_minutes=rest)
        self.assertEqual(self.store.path.read_bytes(), original)
        empty = TrokoStore(self.root / "empty", clock=lambda: self.now)
        for title in ("", " ", "x" * (MAX_TITLE + 1), "uno\n dos", "\ud800", "raw prompt: oculto"):
            with self.subTest(title=title), self.assertRaises(ValueError):
                empty.update("habits", {"action": "add", "title": title})
        for hour in ("9:00", "24:00", "23:60", "", 930):
            with self.subTest(hour=hour), self.assertRaises(ValueError):
                empty.update("reminders", {"action": "add", "title": "Prueba", "time": hour})
        self.assertFalse(empty.path.exists())

    def test_titles_are_sanitized_before_storage_and_after_loading(self):
        title = "Contacto prueba@example.test y " + "Bearer" + " muestra_sintetica"
        habit, = self.change("habits", "add", title=title)
        self.assertEqual(habit["title"], "Contacto [REDACTED] y [REDACTED]")
        self.assertNotIn("muestra_sintetica", self.store.path.read_text(encoding="utf-8"))
        state = json.loads(self.store.path.read_text(encoding="utf-8"))
        state["habits"][0]["title"] = r"C:\Proyectos privados\notas"
        self.store.path.write_text(json.dumps(state), encoding="utf-8")
        self.assertEqual(self.store.update()["habits"][0]["title"], "[REDACTED]")
        reminder, = self.change("reminders", "add", title="/home/private/informe.txt")
        self.assertEqual(reminder["title"], "[REDACTED]")
        self.assertNotIn("privados", self.store.path.read_text(encoding="utf-8"))

    def test_simultaneous_requests_do_not_drop_items(self):
        with ThreadPoolExecutor(max_workers=4) as workers:
            list(workers.map(lambda index: self.change("habits", "add", title=str(index)), range(8)))
        self.assertEqual({item["title"] for item in self.store.update()["habits"]}, set("01234567"))

    def test_failed_atomic_replace_keeps_previous_state_and_removes_temporary_file(self):
        self.store.update("view", {"view": "habits"})
        with patch("ai_workspace.troko_views.os.replace", side_effect=OSError("disk error")):
            with self.assertRaises(OSError):
                self.store.update("view", {"view": "today"})
        self.assertEqual(self.store.update()["view"], "habits")
        self.assertEqual(list(self.root.iterdir()), [self.store.path])


class TodayTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.manager = WorkspaceManager(self.root)
        self.project = self.manager.root / "project"
        self.project.mkdir(parents=True)
        self.tasks = self.project / "TASKS.md"

    def test_counts_and_sanitizes_four_tasks_from_selected_workspace(self):
        self.tasks.write_text(
            "# Tasks\n- [x] Revisado\n"
            "- [ ] Avisar a prueba@example.test\n"
            "- [ ] Revisar /home/test/Privado local\n"
            "- [X] Entregado\n- [ ] Preparar agenda\n"
            + chr(96) * 3 + "\n- [ ] Ejemplo\n" + chr(96) * 3 + "\n",
            encoding="utf-8",
        )
        today = summarize_today(self.manager.read_tasks("project"), selected=True)
        self.assertEqual((today["open"], today["completed"]), (3, 2))
        self.assertEqual(today["items"], [
            {"title": "Avisar a [REDACTED]", "completed": False},
            {"title": "[REDACTED]", "completed": False},
            {"title": "Preparar agenda", "completed": False},
            {"title": "Revisado", "completed": True},
        ])

    def test_missing_oversized_and_invalid_workspace_fail_closed(self):
        self.assertIsNone(self.manager.read_tasks("project"))
        self.assertEqual(summarize_today(None, selected=False), {
            "workspace_selected": False, "open": 0, "completed": 0, "items": [],
        })
        self.tasks.write_bytes(b"x" * 128_001)
        self.assertIsNone(self.manager.read_tasks("project"))
        self.assertIsNone(self.manager.read_tasks("../project"))

    def test_task_link_outside_workspace_is_refused(self):
        outside = self.root / "outside.md"
        outside.write_text("- [ ] Private item\n", encoding="utf-8")
        try:
            self.tasks.symlink_to(outside)
        except OSError:
            self.skipTest("symbolic links unavailable")
        self.assertIsNone(self.manager.read_tasks("project"))
