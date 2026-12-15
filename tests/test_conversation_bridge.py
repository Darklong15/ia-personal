from __future__ import annotations

from contextlib import chdir, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO, StringIO
import json
from pathlib import Path
import socket
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch
import wave

from ai_workspace import FaceSimulatorConfig, FaceSimulatorServer, cli
from ai_workspace.conversation_bridge import (
    ConversationBridgeError,
    FaceExpressionClient,
    LiveConversationBridge,
    LocalChatClient,
    SoundDevicePttRecorder,
    build_live_bridge,
    parse_assistant_reply,
    run_interactive_session,
)
from ai_workspace.local_memory import LocalMemory
from ai_workspace.voice_emotion import ExpressionStateContract


VOICE_CONFIG = Path(__file__).resolve().parents[1] / "config" / "voice.toml"


def _pcm_wav(frames: int = 16) -> bytes:
    output = BytesIO()
    with wave.open(output, "wb") as wav_file:
        wav_file.setparams((1, 2, 16_000, 0, "NONE", ""))
        wav_file.writeframes(b"\x01\x00" * frames)
    return output.getvalue()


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
                "--stt-model",
                "tiny",
                "--stt-device",
                "cpu",
                "--voice",
                "off",
                "--no-face",
                "--dry-run",
            ]
            outputs = []
            with (
                patch(
                    "ai_workspace.conversation_bridge.find_spec",
                    side_effect=lambda name: object() if name == "faster_whisper" else None,
                ),
                patch("socket.socket", side_effect=AssertionError("unexpected socket")),
                patch(
                    "ai_workspace.voice_pipeline.FasterWhisperEngine",
                    side_effect=AssertionError("unexpected STT load"),
                ),
                patch.object(
                    SoundDevicePttRecorder, "record",
                    side_effect=AssertionError("unexpected audio capture"),
                ),
            ):
                for _ in range(2):
                    stream = StringIO()
                    with redirect_stdout(stream):
                        code = cli.main(arguments)
                    self.assertEqual(code, 0)
                    outputs.append(stream.getvalue())
                with redirect_stdout(StringIO()) as stream:
                    self.assertEqual(cli.main([*arguments, "--stt-model", str(root)]), 0)
                self.assertNotIn(str(root), stream.getvalue())
                self.assertEqual(json.loads(stream.getvalue())["stt"]["model"], "[redacted]")
            self.assertEqual(outputs[0], outputs[1])
            self.assertNotIn(str(root), outputs[0])
            payload = json.loads(outputs[0])
            self.assertEqual(payload["local_llm"]["model"], "override-local")
            self.assertFalse(payload["sockets_opened"])
            self.assertFalse(payload["models_loaded"])
            self.assertEqual(
                payload["stt"],
                {
                    "device": "cpu",
                    "faster_whisper_available": True,
                    "mode": "push_to_talk",
                    "model": "tiny",
                    "sounddevice_available": False,
                },
            )

    def test_mic_turn_updates_real_simulator_and_reuses_text_turn(self) -> None:
        audio = _pcm_wav()
        chat = Mock(spec=_FakeChat)
        chat.chat.return_value = '{"emotion":"happy","reply":"Hola"}'
        mic = Mock(**{"record.return_value": audio})
        stt = Mock(**{"transcribe.return_value": "  Hola desde el micrófono  "})
        output = Mock()
        with FaceSimulatorServer(FaceSimulatorConfig(host="127.0.0.1", port=0)) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                face = FaceExpressionClient(server.url)
                bridge = LiveConversationBridge(
                    chat, face_client=face, mic_recorder=mic, stt_engine=stt
                )
                with patch.object(face, "send", wraps=face.send) as send:
                    turn = bridge.process_voice_turn(output_func=output)
                self.assertTrue(turn.face_connected)
                contracts = [invocation.args[0] for invocation in send.call_args_list]
            finally:
                server.shutdown()
                thread.join(timeout=2)
        self.assertEqual(
            [(item.operational_state, item.emotion, item.speaking) for item in contracts],
            [
                ("listening", "curious", False),
                ("thinking", "thinking", False),
                ("speaking", "happy", True),
                ("idle", "happy", False),
            ],
        )
        self.assertEqual(mic.record.call_args.kwargs["max_audio_bytes"], 5_000_000)
        self.assertEqual(mic.record.call_args.kwargs["max_audio_duration_ms"], 60_000)
        stt.transcribe.assert_called_once_with(audio, language="es")
        output.assert_called_once_with("Tú (mic)> Hola desde el micrófono")
        chat.chat.assert_called_once_with("Hola desde el micrófono")

    def test_empty_capture_or_transcript_returns_to_neutral(self) -> None:
        for audio in (b"", _pcm_wav(0), _pcm_wav()):
            with self.subTest(audio_length=len(audio)):
                chat, face, mic, stt, output = Mock(), Mock(), Mock(), Mock(), Mock()
                mic.record.return_value = audio
                stt.transcribe.return_value = " \t "
                bridge = LiveConversationBridge(
                    chat, face_client=face, mic_recorder=mic, stt_engine=stt
                )
                self.assertIsNone(bridge.process_voice_turn(output_func=output))
                contracts = [invocation.args[0] for invocation in face.send.call_args_list]
                self.assertEqual([item.operational_state for item in contracts], ["listening", "idle"])
                self.assertEqual(contracts[-1].emotion, "neutral")
                self.assertFalse(contracts[-1].speaking)
                chat.chat.assert_not_called()
                if audio in (b"", _pcm_wav(0)):
                    stt.transcribe.assert_not_called()
                    output.assert_called_once_with("No se capturó audio.")
                else:
                    output.assert_called_once_with("No se detectó voz en la grabación.")

    def test_voice_errors_are_sanitized_and_repl_can_continue(self) -> None:
        for fault in ("microphone", "stt", "sounddevice"):
            with self.subTest(fault=fault), patch.dict("sys.modules", {"sounddevice": None}):
                chat, face, mic, stt = Mock(), Mock(), Mock(), Mock()
                chat.chat.return_value = '{"emotion":"happy","reply":"Continúa"}'
                mic.record.return_value = _pcm_wav()
                if fault == "microphone":
                    mic.record.side_effect = OSError("detalle privado del micrófono")
                if fault == "stt":
                    stt.transcribe.side_effect = RuntimeError("detalle privado del STT")
                bridge = LiveConversationBridge(
                    chat,
                    face_client=face,
                    mic_recorder=None if fault == "sounddevice" else mic,
                    stt_engine=stt,
                )
                commands = iter(("/mic", "texto", "/salir"))
                outputs = []
                self.assertEqual(run_interactive_session(
                    bridge, input_func=lambda _: next(commands), output_func=outputs.append
                ), 0)
                error = json.loads(outputs[0])
                self.assertEqual(
                    error["error_code"], "stt_unavailable" if fault == "stt" else "mic_unavailable"
                )
                self.assertNotIn("detalle privado", error["error"])
                self.assertIn("[voice]", error["error"])
                if fault == "sounddevice":
                    self.assertIn("sounddevice", error["error"])
                states = [invocation.args[0] for invocation in face.send.call_args_list]
                self.assertEqual(states[1].operational_state, "error")
                self.assertEqual(states[1].emotion, "concerned")
                self.assertFalse(states[1].speaking)
                chat.chat.assert_called_once_with("texto")

    def test_ptt_rejects_config_that_allows_persistence_or_passive_capture(self) -> None:
        original = VOICE_CONFIG.read_text(encoding="utf-8")
        with tempfile.TemporaryDirectory() as temp:
            config = Path(temp) / "voice.toml"
            for setting, value in (
                ("mode", '"always_on"'),
                ("persist_audio", "true"),
                ("persist_transcript", "true"),
            ):
                with self.subTest(setting=setting):
                    previous = next(line for line in original.splitlines() if line.startswith(setting))
                    config.write_text(original.replace(previous, f"{setting} = {value}"), encoding="utf-8")
                    mic, chat, face = Mock(), Mock(), Mock()
                    bridge = LiveConversationBridge(
                        chat, face_client=face, voice_config=config, mic_recorder=mic
                    )
                    with self.assertRaises(ConversationBridgeError):
                        bridge.process_voice_turn()
                    mic.record.assert_not_called()
                    chat.chat.assert_not_called()
                    contract = face.send.call_args.args[0]
                    self.assertEqual((contract.operational_state, contract.emotion), ("error", "concerned"))

    def test_mic_and_hablar_read_enter_and_never_open_output_files(self) -> None:
        def record(*, stop, on_started, **limits):
            on_started()
            self.assertTrue(stop.wait(2))
            return _pcm_wav()

        def read_only_open(path, mode="r", *args, **kwargs):
            self.assertIn(mode, {"r", "rb"}, path)
            return original_open(path, mode, *args, **kwargs)

        mic = Mock(**{"record.side_effect": record})
        stt = Mock(**{"transcribe.return_value": "En memoria"})
        chat = Mock(**{"chat.return_value": "Listo"})
        bridge = LiveConversationBridge(
            chat, voice_config=VOICE_CONFIG, mic_recorder=mic, stt_engine=stt
        )
        commands = iter(("/mic", "", "/hablar", "", "/salir"))
        output = Mock()
        original_open = Path.open
        with tempfile.TemporaryDirectory() as temp, chdir(temp):
            with (
                patch.object(Path, "open", read_only_open),
                patch("builtins.open", side_effect=AssertionError("unexpected file open")),
                patch("tempfile.NamedTemporaryFile", side_effect=AssertionError("unexpected temporary file")),
            ):
                self.assertEqual(run_interactive_session(
                    bridge, input_func=lambda _: next(commands), output_func=output
                ), 0)
            self.assertEqual(list(Path(temp).iterdir()), [])
        self.assertEqual(mic.record.call_count, 2)
        self.assertEqual(chat.chat.call_args_list, [call("En memoria"), call("En memoria")])
        self.assertEqual(output.call_args_list, [
            call("Grabando... presiona Enter para detener"),
            call("Tú (mic)> En memoria"),
            call("IA [neutral]> Listo"),
        ] * 2)

    def test_stt_cli_settings_are_lazy_cached_and_replaced_by_repl_command(self) -> None:
        mic = Mock(**{"record.return_value": _pcm_wav()})
        chat = Mock(**{"chat.return_value": "Listo"})
        with patch("ai_workspace.voice_pipeline.FasterWhisperEngine") as factory:
            bridge = LiveConversationBridge(
                chat, mic_recorder=mic, stt_model_override="tiny", stt_device_override="cpu"
            )
            factory.assert_not_called()
            factory.return_value.transcribe.return_value = "Hola"
            commands = iter(("/mic", "/hablar", "/stt small", "/mic", "/salir"))
            self.assertEqual(run_interactive_session(
                bridge, input_func=lambda _: next(commands), output_func=Mock()
            ), 0)
            self.assertEqual(factory.call_args_list, [
                call("tiny", device="cpu", local_files_only=True),
                call("small", device="cpu", local_files_only=True),
            ])

    def test_sounddevice_recorder_bounds_wav_by_size_and_duration(self) -> None:
        class CallbackAbort(Exception):
            pass

        assert_raises = self.assertRaises

        class FakeStream:
            def __init__(self, **settings):
                self.settings = settings

            def __enter__(self):
                with assert_raises(CallbackAbort):
                    self.settings["callback"](b"\x01\x00" * 64, 64, None, False)
                return self

            def __exit__(self, *args):
                pass

        for max_bytes, max_ms, frames in ((50, 1_000, 3), (1_000, 2, 32)):
            with self.subTest(max_bytes=max_bytes, max_ms=max_ms):
                stream_factory = Mock(side_effect=FakeStream)
                fake_module = SimpleNamespace(
                    RawInputStream=stream_factory, CallbackAbort=CallbackAbort
                )
                stop = threading.Event()
                with (
                    patch.dict("sys.modules", {"sounddevice": fake_module}),
                    patch("ai_workspace.conversation_bridge.monotonic", return_value=0),
                ):
                    audio = SoundDevicePttRecorder().record(
                        max_audio_bytes=max_bytes, max_audio_duration_ms=max_ms, stop=stop
                    )
                self.assertTrue(stop.is_set())
                self.assertEqual(audio, _pcm_wav(frames))
                self.assertEqual(stream_factory.call_args.kwargs["dtype"], "int16")

    def test_capture_deadline_closes_stream_before_enter_and_transcription(self) -> None:
        stream_closed = threading.Event()
        release_enter = threading.Event()
        commands = iter(("/mic", "/salir"))

        def terminal_read(prompt):
            if prompt:
                return next(commands)
            if not release_enter.wait(2):
                raise EOFError
            return ""

        def transcribe(audio, *, language):
            self.assertTrue(stream_closed.is_set())
            self.assertFalse(release_enter.is_set())
            self.assertEqual(audio, _pcm_wav(1))
            return "Hola"

        def display(line):
            if line == "IA [neutral]> Listo":
                release_enter.set()

        class FakeStream:
            def __init__(self, *, callback, **settings):
                self.callback = callback

            def __enter__(self):
                self.callback(b"\x01\x00", 1, None, False)
                return self

            def __exit__(self, *args):
                stream_closed.set()

        fake_module = SimpleNamespace(RawInputStream=FakeStream)
        stt = Mock()
        stt.transcribe.side_effect = transcribe
        chat = Mock()
        chat.chat.return_value = "Listo"
        bridge = LiveConversationBridge(chat, stt_engine=stt)
        with (
            patch.dict("sys.modules", {"sounddevice": fake_module}),
            patch("ai_workspace.conversation_bridge.monotonic", side_effect=(0, 0, 61)),
        ):
            self.assertEqual(run_interactive_session(
                bridge, input_func=terminal_read, output_func=display
            ), 0)
        self.assertTrue(release_enter.is_set())
        chat.chat.assert_called_once_with("Hola")


if __name__ == "__main__":
    unittest.main()
