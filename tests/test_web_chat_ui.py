from __future__ import annotations

from contextlib import redirect_stdout
from dataclasses import replace
from http.client import HTTPConnection
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO, StringIO
import json
import os
from pathlib import Path
from queue import Queue
import re
import shutil
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import monotonic
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import wave

from ai_workspace import FaceSimulatorConfig, FaceSimulatorError, FaceSimulatorServer, WebChatServer, WebChatSession
from ai_workspace import face_style
from ai_workspace import chatgpt_execution, cli, gemini_cli_execution
from ai_workspace.chatgpt_execution import ChatGptHttpResponse
from ai_workspace.conversation_bridge import (
    ConversationBridgeError, LiveConversationBridge, SoundDevicePttRecorder,
)
from ai_workspace.local_llm_execution import LocalLlmHttpResponse
from ai_workspace.voice_pipeline import Qwen3TtsEngine
from ai_workspace.workspace_manager import WorkspaceManager

from test_conversation_bridge import (
    VOICE_CONFIG, _ServerContext, _pcm_wav, _write_llm_config, _write_skill,
)
from test_voice_pipeline import NUMPY_AVAILABLE, write_local_v14_config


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


class _HttpClient:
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

    def chat_stream(self, payload, *, status=200):
        actual, headers, raw = self.request(
            "POST", "/api/chat/stream", payload, headers={"Origin": self.server.url},
        )
        self.assertEqual(actual, status, raw)
        if status != 200:
            return []
        self.assertEqual(headers["Content-Type"], "application/x-ndjson; charset=utf-8")
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
        return [json.loads(line) for line in raw.splitlines()]

    def api(self, method, path, body=None, status=200):
        actual, headers, response = self.request(method, path, body)
        self.assertEqual(actual, status, response)
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
        decoded = response.decode("utf-8")
        self.assertNotIn(json.dumps(str(self.root))[1:-1], decoded)
        self.assertNotIn("perfil privado de prueba", decoded)
        return json.loads(decoded)


