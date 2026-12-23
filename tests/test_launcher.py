from __future__ import annotations

import contextlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import io
import json
import os
import subprocess
from threading import Thread
import unittest
from unittest.mock import MagicMock, Mock, patch

from ai_workspace.cli import main
from ai_workspace.launcher import (
    LauncherError,
    OllamaStatus,
    check_port_available,
    ensure_ollama_running,
    prepare_launch_plan,
    probe_ollama,
    select_best_model,
)


@contextlib.contextmanager
def fake_ollama(payload: bytes, status: int = 200):
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append(self.path)
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            if status == 302:
                self.send_header("Location", "/other")
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args):
            pass

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        worker.start()
        try:
            yield server.server_port, requests
        finally:
            server.shutdown()
            worker.join(timeout=1)


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class ProbeTests(unittest.TestCase):
    def test_direct_loopback_sanitizes_names_and_ignores_environment_proxy(self):
        payload = json.dumps({"models": [
            {"name": "qwen2.5:7b"},
            {"name": "llama3.2:latest"},
            {"name": "qwen2.5:7b"},
            {"name": "person@example.invalid"},
            {"name": "/private/path"},
            {"name": "bad\nmodel"},
            {"name": 42},
            None,
        ]}).encode()
        with fake_ollama(payload) as (port, requests), patch.dict(
            os.environ, {"HTTP_PROXY": "http://127.0.0.1:1", "ALL_PROXY": "http://127.0.0.1:1"},
        ):
            ready, names = probe_ollama(port=port)
        self.assertTrue(ready)
        self.assertEqual(["qwen2.5:7b", "llama3.2:latest"], names)
        self.assertEqual(["/api/tags"], requests)

    def test_no_redirect_or_raw_error_body(self):
        with fake_ollama(b'{"models":[]}', status=302) as (port, requests):
            self.assertEqual((False, []), probe_ollama(port=port))
        self.assertEqual(["/api/tags"], requests)
        with fake_ollama(b"not JSON") as (port, _):
            self.assertEqual((False, []), probe_ollama(port=port))

    def test_non_loopback_and_invalid_port_rejected_before_network(self):
        with patch("ai_workspace.launcher.HTTPConnection") as connection:
            for host in ("localhost", "::1", "127.0.0.2", "0.0.0.0", "example.invalid"):
                with self.subTest(host=host), self.assertRaises(LauncherError) as caught:
                    probe_ollama(host)
                self.assertEqual("invalid_host", caught.exception.code)
            with self.assertRaises(LauncherError):
                probe_ollama(port=0)
            connection.assert_not_called()

    def test_port_occupied_by_listener(self):
        with fake_ollama(b'{"models":[]}') as (port, _):
            self.assertFalse(check_port_available(port=port))

    def test_port_available_on_free_loopback_port(self):
        import socket
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            free_port = sock.getsockname()[1]
        self.assertTrue(check_port_available(port=free_port))


class ModelSelectionTests(unittest.TestCase):
    def test_explicit_exact_and_family(self):
        installed = ["qwen2.5:7b", "llama3.2:latest", "custom:2b"]
        self.assertEqual(("custom:2b", True), select_best_model(installed, "custom:2b"))
        self.assertEqual(("llama3.2:latest", True), select_best_model(installed, "llama3.2"))
        self.assertEqual(("custom:2b", True), select_best_model(installed, "custom:latest"))

    def test_order_missing_preference_and_no_models(self):
        installed = ["other", "llama3.2:3b", "qwen2.5:7b", "qwen2.5-coder:7b"]
        self.assertEqual(("qwen2.5-coder:7b", True), select_best_model(installed))
        self.assertEqual(("qwen2.5-coder:7b", True), select_best_model(installed, "missing"))
        self.assertEqual(("other", True), select_best_model(["other", "another"]))
        self.assertEqual(("qwen2.5:7b", False), select_best_model([]))
        self.assertEqual(("qwen2.5:7b", True), select_best_model(
            ["custom:70b", "qwen2.5:7b"], "custom:7b",
        ))


