from __future__ import annotations

from contextlib import redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import StringIO
import json
from pathlib import Path
import socket
import tempfile
import threading
import unittest

from ai_workspace import cli
from ai_workspace.conversation_bridge import (
    ConversationBridgeError,
    FaceExpressionClient,
    LiveConversationBridge,
    LocalChatClient,
    build_live_bridge,
    parse_assistant_reply,
    run_interactive_session,
)
from ai_workspace.local_memory import LocalMemory
from ai_workspace.voice_emotion import ExpressionStateContract


def _write_llm_config(path: Path, port: int, host: str = "127.0.0.1") -> None:
    path.write_text(
        "\n".join(
            (
                "[local_llm]",
                'version = "1.0"',
                f'host = "{host}"',
                f"port = {port}",
                'model = "test-local"',
                "request_timeout_ms = 1000",
                "total_timeout_ms = 2000",
                "max_input_bytes = 100000",
                "max_output_bytes = 100000",
                "max_output_tokens = 128",
                "max_retries = 0",
                "initial_backoff_ms = 10",
                "max_backoff_ms = 10",
                "",
            )
        ),
        encoding="utf-8",
    )


class _ExpressionHandler(BaseHTTPRequestHandler):
    server: "_ExpressionServer"

    def log_message(self, format: str, *args: object) -> None:
        pass

    def do_POST(self) -> None:
        if self.path != "/api/expression":
            self.send_response(404)
            self.end_headers()
            return
        size = int(self.headers["Content-Length"])
        contract = ExpressionStateContract.from_dict(
            json.loads(self.rfile.read(size).decode("utf-8"))
        )
        self.server.contracts.append(contract)
        body = json.dumps(contract.to_dict()).encode("ascii")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class _ExpressionServer(ThreadingHTTPServer):
    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _ExpressionHandler)
        self.contracts: list[ExpressionStateContract] = []


class _ChatHandler(BaseHTTPRequestHandler):
    server: "_ChatServer"

    def log_message(self, format: str, *args: object) -> None:
        pass

    def do_POST(self) -> None:
        size = int(self.headers["Content-Length"])
        self.server.requests.append(
            json.loads(self.rfile.read(size).decode("utf-8"))
        )
        body = json.dumps(
            {
                "choices": [
                    {
                        "message": {
                            "content": '{"emotion":"curious","reply":"Listo"}'
                        }
                    }
                ]
            }
        ).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class _ChatServer(ThreadingHTTPServer):
    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _ChatHandler)
        self.requests: list[dict[str, object]] = []


class _ServerContext:
    def __init__(self, server: ThreadingHTTPServer) -> None:
        self.server = server
        self.thread = threading.Thread(target=server.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self.server

    def __exit__(self, *args: object) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)


class _FakeChat:
    def __init__(self, response: str = '{"emotion":"happy","reply":"Hola"}') -> None:
        self.response = response
        self.reset_count = 0
        self.model = "initial"

    def chat(self, prompt: str) -> str:
        return self.response

    def reset(self) -> None:
        self.reset_count += 1

    def set_model(self, model: str) -> None:
        self.model = model


class _FailingChat(_FakeChat):
    def chat(self, prompt: str) -> str:
        raise OSError("offline")


class _FakeTts:
    backend = "fake"

    def __init__(self) -> None:
        self.texts: list[str] = []

    def synthesize(self, text: str, **kwargs: object) -> bytes:
        self.texts.append(text)
        return b"RIFF-memory-wav"


