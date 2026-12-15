from contextlib import redirect_stdout
from http.client import HTTPConnection
from io import StringIO
import json
import threading
import unittest
from unittest.mock import patch

from ai_workspace import (
    EMOTION_CATALOG,
    OPERATIONAL_STATES,
    ExpressionStateContract,
    FaceSimulatorConfig,
    FaceSimulatorError,
    FaceSimulatorServer,
    create_expression_state,
)
from ai_workspace.cli import main
from ai_workspace.face_simulator import MAX_EXPRESSION_BYTES


EXPRESSION_PATH = "/api/expression"


class FaceSimulatorConfigTests(unittest.TestCase):
    def test_only_literal_loopback_hosts_are_allowed(self) -> None:
        for host in ("0.0.0.0", "::", "192.168.1.5", "8.8.8.8", "localhost"):
            with self.subTest(host=host):
                with self.assertRaisesRegex(
                    FaceSimulatorError, r"^host must be 127\.0\.0\.1 or ::1$"
                ):
                    FaceSimulatorConfig(host=host)
        self.assertEqual("127.0.0.1", FaceSimulatorConfig().host)
        self.assertEqual("[::1]", FaceSimulatorConfig(host="::1").url_host)

    def test_port_validation(self) -> None:
        for port in (-1, 65536, True, "8766"):
            with self.subTest(port=port):
                with self.assertRaisesRegex(
                    FaceSimulatorError, "^port is outside the allowed range$"
                ):
                    FaceSimulatorConfig(port=port)
        self.assertEqual(0, FaceSimulatorConfig(port=0).port)
        self.assertEqual(65535, FaceSimulatorConfig(port=65535).port)


class FaceSimulatorHttpTests(unittest.TestCase):
    def setUp(self) -> None:
        self.server = FaceSimulatorServer(FaceSimulatorConfig(port=0))
        self.addCleanup(self.server.server_close)
        thread = threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        )
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)

    def request(self, method, path, body=None, headers=None):
        connection = HTTPConnection("127.0.0.1", self.server.server_port, timeout=3)
        try:
            connection.request(method, path, body=body, headers=headers or {})
            response = connection.getresponse()
            return response.status, response.getheader("Content-Type"), response.read()
        finally:
            connection.close()

    def post(self, payload):
        return self.request(
            "POST", EXPRESSION_PATH, json.dumps(payload),
            {"Content-Type": "application/json"},
        )

    def test_html_is_self_contained_and_contains_the_full_catalog(self) -> None:
        status, content_type, body = self.request("GET", "/")
        self.assertEqual(200, status)
        self.assertEqual("text/html; charset=utf-8", content_type)
        html = body.decode("utf-8")
        self.assertIn('<canvas width="240" height="240"', html)
        self.assertIn("requestAnimationFrame(render)", html)
        self.assertIn("#000000", html)
        self.assertNotRegex(html, r"https?://|(?:src|href)\s*=\s*['\"]//")
        for label in (*EMOTION_CATALOG, *OPERATIONAL_STATES):
            with self.subTest(label=label):
                self.assertIn(f'"{label}"', html)

    def test_get_and_post_preserve_the_versioned_contract(self) -> None:
        status, content_type, body = self.request("GET", EXPRESSION_PATH)
        self.assertEqual(200, status)
        self.assertEqual("application/json", content_type)
        self.assertEqual(
            create_expression_state(operational_state="idle").to_dict(), json.loads(body)
        )
        state = create_expression_state(
            operational_state="speaking", emotion="happy", intensity=1.0,
            transition_ms=1000, speaking=True,
        ).to_dict()
        state["intensity"] = 1
        status, _, body = self.post(state)
        self.assertEqual(200, status)
        parsed = ExpressionStateContract.from_dict(json.loads(body))
        self.assertEqual(state, parsed.to_dict())
        self.assertIs(type(parsed.intensity), float)
        self.assertEqual(body, self.request("GET", EXPRESSION_PATH)[2])

    def test_unknown_emotion_degrades_to_neutral(self) -> None:
        status, _, body = self.post(
            {"operational_state": "thinking", "emotion": "uncatalogued expression"}
        )
        self.assertEqual(200, status)
        self.assertEqual(
            {
                "schema_version": "1.0",
                "operational_state": "thinking",
                "emotion": "neutral",
                "intensity": 0.5,
                "transition_ms": 250,
                "speaking": False,
                "fallback_applied": True,
            },
            json.loads(body),
        )
        self.assertEqual(body, self.request("GET", EXPRESSION_PATH)[2])

    def test_invalid_payloads_are_sanitized_and_leave_state_intact(self) -> None:
        previous = self.request("GET", EXPRESSION_PATH)[2]
        for changes in (
            {"transcript": "untrusted text"},
            {"emotion": "x" * MAX_EXPRESSION_BYTES},
            {"emotion": ["happy"]},
            {"operational_state": "untrusted state"},
            {"schema_version": "2.0"},
            {"intensity": True},
            {"intensity": float("nan")},
            {"transition_ms": 99},
            {"speaking": 1},
            {"fallback_applied": 1},
        ):
            with self.subTest(fields=list(changes)):
                status, _, body = self.post({"operational_state": "idle"} | changes)
                self.assertEqual(400, status)
                self.assertEqual({"error": "invalid request"}, json.loads(body))
        for body in ("[]", "incomplete", '{"operational_state":"idle","emotion":"wink","emotion":"sad"}'):
            with self.subTest(body=body):
                status, _, payload = self.request(
                    "POST", EXPRESSION_PATH, body, {"Content-Type": "application/json"}
                )
                self.assertEqual(400, status)
                self.assertEqual({"error": "invalid request"}, json.loads(payload))
        self.assertEqual(previous, self.request("GET", EXPRESSION_PATH)[2])

    def test_browser_requests_must_be_same_origin_json(self) -> None:
        valid_body = json.dumps({"operational_state": "completed"})
        for headers in (
            {"Origin": "null", "Content-Type": "application/json"},
            {"Host": "external.invalid", "Content-Type": "application/json"},
            {"Content-Type": "text/plain"},
        ):
            with self.subTest(headers=headers):
                status, _, body = self.request("POST", EXPRESSION_PATH, valid_body, headers)
                self.assertEqual(400, status)
                self.assertEqual({"error": "invalid request"}, json.loads(body))
        status, _, _ = self.request(
            "POST", EXPRESSION_PATH, valid_body,
            {"Origin": self.server.url, "Content-Type": "application/json"},
        )
        self.assertEqual(200, status)