class EnsureOllamaTests(unittest.TestCase):
    def setUp(self):
        self.which = Mock(return_value="ollama")
        self.process = Mock()
        self.process.poll.return_value = None
        self.popen = Mock(return_value=self.process)
        self.clock = FakeClock()

    def ensure(self, probe, **kwargs):
        return ensure_ollama_running(
            probe=probe, which=self.which, popen=self.popen,
            monotonic=self.clock.monotonic, sleep=self.clock.sleep, **kwargs,
        )

    def test_already_running(self):
        probe = Mock(return_value=(True, ["llama3.2"]))
        status = self.ensure(probe)
        self.assertEqual(OllamaStatus(True, False, ("llama3.2",)), status)
        self.which.assert_not_called()
        self.popen.assert_not_called()

    def test_no_auto_start(self):
        status = self.ensure(Mock(return_value=(False, [])), auto_start=False)
        self.assertFalse(status.ready)
        self.assertFalse(status.started)
        self.which.assert_not_called()
        self.popen.assert_not_called()

    def test_auto_start_is_detached_and_forces_literal_loopback(self):
        probe = Mock(side_effect=[(False, []), (False, []), (True, ["qwen2.5:7b"])])
        with patch.dict(os.environ, {
            "OLLAMA_HOST": "0.0.0.0:11434", "HTTP_PROXY": "http://127.0.0.1:1",
        }):
            status = self.ensure(probe, port=11555)
        self.assertEqual(OllamaStatus(True, True, ("qwen2.5:7b",)), status)
        self.which.assert_called_once_with("ollama")
        args, kwargs = self.popen.call_args
        self.assertEqual((["ollama", "serve"],), args)
        self.assertFalse(kwargs["shell"])
        self.assertEqual("127.0.0.1:11555", kwargs["env"]["OLLAMA_HOST"])
        self.assertNotIn("HTTP_PROXY", kwargs["env"])
        for stdio in ("stdin", "stdout", "stderr"):
            self.assertEqual(subprocess.DEVNULL, kwargs[stdio])
        if os.name == "nt":
            self.assertTrue(kwargs["creationflags"] & subprocess.DETACHED_PROCESS)
        else:
            self.assertTrue(kwargs["start_new_session"])
        self.assertTrue(all(call.args == ("127.0.0.1", 11555) for call in probe.call_args_list))

    def test_executable_absent(self):
        self.which.return_value = None
        status = self.ensure(Mock(return_value=(False, [])))
        self.assertFalse(status.ready)
        self.assertFalse(status.started)
        self.assertIn("ejecutable", status.warning)
        self.popen.assert_not_called()

    def test_timeout_is_bounded_and_degrades(self):
        probe = Mock(return_value=(False, []))
        status = self.ensure(probe, startup_timeout_s=0.7)
        self.assertFalse(status.ready)
        self.assertTrue(status.started)
        self.assertIn("tiempo", status.warning)
        self.assertAlmostEqual(0.7, self.clock.now)
        self.assertLessEqual(probe.call_args.kwargs["timeout_s"], 0.2)

    def test_spawn_error_and_early_exit_are_safe(self):
        probe = Mock(return_value=(False, []))
        self.popen.side_effect = OSError("private details")
        status = self.ensure(probe)
        self.assertFalse(status.started)
        self.assertNotIn("private details", status.warning)
        self.popen.side_effect = None
        self.process.poll.return_value = 1
        status = self.ensure(probe)
        self.assertTrue(status.started)
        self.assertFalse(status.ready)
        self.assertIn("terminó", status.warning)


