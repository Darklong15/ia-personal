from __future__ import annotations

from contextlib import redirect_stdout
from http.client import HTTPConnection
from io import StringIO
import json
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest.mock import Mock, patch

from ai_workspace import FaceSimulatorConfig, FaceSimulatorError, WebChatServer, WebChatSession
from ai_workspace import cli
from ai_workspace.conversation_bridge import (
    ConversationBridgeError, LiveConversationBridge, SoundDevicePttRecorder,
)
from ai_workspace.workspace_manager import WorkspaceManager

from test_conversation_bridge import VOICE_CONFIG, _pcm_wav, _write_skill


class FakeChat:
    def __init__(self):
        self.history = []
        self.model = "local-test"

    def chat(self, prompt):
        self.history.append(prompt)
        return '{"emotion":"happy","reply":"Hola\n- Lista\n<img src=x onerror=alert(1)>"}'

    def reset(self):
        self.history.clear()

    def set_model(self, model):
        self.model = model


class WebChatHttpTests(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(TemporaryDirectory())
        self.root = Path(temp)
        _write_skill(self.root / ".agents" / "skills", "sample-skill", "Use a short reply.")
        self.profile = self.root / "USER_PROFILE.md"
        self.profile.write_text("perfil privado de prueba", encoding="utf-8")
        self.chat = FakeChat()
        self.manager = WorkspaceManager(self.root)
        self.executors = {
            provider: Mock(return_value=json.dumps({"emotion": "neutral", "reply": provider}))
            for provider in ("gemini_cli", "chatgpt")
        }
        self.stt = Mock(**{"transcribe.return_value": "Mensaje del micrófono"})
        self.mic = Mock()

        def record(*, max_audio_bytes, max_audio_duration_ms, stop, on_started):
            self.assertGreater(max_audio_bytes, 0)
            self.assertGreater(max_audio_duration_ms, 0)
            on_started()
            self.assertTrue(stop.wait(5))
            return _pcm_wav()

        self.mic.record.side_effect = record
        bridge = LiveConversationBridge(
            self.chat, workspace_root=self.root, profile_path=self.profile,
            voice_config=VOICE_CONFIG, mic_recorder=self.mic, stt_engine=self.stt,
            provider_executors=self.executors, workspace_policy=self.manager.read_settings,
        )
        config = FaceSimulatorConfig(port=0, packs_dir=self.root / "packs")
        session = WebChatSession(
            bridge, model=self.chat.model, expression=config.expression,
            workspace_manager=self.manager,
        )
        self.server = self.enterContext(WebChatServer(config, session))
        worker = Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": .02}, daemon=True,
        )
        worker.start()
        self.addCleanup(worker.join, 2)
        self.addCleanup(self.server.shutdown)
        self.addCleanup(session.close)

    def request(self, method, path, data=None, *, headers=None):
        default_headers = {"Content-Type": "application/json"} if data is not None else {}
        if isinstance(data, dict):
            data = json.dumps(data).encode("utf-8")
        connection = HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        try:
            connection.request(method, path, body=data, headers=default_headers | (headers or {}))
            response = connection.getresponse()
            return response.status, response.headers, response.read()
        finally:
            connection.close()

    def api(self, method, path, body=None, status=200):
        actual, headers, response = self.request(method, path, body)
        self.assertEqual(actual, status, response)
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
        self.assertNotIn(str(self.root), response.decode("utf-8"))
        self.assertNotIn("perfil privado de prueba", response.decode("utf-8"))
        return json.loads(response)

    def test_offline_html_and_javascript_syntax(self):
        status, headers, html = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
        self.assertIn(b'<canvas width="240" height="240"', html)
        self.assertIn(b"Micr", html)
        for control in (b"chat-workspace", b"workspace-form", b"workspace-reindex", b"chat-provider"):
            self.assertIn(b'id="' + control + b'"', html)
        self.assertNotRegex(html, rb"https?://|<script\s+src=|innerHTML")
        if node := shutil.which("node"):
            script, = re.findall(rb"<script>(.*?)</script>", html, flags=re.S)
            path = self.root / "chat.js"
            path.write_bytes(script)
            checked = subprocess.run([node, "--check", str(path)], capture_output=True, text=True)
            self.assertEqual(checked.returncode, 0, checked.stderr)

    def test_workspaces_and_remote_provider_endpoints(self):
        def create(name, privacy, allow_remote=True):
            return self.api("POST", "/api/workspaces", {
                "name": name, "tone": "academic", "privacy_level": privacy,
                "allow_remote": allow_remote,
            })["created"]

        self.assertEqual(self.api("GET", "/api/workspaces")["active_provider"], "local_llm")
        self.assertTrue(create("curso", "public")["allow_remote"])
        self.api("POST", "/api/chat", {"text": "historial anterior"})
        selection = self.api("POST", "/api/workspaces/select", {"name": "curso"})
        self.assertEqual(selection["active_workspace"]["tone"], "academic")
        self.assertEqual(self.chat.history, [])
        self.assertEqual(self.api("POST", "/api/workspaces/reindex", {})["indexed"], 4)
        for name, privacy, consent in (
            ("privado", "private-context", True), ("aislado", "local-only", True),
            ("sin-consentimiento", "internal", False),
        ):
            self.assertFalse(create(name, privacy, consent)["allow_remote"])
            for provider, execute in self.executors.items():
                with self.subTest(name=name, provider=provider):
                    self.api("POST", "/api/workspaces/select", {"name": "curso"})
                    self.api("POST", "/api/provider", {"provider": provider})
                    turn = self.api("POST", "/api/chat", {"text": "prueba remota"})
                    self.assertEqual(turn["reply"], provider)
                    prompt = execute.call_args.args[0]
                    self.assertIn("curso", prompt)
                    self.assertIn("academic", prompt)
                    self.assertNotIn("perfil privado de prueba", prompt)
                    execute.reset_mock()
                    selection = self.api("POST", "/api/workspaces/select", {"name": name})
                    self.assertFalse(selection["remote_allowed"])
                    self.assertEqual(selection["active_provider"], "local_llm")
                    self.assertEqual(
                        self.api("POST", "/api/provider", {"provider": provider}, status=403),
                        {"error": "remote_provider_blocked"},
                    )
                    self.api("POST", "/api/chat", {"text": "turno local"})
                    self.assertEqual(self.chat.history, ["turno local"])
                    execute.assert_not_called()
        selection = self.api("POST", "/api/workspaces/select", {"name": None})
        self.assertIsNone(selection["active_workspace"])
        self.assertEqual(self.chat.history, [])

    def test_stale_browser_cannot_send_a_turn_to_the_new_route(self):
        self.api("POST", "/api/provider", {"provider": "chatgpt"})
        route = {"workspace": None, "provider": "local_llm"}
        self.api("POST", "/api/chat", {"text": "consulta local", "route": route}, status=409)
        self.api("POST", "/api/mic/start", {"route": route}, status=409)
        self.executors["chatgpt"].assert_not_called()
        self.mic.record.assert_not_called()

    def test_rejects_invalid_headers_and_payloads_without_touching_chat(self):
        path = "/api/chat"
        for body, headers in (
            ({"text": "a"}, {"Host": "example.invalid"}),
            ({"text": "a"}, {"Origin": "http://example.invalid"}),
            ({"text": "a"}, {"Content-Length": "not-a-size"}),
            ({"text": "a"}, {"Content-Type": "text/plain"}),
            (b"{}", {"Transfer-Encoding": "chunked"}),
            (b'{"text": "a", "text": "b"}', {}),
            (b'{"text": "\\ud800"}', {}),
            (b"[]", {}),
            (b"x" * (16 * 1024 + 1), {}),
        ):
            with self.subTest(headers=headers, size=len(body)):
                status, _, data = self.request("POST", path, body, headers=headers)
                self.assertEqual(status, 400, data)
                self.assertEqual(json.loads(data), {"error": "invalid request"})
        self.assertEqual(self.chat.history, [])

    def test_chat_config_reset_and_shared_expression(self):
        state = self.api("GET", "/api/state")
        self.assertEqual(state["model"], "local-test")
        self.assertEqual(state["profile"], {"loaded": True})
        self.assertEqual(state["notes_count"], 0)
        self.assertEqual(state["skills"][0]["name"], "sample-skill")
        self.assertFalse(state["mic"]["recording"])
        self.assertEqual(state["expression"]["operational_state"], "idle")
        self.assertIn("lofi_dev", self.api("GET", "/api/style")["presets"])
        style = self.api("POST", "/api/style", {"preset": "shonen_spark"})
        self.assertEqual(style["style"], self.api("GET", "/api/state")["style"])
        changed = self.api("POST", "/api/expression", {"operational_state": "thinking"})
        self.assertEqual(changed, self.api("GET", "/api/state")["expression"])

        turn = self.api("POST", "/api/chat", {"text": "Hola"})
        self.assertIn("Hola\n- Lista", turn["reply"])
        self.assertIn("<img", turn["reply"])
        self.assertEqual(turn["emotion"], "happy")
        self.assertEqual(turn["operational_state"], "idle")
        self.assertFalse(turn["voice_played"])
        self.assertIsNone(turn["voice_warning"])
        self.assertEqual(turn["expression"], self.api("GET", "/api/expression"))
        events = self.api("GET", "/api/expression/events")["events"]
        self.assertEqual(
            [event["expression"]["operational_state"] for event in events[-4:]],
            ["listening", "thinking", "speaking", "idle"],
        )

        updated = self.api("POST", "/api/config", {"skill": "sample-skill", "model": "other:local"})
        self.assertEqual(updated["skill"], "sample-skill")
        self.assertEqual(self.chat.model, "other:local")
        self.assertEqual(self.chat.history, [])
        self.api("POST", "/api/chat", {"text": "Contexto con skill"})
        self.api("POST", "/api/config", {"skill": None, "voice": "piper"})
        self.assertEqual(self.chat.history, [])
        self.assertEqual(self.api("GET", "/api/state")["voice"], "piper")
        self.api("POST", "/api/config", {"voice": "off"})
        self.api("POST", "/api/chat", {"text": "Contexto antes de limpiar"})
        self.api("POST", "/api/chat/reset", {})
        self.assertEqual(self.chat.history, [])

    def test_voice_failure_returns_mode_specific_warning_without_exception_details(self):
        private_error = r"Traceback: C:\Users\private\voice.onnx /home/private/model"
        factory = Mock(side_effect=RuntimeError(private_error))
        self.server.session.bridge.tts_engine_factory = factory

        warnings = {}
        for mode in ("piper", "v14"):
            with self.subTest(mode=mode):
                self.api("POST", "/api/config", {"voice": mode})
                turn = self.api("POST", "/api/chat", {"text": "Prueba de voz"})
                self.assertFalse(turn["voice_played"])
                self.assertIn("Hola", turn["reply"])
                warning = warnings[mode] = turn["voice_warning"]
                self.assertNotRegex(warning, r"Traceback|private|[A-Za-z]:\\|/home/")

        self.assertIn("[voice]", warnings["piper"])
        self.assertIn("ONNX", warnings["piper"])
        self.assertIn("[voice-gpu]", warnings["v14"])
        self.assertIn("referencia de voz", warnings["v14"])
        self.assertIn("VRAM", warnings["v14"])
        self.assertIn("qwen2.5:7b", warnings["v14"])
        self.assertIn("Piper en CPU", warnings["v14"])
        self.assertEqual([call.args for call in factory.call_args_list], [("piper",), ("v14",)])

        self.api("POST", "/api/mic/start", {})
        turn = self.api("POST", "/api/mic/stop", {})
        self.assertEqual(turn["voice_warning"], warnings["v14"])

    def test_chat_keeps_svg_coordinates_in_reply(self):
        svg = '<svg viewBox="0 0 240 240" width="240"></svg>'
        with patch.object(self.chat, "chat", return_value='{"emotion":"focused","reply":"' + svg + '"}'):
            turn = self.api("POST", "/api/chat", {"text": "Genera SVG"})
        self.assertEqual(turn["reply"], svg)
        self.assertEqual(turn["emotion"], "focused")

    def test_memory_audit_and_secret_rejection(self):
        store = "/api/memory"
        note = self.api("POST", store + "/remember", {"text": "Usa ejemplos cortos"})["note"]
        data = self.api("GET", store)
        self.assertEqual(data["notes"], [note])
        self.assertEqual(data["notes_in_prompt"], [note["id"]])
        self.assertEqual(self.api("GET", "/api/state")["notes_count"], 1)
        self.api("POST", store + "/remember", {"text": "ghp_" + "a" * 32}, status=400)
        self.assertEqual(self.api("GET", store)["notes"], [note])
        self.assertEqual(self.api("POST", store + "/forget", {"id": note["id"]}), {"removed": 1})
        self.api("POST", store + "/remember", {"text": "Nota temporal"})
        self.assertEqual(self.api("POST", store + "/forget", {"id": "all"}), {"removed": 1})
        self.assertEqual(self.api("GET", store)["notes"], [])

    def test_mic_explicit_start_stop_and_unavailable_device(self):
        self.assertEqual(self.api("POST", "/api/mic/start", {}), {"recording": True})
        state = self.api("GET", "/api/state")
        self.assertTrue(state["mic"]["recording"])
        self.assertEqual(state["expression"]["operational_state"], "listening")
        self.api("POST", "/api/chat", {"text": "No mezclar con audio"}, status=409)
        self.stt.transcribe.assert_not_called()
        result = self.api("POST", "/api/mic/stop", {})
        self.assertEqual(result["transcript"], "Mensaje del micrófono")
        self.assertEqual(result["emotion"], "happy")
        self.assertEqual(self.chat.history, ["Mensaje del micrófono"])
        self.assertFalse(self.api("GET", "/api/state")["mic"]["recording"])
        self.stt.transcribe.assert_called_once()
        self.api("POST", "/api/mic/stop", {}, status=400)
        self.mic.record.side_effect = OSError(str(self.root))
        self.api("POST", "/api/mic/start", {}, status=503)
        self.assertEqual(self.api("GET", "/api/expression")["operational_state"], "error")