class WebChatHttpTests(_HttpClient, unittest.TestCase):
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
        self.tool_transport = Mock(spec=["send"])
        self.server = self.enterContext(WebChatServer(config, session, transport=self.tool_transport))
        worker = Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": .02}, daemon=True,
        )
        worker.start()
        self.worker = worker
        self.addCleanup(worker.join, 2)
        self.addCleanup(self.server.shutdown)
        self.addCleanup(session.close)

    def test_explicit_shutdown_validates_origin_and_instance_and_cancels_capture(self):
        health = self.api("GET", "/api/instance")
        self.assertEqual({"service": "ia-personal", "instance_id": self.server.instance.instance_id}, health)
        payload = {"instance_id": health["instance_id"]}
        for data, headers in (
            (payload, {}),
            (payload, {"Origin": "http://localhost:1234"}),
            (payload, {"Origin": self.server.url, "Sec-Fetch-Site": "cross-site"}),
            ({"instance_id": "0" * 32}, {"Origin": self.server.url}),
        ):
            with self.subTest(data=data, headers=headers):
                status, _, _ = self.request("POST", "/api/shutdown", data, headers=headers)
                self.assertEqual(403, status)
                self.assertTrue(self.worker.is_alive())
        self.assertTrue(self.api("POST", "/api/mic/start", {})["recording"])
        capture = self.server.session._capture
        status, _, response = self.request(
            "POST", "/api/shutdown", payload, headers={"Origin": self.server.url},
        )
        self.assertEqual(200, status)
        self.assertEqual({"stopping": True}, json.loads(response))
        self.worker.join(2)
        self.assertFalse(self.worker.is_alive())
        self.server.server_close()
        self.assertTrue(capture.done.is_set())
        self.assertTrue(capture.cancel.is_set())
        self.stt.transcribe.assert_not_called()

    def test_explicit_shutdown_cancels_active_chat_stream(self):
        started, cancelled = Event(), Event()

        def stream_chat(prompt, *, on_fragment, cancel):
            started.set()
            if cancel.wait(3):
                cancelled.set()
            return '{"reply":"Respuesta","emotion":"neutral"}'

        self.chat.stream_chat = stream_chat
        responses = []
        worker = Thread(target=lambda: responses.append(self.request(
            "POST", "/api/chat/stream", {"text": "Hola"}, headers={"Origin": self.server.url},
        )), daemon=True)
        worker.start()
        try:
            self.assertTrue(started.wait(2))
            status, _, _ = self.request(
                "POST", "/api/shutdown", {"instance_id": self.server.instance.instance_id},
                headers={"Origin": self.server.url},
            )
            self.assertEqual(200, status)
            self.worker.join(2)
            self.assertFalse(self.worker.is_alive())
            self.server.server_close()
            self.assertTrue(cancelled.wait(1))
        finally:
            worker.join(4)
        self.assertFalse(worker.is_alive())
        self.assertEqual(200, responses[0][0])

    def test_offline_html_and_javascript_syntax(self):
        status, headers, html = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
        self.assertIn(b'<canvas width="240" height="240"', html)
        self.assertIn(b"Micr", html)
        for control in (
            b"chat-workspace", b"workspace-form", b"workspace-reindex", b"chat-provider",
            b"code-context", b"code-files", b"code-git", b"code-attachments", b"repo-form",
            b"code-test-runner", b"code-test-run", b"code-test-send", b"code-test-output",
            b"code-patch-review", b"code-patch-undo", b"code-patch-tests",
            b"troko-view", b"troko-configure", b"troko-today", b"troko-add-habit",
            b"troko-add-reminder", b"tool-brief", b"tool-rescue", b"tool-organize",
            b"brief-scope", b"brief-smart", b"rescue-blocker", b"rescue-minutes", b"rescue-smart",
            b"organize-source", b"organize-target", b"organize-profile", b"organize-clean",
            b"organize-smart", b"organize-audit", b"organize-preview", b"tool-result",
        ):
            self.assertIn(b'id="' + control + b'"', html)
        self.assertIn(b"previewOnly = companion.hidden || renderTroko();", self.request("GET", "/assets/canvas.js")[2])
        self.assertIn(b"qwen2.5-coder:7b", html)
        self.assertNotRegex(html, rb"https?://|<script>|<style>|innerHTML")
        self.assertIn("script-src 'self'", headers["Content-Security-Policy"])
        self.assertIn("style-src 'self'", headers["Content-Security-Policy"])
        self.assertNotIn("'unsafe-inline'", headers["Content-Security-Policy"])
        self.assertEqual(re.findall(rb'<script defer src="([^"]+)">', html),
                         [b"/assets/canvas.js", b"/assets/app.js"])
        self.assertEqual(re.findall(rb'<link rel="stylesheet" href="([^"]+)">', html),
                         [b"/assets/face.css", b"/assets/design-system.css"])

    def test_avatar_profile_shared_with_simulator_and_secure_import(self):
        from ai_workspace.face_simulator import FaceSimulatorServer

        status, _, raw = self.request("GET", "/api/style/profile/export")
        self.assertEqual(200, status)
        profile = json.loads(raw)
        profile["active_style"]["show_fps"] = True
        profile["active_style"]["eye_spacing"] = 1.2
        profile["pack_overrides"]["not_installed"] = {"glow": 0.3}
        endpoint = "/api/style/profile/import"
        origin = {"Origin": self.server.url}
        self.assertEqual(400, self.request("POST", endpoint, profile)[0])
        self.assertEqual(400, self.request("POST", endpoint, profile, headers={"Origin": "null"})[0])
        status, _, raw = self.request("POST", endpoint, profile, headers=origin)
        self.assertEqual(200, status)
        result = json.loads(raw)
        self.assertEqual(["not_installed"], result["warnings"])
        self.assertNotIn(str(self.root), raw.decode())
        with FaceSimulatorServer(self.server.config) as simulator:
            self.assertTrue(simulator.style.show_fps)
            self.assertEqual(1.2, simulator.style.eye_spacing)
        invalid = profile | {"pack_overrides": {"bad/path": {}}}
        self.assertEqual(400, self.request("POST", endpoint, invalid, headers=origin)[0])
        self.assertEqual(profile, json.loads(self.request("GET", "/api/style/profile/export")[2]))

    def test_companion_and_preview_shared_routes(self):
        status, headers, html = self.request("GET", "/companion")
        self.assertEqual(200, status)
        self.assertEqual("no-store", headers["Cache-Control"])
        self.assertEqual("nosniff", headers["X-Content-Type-Options"])
        self.assertIn("script-src 'self'", headers["Content-Security-Policy"])
        self.assertNotIn(b"innerHTML", html)
        script = self.request("GET", "/assets/companion.js")[2]
        self.assertIn(b"dockPollExpression", script)
        self.assertIn(b"dockPollStyle", script)
        self.assertNotIn(b"innerHTML", script)
        state = self.api("GET", "/api/style")
        profile = self.api("GET", "/api/style/profile/export")
        profile["active_style"]["glow"] = 0.9
        profile["named_profiles"]["missing"] = {"Test": {"glow": 0.4}}
        route = "/api/style/profile/preview"
        origin = {"Origin": self.server.url}
        self.assertEqual(400, self.request("POST", route, profile)[0])
        status, _, data = self.request("POST", route, profile, headers=origin)
        self.assertEqual(200, status)
        self.assertEqual(["missing"], json.loads(data)["missing_packs"])
        self.assertEqual(state["style"], self.api("GET", "/api/style")["style"])
        self.assertFalse(self.server.store.path.exists())
        self.assertEqual(200, self.request("POST", "/api/style/profile/save",
            {"pack_id": "__procedural__", "name": "Prueba"}, headers=origin)[0])
        self.assertEqual(["Prueba"], self.api("GET", "/api/style")["named_profiles"])

    @unittest.skipUnless(shutil.which("node"), "Node.js unavailable")
    def test_style_history_harness(self):
        script = self.request("GET", "/assets/canvas.js")[2].decode("utf-8")
        history = script[script.index("class StyleHistory"):script.index("let committedStyle")]
        snapshot = script[script.index("function styleSnapshot"):script.index("async function styleRequest")]
        harness = history + snapshot + """
const assert = require("node:assert/strict");
for (let i=0; i<40; i++) styleHistory.record({glow:i});
assert.equal(styleHistory.entries.length, 30);
assert.equal(styleHistory.index, 29);
styleHistory.record({glow:39});
assert.equal(styleHistory.entries.length, 30);
assert.equal(styleHistory.peek(-1).glow, 38);
styleHistory.accept(-1);
assert.equal(styleHistory.peek(1).glow, 39);
styleHistory.accept(1);
styleHistory.accept(-1);
styleHistory.record({glow:42});
assert.equal(styleHistory.peek(1), undefined);
assert.equal(styleHistory.entries.at(-1).glow, 42);
const pose = new StyleHistory();
const style = {render_mode: "pack", pack_id: "robot"};
pose.record(styleSnapshot({style}));
pose.record(styleSnapshot({style, layer_overrides: {"left-eye": {pivot: [.2, .6]}}}));
assert.deepEqual(pose.peek(-1).layer_overrides, {});
pose.accept(-1);
assert.deepEqual(pose.peek(1).layer_overrides, {"left-eye": {pivot: [.2, .6]}});
"""
        result = subprocess.run(["node", "-"], input=harness.encode(), capture_output=True, timeout=10)
        self.assertEqual(0, result.returncode, result.stderr)
        dock = self.root / "companion.js"
        dock.write_bytes(self.request("GET", "/assets/companion.js")[2])
        result = subprocess.run(["node", "--check", str(dock)], capture_output=True, timeout=10)
        self.assertEqual(0, result.returncode, result.stderr)

    def test_strict_asset_allowlist_and_security_headers(self):
        for name, content_type in (
            ("app.js", "text/javascript; charset=utf-8"),
            ("canvas.js", "text/javascript; charset=utf-8"),
            ("face.css", "text/css; charset=utf-8"),
            ("design-system.css", "text/css; charset=utf-8"),
        ):
            with self.subTest(name=name):
                status, headers, body = self.request("GET", "/assets/" + name)
                self.assertEqual(status, 200)
                self.assertEqual(headers["Content-Type"], content_type)
                self.assertEqual(headers["Cache-Control"], "no-store")
                self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
                self.assertEqual(int(headers["Content-Length"]), len(body))
                self.assertTrue(body.decode("utf-8").strip())
                self.assertNotRegex(body, rb"(?i)\b(?:innerHTML|outerHTML|insertAdjacentHTML)\b|https?://|@import")
        for path in (
            "/assets/", "/assets/index.html", "/assets/face-screen.html",
            "/assets/../app.js", "/assets/../web_chat_ui.py",
            "/assets/%2e%2e/app.js", "/assets/%61pp.js", "/assets/app.js?x=1",
            "/assets/sub/../app.js", "/assets/APP.js", "/assets/app.js/extra",
            "/assets/..%5cweb_chat_ui.py", "/assets/unknown.js",
        ):
            with self.subTest(path=path):
                status, _, body = self.request("GET", path)
                self.assertIn(status, (400, 404))
                self.assertEqual(json.loads(body), {"error": "invalid request"})
        self.assertEqual(self.request("GET", "/assets/app.js", headers={"Host": "invalid"})[0], 400)

    @unittest.skipUnless(shutil.which("node"), "Node.js unavailable")
    def test_javascript_assets_and_rendered_canvas_syntax(self):
        from ai_workspace.face_simulator import render_face_page

        asset_dir = Path(__file__).resolve().parents[1] / "src/ai_workspace/web_assets"
        paths = sorted(asset_dir.glob("*.js"))
        self.assertTrue(paths)
        for asset in paths:
            rendered = self.root / asset.name
            rendered.write_bytes(self.request("GET", "/assets/" + asset.name)[2])
            for path in (asset, rendered):
                with self.subTest(path=path):
                    checked = subprocess.run(["node", "--check", str(path)], capture_output=True, timeout=10)
                    self.assertEqual(checked.returncode, 0, checked.stderr)
        script, = re.findall(rb"<script>(.*?)</script>", render_face_page(), flags=re.S)
        standalone = self.root / "standalone.js"
        standalone.write_bytes(script)
        checked = subprocess.run(["node", "--check", str(standalone)], capture_output=True, timeout=10)
        self.assertEqual(checked.returncode, 0, checked.stderr)

    @unittest.skipUnless(shutil.which("node"), "Node.js unavailable")
    def test_action_reaction_is_visual_only_and_yields_to_live_events(self):
        html = self.request("GET", "/assets/app.js")[2].decode("utf-8")
        self.assertIn('reactToAction(choice === "confirm" ? "confirmed" : "cancelled")', html)
        self.assertIn('reactToAction("error")', html)
        script = html.split("function displayExpression(expression)", 1)[1].split(
            "function animateExpressions()", 1
        )[0]
        harness = """
const assert = require("node:assert/strict");
const initial = {emotion: "neutral", operational_state: "idle", intensity: .5,
  transition_ms: 250, speaking: false, schema_version: "1.0", fallback_applied: false};
const reducedMotion = {matches: false};
let latestExpression = initial, actionReactionTimer = null, displayed, nextTimer, delay;
const nodes = {};
const $ = name => nodes[name] ||= {};
const apply = expression => { displayed = expression; };
const setTimeout = (callback, ms) => { nextTimer = callback; delay = ms; return 1; };
const clearTimeout = () => { nextTimer = null; };
function displayExpression(expression)""" + script + """
reactToAction("confirmed");
assert.equal(displayed.emotion, "happy"); assert.equal(delay, 1300);
showExpression(initial); assert.equal(displayed.emotion, "happy");
nextTimer(); assert.deepEqual(displayed, initial);
reactToAction("cancelled"); assert.equal(displayed.emotion, "empathetic");
reactToAction("error"); assert.equal(displayed.emotion, "concerned");
const work = {...initial, operational_state: "thinking", emotion: "thinking"};
showExpression(work); assert.deepEqual(displayed, work);
assert.equal(actionReactionTimer, null); assert.equal(nextTimer, null);
reducedMotion.matches = true;
reactToAction("confirmed"); assert.equal(delay, 450);
nextTimer(); assert.deepEqual(displayed, work);
"""
        checked = subprocess.run(
            ["node", "-"], input=harness.encode("utf-8"), capture_output=True, timeout=10,
        )
        self.assertEqual(checked.returncode, 0, checked.stderr.decode("utf-8"))

    def test_workspace_modules_theme_and_control_placement(self):
        class LayoutParser(HTMLParser):
            def __init__(self):
                super().__init__()
                self.stack = []
                self.nodes = {}
                self.navigation = []

            def handle_starttag(self, tag, attrs):
                attrs = dict(attrs)
                if "id" in attrs:
                    node_id = attrs["id"]
                    if node_id in self.nodes:
                        raise AssertionError("Duplicate element ID: " + node_id)
                    self.nodes[node_id] = (tag, attrs, tuple(item[1] for item in self.stack))
                if "data-module" in attrs:
                    self.navigation.append(attrs)
                if tag not in {"area", "base", "br", "col", "embed", "hr", "img", "input",
                               "link", "meta", "param", "source", "track", "wbr"}:
                    self.stack.append((tag, attrs.get("id")))

            def handle_startendtag(self, tag, attrs):
                self.handle_starttag(tag, attrs)
                self.handle_endtag(tag)

            def handle_endtag(self, tag):
                for index in range(len(self.stack) - 1, -1, -1):
                    if self.stack[index][0] == tag:
                        del self.stack[index:]
                        break

        status, _, html = self.request("GET", "/")
        self.assertEqual(status, 200)
        parser = LayoutParser()
        parser.feed(html.decode("utf-8"))
        ids = parser.nodes
        modules = ("conversation", "projects", "focus", "organizer", "memory", "appearance", "settings")
        self.assertEqual([item["data-module"] for item in parser.navigation], list(modules))
        self.assertEqual([item["data-module"] for item in parser.navigation
                          if item.get("aria-current") == "page"], ["conversation"])
        for item in parser.navigation:
            module = item["data-module"]
            self.assertEqual(item["aria-controls"], "module-" + module)
            _, attrs, ancestors = ids["module-" + module]
            self.assertIn("workspace-main", ancestors)
            self.assertEqual("inert" in attrs, module != "conversation")
        for zone in ("workspace-sidebar", "workspace-main", "workspace-companion"):
            self.assertIn(zone, ids)
        groups = {
            "module-conversation": ("messages", "composer", "mic", "send", "code-context", "code-git",
                                    "code-test-run", "code-test-send", "code-context-toggle", "code-tabs", "code-test-chip"),
            "module-projects": ("chat-workspace", "workspace-form", "repo-form", "workspace-reindex"),
            "module-focus": ("brief-form", "rescue-form", "tool-result"),
            "module-organizer": ("organize-form", "organize-result"),
            "module-memory": ("profile-status", "notes", "memory-form"),
            "module-appearance": ("appearance-controls",),
            "module-settings": ("chat-provider", "chat-model", "chat-skill", "chat-voice", "theme-select"),
            "workspace-companion": ("live-state", "live-emotion", "zoom", "troko-view"),
            "workspace-sidebar": ("module-nav", "sidebar-workspace", "sidebar-provider",
                                  "sidebar-model", "sidebar-privacy"),
        }
        for zone, controls in groups.items():
            for control in controls:
                with self.subTest(zone=zone, control=control):
                    self.assertIn(zone, ids[control][2])
        self.assertNotIn("customize-face", ids)
        for tab in ("files", "tests", "patches"):
            self.assertEqual(ids["code-tab-" + tab][1]["aria-controls"], "code-panel-" + tab)
            self.assertEqual(ids["code-panel-" + tab][1]["role"], "tabpanel")
        js = self.request("GET", "/assets/app.js")[2]
        css = self.request("GET", "/assets/design-system.css")[2]
        self.assertIn(b'$("appearance-controls").append($("style-title").closest("section"))', js)
        face_css = self.request("GET", "/assets/face.css")[2]
        canvas_js = self.request("GET", "/assets/canvas.js")[2]
        for removed in (b"studio-preview", b"studio-emotion", b"studio-intensity",
                        b"studio-speaking", b"studio-live", b"previewStudio",
                        b"endStudioPreview", "Probar expresión".encode(),
                        b"Volver al estado real"):
            for content in (html, css, face_css, js, canvas_js):
                self.assertNotIn(removed, content)
        for control in ("reset-pack-style", "refresh-style", "pack-gallery", "pack_tint_enabled"):
            self.assertIn(control, ids)
            self.assertIn("workspace-companion", ids[control][2])
        self.assertIn(b"Restaurar valores del pack", html)
        self.assertIn(b"Actualizar packs", html)
        self.assertRegex(html, rb'<div class="actions"><button id="reset-pack-style"[^>]*>[^<]+</button>\s*<button id="refresh-style"')
        self.assertIn(b'class="wide pack-tint-toggle"', html)
        self.assertRegex(face_css, rb"\.style-grid label\.pack-tint-toggle\s*\{\s*justify-content:\s*flex-start;")
        for control in ("presets", "shape", "left_color", "eyewear", "headwear", "pack_id",
                        "performance_profile", "profile-note"):
            self.assertIn(control, ids)
        for theme, label in (
            (b"midnight", b"Midnight"), (b"cyber", b"Cyber"),
            (b"graphite", b"Graphite"), (b"studio-light", b"Studio Light"),
        ):
            self.assertIn(b'<option value="' + theme + b'">' + label + b'</option>', html)
            self.assertIn(b'[data-theme="' + theme + b'"]', css)
        for control in ("nav-toggle", "companion-toggle", "workspace-mode", "command-open",
                        "command-palette", "command-search", "command-results", "command-close"):
            self.assertIn(control, ids)
        self.assertEqual(ids["nav-toggle"][1]["aria-controls"], "workspace-sidebar")
        self.assertEqual(ids["companion-toggle"][1]["aria-controls"], "workspace-companion")
        self.assertEqual(ids["command-palette"][0], "dialog")
        self.assertEqual(ids["command-open"][1]["aria-keyshortcuts"], "Control+K")
        for mode in (b"conversation", b"development", b"productivity"):
            self.assertIn(b'<option value="' + mode + b'">', html)
        self.assertIn(b"prefers-reduced-motion: reduce", css)
        self.assertIn(b"opacity 160ms", css)
        self.assertIn(b'localStorage.getItem(key)', js)
        self.assertIn(b'localStorage.setItem(key, value)', js)
        self.assertIn(b'dark: "midnight", minimal: "studio-light", cyberpunk: "cyber"', js)
        self.assertNotRegex(html + js + css, rb"(?i)<iframe\b|\b(?:innerHTML|outerHTML|insertAdjacentHTML)\b")
        self.assertNotRegex(css, rb"(?i)@import|url\s*\(\s*['\"]?https?:")

    def test_theme_tokens_meet_wcag_aa_contrast(self):
        css = self.request("GET", "/assets/design-system.css")[2].decode("utf-8")

        def luminance(color):
            channels = [int(color[i:i + 2], 16) / 255 for i in (1, 3, 5)]
            linear = [c / 12.92 if c <= .04045 else ((c + .055) / 1.055) ** 2.4
                      for c in channels]
            return sum(c * w for c, w in zip(linear, (.2126, .7152, .0722)))

        def contrast(a, b):
            low, high = sorted((luminance(a), luminance(b)))
            return (high + .05) / (low + .05)

        for theme in ("midnight", "cyber", "graphite", "studio-light"):
            block = re.search(r'\[data-theme="' + theme + r'"\]\s*\{([^}]+)\}', css)[1]
            colors = dict(re.findall(r"--([a-z-]+): (#[0-9a-fA-F]{6});", block))
            for surface in ("bg", "surface", "raised", "field", "selected", "user"):
                for foreground in ("text", "muted", "accent", "warning", "success", "danger"):
                    with self.subTest(theme=theme, surface=surface, foreground=foreground):
                        self.assertGreaterEqual(contrast(colors[foreground], colors[surface]), 4.5)
                for foreground in ("edge", "focus"):
                    with self.subTest(theme=theme, surface=surface, foreground=foreground):
                        self.assertGreaterEqual(contrast(colors[foreground], colors[surface]), 3)
            self.assertGreaterEqual(contrast(colors["accent"], colors["on-accent"]), 4.5)

    @unittest.skipUnless(shutil.which("node"), "Node.js unavailable")
    def test_adaptive_controls_with_local_dom_harness(self):
        js = self.request("GET", "/assets/app.js")[2].decode("utf-8")
        fragment = js.split("const navButtons =", 1)[1].split("const toolPanels", 1)[0]
        harness = """
const assert = require("node:assert/strict");
const nodes = new Map(), saved = new Map(), listeners = {}, views = [];
function mock(id) {
  return {id, dataset: {}, attributes: {}, hidden: false, inert: false, value: "", open: false,
    children: [], options: [], scrollHeight: 100,
    classList: {toggle(name, value) { this[name] = value; }},
    setAttribute(name, value) { this.attributes[name] = value; },
    removeAttribute(name) { delete this.attributes[name]; },
    contains(node) { return this.children.includes(node); },
    focus() { document.activeElement = this; },
    querySelector() { return {textContent: id}; },
    replaceChildren(...children) { this.children = children; },
    querySelectorAll() { return this.children; },
    addEventListener(name, fn) { if (name === "close") this.onclose = fn; else this[name] = fn; },
    showModal() { this.open = true; }, close() { this.open = false; },
    click() { this.onclick?.(); }};
}
const $ = id => { if (!nodes.has(id)) nodes.set(id, mock(id)); return nodes.get(id); };
const navs = ["conversation", "focus", "projects", "memory"].map(id => {
  const button = mock(id); button.dataset.module = id; return button;
});
const document = {querySelectorAll: () => navs, activeElement: null,
  documentElement: mock("root"), createElement: tag => mock(tag),
  addEventListener(name, fn) { listeners[name] = fn; }};
const window = {matchMedia: () => ({matches: false, addEventListener() {}})};
const localStorage = {getItem: key => saved.get(key) ?? null, setItem: (key, value) => saved.set(key, value)};
let workspaceState = null;
const style = {show_fps: false};
const requestTrokoView = view => views.push(view);
const memoryAction = () => {};
$("workspace-mode").options = [{value: "development", textContent: "Desarrollo"}];
$("theme-select").options = [{value: "studio-light", textContent: "Studio Light"}];
saved.set("ia-personal.visual-theme", "minimal");
const navButtons =""" + fragment + """
assert.equal(document.documentElement.dataset.theme, "studio-light");
applyTheme("cyberpunk", true); assert.equal(saved.get(themeKey), "cyber");
applyTheme("__proto__"); assert.equal(document.documentElement.dataset.theme, "midnight");
$("nav-toggle").click(); assert.equal(sidebar.hidden, true); assert.equal(saved.get(navKey), "true");
$("companion-toggle").click(); assert.equal(companion.hidden, true);
selectWorkspaceMode("development");
assert.equal(companion.hidden, false); assert.equal($("code-context-toggle").hidden, false);
assert.equal($("code-context").hidden, true); assert.equal($("code-no-repo").hidden, false);
$("code-context-toggle").click();
assert.equal($("code-context").hidden, false);
assert.equal($("code-test-fields").hidden, true);
workspaceState = {repo_revision: "test"}; syncCodeWorkspaceDisplay();
assert.equal($("code-no-repo").hidden, true); assert.equal($("code-test-fields").hidden, false);
assert.equal($("code-panel-files").hidden, false); assert.equal($("code-panel-patches").hidden, true);
$("code-tab-patches").click();
assert.equal($("code-panel-files").hidden, true); assert.equal($("code-panel-patches").hidden, false);
selectWorkspaceMode("productivity");
assert.equal($("module-focus").inert, false); assert.equal(views.at(-1), "today");
assert.equal($("code-context").hidden, true);
selectWorkspaceMode("conversation"); assert.equal(views.at(-1), "face");
const key = {ctrlKey: true, key: "k", preventDefault() { this.prevented = true; }};
listeners.keydown(key); assert.equal(key.prevented, true); assert.equal(palette.open, true);
commandSearch.value = "desarrollo"; commandSearch.oninput();
assert.equal(commandResults.children.length, 1);
palette.keydown({key: "ArrowDown", preventDefault() {}});
assert.equal(document.activeElement, commandResults.children[0]);
document.activeElement.click(); assert.equal(palette.open, false);
assert.equal(currentMode, "development");
openPalette(); commandSearch.value = "Studio"; commandSearch.oninput();
palette.keydown({key: "Enter", preventDefault() {}});
assert.equal(document.documentElement.dataset.theme, "studio-light");
openPalette(); commandSearch.value = "no match"; commandSearch.oninput();
palette.keydown({key: "Escape", preventDefault() {}});
assert.equal(palette.open, false);
"""
        checked = subprocess.run(["node", "-"], input=harness.encode("utf-8"),
                                 capture_output=True, timeout=10)
        self.assertEqual(checked.returncode, 0, checked.stderr.decode("utf-8"))

    def test_stream_injected_plain_and_structured_replies(self):
        for fragments, expected, emotion in (
            (["Hola ", "desde ", "el asistente."], "Hola desde el asistente.", "neutral"),
            (['{"emotion":"happy","rep', 'ly":"Hola ', 'desde ', 'el asistente."}'],
             "Hola desde el asistente.", "happy"),
            (['{"emotion":"neutral","reply":"Conviene ', 'mantener ', 'la productividad"]'],
             "Conviene mantener la productividad", "neutral"),
            (['{"reply":"Hola ', 'mundo \\u00', 'e9 ", "emotion":"happy"}'],
             "Hola mundo é", "happy"),
        ):
            with self.subTest(fragments=fragments):
                def stream(prompt, *, on_fragment, cancel):
                    for fragment in fragments:
                        self.assertFalse(cancel.is_set())
                        on_fragment(fragment)
                    return "".join(fragments)

                self.chat.stream_chat = stream
                events = self.chat_stream({"text": "prueba"})
                deltas = [event["text"] for event in events if event["type"] == "delta"]
                self.assertGreaterEqual(len(deltas), 2)
                self.assertEqual("".join(deltas).strip(), expected)
                self.assertEqual(events[0], {"type": "activity", "phase": "reading_context"})
                self.assertEqual(events[1], {"type": "activity", "phase": "thinking"})
                self.assertEqual(events[2], {"type": "activity", "phase": "streaming"})
                self.assertEqual(events[-2], {"type": "activity", "phase": "done"})
                self.assertEqual(events[-1]["type"], "final")
                self.assertEqual(events[-1]["reply"], expected)
                self.assertEqual(events[-1]["emotion"], emotion)
                self.assertEqual(events[-1]["expression"]["operational_state"], "idle")

    def test_stream_action_does_not_call_model_and_requires_origin(self):
        self.chat.chat = Mock(side_effect=AssertionError("must not call LLM"))
        self.chat.stream_chat = Mock(side_effect=AssertionError("must not stream LLM"))
        for headers in ({}, {"Origin": "https://foreign.example"}):
            status, _, _ = self.request(
                "POST", "/api/chat/stream", {"text": "pomodoro 35"}, headers=headers,
            )
            self.assertEqual(status, 400)
        self.chat_stream({"text": ""}, status=400)
        self.chat_stream({"text": "consulta", "route": {
            "workspace": "stale", "provider": "local_llm",
        }}, status=409)
        events = self.chat_stream({"text": "pomodoro 35"})
        self.assertEqual(events[-1]["type"], "final")
        self.assertIn("pending_action", events[-1])
        self.assertEqual(self.api("GET", "/api/troko")["pomodoro"]["state"], "idle")
        self.chat.chat.assert_not_called()
        self.chat.stream_chat.assert_not_called()

    def test_stream_fallback_and_redacted_preview(self):
        self.chat.chat = Mock(return_value='{"emotion":"happy","reply":"Respuesta completa"}')
        events = self.chat_stream({"text": "consulta"})
        self.assertEqual([event["type"] for event in events],
                         ["activity", "activity", "activity", "delta", "activity", "final"])
        self.assertEqual(events[-1]["reply"], "Respuesta completa")

        def fragmented(prompt, *, on_fragment, cancel):
            chunks = ["Hola ", "contacto ", "private@", "example.test ", "fin"]
            for chunk in chunks:
                on_fragment(chunk)
            return "".join(chunks)

        self.chat.stream_chat = fragmented
        events = self.chat_stream({"text": "consulta"})
        self.assertNotIn("private@", json.dumps(events))
        self.assertIn("[REDACTED]", events[-1]["reply"])

    def test_stream_voice_phase_and_remote_policy(self):
        bridge = self.server.session.bridge
        bridge.set_voice_mode("piper")
        audio = _pcm_wav()
        with patch.object(bridge, "_synthesize_voice", return_value=audio) as synth, \
                patch.object(bridge, "audio_player") as player:
            events = self.chat_stream({"text": "consulta"})
            wav_url = "/api/lip-sync/wav?playback_id=" + events[-1]["playback"]["playback_id"]
            self.assertEqual(self.request("GET", wav_url)[2], audio)
        phases = [event["phase"] for event in events if event["type"] == "activity"]
        self.assertEqual(phases, ["reading_context", "thinking", "streaming", "synthesizing_voice", "done"])
        self.assertFalse(events[-1]["voice_played"])
        self.assertIsNone(events[-1]["voice_warning"])
        synth.assert_called_once()
        player.assert_not_called()
        bridge.set_voice_mode("off")
        self.api("POST", "/api/workspaces", {
            "name": "private-stream", "tone": "work", "privacy_level": "private-context",
            "allow_remote": True,
        })
        self.api("POST", "/api/workspaces/select", {"name": "private-stream"})
        self.chat_stream({"text": "consulta", "route": {
            "workspace": "private-stream", "provider": "chatgpt",
        }}, status=409)
        for executor in self.executors.values():
            executor.assert_not_called()

    def test_stream_disconnect_during_synthesis_discards_browser_voice(self):
        session = self.server.session
        bridge = session.bridge
        bridge.set_voice_mode("piper")
        entered, release = Event(), Event()

        def synthesize(*_):
            entered.set()
            self.assertTrue(release.wait(3))
            return _pcm_wav()

        with patch.object(bridge, "_synthesize_voice", side_effect=synthesize), \
                patch.object(bridge, "audio_player") as player:
            connection = HTTPConnection("127.0.0.1", self.server.server_port, timeout=3)
            try:
                connection.request("POST", "/api/chat/stream", json.dumps({"text": "consulta"}),
                                   {"Content-Type": "application/json", "Origin": self.server.url})
                with connection.getresponse() as response:
                    self.assertEqual(response.status, 200)
                    self.assertTrue(entered.wait(2))
                    cancel, released = session._active_stream
                self.assertTrue(cancel.wait(2))
            finally:
                connection.close()
                release.set()
            self.assertTrue(released.wait(2))
            self.assertIsNone(bridge._browser_voice)
            self.assertIsNone(bridge.mouth_tracks.snapshot()["track"])
        player.assert_not_called()

    @unittest.skipUnless(shutil.which("node"), "Node.js unavailable")
    def test_browser_voice_finishes_after_lip_sync_retires_and_releases_on_cancel(self):
        app = self.request("GET", "/assets/app.js")[2].decode("utf-8")
        voice = app[app.index("const voicePlaybackEndpoint"):app.index("const activityLabels")]
        harness = """
const assert = require("node:assert/strict");
const lipSyncEndpoint = "/api/lip-sync", id = "a".repeat(32);
let voiceContext = null, browserVoice = null, chatStreamController = null;
const status = {}, scheduled = new Map(), events = [];
let sequence = 0, retireLipTrack;
const setTimeout = (callback, delay) => { scheduled.set(++sequence, callback); return sequence; };
const clearTimeout = key => scheduled.delete(key);
const syncControls = () => {};
const $ = name => name === "chat-voice" ? {value: "piper"} : status;
const source = {
  connect(destination) { assert.equal(destination, context.destination); },
  start(time, ...options) {
    assert.deepEqual(options, []);
    events.push(["source", time]);
  },
  stop() { events.push(["stop"]); },
  disconnect() { events.push(["disconnect"]); }
};
const buffer = new ArrayBuffer(64);
const context = {
  state: "suspended", currentTime: 12, destination: {},
  async resume() { this.state = "running"; },
  async decodeAudioData(bytes) { assert.equal(bytes, buffer); return {duration: 1}; },
  createBufferSource() { return source; }
};
const window = {AudioContext: function() { return context; }, addEventListener() {}};
const startAudioLipSync = (track, clock, time, onRetired) => {
  assert.equal(track.playback_id, id);
  assert.equal(clock, context);
  retireLipTrack = onRetired;
  events.push(["canvas", time]);
};
const stopAudioLipSync = playbackId => events.push(["rest", playbackId]);
const confirmAudioLipSync = playbackId => events.push(["confirmed", playbackId]);
const api = async (path, data) => events.push(["started", path, data]);
const fetch = async (path, options) => {
  if (options.method === "POST") {
    assert.equal(options.keepalive, true);
    events.push(["released", path, JSON.parse(options.body).playback_id]);
    return {};
  }
  assert.equal(path, "/api/lip-sync/wav?playback_id=" + id);
  assert.equal(options.mode, "same-origin");
  return {ok: true, headers: new Headers({"Content-Type": "audio/wav"}), arrayBuffer: async () => buffer};
};
""" + voice + """
(async () => {
  const audio = prepareBrowserAudio();
  assert.equal(audio, context);
  assert.equal(audio.state, "running");
  await playBrowserVoice({playback_id: id}, audio);
  assert.deepEqual(events, [["canvas", 12.03], ["source", 12.03]]);
  context.currentTime = 12.047;
  const [key, announce] = scheduled.entries().next().value;
  scheduled.delete(key);
  await announce();
  const [, path, data] = events[2];
  assert.equal(path, "/api/lip-sync/playback");
  assert.equal(data.playback_id, id);
  assert(Math.abs(data.elapsed_ms - 17) < 1e-5);
  assert.deepEqual(events[3], ["confirmed", id]);

  // The avatar track can retire while there are still samples in the source.
  context.currentTime = 12.83;
  retireLipTrack();
  assert.deepEqual(events.slice(4), [["rest", id]]);
  assert.equal(browserVoice.source, source);
  context.currentTime = 13.03;
  source.onended();
  assert.deepEqual(events.slice(5), [["disconnect"], ["rest", id], ["released", path, id]]);
  assert.equal(browserVoice, null);
  assert.equal(scheduled.size, 0);

  events.length = 0;
  await playBrowserVoice({playback_id: id}, context);
  stopBrowserVoice();
  assert.deepEqual(events.slice(2), [["stop"], ["disconnect"], ["rest", id], ["released", path, id]]);
  assert.equal(source.onended, null);
  assert.equal(browserVoice, null);
  assert.equal(scheduled.size, 0);

  context.state = "suspended";
  events.length = 0;
  await playBrowserVoice({playback_id: id}, context);
  assert.deepEqual(events, [["rest", id], ["released", path, id]]);
  assert.match(status.textContent, /No se pudo reproducir/);
  assert.equal(browserVoice, null);
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
        result = subprocess.run(["node", "-"], input=harness.encode("utf-8"),
                                capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8"))

    @unittest.skipUnless(shutil.which("node"), "Node.js unavailable")
    def test_stream_reader_never_replays_an_interrupted_turn(self):
        app = self.request("GET", "/assets/app.js")[2].decode("utf-8")
        fragment = app.split("const activityLabels =", 1)[1].split('$("chat-stop").onclick', 1)[0]
        harness = """