class LaunchPlanTests(unittest.TestCase):
    def test_port_fallback_and_no_available_ports(self):
        with patch("ai_workspace.launcher.ensure_ollama_running", return_value=OllamaStatus(
            True, False, ("qwen2.5:7b",),
        )), patch("ai_workspace.launcher.check_port_available", side_effect=[False, True]):
            plan = prepare_launch_plan()
        self.assertEqual(8767, plan["port"])
        self.assertEqual("http://127.0.0.1:8767", plan["url"])
        self.assertIn("port_in_use", plan["warnings"][0])
        with patch("ai_workspace.launcher.ensure_ollama_running", return_value=OllamaStatus(
            True, False,
        )), patch("ai_workspace.launcher.check_port_available", return_value=False):
            with self.assertRaises(LauncherError) as caught:
                prepare_launch_plan()
        self.assertEqual("port_in_use", caught.exception.code)

    def test_dry_run_json_uses_no_server_browser_or_subprocess(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output), patch(
            "ai_workspace.launcher.probe_ollama", return_value=(False, []),
        ) as probe, patch(
            "ai_workspace.launcher.check_port_available", return_value=True,
        ), patch("ai_workspace.launcher.socket.socket") as sockets, patch(
            "ai_workspace.launcher.shutil.which",
        ) as which, patch("ai_workspace.launcher.subprocess.Popen") as popen, patch(
            "ai_workspace.cli.WebChatServer",
        ) as server, patch("ai_workspace.cli._open_face_browser") as browser:
            code = main(["launch", "--dry-run", "--json", "--voice", "piper"])
        self.assertEqual(0, code)
        plan = json.loads(output.getvalue())
        self.assertEqual("http://127.0.0.1:8766", plan["url"])
        self.assertFalse(plan["ollama_ready"])
        self.assertFalse(plan["ollama_started"])
        self.assertFalse(plan["model_installed"])
        self.assertEqual("qwen2.5:7b", plan["selected_model"])
        self.assertEqual("piper", plan["voice"])
        probe.assert_called_once()
        for mocked in (which, popen, server, browser, sockets):
            mocked.assert_not_called()

    def test_normal_launch_delegates_to_chat_ui_with_selected_model_and_port(self):
        with patch("ai_workspace.launcher.probe_ollama", return_value=(True, ["llama3.2:latest"])), patch(
            "ai_workspace.launcher.check_port_available", side_effect=[False, True],
        ), patch("ai_workspace.cli._run_chat_ui", return_value=0) as chat, patch(
            "ai_workspace.launcher.subprocess.Popen",
        ) as popen:
            code = main(["launch", "--model", "llama3.2", "--voice", "v14", "--no-browser", "--no-auto-ollama"])
        self.assertEqual(0, code)
        args = chat.call_args.args[0]
        self.assertEqual("chat-ui", args.command)
        self.assertEqual("127.0.0.1", args.host)
        self.assertEqual(8767, int(args.port))
        self.assertEqual("llama3.2:latest", args.model)
        self.assertEqual("v14", args.voice)
        self.assertTrue(args.no_browser)
        self.assertTrue(chat.call_args.kwargs["launch_plan"]["ollama_ready"])
        popen.assert_not_called()

    def test_normal_launch_without_ollama_builds_existing_chat_without_browser(self):
        output = io.StringIO()
        server = MagicMock()
        with contextlib.redirect_stdout(output), patch(
            "ai_workspace.launcher.probe_ollama", return_value=(False, []),
        ), patch("ai_workspace.launcher.check_port_available", return_value=True), patch(
            "ai_workspace.cli.WebChatServer", return_value=server,
        ) as factory, patch("ai_workspace.cli._open_face_browser") as browser, patch(
            "ai_workspace.launcher.subprocess.Popen",
        ) as popen:
            code = main(["launch", "--no-browser", "--no-auto-ollama", "--json"])
        self.assertEqual(0, code)
        factory.assert_called_once()
        self.assertEqual("127.0.0.1", factory.call_args.args[0].host)
        self.assertEqual("qwen2.5:7b", factory.call_args.args[1].model)
        server.__enter__.return_value.serve_forever.assert_called_once()
        browser.assert_not_called()
        popen.assert_not_called()
        plan = json.loads(output.getvalue())
        self.assertFalse(plan["ollama_ready"])
        self.assertFalse(plan["model_installed"])

    def test_invalid_host_is_sanitized_in_cli(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output), patch(
            "ai_workspace.launcher.probe_ollama",
        ) as probe:
            code = main(["launch", "--host", "example.invalid", "--dry-run", "--json"])
        self.assertEqual(2, code)
        self.assertEqual("invalid_host", json.loads(output.getvalue())["error"])
        self.assertNotIn("example.invalid", output.getvalue())
        probe.assert_not_called()


if __name__ == "__main__":
    unittest.main()