class WebChatConfigTests(unittest.TestCase):
    def test_remote_cli_adapters_keep_boundaries_and_use_sanitized_diagnostics(self):
        for provider, boundary_name in (
            ("gemini_cli", "GeminiCliExecutionBoundary"), ("chatgpt", "ChatGptExecutionBoundary"),
        ):
            with self.subTest(provider=provider), patch.object(
                cli, "current_git_branch", return_value="feature/chat"
            ) as branch, patch.object(cli, boundary_name) as boundary:
                execute = boundary.return_value.execute
                execute.return_value = Mock(succeeded=True, response="respuesta")
                self.assertEqual(cli._chat_remote_turn(provider, "sistema", "pregunta"), "respuesta")
                self.assertIn("sistema", execute.call_args.kwargs["request"].prompt)
                execute.reset_mock()
                branch.return_value = "main"
                with self.assertRaises(ConversationBridgeError) as blocked:
                    cli._chat_remote_turn(provider, "sistema", "pregunta")
                self.assertEqual(blocked.exception.code, "remote_provider_main_forbidden")
                execute.assert_not_called()
                branch.return_value = "feature/chat"
                execute.return_value = Mock(
                    succeeded=False, reason_code="credential_rejected",
                    response="información privada del proveedor",
                )
                with self.assertRaises(ConversationBridgeError) as missing:
                    cli._chat_remote_turn(provider, "sistema", "pregunta")
                self.assertEqual(missing.exception.code, "remote_provider_unconfigured")
                self.assertNotIn("información privada", str(missing.exception))

    def test_nonloopback_hosts_are_rejected(self):
        for host in ("0.0.0.0", "192.0.2.10", "::", "localhost"):
            with self.subTest(host=host), self.assertRaises(FaceSimulatorError):
                FaceSimulatorConfig(host=host)
        with self.assertRaises(FaceSimulatorError):
            WebChatServer(FaceSimulatorConfig(host="::1"), Mock())

    def test_cli_dry_run_is_deterministic_without_private_paths_or_side_effects(self):
        with TemporaryDirectory() as temp:
            path = Path(temp)
            profile = path / "USER_PROFILE.md"
            profile.write_text("private profile contents", encoding="utf-8")
            args = [
                "chat-ui", "--dry-run", "--port", "0", "--host", "::1",
                "--model", "example-local", "--preset", "lofi_dev",
                "--profile", str(profile), "--notes-file", str(path / "notes.json"),
                "--packs-dir", str(path / "packs"),
            ]
            outputs = []
            with (
                patch("socket.socket", side_effect=AssertionError("unexpected socket")),
                patch.object(cli, "_open_face_browser", side_effect=AssertionError("browser")),
                patch.object(SoundDevicePttRecorder, "record", side_effect=AssertionError("mic")),
            ):
                for _ in range(2):
                    with redirect_stdout(StringIO()) as output:
                        self.assertEqual(cli.main(args), 0)
                    outputs.append(output.getvalue())
            self.assertEqual(*outputs)
            self.assertNotIn(temp, outputs[0])
            self.assertNotIn("private profile contents", outputs[0])
            payload = json.loads(outputs[0])
            self.assertEqual(payload["web"]["host"], "::1")
            self.assertEqual(payload["web"]["style"]["preset"], "lofi_dev")
            self.assertEqual(payload["local_llm"]["model"], "example-local")
            self.assertFalse(payload["sockets_opened"])
            self.assertFalse(payload["browser_opened"])
            self.assertFalse(payload["microphone_opened"])