class FaceSimulatorCliTests(unittest.TestCase):
    def test_dry_run_is_deterministic_and_opens_no_socket_or_browser(self) -> None:
        args = [
            "face-simulate", "--dry-run", "--host", "::1", "--port", "0",
            "--state", "speaking", "--emotion", "unknown",
        ]
        outputs = []
        with (
            patch("socket.socket", side_effect=AssertionError("unexpected socket")),
            patch("webbrowser.open", side_effect=AssertionError("unexpected browser")),
        ):
            for _ in range(2):
                stream = StringIO()
                with redirect_stdout(stream):
                    self.assertEqual(0, main(args))
                outputs.append(stream.getvalue())
        self.assertEqual(outputs[0], outputs[1])
        self.assertEqual(
            {
                "host": "::1",
                "port": 0,
                "expression": create_expression_state(
                    operational_state="speaking", emotion="unknown"
                ).to_dict(),
            },
            json.loads(outputs[0]),
        )

    def test_dry_run_errors_are_sanitized(self) -> None:
        for args, message in (
            (["--host", "untrusted.invalid"], "host must be 127.0.0.1 or ::1"),
            (["--port", "untrusted"], "port must be an integer"),
            (["--state", "untrusted"], "operational_state is invalid"),
        ):
            with self.subTest(args=args), redirect_stdout(StringIO()) as stream:
                self.assertEqual(2, main(["face-simulate", "--dry-run", *args]))
                self.assertEqual({"error": message}, json.loads(stream.getvalue()))

    def test_no_browser_starts_server_without_opening_browser(self) -> None:
        with (
            patch("ai_workspace.cli.FaceSimulatorServer") as server_class,
            patch("ai_workspace.cli._open_face_browser") as open_browser,
            redirect_stdout(StringIO()) as stream,
        ):
            server = server_class.return_value.__enter__.return_value
            server.url = "http://127.0.0.1:8766"
            self.assertEqual(0, main(["face-simulate", "--no-browser"]))
        server_class.assert_called_once_with(FaceSimulatorConfig())
        server.serve_forever.assert_called_once_with()
        open_browser.assert_not_called()
        self.assertEqual({"url": server.url}, json.loads(stream.getvalue()))


if __name__ == "__main__":
    unittest.main()