const assert = require("node:assert/strict");
let requests = [], acknowledged = [];
const api = async (path, payload, signal) => { requests.push(path); return {reply: "legacy"}; };
const encoded = new TextEncoder();
let status = 200, chunks = [];
global.fetch = async path => {
  requests.push(path);
  return {status, ok: status === 200, headers: new Headers({"Content-Type": "application/x-ndjson"}),
    body: new ReadableStream({start(c) { chunks.forEach(x => c.enqueue(encoded.encode(x))); c.close(); }})};
};
""" + "const activityLabels =" + fragment + """
(async () => {
  const signal = new AbortController().signal;
  const accept = event => acknowledged.push(event);
  chunks = ['{"type":"delta","text":"<img', ' src=x>"}\\n'];
  await assert.rejects(streamChat({}, signal, accept), /interrumpió/);
  assert.deepEqual(requests, ["/api/chat/stream"]);
  assert.equal(acknowledged[0].text, "<img src=x>");
  requests = []; status = 404;
  assert.equal((await streamChat({}, signal, accept)).reply, "legacy");
  assert.deepEqual(requests, ["/api/chat/stream", "/api/chat"]);
  status = 200; requests = [];
  chunks = ['{"type":"activity","phase":"thinking"}\\n', '{"type":"final","reply":"OK"}\\n'];
  assert.equal((await streamChat({}, signal, accept)).reply, "OK");
  assert.deepEqual(requests, ["/api/chat/stream"]);
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
        result = subprocess.run(["node", "-"], input=harness.encode("utf-8"),
                                capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8"))

    @unittest.skipUnless(shutil.which("node"), "Node.js unavailable")
    def test_immediate_stream_http_rejection_removes_both_bubbles_and_keeps_draft(self):
        app = self.request("GET", "/assets/app.js")[2].decode("utf-8")
        fragment = app.split("const activityLabels =", 1)[1].split('$("prompt").oninput', 1)[0]
        harness = """
const assert = require("node:assert/strict");
const nodes = new Map(), bubbles = [];
let chatBusy = false, micActive = false, chatStreamController = null, testDraft = false;
let calls = 0;
function element(tag, text = "") {
  return {textContent: text, classList: {add() {}, remove() {}},
    setAttribute() {}, append() {}, remove() { bubbles.splice(bubbles.indexOf(this), 1); }};
}
const $ = id => {
  if (!nodes.has(id)) nodes.set(id, element(id));
  return nodes.get(id);
};
$("messages").append = node => bubbles.push(node);
$("prompt").value = "conservar borrador";
const message = () => { const node = element("article"); bubbles.push(node); return node; };
const activeRoute = () => ({}), codeSelection = () => null;
const nearMessagesEnd = () => true, scrollMessages = () => {}, syncControls = () => {};
const prepareBrowserAudio = () => null, stopBrowserVoice = () => {};
const chatAction = async action => {
  try { await action(); } catch(error) { $("chat-status").textContent = error.message; }
};
global.fetch = async () => {
  calls++;
  return {status: 409, ok: false, json: async () => ({error: "Ya hay una operación en curso."})};
};
""" + "const activityLabels =" + fragment + """
(async () => {
  for (let i = 0; i < 2; i++) {
    await $("composer").onsubmit({preventDefault() {}});
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(bubbles.length, 0);
    assert.equal($("prompt").value, "conservar borrador");
    assert.equal($("chat-status").textContent, "Ya hay una operación en curso.");
  }
  assert.equal(calls, 2);
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
        result = subprocess.run(["node", "-"], input=harness.encode("utf-8"),
                                capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8"))

    def test_chat_actions_confirm_cancel_and_replay_without_llm(self):
        self.chat.chat = Mock(side_effect=AssertionError("must not call LLM"))
        proposal = self.api("POST", "/api/chat", {"text": "pomodoro 35"})["pending_action"]
        self.assertEqual(self.api("GET", "/api/troko")["pomodoro"]["state"], "idle")
        action_id = proposal["action_id"]
        status, _, _ = self.request("POST", "/api/actions/confirm", {"action_id": action_id},
                                    headers={"Origin": "https://foreign.example"})
        self.assertEqual(status, 400)
        result = self.api("POST", "/api/actions/confirm", {"action_id": action_id})
        self.assertEqual(result["troko"]["view"], "pomodoro")
        self.assertEqual(result["troko"]["pomodoro"]["work_minutes"], 35)
        self.api("POST", "/api/actions/confirm", {"action_id": action_id}, status=400)
        proposal = self.api("POST", "/api/chat", {"text": "agrega hábito: tomar agua"})["pending_action"]
        action_id = proposal["action_id"]
        self.api("POST", "/api/actions/cancel", {"action_id": action_id})
        self.api("POST", "/api/actions/confirm", {"action_id": action_id}, status=400)
        self.assertEqual(self.api("GET", "/api/troko")["habits"], [])
        self.api("POST", "/api/actions/confirm", {"action_id": "invalid"}, status=400)
        self.chat.chat.assert_not_called()

    def test_chat_action_workspace_change_invalidates_pending_task(self):
        self.api("POST", "/api/chat", {"text": "anota tarea: revisar"}, status=400)
        self._tool_workspace("first")
        self._tool_workspace("second")
        self.api("POST", "/api/workspaces/select", {"name": "first"})
        proposal = self.api("POST", "/api/chat", {"text": "anota tarea: revisar"})["pending_action"]
        self.api("POST", "/api/workspaces/select", {"name": "second"})
        self.api("POST", "/api/actions/confirm", {"action_id": proposal["action_id"]}, status=400)
        proposal = self.api("POST", "/api/chat", {"text": "anota tarea: revisar"})["pending_action"]
        result = self.api("POST", "/api/actions/confirm", {"action_id": proposal["action_id"]})
        self.assertEqual(result["troko"]["view"], "today")
        self.assertEqual(result["troko"]["today"]["items"][0]["title"], "revisar")
        self.assertNotIn("revisar", (self.manager.root / "first" / "TASKS.md").read_text(encoding="utf-8"))
        self.assertIn("revisar", (self.manager.root / "second" / "TASKS.md").read_text(encoding="utf-8"))

    def _tool_workspace(self, name, *tasks):
        self.api("POST", "/api/workspaces", {
            "name": name, "tone": "work", "privacy_level": "local-only", "allow_remote": False,
        })
        (self.manager.root / name / "TASKS.md").write_text(
            "".join(f"- [ ] {task}\n" for task in tasks), encoding="utf-8",
        )
        self.api("POST", "/api/workspaces/select", {"name": name})

    def _tree_snapshot(self):
        return {path.relative_to(self.root): path.read_bytes() if path.is_file() else None
                for path in self.root.rglob("*")}

    def test_brief_defaults_to_active_workspace_or_all(self):
        self._tool_workspace("primero", "Revisar informe")
        self._tool_workspace("segundo", "Preparar lista")
        self.api("POST", "/api/troko/habits", {"action": "add", "title": "Leer"})
        before = self._tree_snapshot()
        with patch("ai_workspace.daily_brief.time", return_value=1770000000):
            active = self.api("POST", "/api/brief")
            self.assertEqual(active, self.api("POST", "/api/brief", {"workspace": None, "all": False}))
            self.assertEqual(active, self.api("POST", "/api/brief", {"workspace": "segundo"}))
            explicit = self.api("POST", "/api/brief", {"all": True})
            self.api("POST", "/api/workspaces/select", {"name": None})
            self.assertEqual(self.api("POST", "/api/brief", {}), explicit)
        self.assertEqual(active["brief"]["scope"], "workspace")
        self.assertEqual(active["brief"]["top_priorities"], ["Preparar lista"])
        self.assertEqual(active["brief"]["troko_snapshot"]["pending_habits"], ["Leer"])
        self.assertEqual([item["name"] for item in explicit["brief"]["workspaces"]], ["primero", "segundo"])
        self.assertIn("Resumen diario (todos los proyectos)", explicit["formatted"])
        self.assertIn("Revisar informe", explicit["formatted"])
        self.assertEqual(self._tree_snapshot(), before)
        self.tool_transport.send.assert_not_called()

    @unittest.skipUnless(shutil.which("node"), "Node.js unavailable")
    def test_focus_tools_discard_late_results_and_clear_on_workspace_change(self):
        script = self.request("GET", "/assets/app.js")[2].decode("utf-8")
        tools = "const toolPanels = " + script.split("const toolPanels = ", 1)[1].split("function toolList", 1)[0]
        fields = "function workspaceFields(data)" + script.split("function workspaceFields(data)", 1)[1].split(
            "function syncRemoteConsent", 1
        )[0]
        harness = """
const assert = require("node:assert/strict");
const nodes = new Map();
function $(id) {
  if (!nodes.has(id)) nodes.set(id, {
    options: [], selectedOptions: [{textContent: "Local"}], value: "local",
    textContent: "", children: [], reset() {},
    append(...children) { this.children.push(...children); },
    replaceChildren(...children) { this.children = children; }
  });
  return nodes.get(id);
}
const state = name => ({
  active_workspace: name && {name}, workspaces: [], active_provider: "local_llm"
});
let workspaceState = state("primero");
const activeRoute = () => ({
  workspace: workspaceState.active_workspace?.name ?? null, provider: "local_llm"
});
const option = () => ({});
const modelFields = () => {}, syncCodeWorkspaceDisplay = () => {}, clearAttachments = () => {};
const resetPatchControls = () => {}, resetCodeTests = () => {};
const codeDrawerOpen = false, trokoState = null;
const pending = [];
const api = (path, data, signal) => new Promise((resolve, reject) => {
  pending.push({path, signal, resolve, reject});
});
const render = (result, value) => result.replaceChildren(value);
""" + tools + fields + """
(async () => {
  const oldBrief = runTool("/api/brief", {}, render);
  const audit = runTool("/api/organize/audit", {}, render);
  workspaceFields(state("segundo"));
  assert(pending[0].signal.aborted);
  assert.deepEqual($("tool-result").children, []);
  assert.equal($("tool-status").textContent, "");

  const rescue = runTool("/api/rescue", {}, render);
  pending[0].resolve("brief obsoleto");
  await oldBrief;
  assert.deepEqual($("tool-result").children, []);
  assert.equal($("tool-status").textContent, "Consultando.");

  pending[2].resolve("rescate vigente");
  await rescue;
  assert.deepEqual($("tool-result").children, ["rescate vigente"]);
  workspaceFields(state("segundo"));
  assert.deepEqual($("tool-result").children, ["rescate vigente"]);
  workspaceFields(state(null));
  assert.deepEqual($("tool-result").children, []);
  assert.equal($("tool-status").textContent, "");

  const oldRescue = runTool("/api/rescue", {}, render);
  workspaceFields(state("primero"));
  assert(pending[3].signal.aborted);
  pending[3].reject(new Error("error obsoleto"));
  await oldRescue;
  assert.equal($("tool-status").textContent, "");

  pending[1].resolve("auditoría vigente");
  await audit;
  assert.deepEqual($("organize-result").children, ["auditoría vigente"]);
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
        checked = subprocess.run(
            ["node", "-"], input=harness.encode("utf-8"), capture_output=True, timeout=10,
        )
        self.assertEqual(checked.returncode, 0, checked.stderr.decode("utf-8"))

    def test_smart_brief_uses_injected_transport_and_falls_back(self):
        self._tool_workspace("primero", "Revisar informe")
        send = self.tool_transport.send
        content = json.dumps({"executive_summary": "Una prioridad", "top_priorities": ["Revisar índice"]})
        send.side_effect = [
            LocalLlmHttpResponse(200, {}, json.dumps({"choices": [{"message": {"content": content}}]}).encode()),
            LocalLlmHttpResponse(200, {}, b"invalid response"),
        ]
        before = self._tree_snapshot()
        options = {"smart": True, "model": "local-fixture"}
        smart = self.api("POST", "/api/brief", options)["brief"]
        self.assertTrue(smart["smart_used"])
        self.assertEqual(smart["smart_summary"], "Una prioridad")
        self.assertEqual(smart["top_priorities"], ["Revisar índice"])
        sent = json.loads(send.call_args.args[0].body)
        self.assertEqual(sent["model"], "local-fixture")
        self.assertIn("Revisar informe", sent["messages"][1]["content"])
        self.assertNotIn("perfil privado de prueba", sent["messages"][1]["content"])
        fallback = self.api("POST", "/api/brief", options)["brief"]
        self.assertFalse(fallback["smart_used"])
        self.assertTrue(fallback["smart_fallback"])
        self.assertEqual(fallback["smart_reason"], "invalid_local_llm_json")
        self.assertEqual(fallback["top_priorities"], ["Revisar informe"])
        self.assertEqual(send.call_count, 2)
        self.assertEqual(self._tree_snapshot(), before)

    def test_brief_validation_rejects_invalid_fields_and_request_bodies(self):
        for body in (
            {"all": 1}, {"smart": "true"}, {"workspace": []}, {"model": "modelo inválido"},
            {"workspace": "primero", "all": True}, {"workspace": "../privado"}, {"apply": True},
            b'{"smart": true, "smart": false}', b"[]", b"{", b" " * (16 * 1024 + 1),
        ):
            with self.subTest(body=repr(body)[:100]):
                self.assertTrue(self.api("POST", "/api/brief", body, status=400)["error"])
        status, _, body = self.request(
            "POST", "/api/brief", {}, headers={"Origin": "http:" + "//outside.invalid"},
        )
        self.assertEqual(status, 400)
        self.assertTrue(json.loads(body)["error"])
        self.tool_transport.send.assert_not_called()

    def test_rescue_defaults_and_prioritizes_blocker_without_writing(self):
        self._tool_workspace("primero", "Preparar datos", "Revisar informe", "Enviar borrador", "Archivar notas")
        before = self._tree_snapshot()
        result = self.api("POST", "/api/rescue", {"blocker": "Revisar informe", "minutes": 25})
        plan = result["rescue"]
        self.assertEqual(plan["blocker"], "Revisar informe")
        self.assertEqual(plan["recommended_minutes"], 25)
        self.assertEqual(plan["immediate_action"], "Revisar informe")
        self.assertEqual(plan["next_steps"], ["Preparar datos", "Enviar borrador"])
        self.assertEqual(plan["park_for_later"], ["Archivar notas"])
        self.assertIn("Empieza ahora: Revisar informe", result["formatted"])
        default = self.api("POST", "/api/rescue")["rescue"]
        self.assertEqual(default["recommended_minutes"], 15)
        self.assertIsNone(default["blocker"])
        self.assertEqual(default["immediate_action"], "Preparar datos")
        self.assertEqual(self._tree_snapshot(), before)

    def test_rescue_rejects_invalid_minutes_and_private_blockers_before_smart(self):
        for field in (
            {"minutes": 4}, {"minutes": 61}, {"minutes": "15"}, {"minutes": True},
            {"blocker": "ghp_" + "a" * 32}, {"blocker": "private transcript: contenido privado"},
            {"blocker": "password" + "=" + "fixture-only"}, {"blocker": " "}, {"blocker": "x" * 301},
        ):
            with self.subTest(field=field):
                status, headers, body = self.request("POST", "/api/rescue", {"smart": True, **field})
                self.assertEqual(status, 400)
                self.assertEqual(headers["Cache-Control"], "no-store")
                self.assertNotIn("contenido privado", body.decode())
                self.assertNotIn("fixture-only", body.decode())
                self.assertTrue(json.loads(body)["error"])
        self.tool_transport.send.assert_not_called()

    def test_organize_audit_is_read_only_with_project_advice(self):
        source = self.root / "proyecto"
        source.mkdir()
        (source / "package.json").write_text('{"dependencies":{"astro":"1"}}', encoding="utf-8")
        (source / "privado.pem").write_text("contenido sensible de ejemplo", encoding="utf-8")
        (source / "foto.png").write_bytes(b"image")
        before = self._tree_snapshot()
        status, headers, body = self.request("POST", "/api/organize/audit", {"source": str(source), "max_depth": 2})
        self.assertEqual(status, 200, body)
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertNotIn("contenido sensible de ejemplo", body.decode())
        result = json.loads(body)
        audit = result["audit"]
        self.assertEqual(audit["source_dir"], "proyecto")
        self.assertNotIn(json.dumps(str(self.root.resolve()))[1:-1], body.decode())
        self.assertEqual(audit["max_depth"], 2)
        self.assertEqual(audit["detected_profile"]["profile"], "project")
        self.assertEqual(audit["detected_profile"]["detected_stack"], "astro")
        self.assertEqual(audit["project_advice"]["stack"], "astro")
        self.assertEqual(audit["sensitive_files"], ["privado.pem"])
        self.assertIn("Audit (read-only)", result["formatted"])
        self.assertEqual(self._tree_snapshot(), before)

    def test_organize_audit_rejects_protected_and_invalid_paths(self):
        for name in (".git", ".venv", ".ai-workspace"):
            (self.root / name).mkdir(exist_ok=True)
        for path in (
            str(self.root / "privado-inexistente"), str(self.root / ".." / self.root.name),
            str(self.root / ".git"), str(self.root / ".venv"), str(self.root / ".ai-workspace"),
            "/", "/etc", "C:\\", "C:\\Windows", "\\\\server.invalid\\share",
        ):
            with self.subTest(path=path):
                self.assertTrue(self.api("POST", "/api/organize/audit", {"source": path}, status=400)["error"])
        for depth in (0, True, "3"):
            self.api("POST", "/api/organize/audit", {"source": str(self.root), "max_depth": depth}, status=400)

    def test_organize_audit_rejects_symlink_source(self):
        link = self.root / "linked"
        directory = self.root / "real-directory"
        directory.mkdir()
        try:
            link.symlink_to(directory, target_is_directory=True)
        except (NotImplementedError, OSError) as error:
            if isinstance(error, NotImplementedError) or getattr(error, "winerror", None) == 1314:
                self.skipTest("Directory symlinks are unavailable")
            raise
        self.api("POST", "/api/organize/audit", {"source": str(link)}, status=400)

    def test_organize_preview_does_not_move_files_or_create_destinations(self):
        source, target = self.root / "origen", self.root / "destino"
        source.mkdir()
        target.mkdir()
        (source / "informe.pdf").write_bytes(b"sample")
        (source / "privado.pem").write_bytes(b"fixture")
        before = self._tree_snapshot()
        options = {"source": str(source), "target": str(target), "profile": "inbox"}
        status, headers, body = self.request("POST", "/api/organize/preview", options)
        self.assertEqual(status, 200, body)
        self.assertEqual(headers["Cache-Control"], "no-store")
        result = json.loads(body)
        self.assertIs(result["read_only"], True)
        operation, = result["plan"]["operations"]
        self.assertEqual(result["plan"]["source_dir"], "origen")
        self.assertEqual(result["plan"]["target_root"], "destino")
        self.assertEqual(operation["source"], "informe.pdf")
        self.assertEqual(operation["destination"], "documents/informe.pdf")
        self.assertNotIn(json.dumps(str(self.root.resolve()))[1:-1], body.decode())
        self.assertEqual(result["plan"]["skipped_sensitive"], ["privado.pem"])
        self.assertIn("informe.pdf", result["formatted"])
        self.assertEqual(self._tree_snapshot(), before)

    def test_organize_rejects_invalid_targets_and_mutating_requests(self):
        target = self.root / "archivo"
        target.write_text("fixture", encoding="utf-8")
        options = {"source": str(self.root)}
        for extra in (
            {}, {"target": None}, {"target": str(target)}, {"target": str(self.root / "inexistente")},
            {"target": str(self.root / ".." / "privado")}, {"target": "/", "profile": []},
            {"target": str(self.root), "apply": True}, {"target": str(self.root), "undo": True},
        ):
            with self.subTest(extra=extra):
                self.api("POST", "/api/organize/preview", options | extra, status=400)
        for action in ("apply", "undo"):
            self.api("POST", "/api/organize/audit", options | {action: True}, status=400)
            self.assertEqual(self.request("POST", "/api/organize/" + action, options)[0], 404)
        self.tool_transport.send.assert_not_called()

    def test_troko_endpoints_and_active_workspace(self):
        snapshot = self.api("GET", "/api/troko")
        self.assertEqual(snapshot["view"], "face")
        self.assertFalse(snapshot["today"]["workspace_selected"])
        self.assertEqual(snapshot["pomodoro"]["remaining_seconds"], 1500)
        self.assertEqual(snapshot["habits"], [])
        self.assertEqual(snapshot["reminders"], [])
        for view in ("pomodoro", "today", "habits", "reminders", "face"):
            self.assertEqual(self.api("POST", "/api/troko/view", {"view": view})["view"], view)
        for data, expected in (
            ({"action": "configure", "work_minutes": 30, "break_minutes": 8}, "idle"),
            ({"action": "start"}, "running"),
            ({"action": "pause"}, "paused"),
            ({"action": "reset"}, "idle"),
        ):
            timer = self.api("POST", "/api/troko/pomodoro", data)["pomodoro"]
            self.assertEqual(timer["state"], expected)
            self.assertEqual(timer["work_minutes"], 30)
            self.assertEqual(timer["break_minutes"], 8)

        for section, extra in (("habits", {}), ("reminders", {"time": "07:45"})):
            path = "/api/troko/" + section
            title = "<img src=x onerror=alert(1)> prueba@example.test"
            item, = self.api("POST", path, {"action": "add", "title": title, **extra})[section]
            self.assertEqual(item["title"], "<img src=x onerror=alert(1)> [REDACTED]")
            key = item["id"]
            marked, = self.api("POST", path, {"action": "toggle", "id": key})[section]
            self.assertTrue(marked["completed"])
            self.assertEqual(marked.get("streak" if section == "habits" else "time"),
                             1 if section == "habits" else "07:45")
            self.assertEqual(
                self.api("POST", path, {"action": "delete", "id": key})[section], [],
            )

        for name, title in (("primero", "Preparar lista"), ("segundo", "Revisar informe")):
            self.api("POST", "/api/workspaces", {
                "name": name, "tone": "work", "privacy_level": "local-only", "allow_remote": False,
            })
            tasks = self.manager.root / name / "TASKS.md"
            tasks.write_text(f"- [ ] {title}\n- [x] Hecho\n", encoding="utf-8")
            self.api("POST", "/api/workspaces/select", {"name": name})
            today = self.api("GET", "/api/troko")["today"]
            self.assertEqual((today["open"], today["completed"]), (1, 1))
            self.assertEqual(today["items"][0]["title"], title)
        self.api("POST", "/api/workspaces/select", {"name": None})
        self.assertEqual(self.api("GET", "/api/troko")["today"]["items"], [])
        self.assertTrue((self.root / "troko_state.json").is_file())
        self.assertEqual(self.chat.history, [])
        for execute in self.executors.values():
            execute.assert_not_called()

    def test_troko_rejects_invalid_payloads_and_cross_origin_mutations(self):
        before = self.api("GET", "/api/troko")
        for section, data in (
            ("view", {"view": "invalida"}),
            ("view", {"view": "today", "extra": True}),
            ("pomodoro", {"action": "unknown"}),
            ("pomodoro", {"action": "configure", "work_minutes": 91, "break_minutes": 5}),
            ("habits", {"action": "unknown"}),
            ("habits", {"action": "toggle", "id": "0" * 32}),
            ("reminders", {"action": "unknown"}),
            ("reminders", {"action": "add", "title": "Ejemplo", "time": "25:00"}),
        ):
            with self.subTest(section=section, data=data):
                self.api("POST", "/api/troko/" + section, data, status=400)
        self.assertEqual(self.request(
            "POST", "/api/troko/view", {"view": "today"}, headers={"Origin": "null"},
        )[0], 400)
        self.assertEqual(self.request(
            "GET", "/api/troko", headers={"Host": "untrusted.invalid"},
        )[0], 400)
        self.assertEqual(self.api("GET", "/api/troko"), before)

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
                        self.api("POST", "/api/provider", {"provider": provider}, status=403)["error"],
                        "remote_provider_blocked",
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

    def test_layered_pack_and_performance_are_shared_in_chat(self):
        directory = self.root / "packs" / "layered"
        directory.mkdir(parents=True)
        (directory / "base.svg").write_text(
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 240 240"/>', encoding="utf-8",
        )
        (directory / "pack.json").write_text(json.dumps({
            "name": "Layered", "schema_version": "2.0",
            "layers": {"base": "base.svg", "lite_sprite": "base.svg", "mouth": "base.svg",
                       "speaking_mouth": "base.svg", "status_indicator": "base.svg"},
            "emotion_overrides": {"happy": {"lite_sprite": "base.svg"},
                                  "alert": {"layers": {"status_indicator": "base.svg"}}},
        }), encoding="utf-8")
        html = self.request("GET", "/")[2]
        self.assertIn(b'id="performance_profile"', html)
        self.assertIn(b'id="layer-preview"', html)
        data = self.api("POST", "/api/style", {
            "performance_profile": "embedded", "render_mode": "pack", "pack_id": "layered",
        })
        self.assertEqual("embedded", data["style"]["performance_profile"])
        self.assertEqual(data["style"], self.api("GET", "/api/state")["style"])
        layers = {"base": {"anchor": [0.4, 0.6]}}
        edited = self.api("POST", "/api/style", {"pack_id": "layered", "layer_edits": layers})
        self.assertEqual(layers, edited["layer_overrides"])
        self.assertEqual(layers, self.api("GET", "/api/state")["layer_overrides"])
        pack, = data["packs"]
        self.assertEqual("layered", pack["render_mode"])
        manifest = self.api("GET", "/api/packs/layered")
        self.assertEqual(pack["layers"], manifest["layers"])
        self.assertEqual(pack["emotion_overrides"], manifest["emotion_overrides"])
        self.assertEqual(pack["layers"]["base"], manifest["emotion_overrides"]["happy"]["lite_sprite"])
        self.assertEqual(pack["layers"]["status_indicator"],
                         manifest["emotion_overrides"]["alert"]["status_indicator"])
        self.assertEqual({"base", "lite_sprite", "mouth", "speaking_mouth", "status_indicator"},
                         set(manifest["layers"]))
        status, headers, _ = self.request("GET", pack["layers"]["base"])
        self.assertEqual(200, status)
        self.assertEqual("nosniff", headers["X-Content-Type-Options"])
        self.assertEqual("no-store", headers["Cache-Control"])
        self.api("POST", "/api/style", {"performance_profile": "fast"}, status=400)
        self.assertEqual(400, self.request("POST", "/api/style",
                         {"performance_profile": "lite"}, headers={"Origin": "http://external.invalid"})[0])
        self.assertEqual("embedded", self.api("GET", "/api/style")["style"]["performance_profile"])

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

    def test_v14_reports_reference_model_and_vram_failures_without_paths(self):
        bridge = self.server.session.bridge
        bridge.v14_voice_config = write_local_v14_config(self.root)
        bridge.offline_voice = True
        bridge.set_voice_mode("v14")

        class OutOfMemoryError(RuntimeError):
            pass

        fake_qwen = Mock()
        fake_qwen.from_pretrained.side_effect = OutOfMemoryError(r"C:\Users\private\model hf_secret")
        fake_torch = SimpleNamespace(cuda=SimpleNamespace(OutOfMemoryError=OutOfMemoryError), bfloat16=object())
        with patch.dict(sys.modules, {"torch": fake_torch, "qwen_tts": SimpleNamespace(Qwen3TTSModel=fake_qwen)}):
            turn = self.chat_stream({"text": "Prueba de voz"})[-1]
        self.assertEqual("cuda_out_of_memory", turn["voice_error"])
        self.assertIn("VRAM", turn["voice_warning"])
        self.assertNotIn("hf_secret", json.dumps(turn))
        self.assertNotIn("private", json.dumps(turn))
        self.assertIs(fake_qwen.from_pretrained.call_args.kwargs["local_files_only"], True)

        (bridge.v14_voice_config.parent / "qwen-base/model.safetensors").unlink()
        # A new session would prepare the model again after a local configuration change.
        bridge._tts_engines.clear()
        turn = self.api("POST", "/api/chat", {"text": "Prueba de voz"})
        self.assertEqual("local_voice_model_required", turn["voice_error"])
        (self.root / "reference.wav").unlink()
        turn = self.api("POST", "/api/chat", {"text": "Prueba de voz"})
        self.assertEqual("reference_unavailable", turn["voice_error"])
        self.assertNotIn("reference.wav", json.dumps(turn))

    @unittest.skipUnless(NUMPY_AVAILABLE, "numpy is not installed")
    def test_v14_wav_uses_the_browser_lip_sync_endpoints(self):
        bridge = self.server.session.bridge
        bridge.v14_voice_config = write_local_v14_config(self.root)
        bridge.offline_voice = True
        bridge.set_voice_mode("v14")
        qwen = Mock()
        qwen.generate_voice_clone.return_value = ([0.0, .2, -.2, .1] * 12_000, 24_000)
        with patch.object(Qwen3TtsEngine, "_load_model", return_value=qwen):
            turn = self.chat_stream({"text": "Prueba de voz"})[-1]
        self.assertIsNone(turn["voice_warning"])
        playback_id = turn["playback"]["playback_id"]
        url = "/api/lip-sync/wav?playback_id=" + playback_id
        status, headers, raw = self.request("GET", url)
        self.assertEqual(200, status)
        self.assertEqual("audio/wav", headers["Content-Type"])
        with wave.open(BytesIO(raw)) as audio:
            self.assertEqual((24_000, 1, 2), (audio.getframerate(), audio.getnchannels(), audio.getsampwidth()))
        status, _, _ = self.request(
            "POST", "/api/lip-sync/playback", {"playback_id": playback_id, "elapsed_ms": 0},
            headers={"Origin": self.server.url},
        )
        self.assertEqual(200, status)
        self.assertTrue(self.api("GET", "/api/expression")["speaking"])
        qwen.create_voice_clone_prompt.assert_called_once()
        qwen.generate_voice_design.assert_not_called()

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

    def test_mic_reply_exposes_wav_for_browser_playback(self):
        bridge = self.server.session.bridge
        bridge.set_voice_mode("piper")
        audio = _pcm_wav()
        with patch.object(bridge, "_synthesize_voice", return_value=audio), \
                patch.object(bridge, "audio_player") as player:
            self.api("POST", "/api/mic/start", {})
            turn = self.api("POST", "/api/mic/stop", {})
            self.assertEqual(turn["transcript"], "Mensaje del micrófono")
            wav_url = "/api/lip-sync/wav?playback_id=" + turn["playback"]["playback_id"]
            self.assertEqual(self.request("GET", wav_url)[2], audio)
        player.assert_not_called()


class _OllamaHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def do_POST(self):
        self.server.requests.append((
            self.path, json.loads(self.rfile.read(int(self.headers["Content-Length"]))),
        ))
        chunks = getattr(self.server, "stream_chunks", None)
        if chunks is not None and self.server.requests[-1][1].get("stream"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            try:
                for index, chunk in enumerate(chunks):
                    data = json.dumps({"choices": [{"delta": {"content": chunk}}]})
                    self.wfile.write(("data: " + data + "\n\n").encode())
                    self.wfile.flush()
                    gate = getattr(self.server, "stream_gate", None)
                    if index == 0 and gate is not None:
                        gate.wait(5)
                if not getattr(self.server, "omit_done", False):
                    self.wfile.write(b"data: [DONE]\n\n")
                    self.wfile.flush()
            except OSError:
                pass
            return
        status, payload = self.server.chat_response
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class WebChatProviderE2ETests(_HttpClient, unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.memory_root = self.root / ".ai-workspace"
        self.audit = self.memory_root / "audit.jsonl"
        self.ollama = self.enterContext(_ServerContext(
            ThreadingHTTPServer(("127.0.0.1", 0), _OllamaHandler),
        ))
        self.ollama.requests = []
        self.ollama.chat_response = (200, {"choices": [{"message": {"content": json.dumps({
            "emotion": "neutral", "reply": "Respuesta local",
        })}}]})
        config_path = self.root / "ollama.toml"
        _write_llm_config(config_path, self.ollama.server_port)
        self.env = self.enterContext(patch.dict(os.environ))
        for name in gemini_cli_execution.PROVIDER_ENVIRONMENT_NAMES:
            self.env.pop(name, None)
        self.credential = "-".join(("fixture", "offline", "only"))
        self.env["OPENAI_API_KEY"] = self.credential

        self.transport = Mock(spec=["send"])
        self.transport.send.return_value = ChatGptHttpResponse(200, {}, json.dumps({
            "output_text": json.dumps({"emotion": "neutral", "reply": "Respuesta ChatGPT"}),
        }).encode())
        self.gemini_command = gemini_cli_execution.GeminiCliCommand(
            Path(sys._base_executable),
            (str(Path(__file__).resolve().with_name("fake_gemini_cli.py")), "success", "1.0.0"),
        )
        self.minimum_version = None
        self.gemini_paths = ()

        def chatgpt_boundary(**options):
            config = options["config"]
            options["config"] = replace(config, workdir=self.memory_root / "chatgpt")
            return chatgpt_execution.ChatGptExecutionBoundary(**options, transport=self.transport)

        def gemini_boundary(**options):
            config = options["config"]
            options["config"] = replace(
                config, workspace_root=self.root, workdir=self.memory_root / "gemini",
                executable_paths=self.gemini_paths,
                minimum_version=self.minimum_version or config.minimum_version,
            )
            return gemini_cli_execution.GeminiCliExecutionBoundary(
                **options, command=self.gemini_command,
            )

        self.branch = self.enterContext(patch.object(cli, "current_git_branch", return_value="develob"))
        for module in (chatgpt_execution, gemini_cli_execution):
            self.enterContext(patch.object(module, "current_git_branch", side_effect=self.branch))
        self.enterContext(patch.multiple(
            cli, DEFAULT_MEMORY_ROOT=self.memory_root, DEFAULT_AUDIT_LEDGER=self.audit,
            ChatGptExecutionBoundary=chatgpt_boundary, GeminiCliExecutionBoundary=gemini_boundary,
        ))
        self.gemini_process = self.enterContext(patch.object(
            gemini_cli_execution, "run_bounded_process",
            wraps=gemini_cli_execution.run_bounded_process,
        ))
        ready = Queue()
        exit_codes = []

        def start_server(config, session):
            server = WebChatServer(config, session)
            ready.put(server)
            return server

        self.enterContext(patch.object(cli, "WebChatServer", side_effect=start_server))
        self.enterContext(patch.object(cli, "print", create=True))
        profile = self.root / "profile.md"
        profile.write_text("perfil privado de prueba", encoding="utf-8")
        (self.root / "skills").mkdir()
        args = [
            "chat-ui", "--host", "127.0.0.1", "--port", "0", "--no-browser",
            "--local-llm-config", str(config_path), "--voice-config", str(VOICE_CONFIG),
            "--packs-dir", str(self.root / "packs"), "--profile", str(profile),
            "--notes-file", str(self.root / "notes.json"),
            "--skills-root", str(self.root / "skills"),
        ]
        worker = Thread(target=lambda: exit_codes.append(cli.main(args)), daemon=True)
        worker.start()
        self.server = ready.get(timeout=5)

        def stop_chat():
            self.server.shutdown()
            worker.join(5)
            self.assertEqual(exit_codes, [0])

        self.addCleanup(stop_chat)

    def _select(self, name):
        return self.api("POST", "/api/workspaces/select", {"name": name})

    def _provider(self, name, *, status=200):
        return self.api("POST", "/api/provider", {"provider": name}, status=status)

    def _turn(self, workspace, provider, *, status=200):
        return self.api("POST", "/api/chat", {
            "text": "turno simulado",
            "route": {"workspace": workspace, "provider": provider},
        }, status=status)

    def test_real_ollama_sse_arrives_before_completion_and_updates_history(self):
        self.ollama.stream_chunks = ["Hola ", "desde ", "Ollama."]
        self.ollama.stream_gate = Event()
        self.addCleanup(self.ollama.stream_gate.set)
        connection = HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        self.addCleanup(connection.close)
        connection.request("POST", "/api/chat/stream", body=json.dumps({"text": "consulta"}),
                           headers={"Content-Type": "application/json", "Origin": self.server.url})
        response = connection.getresponse()
        self.assertEqual(response.status, 200)
        events = []
        for _ in range(4):
            events.append(json.loads(response.readline()))
        self.assertEqual(events[-1], {"type": "delta", "text": "Hola "})
        self.assertFalse(self.ollama.stream_gate.is_set())
        self.ollama.stream_gate.set()
        events.extend(json.loads(line) for line in response)
        self.assertEqual(events[-1]["reply"], "Hola desde Ollama.")
        self.assertTrue(self.ollama.requests[-1][1]["stream"])
        self.assertEqual(self.server.session.bridge.chat_client.history[-1]["content"],
                         "Hola desde Ollama.")
        self.assertEqual(self._turn(None, "local_llm")["reply"], "Respuesta local")
        self.assertFalse(self.ollama.requests[-1][1]["stream"])

    def test_client_disconnect_cancels_upstream_without_recording_partial_turn(self):
        self.ollama.stream_chunks = ["Hola ", "segunda parte"]
        gate = self.ollama.stream_gate = Event()
        self.addCleanup(gate.set)
        connection = HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        try:
            connection.request("POST", "/api/chat/stream", body=json.dumps({"text": "consulta"}),
                               headers={"Content-Type": "application/json", "Origin": self.server.url})
            response = connection.getresponse()
            for _ in range(4):
                event = json.loads(response.readline())
            self.assertEqual(event["type"], "delta")
            response.close()
        finally:
            connection.close()
        acquired = self.server.session.operation.acquire(timeout=3)
        try:
            self.assertTrue(acquired)
            self.assertFalse(gate.is_set())
            self.assertEqual(self.server.session.bridge.chat_client.history, ())
            self.assertEqual(self.server.session.expression.operational_state, "idle")
        finally:
            if acquired:
                self.server.session.operation.release()
            gate.set()

    def test_remote_disconnect_cancels_provider_and_immediately_allows_reset_and_b2(self):
        # Gemini executes an actual offline child; ChatGPT uses a gated transport.
        self.gemini_command = replace(self.gemini_command, launcher_arguments=(
            str(Path(__file__).resolve().with_name("fake_gemini_cli.py")), "timeout", "1.0.0",
        ))
        original_run = self.gemini_process._mock_wraps
        for provider in ("gemini_cli", "chatgpt"):
            with self.subTest(provider=provider):
                entered, stopped = Event(), Event()
                outcomes = []

                def run(*args, **kwargs):
                    if kwargs["success_reason"] != "gemini_execution_succeeded":
                        return original_run(*args, **kwargs)
                    entered.set()
                    outcome = original_run(*args, **kwargs)
                    outcomes.append(outcome.cancelled)
                    stopped.set()
                    return outcome

                def send(request, *, cancel_event, **kwargs):
                    entered.set()
                    if cancel_event.wait(5):
                        outcomes.append(True)
                        stopped.set()
                        raise chatgpt_execution.ChatGptTransportError(
                            "chatgpt_cancelled", retryable=False, cancelled=True,
                        )
                    raise AssertionError("remote request was not cancelled")

                self.gemini_process.side_effect = run
                self.transport.send.side_effect = send
                self._provider(provider)
                connection = HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
                try:
                    connection.request("POST", "/api/chat/stream", body=json.dumps({"text": "consulta"}),
                                       headers={"Content-Type": "application/json", "Origin": self.server.url})
                    response = connection.getresponse()
                    self.assertEqual(response.status, 200)
                    self.assertTrue(entered.wait(3))
                    self.assertEqual(self.server.session.expression.operational_state, "thinking")
                    # Closing the receiving browser must cancel work without waiting for a delta.
                    started = monotonic()
                    response.close()
                finally:
                    connection.close()
                self.assertEqual(self.api("POST", "/api/chat/reset", {}), {"reset": True})
                self.assertLess(monotonic() - started, 2)
                self.assertTrue(stopped.is_set())
                self.assertEqual(outcomes, [True])
                self.assertEqual(self.server.session.expression.operational_state, "idle")
                proposal = self.chat_stream({"text": "pomodoro 25"})[-1]["pending_action"]
                self.assertEqual(proposal["type"], "pomodoro_start")
                confirmed = self.api("POST", "/api/actions/confirm", {"action_id": proposal["action_id"]})
                self.assertEqual(confirmed["troko"]["pomodoro"]["work_minutes"], 25)
                self.assertFalse(self.server.session.operation.locked())

    def test_incomplete_ollama_stream_is_not_replayed_or_added_to_history(self):
        self.ollama.stream_chunks = ["Hola ", "incompleto"]
        self.ollama.omit_done = True
        events = self.chat_stream({"text": "consulta"})
        self.assertEqual(events[-1]["type"], "error")
        self.assertFalse(any(event["type"] == "final" for event in events))
        self.assertEqual(len(self.ollama.requests), 1)
        self.assertEqual(self.server.session.bridge.chat_client.history, ())

    def test_non_sse_local_and_remote_fallback_and_stale_revision(self):
        self.assertEqual(self.chat_stream({"text": "consulta"})[-1]["reply"], "Respuesta local")
        self.assertTrue(self.ollama.requests[-1][1]["stream"])
        repo = self.root / "stream-repo"
        repo.mkdir()
        (repo / "example.py").write_text("original\n", encoding="utf-8")
        self.api("POST", "/api/workspaces", {
            "name": "streaming", "tone": "work", "privacy_level": "public",
            "allow_remote": True, "repo_path": str(repo),
        })
        self._select("streaming")
        self._provider("chatgpt")
        events = self.chat_stream({"text": "consulta", "route": {
            "workspace": "streaming", "provider": "chatgpt",
        }})
        self.assertEqual(events[-1]["reply"], "Respuesta ChatGPT")
        self._provider("local_llm")
        self.chat_stream({"text": "consulta", "route": {
            "workspace": "streaming", "provider": "local_llm",
        }, "code_context": {"files": ["example.py"], "include_git": False,
                            "repo_revision": "stale"}}, status=409)
        self.assertEqual(len(self.ollama.requests), 1)

    def test_stream_pending_patch_requires_confirmation(self):
        repo = self.root / "stream-patch"
        repo.mkdir()
        target = repo / "example.py"
        target.write_bytes(b"original\n")
        self.api("POST", "/api/workspaces", {
            "name": "stream-patch", "tone": "work", "privacy_level": "public",
            "allow_remote": True, "repo_path": str(repo),
        })
        self._select("stream-patch")
        fence = chr(96) * 3
        reply = fence + "json\n" + json.dumps({"code_patch": {
            "title": "Review fixture", "edits": [{"path": "example.py", "new_content": "updated\n"}],
        }}) + "\n" + fence
        contract = json.dumps({"emotion": "neutral", "reply": reply})
        self.ollama.stream_chunks = [contract[:20], contract[20:]]
        events = self.chat_stream({"text": "consulta", "route": {
            "workspace": "stream-patch", "provider": "local_llm",
        }})
        self.assertIn("pending_patch", events[-1])
        self.assertIn("+updated", events[-1]["pending_patch"]["diff"])
        self.assertEqual(target.read_bytes(), b"original\n")

    def test_real_boundaries_and_workspace_switches(self):
        for name, privacy, consent, allowed in (
            ("publico", "public", True, True),
            ("sin-red", "local-only", False, False),
            ("privado", "private-context", True, False),
            ("sin-consentimiento", "public", False, False),
        ):
            with self.subTest(workspace=name):
                created = self.api("POST", "/api/workspaces", {
                    "name": name, "tone": "academic", "privacy_level": privacy,
                    "allow_remote": consent,
                })["created"]
                self.assertEqual(created["allow_remote"], allowed)
                self._select(name)
                self.assertEqual(self.api("POST", "/api/workspaces/reindex", {})["indexed"], 4)
        for workspace, branch in ((None, "develob"), ("publico", "feature/chat-audit")):
            self.branch.return_value = branch
            self._select(workspace)
            for provider in ("chatgpt", "gemini_cli"):
                with self.subTest(workspace=workspace, provider=provider):
                    self._provider(provider)
                    turn = self._turn(workspace, provider)
                    self.assertTrue(turn["reply"])
                    if provider == "chatgpt":
                        self.assertEqual(turn["reply"], "Respuesta ChatGPT")
                        request = self.transport.send.call_args.args[0]
                        self.assertEqual(request.headers["Authorization"], "Bearer " + self.credential)
                        payload = json.loads(request.body)
                        self.assertEqual(payload["max_output_tokens"], 4000)
                        self.assertFalse(payload["store"])
                        prompt = payload["input"]
                    else:
                        args, prompt_bytes = self.gemini_process.call_args.args
                        self.assertIn("--approval-mode", args)
                        self.assertIn("plan", args)
                        prompt = prompt_bytes.decode()
                    self.assertIn("turno simulado", prompt)
                    self.assertNotIn("perfil privado de prueba", prompt)
                    if workspace is None:
                        self.assertNotIn("Proyecto activo", prompt)
                    else:
                        self.assertIn("Proyecto activo: publico", prompt)
        for name in ("sin-red", "privado", "sin-consentimiento"):
            for provider in ("chatgpt", "gemini_cli"):
                self._select("publico")
                self._provider(provider)
                self.assertEqual(self._select(name)["active_provider"], "local_llm")
                blocked = self._provider(provider, status=403)
                self.assertEqual(blocked["error"], "remote_provider_blocked")
                self.assertIn("bloquea proveedores remotos", blocked["message"])
                self.assertEqual(self._turn(name, "local_llm")["reply"], "Respuesta local")
        self.assertEqual(self.transport.send.call_count, 2)
        self.assertEqual(self.gemini_process.call_count, 4)
        self.assertEqual(len(self.ollama.requests), 6)
        audit = self.audit.read_text(encoding="utf-8")
        for marker in ("gemini_execution_succeeded", "chatgpt_execution_succeeded"):
            self.assertIn(marker, audit)
        for private in (self.credential, "turno simulado", "perfil privado de prueba"):
            self.assertNotIn(private, audit)

        self._select("publico")
        self._provider("gemini_cli")
        manifest = self.memory_root / "workspaces" / "publico" / "workspace.json"
        manifest.write_text("{}", encoding="utf-8")
        blocked = self._turn("publico", "gemini_cli", status=403)
        self.assertEqual(blocked["error"], "remote_provider_blocked")
        self.assertEqual(self.api("GET", "/api/workspaces")["active_provider"], "local_llm")
        self.assertEqual(self._turn("publico", "local_llm")["reply"], "Respuesta local")
        self.assertEqual(self.gemini_process.call_count, 4)

    def test_code_context_is_explicit_revision_bound_and_absent_from_audit(self):
        repo = self.root / "repo"
        repo.mkdir()
        source = "value = 'offline source fixture'"
        (repo / "main.py").write_text(source, encoding="utf-8")
        (repo / ".env").write_text("hidden env fixture", encoding="utf-8")
        self.api("POST", "/api/workspaces", {
            "name": "codigo", "tone": "work", "privacy_level": "public",
            "allow_remote": True, "repo_path": str(repo),
        })
        selected = self._select("codigo")
        listing = self.api("GET", "/api/code-context")
        self.assertEqual(listing, {"files": ["main.py"], "repo_revision": selected["repo_revision"]})
        self.api("POST", "/api/config", {"model": "qwen2.5-coder:7b"})
        attachments = {"files": ["main.py"], "include_git": True, "repo_revision": listing["repo_revision"]}
        turn = {
            "text": "consulta con código",
            "route": {"workspace": "codigo", "provider": "local_llm"},
        }
        self.api("POST", "/api/chat", turn | {"code_context": attachments})
        attached = self.ollama.requests[-1][1]
        self.api("POST", "/api/chat", turn)
        ordinary = self.ollama.requests[-1][1]
        self.assertIn(source, json.dumps(attached["messages"]))
        self.assertIn("git status --short", json.dumps(attached["messages"]))
        self.assertNotIn(source, json.dumps(ordinary["messages"]))
        self.assertEqual(attached["model"], "qwen2.5-coder:7b")

        for files in ([".env"], ["../main.py"], ["main.py"] * 6):
            self.api("POST", "/api/chat", turn | {"code_context": attachments | {"files": files}}, status=400)
        self.assertEqual(len(self.ollama.requests), 2)

        self.assertIsNone(self._provider("gemini_cli")["model"])
        self.assertIsNone(self.api("GET", "/api/state")["model"])
        self.api("POST", "/api/config", {"model": "qwen2.5-coder:7b"}, status=400)
        remote_turn = turn | {"route": turn["route"] | {"provider": "gemini_cli"}}
        self.api("POST", "/api/chat", remote_turn | {"code_context": attachments})
        prompt = self.gemini_process.call_args.args[1].decode()
        self.assertIn(source, prompt)
        self.assertNotIn("hidden env fixture", prompt)
        audit = self.audit.read_text(encoding="utf-8")
        for private in (source, "offline source fixture", turn["text"], str(repo), str(repo).replace(chr(92), "/")):
            self.assertNotIn(private, audit)

        calls = self.gemini_process.call_count
        updated = self.api("POST", "/api/workspaces/repo", {"name": "codigo", "repo_path": str(repo)})
        self.assertNotEqual(updated["repo_revision"], listing["repo_revision"])
        self.api("POST", "/api/chat", remote_turn | {"code_context": attachments}, status=409)
        self.assertEqual(self.gemini_process.call_count, calls)
        self.assertEqual(self._provider("local_llm")["model"], "qwen2.5-coder:7b")
        cleared = self.api("POST", "/api/workspaces/repo", {"name": "codigo", "repo_path": None})
        self.assertIsNone(cleared["repo_revision"])
        self.api("GET", "/api/code-context", status=400)

    def test_governed_code_patch_http(self):
        repo = self.root / "patch-repo"
        repo.mkdir()
        target = repo / "example.py"
        target.write_bytes(b"original\n")
        self.api("POST", "/api/workspaces", {
            "name": "patches", "tone": "work", "privacy_level": "public",
            "allow_remote": True, "repo_path": str(repo),
        })
        self._select("patches")
        body = {"edits": [{"path": "example.py", "new_content": "updated\n"}]}
        origin = {"Origin": self.server.url}

        def post(action, data, status=200, headers=origin):
            actual, _, raw = self.request("POST", "/api/code-patches/" + action, data, headers=headers)
            self.assertEqual(actual, status, raw)
            return json.loads(raw) if actual == 200 else None

        post("propose", body, 400, {})
        post("propose", body, 400, {"Origin": "https://foreign.example"})
        proposal = post("propose", body)
        self.assertIn("+updated", proposal["diff"])
        self.assertEqual(target.read_bytes(), b"original\n")
        key = {"patch_id": proposal["patch_id"]}
        post("apply", key, 400, {})
        self.assertTrue(post("apply", key)["undo_available"])
        self.assertEqual(target.read_bytes(), b"updated\n")
        post("apply", key, 400)
        self.assertTrue(post("undo", key)["reverted"])
        self.assertEqual(target.read_bytes(), b"original\n")
        post("undo", key, 400)
        key = {"patch_id": post("propose", body)["patch_id"]}
        self.assertTrue(post("cancel", key)["cancelled"])
        post("apply", key, 400)
        key = {"patch_id": post("propose", body)["patch_id"]}
        self._select(None)
        self._select("patches")
        post("apply", key, 400)
        key = {"patch_id": post("propose", body)["patch_id"]}
        self._provider("gemini_cli")
        post("apply", key, 400)
        self.assertEqual(target.read_bytes(), b"original\n")
        self._provider("local_llm")
        fence = chr(96) * 3
        body["title"] = "Review fixture"
        reply = fence + "json\n" + json.dumps({"code_patch": body}) + "\n" + fence
        self.ollama.chat_response = (200, {"choices": [{"message": {"content": json.dumps({
            "emotion": "neutral", "reply": reply,
        })}}]})
        turn = self._turn("patches", "local_llm")
        self.assertIn("pending_patch", turn)
        self.assertIn("+updated", turn["pending_patch"]["diff"])
        self.assertEqual(target.read_bytes(), b"original\n")
        post("cancel", {"patch_id": turn["pending_patch"]["patch_id"]})
        if self.audit.exists():
            audit = self.audit.read_text(encoding="utf-8")
            self.assertNotIn("updated", audit)
            self.assertNotIn(str(repo), audit)

    def test_code_test_http_explicit_scope_and_no_audit_output(self):
        self.assertEqual(self.api("GET", "/api/code-tests/runners")["runners"], [])
        repo = self.root / "test-repo"
        (repo / "tests").mkdir(parents=True)
        fixture = "offline failure output fixture"
        (repo / "tests" / "test_example.py").write_text(
            "import unittest\nclass Example(unittest.TestCase):\n"
            "    def test_failure(self): self.fail(" + repr(fixture) + ")\n", encoding="utf-8",
        )
        self.api("POST", "/api/workspaces", {
            "name": "testing", "tone": "work", "privacy_level": "public",
            "allow_remote": True, "repo_path": str(repo),
        })
        selected = self._select("testing")
        listing = self.api("GET", "/api/code-tests/runners")
        self.assertIn("python_unittest", listing["runners"])
        self.assertEqual(listing["repo_revision"], selected["repo_revision"])
        self.assertEqual(listing["workspace"], "testing")
        body = {"runner_id": "python_unittest", "workspace": "testing",
                "repo_revision": listing["repo_revision"]}
        path = "/api/code-tests/run"
        origin = {"Origin": self.server.url}
        for headers in ({}, {"Origin": "https://foreign.example"}, {"Origin": "null"}):
            self.assertEqual(self.request("POST", path, body, headers=headers)[0], 400)
        for extra in ({"runner_id": "arbitrary"}, {"target_file": "../outside.py"},
                      {"command": "echo unsafe"}):
            self.assertEqual(self.request("POST", path, body | extra, headers=origin)[0], 400)
        self.assertEqual(self.request("POST", path, body | {"repo_revision": "old"}, headers=origin)[0], 409)
        status, _, raw = self.request("POST", path, body, headers=origin)
        self.assertEqual(status, 200, raw)
        result = json.loads(raw)
        self.assertEqual(result["status"], "failed", result)
        self.assertIn(fixture, result["output_excerpt"])
        self.assertNotIn(str(repo), result["output_excerpt"])
        self.assertEqual(self.ollama.requests, [])
        if self.audit.exists():
            self.assertNotIn(fixture, self.audit.read_text(encoding="utf-8"))
        self._provider("gemini_cli")
        self.api("POST", "/api/chat", {
            "text": "Analiza estas pruebas: " + result["output_excerpt"],
            "route": {"workspace": "testing", "provider": "gemini_cli"},
        })
        self.assertIn(fixture, self.gemini_process.call_args.args[1].decode())
        audit = self.audit.read_text(encoding="utf-8")
        self.assertNotIn(fixture, audit)
        self.assertNotIn(str(repo), audit)

        # A running request must not prevent changing the workspace, and its
        # result must be discarded even when the user switches away and back.
        entered, release = Event(), Event()
        responses = []

        def slow(*args, **kwargs):
            entered.set()
            release.wait(5)
            return result

        with patch("ai_workspace.web_chat_ui.run_repo_tests", side_effect=slow):
            worker = Thread(target=lambda: responses.append(self.request("POST", path, body, headers=origin)),
                            daemon=True)
            worker.start()
            try:
                self.assertTrue(entered.wait(3))
                self._select(None)
                self._select("testing")
            finally:
                release.set()
                worker.join(5)
        self.assertEqual(responses[0][0], 409)
        self.assertNotIn(fixture.encode(), responses[0][2])

    def test_local_diagnostics_use_http_status_and_discard_response_body(self):
        private = "fixture private detail"
        message = f"model '{self.root / private}' not found"
        for details in (message, {"message": message}, {"code": "model_not_found"}):
            with self.subTest(details=details):
                self.ollama.chat_response = (404, {"error": details})
                error = self._turn(None, "local_llm", status=503)
                self.assertEqual(error["code"], "local_llm_model_not_found")
                self.assertIn("ollama pull", error["error"])
                self.assertNotIn(private, error["error"])
        self.ollama.chat_response = (404, {"error": "unknown route"})
        error = self._turn(None, "local_llm", status=503)
        self.assertEqual(error["code"], "local_llm_rejected")

    def test_ollama_unreachable(self):
        with socket.socket() as offline:
            offline.bind(("127.0.0.1", 0))
            chat_client = self.server.session.bridge.chat_client
            chat_client.config = replace(chat_client.config, port=offline.getsockname()[1])
            error = self._turn(None, "local_llm", status=503)
        self.assertEqual(error["code"], "local_llm_unavailable")
        self.assertIn("127.0.0.1:11434", error["error"])

    def test_credential_and_main_diagnostics_fail_closed(self):
        self._provider("chatgpt")
        del self.env["OPENAI_API_KEY"]
        error = self._turn(None, "chatgpt", status=503)
        self.assertEqual(error["code"], "chatgpt_credential_missing")
        self.assertIn("Falta OPENAI_API_KEY", error["error"])
        self.env["OPENAI_API_KEY"] = self.credential
        self.branch.return_value = "main"
        for provider in ("chatgpt", "gemini_cli"):
            self._provider(provider)
            error = self._turn(None, provider, status=503)
            self.assertEqual(error["code"], "remote_provider_main_forbidden")
            self.assertIn("rama main", error["error"])
            self.assertNotIn(self.credential, error["error"])
        self.branch.return_value = "develob"
        with patch.object(chatgpt_execution, "current_git_branch", return_value="main"):
            self._provider("chatgpt")
            error = self._turn(None, "chatgpt", status=503)
            self.assertEqual(error["code"], "remote_provider_main_forbidden")
        self.transport.send.assert_not_called()
        self.gemini_process.assert_not_called()
        self.assertFalse(self.audit.exists())

    def test_gemini_missing_executable_version_and_execution_diagnostics(self):
        self._provider("gemini_cli")
        command, self.gemini_command = self.gemini_command, None
        with patch.object(gemini_cli_execution, "known_gemini_cli_paths", return_value=()):
            error = self._turn(None, "gemini_cli", status=503)
        self.assertEqual(error["code"], "gemini_executable_not_found")
        self.assertIn("ejecutable gemini", error["error"])
        self.gemini_process.assert_not_called()
        self.gemini_command = command
        self.minimum_version = (999, 0, 0)
        error = self._turn(None, "gemini_cli", status=503)
        self.assertEqual(error["code"], "gemini_version_too_old")
        self.assertIn("versión", error["error"])
        self.assertEqual(self.gemini_process.call_count, 1)
        self.minimum_version = None
        script = self.root / "gemini_failure.py"
        script.write_text(
            "import sys\nif '--version' in sys.argv:\n    print('1.0.0')\n"
            "else:\n    sys.stderr.write(__file__ + ' fixture auth detail')\n    sys.exit(1)\n",
            encoding="utf-8",
        )
        self.gemini_command = replace(command, launcher_arguments=(str(script),))
        error = self._turn(None, "gemini_cli", status=503)
        self.assertEqual(error["code"], "gemini_execution_failed")
        self.assertIn("autenticación", error["error"])
        self.assertNotIn("fixture auth detail", error["error"])


class DefaultCharacterPackHttpTests(_HttpClient, unittest.TestCase):
    def test_complete_v2_packs_from_project_root_with_foreign_cwd(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        project = self.root / "checkout"
        module = project / "src" / "ai_workspace" / "face_style.py"
        module.parent.mkdir(parents=True)
        (project / "pyproject.toml").write_text("[project]\nname = 'test'\n", encoding="utf-8")
        packs_dir = project / ".ai-workspace" / "face" / "packs"
        names = ("anime_violet_v2", "chibi_spark_v2", "cosmic_star_v2",
                 "cyber_hud_v2", "shonen_v2_demo")
        layers = {name: name + ".svg" for name in (
            "sclera", "iris_left", "iris_right", "highlights", "eyelids", "brows",
            "mouth", "speaking_mouth", "status_indicator", "effects", "lite_sprite",
        )}
        overrides = {"happy": {"layers": {"mouth": "happy-mouth.svg"},
                               "lite_sprite": "happy-lite.svg"}}
        svg = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 240 240"><circle r="2"/></svg>'
        for name in names:
            directory = packs_dir / name
            directory.mkdir(parents=True)
            for filename in (*layers.values(), "happy-mouth.svg", "happy-lite.svg"):
                (directory / filename).write_text(svg, encoding="utf-8")
            (directory / "pack.json").write_text(json.dumps({
                "name": name, "schema_version": "2.0", "layers": layers,
                "emotion_overrides": overrides,
            }), encoding="utf-8")
        # Simulate an editable source install launched from another directory.
        # The project root is derived from the module, not from this process cwd.
        foreign = self.root / "launch"
        foreign.mkdir()
        previous = Path.cwd()
        self.addCleanup(os.chdir, previous)
        os.chdir(foreign)
        self.enterContext(patch.object(face_style, "__file__", str(module)))

        def run_cli(args, expected_code=0):
            with redirect_stdout(StringIO()) as stream:
                self.assertEqual(expected_code, cli.main(args))
            raw = stream.getvalue()
            self.assertNotIn(json.dumps(str(self.root))[1:-1], raw)
            return json.loads(raw)

        report = run_cli(["face-packs", "validate"])
        self.assertTrue(report["valid"])
        self.assertEqual(list(names), [pack["pack_id"] for pack in report["packs"]])
        self.assertEqual([], report["issues"])
        self.assertEqual([], report["warnings"])
        self.assertEqual(5, run_cli(["face-simulate", "--dry-run"])["packs_count"])
        self.assertEqual(5, run_cli(["chat-ui", "--dry-run", "--voice", "off"])["web"]["packs_count"])

        # An explicit relative path is still relative to the launch directory,
        # including an explicit spelling identical to the default. No fallback.
        missing = run_cli(["face-packs", "validate", "--packs-dir",
                           ".ai-workspace/face/packs"], expected_code=1)
        self.assertFalse(missing["valid"])
        self.assertEqual("packs_directory_missing", missing["issues"][0]["code"])
        self.assertEqual(0, run_cli(["face-simulate", "--dry-run",
                                    "--packs-dir", "missing"])["packs_count"])
        self.assertEqual(0, run_cli(["chat-ui", "--dry-run", "--voice", "off",
                                    "--packs-dir", "missing"])["web"]["packs_count"])
        registry = face_style.CharacterPackRegistry("relative-packs")
        os.chdir(project)
        self.assertEqual(foreign / "relative-packs", registry.packs_dir)
        os.chdir(foreign)

        for command in ("face-simulate", "chat-ui"):
            with self.subTest(command=command):
                args = cli.build_parser().parse_args([command, "--port", "0"])
                config = FaceSimulatorConfig(port=0, packs_dir=args.packs_dir)
                if command == "chat-ui":
                    bridge = LiveConversationBridge(FakeChat(), workspace_root=self.root,
                                                    voice_mode="off")
                    session = WebChatSession(bridge, model="local-test",
                                             expression=config.expression,
                                             workspace_manager=WorkspaceManager(self.root))
                    server = WebChatServer(config, session)
                else:
                    server = FaceSimulatorServer(config)
                with server:
                    self.server = server
                    worker = Thread(target=server.serve_forever,
                                    kwargs={"poll_interval": .02}, daemon=True)
                    worker.start()
                    try:
                        status, headers, html = self.request("GET", "/")
                        self.assertEqual(200, status)
                        self.assertIn("img-src 'self'", headers["Content-Security-Policy"])
                        self.assertIn(b'id="pack_id"', html)
                        self.assertIn(b'id="refresh-style"', html)
                        for control in (b"pack-gallery", b"packs-diagnostics", b"pack_tint_enabled",
                                        b"reset-pack-style", b"refresh-style"):
                            self.assertIn(b'id="' + control + b'"', html)
                        self.assertNotIn(b"studio-preview", html)
                        self.assertNotIn("Probar expresión".encode(), html)
                        initial_style = self.api("GET", "/api/style")
                        self.assertEqual(list(names), [
                            pack["pack_id"] for pack in initial_style["packs"]
                        ])
                        self.assertEqual(len(names), initial_style["packs_diagnostics"]["valid_count"])
                        self.assertNotIn(str(project), json.dumps(initial_style["packs_diagnostics"]))
                        for name in names:
                            status, _, body = self.request("POST", "/api/style", {
                                "render_mode": "pack", "pack_id": name,
                            }, headers={"Origin": server.url})
                            self.assertEqual(200, status)
                            selected = json.loads(body)
                            self.assertEqual("pack", selected["style"]["render_mode"])
                            self.assertEqual(name, selected["style"]["pack_id"])
                            pack = next(p for p in selected["packs"] if p["pack_id"] == name)
                            manifest = self.api("GET", "/api/packs/" + name)
                            self.assertEqual(pack["layers"], manifest["layers"])
                            self.assertEqual(pack["emotion_overrides"], manifest["emotion_overrides"])
                            self.assertEqual(set(layers), set(manifest["layers"]))
                            self.assertEqual({"mouth", "lite_sprite"},
                                             set(manifest["emotion_overrides"]["happy"]))
                            urls = (*manifest["layers"].values(),
                                    *manifest["emotion_overrides"]["happy"].values())
                            for url in urls:
                                code, headers, body = self.request("GET", url)
                                self.assertEqual(200, code)
                                self.assertEqual("image/svg+xml", headers["Content-Type"])
                                self.assertEqual("no-store", headers["Cache-Control"])
                                self.assertEqual("nosniff", headers["X-Content-Type-Options"])
                                self.assertEqual("same-origin", headers["Cross-Origin-Resource-Policy"])
                                self.assertIn("default-src 'none'", headers["Content-Security-Policy"])
                                self.assertEqual(svg.encode(), body)
                        self.assertEqual(400, self.request("POST", "/api/style",
                            {"render_mode": "eyes"}, headers={"Origin": "http://external.invalid"})[0])
                        self.assertEqual(names[-1], self.api("GET", "/api/style")["style"]["pack_id"])
                        if shutil.which("node"):
                            if command == "chat-ui":
                                script = self.request("GET", "/assets/canvas.js")[2].decode("utf-8")
                            else:
                                script = re.search(rb"<script>(.*?)</script>", html, re.S)[1].decode("utf-8")
                            self.assert_pack_selector_and_render(script, initial_style, selected, manifest)
                    finally:
                        server.shutdown()
                        worker.join(2)


    def assert_pack_selector_and_render(self, script, initial_style, selected, manifest):
        # Execute the actual shared script with the JSON returned by this server.
        # DOM and images are controlled test doubles; HTTP/MIME was tested above.
        payload = json.dumps({"initial": initial_style, "selected": selected, "manifest": manifest})
        harness = "const fixtures = " + payload + ";\n" + r"""
const assert = require("node:assert/strict");
const nodes = new Map(), drawn = [];
let selectedOnServer = false;
function node() {
  return {value: "", textContent: "", checked: false, disabled: false, hidden: false,
    options: [{}, {}], selectedIndex: 0, append() {}, setAttribute() {},
    replaceChildren(...items) { this.options = items; }};
}
function context() {
  return new Proxy({canvas: {}, drawImage(image) { if (image.src) drawn.push(image.src); }},
    {get(target, key) { return key in target ? target[key] : () => {}; }});
}
const canvasMock = {getContext: context, addEventListener() {},
  getBoundingClientRect: () => ({left:0, top:0, width:240, height:240})};
globalThis.document = {
  visibilityState: "visible", querySelector: () => canvasMock,
  getElementById(id) {
    if (!nodes.has(id)) nodes.set(id, node());
    return nodes.get(id);
  },
  createElement(kind) { return kind === "canvas" ? {getContext: context} : node(); },
  addEventListener() {}
};
globalThis.matchMedia = () => ({matches: false, addEventListener() {}});
globalThis.requestAnimationFrame = () => 1;
globalThis.cancelAnimationFrame = () => {};
globalThis.setTimeout = () => 1;
globalThis.Image = class {
  set src(value) { this.url = value; this.complete = true; this.naturalWidth = this.naturalHeight = 240; }
  get src() { return this.url; }
};
globalThis.fetch = async (route, options) => {
  if (route === "/api/style") {
    if (options.method === "POST") {
      const change = JSON.parse(options.body);
      if (change.render_mode === "pack" && Object.keys(change).length === 2) {
        assert.deepEqual(change, {render_mode:"pack", pack_id: fixtures.selected.style.pack_id});
        selectedOnServer = true;
      } else {
        assert(selectedOnServer);
        if (change.reset_pack_style === true) {
          fixtures.selected.style = {...fixtures.selected.style, eye_scale:1, eye_spacing:1,
            glow:0, pack_tint_enabled:false, eyewear:"none", headwear:"none",
            accessory_color:"#F8FAFC", background_color:"#000000", show_blush:false, show_mouth:true};
        } else {
          fixtures.selected.style = {...fixtures.selected.style, ...change};
        }
      }
    }
    return {ok:true, json:async () => selectedOnServer ? fixtures.selected : fixtures.initial};
  }
  if (route === "/api/packs/" + fixtures.selected.style.pack_id)
    return {ok:true, json:async () => fixtures.manifest};
  if (route === "/api/expression") return {ok:true, json:async () => initial};
  throw new Error("Unexpected route " + route);
};
""" + script + r"""
(async () => {
  await styleWrites;
  assert.equal($("pack_id").disabled, false);
  assert.equal($("pack-note").hidden, true);
  assert.deepEqual($("pack_id").options.slice(1).map(o => o.value),
    fixtures.initial.packs.map(p => p.pack_id));
  $("pack_id").onchange({target:{value:fixtures.selected.style.pack_id}});
  await styleWrites;
  await new Promise(setImmediate);
  assert.equal(style.render_mode, "pack");
  assert.equal($("pack_id").value, fixtures.selected.style.pack_id);
  assert.equal(packManifest.render_mode, "layered");
  $("refresh-style").onclick();
  await styleWrites;
  await new Promise(setImmediate);
  assert.equal($("pack_id").disabled, false);
  assert.equal($("pack_id").value, fixtures.selected.style.pack_id);
  apply(initial);
  assert.equal(packCards.size, fixtures.initial.packs.length);
  // Direct expression updates from the live event stream must reach the avatar.
  const live = {...initial, emotion:"happy", intensity:.6, speaking:true};
  apply(live);
  assert.equal(contract.emotion, "happy");
  assert.equal(contract.intensity, .6);
  assert.equal($("speaking").checked, true);
  assert.equal(JSON.parse($("contract").textContent).emotion, "happy");
  apply(initial);
  assert.deepEqual(contract, initial);
  for (const id of ["studio-emotion", "studio-intensity", "studio-speaking", "studio-live"]) {
    assert(!nodes.has(id), id);
  }
  updateStyle({glow:0.9});
  await styleWrites;
  $("reset-pack-style").onclick();
  await styleWrites;
  assert.equal(style.pack_id, fixtures.selected.style.pack_id);
  assert.equal(style.pack_tint_enabled, false);
  assert.equal(style.eye_scale, 1);
  const historyLength = styleHistory.entries.length;
  const prior = styleHistory.peek(-1);
  assert(prior);
  $("style-undo").onclick();
  await styleWrites;
  assert.deepEqual(style, prior);
  assert.equal(styleHistory.entries.length, historyLength);
  $("style-redo").onclick();
  await styleWrites;
  assert.equal(style.eye_scale, 1);
  assert.equal(styleHistory.entries.length, historyLength);

  style.show_mouth = true;
  currentVariants = {neutral:1};
  assert(drawPack(100, 1, stillBehavior, 0));
  for (const name of ["sclera","iris_left","iris_right","highlights","eyelids","brows",
      "mouth","status_indicator","effects"]) assert(drawn.includes(packManifest.layers[name]), name);
  drawn.length = 0;
  contract = {...contract, speaking:true};
  assert(drawPack(120, 1, stillBehavior, 0));
  assert(drawn.includes(packManifest.layers.speaking_mouth));
  style.performance_profile = "lite";
  currentVariants = {happy:1};
  contract = {...contract, speaking:false};
  drawPack(200, 1, stillBehavior, 0);
  drawn.length = 0;
  assert(drawPack(400, 1, stillBehavior, 0));
  assert(drawn.includes(packManifest.emotion_overrides.happy.lite_sprite));
  assert(drawn.includes(packManifest.emotion_overrides.happy.mouth));
  assert(drawn.includes(packManifest.layers.status_indicator));
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
        checked = subprocess.run(["node", "-"], input=harness.encode("utf-8"),
                                 capture_output=True, timeout=10)
        self.assertEqual(0, checked.returncode, checked.stderr.decode("utf-8", errors="replace"))


class WebChatConfigTests(unittest.TestCase):
    def test_gemini_resolves_and_runs_known_and_configured_launchers(self):
        gemini = gemini_cli_execution
        root = Path(self.enterContext(TemporaryDirectory()))
        workdir = root / ".ai-workspace"
        workdir.mkdir()
        self.enterContext(patch.dict(os.environ, {"APPDATA": str(root)}))
        self.enterContext(patch.object(Path, "home", return_value=root))
        if os.name == "nt":
            launcher = root / "npm" / "gemini.cmd"
            launcher.parent.mkdir()
            launcher.write_text("@echo off\necho 1.2.3\n", encoding="ascii")
            configured = root / "gemini.cmd"
            configured.write_text("@echo off\necho 1.2.4\n", encoding="ascii")
        else:
            launcher = root / ".local" / "bin" / "gemini"
            launcher.parent.mkdir(parents=True)
            target = root / "gemini-entry"
            target.write_text("#!/usr/bin/env node\n", encoding="ascii")
            target.chmod(0o700)
            try:
                launcher.symlink_to(target)
            except (NotImplementedError, PermissionError):
                self.skipTest("Gemini launcher symlinks are unavailable")
            node = launcher.parent / "node"
            node.write_text("#!/bin/sh\nprintf '1.2.3\\n'\n", encoding="ascii")
            node.chmod(0o700)
            configured = root / "gemini"
            configured.write_text("#!/bin/sh\nprintf '1.2.4\\n'\n", encoding="ascii")
            configured.chmod(0o700)
            # Limit discovery to this user's simulated install.
            self.enterContext(patch.object(
                gemini, "known_gemini_cli_paths",
                return_value=tuple(path for path in gemini.known_gemini_cli_paths()
                                   if path.is_relative_to(root)),
            ))
        config = gemini.GeminiCliConfig(
            "1.0", (1, 2, 0), root, workdir,
            gemini.GeminiCliLimits(3000, 3000, 4096, 4096, 10), (),
        )
        for settings, expected, version in (
            (config, launcher, "1.2.3"),
            (replace(config, executable_paths=(configured,)), configured, "1.2.4"),
        ):
            with self.subTest(version=version):
                command = gemini.resolve_gemini_cli(settings)
                self.assertEqual(command.executable, expected)
                environment = gemini._sanitized_environment(command.executable, include_credentials=False)
                self.assertEqual(gemini.validate_gemini_cli_version(command, settings, environment), version)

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