class ConversationBridgeTests(unittest.TestCase):
    def test_non_loopback_hosts_are_rejected(self) -> None:
        with self.assertRaises(ConversationBridgeError):
            FaceExpressionClient("http://example.invalid:8766")
        with tempfile.TemporaryDirectory() as temp:
            config = Path(temp) / "local_llm.toml"
            _write_llm_config(config, 11434, host="example.invalid")
            with self.assertRaises(ConversationBridgeError):
                LocalChatClient(config)

    def test_parse_assistant_reply_variants_fail_closed(self) -> None:
        valid = parse_assistant_reply(
            '{"emotion":"happy","reply":"Respuesta"}'
        )
        self.assertEqual((valid.emotion, valid.reply), ("happy", "Respuesta"))
        self.assertFalse(valid.fallback_applied)

        wrapped = parse_assistant_reply(
            'Texto previo {"emotion":"curious","reply":"Dentro"} final'
        )
        self.assertEqual((wrapped.emotion, wrapped.reply), ("curious", "Dentro"))
        self.assertFalse(wrapped.fallback_applied)

        plain = parse_assistant_reply("Solo texto")
        self.assertEqual((plain.emotion, plain.reply), ("neutral", "Solo texto"))
        self.assertTrue(plain.fallback_applied)

        unknown = parse_assistant_reply(
            '{"emotion":"invented","reply":"Seguro"}'
        )
        self.assertEqual(unknown.emotion, "neutral")
        self.assertTrue(unknown.fallback_applied)

    def test_exact_face_state_sequence_and_llm_error(self) -> None:
        with _ServerContext(_ExpressionServer()) as server:
            face = FaceExpressionClient(
                f"http://127.0.0.1:{server.server_port}"
            )
            bridge = LiveConversationBridge(_FakeChat(), face_client=face)
            result = bridge.process_turn("Hola")
            self.assertTrue(result.face_connected)
            self.assertEqual(
                [item.operational_state for item in server.contracts],
                ["thinking", "speaking", "idle"],
            )
            self.assertEqual(
                [item.emotion for item in server.contracts],
                ["thinking", "happy", "happy"],
            )
            self.assertEqual(
                [item.speaking for item in server.contracts],
                [False, True, False],
            )

            server.contracts.clear()
            failing = LiveConversationBridge(_FailingChat(), face_client=face)
            with self.assertRaises(ConversationBridgeError):
                failing.process_turn("Falla")
            self.assertEqual(
                [item.operational_state for item in server.contracts],
                ["thinking", "error"],
            )
            self.assertEqual(server.contracts[-1].emotion, "concerned")
            self.assertFalse(server.contracts[-1].speaking)

    def test_face_offline_degrades_without_stopping_chat(self) -> None:
        probe = socket.socket()
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
        probe.close()
        bridge = LiveConversationBridge(
            _FakeChat(),
            face_client=FaceExpressionClient(f"http://127.0.0.1:{port}"),
        )
        result = bridge.process_turn("Continúa")
        self.assertEqual(result.reply, "Hola")
        self.assertFalse(result.face_connected)

    def test_memory_context_is_injected_without_chat_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as temp, _ServerContext(
            _ChatServer()
        ) as server:
            root = Path(temp)
            project = root / "project"
            project.mkdir()
            (project / "PROJECT_CONTEXT.md").write_text(
                "# Contexto visible\nDecisión local.", encoding="utf-8"
            )
            memory_root = root / "memory"
            LocalMemory(memory_root, "demo").index_markdown(project)
            before = {
                path.relative_to(memory_root): path.read_bytes()
                for path in memory_root.rglob("*")
                if path.is_file()
            }
            config = root / "local_llm.toml"
            _write_llm_config(config, server.server_port)
            bridge = build_live_bridge(
                local_llm_config=config,
                voice_config=root / "unused.toml",
                workspace="demo",
                memory_root=memory_root,
                face_enabled=False,
                workspace_root=root,
            )
            result = bridge.process_turn("Usa contexto")
            self.assertEqual(result.reply, "Listo")
            system_prompt = server.requests[0]["messages"][0]["content"]
            self.assertIn("PROJECT_CONTEXT.md", system_prompt)
            after = {
                path.relative_to(memory_root): path.read_bytes()
                for path in memory_root.rglob("*")
                if path.is_file()
            }
            self.assertEqual(before, after)
            self.assertEqual(len(bridge.chat_client.history), 2)

    def test_voice_audio_stays_in_memory_and_repl_commands_work(self) -> None:
        fake_tts = _FakeTts()
        played: list[bytes] = []
        chat = _FakeChat()
        bridge = LiveConversationBridge(
            chat,
            voice_mode="piper",
            tts_engine_factory=lambda mode: fake_tts,
            audio_player=played.append,
        )
        result = bridge.process_turn("Habla")
        self.assertTrue(result.voice_played)
        self.assertEqual(fake_tts.texts, ["Hola"])
        self.assertEqual(played, [b"RIFF-memory-wav"])

        commands = iter(("/voice off", "/emotion curious", "/reset", "/salir"))
        outputs: list[str] = []
        code = run_interactive_session(
            bridge,
            input_func=lambda prompt: next(commands),
            output_func=outputs.append,
        )
        self.assertEqual(code, 0)
        self.assertEqual(bridge.voice_mode, "off")
        self.assertEqual(chat.reset_count, 1)
        self.assertIsNone(bridge.emotion_override)
        self.assertIn("emotion=curious", outputs)

    def test_cli_dry_run_is_deterministic_and_sanitized(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            config = root / "local_llm.toml"
            _write_llm_config(config, 11434)
            arguments = [
                "chat-live",
                "--local-llm-config",
                str(config),
                "--model",
                "override-local",
                "--voice",
                "off",
                "--no-face",
                "--dry-run",
            ]
            outputs = []
            for _ in range(2):
                stream = StringIO()
                with redirect_stdout(stream):
                    code = cli.main(arguments)
                self.assertEqual(code, 0)
                outputs.append(stream.getvalue())
            self.assertEqual(outputs[0], outputs[1])
            self.assertNotIn(str(root), outputs[0])
            payload = json.loads(outputs[0])
            self.assertEqual(payload["local_llm"]["model"], "override-local")
            self.assertFalse(payload["sockets_opened"])
            self.assertFalse(payload["models_loaded"])


if __name__ == "__main__":
    unittest.main()
