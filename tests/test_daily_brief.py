"""Offline tests for the read-only daily planning commands."""

from contextlib import redirect_stdout, redirect_stderr
from dataclasses import replace
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from ai_workspace.cli import main
from ai_workspace.context_summaries import LIST_FIELDS, save_summary, summary_from_mapping
from ai_workspace.daily_brief import (
    DailyBriefError, build_daily_brief, build_focus_rescue, format_daily_brief,
    format_focus_rescue,
)
from ai_workspace.local_llm_execution import (
    LocalLlmConfig, LocalLlmExecutionError, LocalLlmHttpResponse, LocalLlmLimits,
    LocalLlmTransportError,
)
from ai_workspace.local_memory import LocalMemory
from ai_workspace.troko_views import TrokoStore
from ai_workspace.workspace_manager import WorkspaceManager


class FakeLocalLlmTransport:
    def __init__(self, content="", error=None):
        self.content = content
        self.error = error
        self.requests = []

    def send(self, request, **kwargs):
        self.requests.append(request)
        if self.error:
            raise self.error
        return LocalLlmHttpResponse(
            200, {}, json.dumps({"choices": [{"message": {"content": self.content}}]}).encode(),
        )


class DailyBriefTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.workspaces = self.root / "projects"
        self.memory = self.root / "memory"
        self.troko = self.root / "troko_state.json"
        self.options = dict(workspaces_root=self.workspaces, memory_root=self.memory, troko_file=self.troko)
        self.config = LocalLlmConfig("1", "127.0.0.1", 11434, "local-model", self.root, LocalLlmLimits())

    def project(self, name, tasks):
        path = self.workspaces / name
        path.mkdir(parents=True)
        (path / "workspace.json").write_text(json.dumps({
            "name": name, "tone": "work", "privacy_level": "internal", "allow_remote": False,
        }), encoding="utf-8")
        (path / "TASKS.md").write_text(tasks, encoding="utf-8")
        return path

    def summary(self, name, **kwargs):
        value = {field: [] for field in LIST_FIELDS}
        value.update(workspace=name, task_id="task-1", created_at="2026-12-20T12:00:00Z",
                     objective="Finish report", pending_items=["Review draft"], open_risks=["Late review"])
        value.update(kwargs)
        LocalMemory(self.memory, name).index_summary(summary_from_mapping(value), "summary.json")

    def snapshot(self):
        return {
            p.relative_to(self.root).as_posix(): (
                None if p.is_dir() else (sha256(p.read_bytes()).hexdigest(), p.stat().st_mtime_ns)
            )
            for p in self.root.rglob("*")
        }

    def fixture(self):
        self.project("alpha", "- [ ] Draft report\n- [ ] Review charts\n- [x] Collect data\n"
                              "```md\n- [ ] Example only\n```\n- [X] Confirm scope\n")
        self.project("beta", "- [ ] Call supplier\n")
        self.summary("alpha")
        store = TrokoStore(self.root)
        store.update("habits", {"action": "add", "title": "Read notes"})
        state = store.update("habits", {"action": "add", "title": "Finished habit"})
        store.update("habits", {"action": "toggle", "id": state["habits"][1]["id"]})
        store.update("reminders", {"action": "add", "title": "Send report", "time": "10:30"})
        state = store.update("reminders", {"action": "add", "title": "Completed reminder"})
        store.update("reminders", {"action": "toggle", "id": state["reminders"][1]["id"]})
        store.update("pomodoro", {"action": "start"})

    def test_single_and_all_read_only(self):
        self.fixture()
        # An expired timer is evaluated in memory and must not be persisted.
        data = json.loads(self.troko.read_text(encoding="utf-8"))
        data["pomodoro"]["deadline"] = 1
        self.troko.write_text(json.dumps(data), encoding="utf-8")
        before = self.snapshot()
        single = build_daily_brief(workspace="alpha", **self.options)
        self.assertEqual(single.scope, "workspace")
        project = single.workspaces[0]
        self.assertEqual(project["open_tasks"], ["Draft report", "Review charts"])
        self.assertEqual(project["completed_tasks"], ["Collect data", "Confirm scope"])
        self.assertEqual(project["task_counts"], {"open": 2, "completed": 2})
        self.assertEqual(project["latest_summary"]["objective"], "Finish report")
        self.assertEqual(project["latest_summary"]["created_at"], "2026-12-20T12:00:00Z")
        self.assertEqual(single.open_risks, ["Late review"])
        self.assertIn("Review draft", single.top_priorities)
        self.assertEqual(single.troko_snapshot["pending_habits"], ["Read notes"])
        self.assertEqual(single.troko_snapshot["active_reminders"], [{"title": "Send report", "time": "10:30"}])
        self.assertEqual(single.troko_snapshot["pomodoro"]["state"], "idle")
        all_projects = build_daily_brief(include_all=True, **self.options)
        self.assertEqual([p["name"] for p in all_projects.workspaces], ["alpha", "beta"])
        self.assertEqual(build_daily_brief(**self.options).scope, "all")
        self.assertIn("Draft report", format_daily_brief(single))
        self.assertEqual(before, self.snapshot())

    def test_empty_and_missing(self):
        before = self.snapshot()
        result = build_daily_brief(**self.options)
        self.assertEqual(result.workspaces, [])
        self.assertIsNone(result.troko_snapshot["pomodoro"])
        self.assertEqual(build_daily_brief(workspace="missing", **self.options).workspaces, [])
        self.assertEqual(before, self.snapshot())
        self.workspaces.mkdir()
        self.assertEqual(build_daily_brief(**self.options).workspaces, [])
        self.assertTrue(build_focus_rescue(**self.options).immediate_action)

    def test_shared_root_for_manager_memory_and_cli_with_legacy_summary(self):
        root = self.root / ".ai-workspace"
        manager = WorkspaceManager(root)
        manager.create("alpha", "work", "internal", False)
        value = {field: [] for field in LIST_FIELDS}
        value.update(workspace="alpha", task_id="legacy", created_at="2026-12-20T12:00:00Z",
                     objective="Historical objective", pending_items=["Review historical summary"])
        save_summary(summary_from_mapping(value), root / "memory")

        memory = LocalMemory(root, "alpha")
        options = dict(workspace="alpha", memory_root=root, troko_file=self.troko)
        before = self.snapshot()
        self.assertEqual(memory.workspace_dir, manager.root / "alpha")
        self.assertEqual(memory.resume()["latest_summary"]["task_id"], "legacy")
        self.assertEqual(build_daily_brief(**options).workspaces[0]["latest_summary"]["objective"],
                         "Historical objective")
        self.assertEqual(build_focus_rescue(blocker="historical summary", **options).immediate_action,
                         "Review historical summary")
        self.assertEqual(before, self.snapshot())

        value.update(task_id="current", objective="Canonical objective",
                     pending_items=["Review current summary"])
        with patch("ai_workspace.cli.DEFAULT_MEMORY_ROOT", root):
            input_file = self.root / "summary.json"
            input_file.write_text(json.dumps(value), encoding="utf-8")
            for args, key in [
                (("summary", "save", "--input", str(input_file)), "saved"),
                (("resume",), "latest_summary"),
                (("brief", "--json", "--troko-file", str(self.troko)), "workspaces"),
            ]:
                output = StringIO()
                with redirect_stdout(output):
                    self.assertEqual(main([*args, "--workspace", "alpha"]), 0)
                result = json.loads(output.getvalue())[key]
                if key == "workspaces":
                    result = result[0]["latest_summary"]
                if key == "saved":
                    self.assertTrue(result)
                else:
                    self.assertEqual(result["objective"], "Canonical objective")
        self.assertEqual(memory.resume()["latest_summary"]["task_id"], "current")
        self.assertEqual(
            build_daily_brief(workspace="alpha", workspaces_root=manager.root,
                              troko_file=self.troko).workspaces[0]["latest_summary"]["objective"],
            "Canonical objective",
        )

    def test_rescue_with_and_without_blocker(self):
        self.fixture()
        before = self.snapshot()
        result = build_focus_rescue(workspace="alpha", **self.options)
        self.assertEqual(result.immediate_action, "Draft report")
        self.assertEqual(result.next_steps, ["Review charts", "Review draft"])
        self.assertIn("Late review", result.park_for_later)
        self.assertEqual(result.recommended_minutes, 15)
        result = build_focus_rescue(workspace="alpha", blocker="charts are blocked", minutes=25, **self.options)
        self.assertEqual(result.immediate_action, "Review charts")
        self.assertEqual(result.recommended_minutes, 25)
        self.assertIn("charts are blocked", format_focus_rescue(result))
        self.assertEqual(before, self.snapshot())

    def test_sanitization_in_result_and_llm_input(self):
        secret = "fake-value-123456"
        private_path = str(self.root / "private folder" / "report.txt")
        self.project("alpha", f"- [ ] Email person@example.test\n- [ ] password: {secret}\n"
                              f"- [x] Read {private_path}\n- [ ] Read /home/private/report\n"
                              f"- [ ] token: {secret}\n")
        self.summary("alpha", objective="Access " + private_path, open_risks=["Email person@example.test"])
        fake = FakeLocalLlmTransport(json.dumps({"executive_summary": "Review work", "top_priorities": ["Review work"]}))
        before = self.snapshot()
        result = build_daily_brief(smart=True, local_llm_config=self.config, transport=fake, **self.options)
        self.assertTrue(result.smart_used)
        for value in [json.dumps(result.to_dict()), json.loads(fake.requests[0].body)["messages"][1]["content"]]:
            for forbidden in (secret, "person@example.test", str(self.root), "private folder", "/home/private"):
                self.assertNotIn(forbidden, value)
            self.assertIn("[REDACTED]", value)
        rescue_fake = FakeLocalLlmTransport(json.dumps({
            "executive_summary": "Review work", "immediate_action": "Review work",
            "next_steps": [], "park_for_later": [],
        }))
        rescue = build_focus_rescue(smart=True, local_llm_config=self.config, transport=rescue_fake, **self.options)
        self.assertTrue(rescue.smart_used)
        payload = json.loads(rescue_fake.requests[0].body)["messages"][1]["content"]
        for forbidden in (secret, "person@example.test", "private folder", "/home/private"):
            self.assertNotIn(forbidden, payload)
        self.assertEqual(before, self.snapshot())

    def test_invalid_inputs(self):
        for name in ("../escape", "a/b", "a\\b", "a:b", "CON", "nul", ""):
            with self.subTest(name=name), self.assertRaises(DailyBriefError):
                build_daily_brief(workspace=name, **self.options)
        for minutes in (4, 61, True, 15.5):
            with self.assertRaises(DailyBriefError):
                build_focus_rescue(minutes=minutes, **self.options)
        for blocker in ("private prompt: hidden", "full transcript: hidden", "password: fake-value",
                        "open /home/private/file", "token: fake-value", "x" * 301):
            with self.assertRaises(DailyBriefError):
                build_focus_rescue(blocker=blocker, **self.options)
        with self.assertRaises(DailyBriefError):
            build_daily_brief(workspace="alpha", include_all=True, **self.options)
        with self.assertRaises(LocalLlmExecutionError):
            replace(self.config, host="example.test")
        fake = FakeLocalLlmTransport()
        # A tampered config must still be rejected before the injectable transport.
        object.__setattr__(self.config, "host", "example.test")
        with self.assertRaises(DailyBriefError):
            build_daily_brief(smart=True, local_llm_config=self.config, transport=fake, **self.options)
        self.assertEqual(fake.requests, [])

    def test_smart_success_and_fallback(self):
        self.fixture()
        before = self.snapshot()
        brief_response = {"executive_summary": "Start small", "top_priorities": ["Draft report"]}
        rescue_response = {"executive_summary": "Focus on report", "immediate_action": "Draft report",
                           "next_steps": ["Review charts"], "park_for_later": ["Late review"]}
        for builder, response in [(build_daily_brief, brief_response), (build_focus_rescue, rescue_response)]:
            for content in (json.dumps(response), "```json\n" + json.dumps(response) + "\n```"):
                fake = FakeLocalLlmTransport(content)
                result = builder(smart=True, local_llm_config=self.config, model_override="qwen2.5:7b",
                                 transport=fake, **self.options)
                self.assertTrue(result.smart_used)
                self.assertEqual(result.smart_model, "qwen2.5:7b")
                self.assertEqual(result.smart_summary, response["executive_summary"])
                self.assertEqual(fake.requests[0].url, self.config.endpoint)
                sent = json.loads(fake.requests[0].body)
                self.assertEqual(sent["model"], "qwen2.5:7b")
                self.assertIn("en español y conserva las claves", sent["messages"][0]["content"])
            for fake in (FakeLocalLlmTransport("bad json"), FakeLocalLlmTransport(
                    error=LocalLlmTransportError("fake_failure", retryable=True)),
                    FakeLocalLlmTransport(error=LocalLlmTransportError("timeout", retryable=True, timed_out=True))):
                result = builder(smart=True, local_llm_config=self.config, transport=fake, **self.options)
                self.assertTrue(result.smart_fallback)
                self.assertFalse(result.smart_used)
                self.assertTrue(result.smart_reason)
            unsafe = response | {"executive_summary": "Read /home/private/file"}
            result = builder(smart=True, local_llm_config=self.config,
                             transport=FakeLocalLlmTransport(json.dumps(unsafe)), **self.options)
            self.assertTrue(result.smart_fallback)
        self.assertEqual(before, self.snapshot())

    def test_spanish_format_and_deterministic_fallback_for_empty_workspace(self):
        self.project("vacio", "")
        transport = FakeLocalLlmTransport("invalid")
        options = dict(workspace="vacio", smart=True, local_llm_config=self.config,
                       transport=transport, **self.options)
        brief = build_daily_brief(**options)
        plan = build_focus_rescue(**options)
        blocked = build_focus_rescue(blocker="Falta una decisión", **options)

        self.assertEqual(brief.scope, "workspace")
        self.assertEqual(brief.smart_reason, "invalid_local_llm_json")
        self.assertEqual(plan.immediate_action, "Anota una tarea pequeña y concreta para empezar.")
        self.assertEqual(blocked.immediate_action, "Identifica una acción pequeña para avanzar con el bloqueo.")
        formatted_brief = format_daily_brief(brief)
        formatted_rescue = format_focus_rescue(blocked)
        self.assertIn("Resumen diario (un proyecto)", formatted_brief)
        self.assertIn("Sin prioridades", formatted_brief)
        self.assertIn("Hábitos pendientes: Ninguno", formatted_brief)
        self.assertIn("Rescate de enfoque", formatted_rescue)
        self.assertIn("Bloqueo: Falta una decisión", formatted_rescue)
        for output in (formatted_brief, formatted_rescue):
            self.assertIn("No se pudo generar el resumen con el modelo local", output)

    def cli(self, *args):
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main([*args, "--workspaces-root", str(self.workspaces), "--memory-root", str(self.memory),
                         "--troko-file", str(self.troko)])
        return code, out.getvalue()

    def test_cli(self):
        self.fixture()
        before = self.snapshot()
        code, output = self.cli("brief", "--workspace", "alpha", "--json")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(output)["scope"], "workspace")
        code, output = self.cli("brief", "--all")
        self.assertEqual(code, 0)
        self.assertIn("beta", output)
        code, output = self.cli("rescue", "--json")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(output)["immediate_action"], "Draft report")
        for args in [("brief", "--workspace", "../bad"), ("brief", "--workspace", "alpha", "--all"),
                     ("rescue", "--minutes", "61")]:
            self.assertEqual(self.cli(*args, "--json")[0], 2)
        self.assertEqual(before, self.snapshot())


if __name__ == "__main__":
    unittest.main()
