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

from ai_workspace import AuditableMemoryStore, FaceSimulatorConfig, FaceSimulatorServer, cli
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
from ai_workspace.voice_emotion import ExpressionStateContract, create_expression_state
from ai_workspace.web_chat_ui import WebChatSession
from ai_workspace.workspace_manager import WorkspaceManager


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


def _write_skill(root: Path, name: str, instructions: str) -> None:
    directory = root / name
    directory.mkdir(parents=True)
    (directory / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: Design clear technical diagrams.\n---\n\n"
        f"{instructions}\n",
        encoding="utf-8",
    )


class LiveContextTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.config = self.root / "llm.toml"
        _write_llm_config(self.config, 11434)
        self.transport = Mock()
        self.transport.getresponse.return_value.status = 200
        self.transport.getresponse.return_value.read.return_value = json.dumps({
            "choices": [{"message": {"content": '{"emotion":"neutral","reply":"Listo"}'}}]
        }).encode("utf-8")
        self.enterContext(patch("socket.socket", side_effect=AssertionError("unexpected socket")))

    def bridge(self, *, workspace_summary: str = "", **options) -> LiveConversationBridge:
        client = LocalChatClient(
            self.config,
            workspace_root=self.root,
            memory_context=workspace_summary,
            connection_factory=Mock(return_value=self.transport),
        )
        return LiveConversationBridge(client, workspace_root=self.root, **options)

    def repl(self, bridge: LiveConversationBridge, *commands: str) -> list[str]:
        commands = iter((*commands, "/exit"))
        outputs = []
        self.assertEqual(
            run_interactive_session(
                bridge, input_func=lambda _: next(commands), output_func=outputs.append
            ),
            0,
        )
        return outputs

    def system_prompts(self) -> list[str]:
        return [
            json.loads(request.kwargs["body"])["messages"][0]["content"]
            for request in self.transport.request.call_args_list
        ]

    def test_workspace_switch_resets_local_history_and_updates_the_system_prompt(self):
        manager = WorkspaceManager(self.root)
        manager.create("curso", "academic", "private-context", True)
        manager.create("taller", "work", "internal", False)
        (manager.root / "curso" / "PROJECT_CONTEXT.md").write_text(
            "# Entrega de Álgebra\n", encoding="utf-8"
        )
        bridge = self.bridge()
        bridge.process_turn("historial previo")
        bridge.set_workspace(manager.read_context("curso"))
        self.assertEqual(bridge.chat_client.history, ())
        bridge.process_turn("primer turno del curso")
        prompt = self.system_prompts()[-1]
        for detail in ("curso", "academic", "private-context", "allow_remote: false", "Álgebra"):
            self.assertIn(detail, prompt)
        bridge.set_workspace(manager.read_context("taller"))
        self.assertEqual(bridge.chat_client.history, ())
        bridge.process_turn("nuevo proyecto")
        self.assertNotIn("Álgebra", self.system_prompts()[-1])
        bridge.set_workspace(None)
        self.assertEqual(bridge.chat_client.history, ())

    def test_remote_routing_and_fail_closed_policy_with_injected_executors(self):
        manager = WorkspaceManager(self.root)
        manager.create("compartido", "personal", "public", True)
        for name, privacy, consent in (
            ("privado", "private-context", True), ("aislado", "local-only", True),
            ("sin-permiso", "internal", False),
        ):
            manager.create(name, "work", privacy, consent)
        executors = {
            provider: Mock(return_value=json.dumps({"emotion": "neutral", "reply": provider}))
            for provider in ("gemini_cli", "chatgpt")
        }
        bridge = self.bridge(
            workspace_summary="memoria local privada",
            provider_executors=executors, workspace_policy=manager.read_settings,
        )
        for name in ("privado", "aislado", "sin-permiso"):
            for provider, execute in executors.items():
                with self.subTest(name=name, provider=provider):
                    bridge.set_workspace(manager.read_context("compartido"))
                    bridge.set_provider(provider)
                    self.assertEqual(bridge.process_turn("consulta").reply, provider)
                    system, prompt = execute.call_args.args
                    self.assertEqual(prompt, "consulta")
                    self.assertIn("personal", system)
                    self.assertNotIn("memoria local privada", system)
                    execute.reset_mock()
                    bridge.set_workspace(manager.read_context(name))
                    self.assertEqual(bridge.active_provider, "local_llm")
                    with self.assertRaises(ConversationBridgeError) as error:
                        bridge.set_provider(provider)
                    self.assertEqual(error.exception.code, "remote_provider_blocked")
                    self.assertEqual(bridge.process_turn("solo local").reply, "Listo")
                    execute.assert_not_called()

        bridge.set_workspace(manager.read_context("compartido"))
        bridge.set_provider("chatgpt")
        (manager.root / "compartido" / "workspace.json").write_text(
            "{}", encoding="utf-8"
        )
        with self.assertRaises(ConversationBridgeError) as error:
            bridge.process_turn("permiso revocado")
        self.assertEqual(error.exception.code, "remote_provider_blocked")
        self.assertEqual(bridge.active_provider, "local_llm")
        executors["chatgpt"].assert_not_called()

        manifest = manager.root / "compartido" / "workspace.json"
        manifest.write_text(json.dumps({
            "name": "compartido", "tone": "personal",
            "privacy_level": "public", "allow_remote": True,
        }), encoding="utf-8")
        with self.assertRaises(ConversationBridgeError) as error:
            bridge.set_provider("chatgpt")
        self.assertEqual(error.exception.code, "remote_provider_blocked")
        bridge.set_workspace(manager.read_context("compartido"))
        bridge.set_provider("chatgpt")
        self.assertEqual(bridge.process_turn("permiso renovado").reply, "chatgpt")

    def test_system_prompt_tracks_session_capabilities(self) -> None:
        skills = self.root / ".agents" / "skills"
        _write_skill(skills, "sample-skill", "Use a short reply.")
        bridge = self.bridge(
            face_client=Mock(), voice_mode="piper", voice_config=VOICE_CONFIG,
            mic_recorder=Mock(), stt_engine=Mock(),
            tts_engine_factory=Mock(side_effect=RuntimeError("sin audio de prueba")),
        )
        bridge.activate_skill("sample-skill")
        bridge.process_turn("¿Tienes voz o micrófono?")

        bridge.set_face_enabled(False)
        bridge.set_voice_mode("v14")
        bridge.deactivate_skill()
        bridge.voice_config = self.root / "missing.toml"
        bridge.process_turn("¿Y ahora?")

        bridge.set_voice_mode("off")
        bridge.process_turn("¿Cuál es el modo de voz?")
        first, second, third = self.system_prompts()
        for text in (
            "Capacidades de esta sesión.", "Rostro digital integrado de 240×240: sí.",
            "Modo de voz: piper (CPU).", "Micrófono Push-to-Talk disponible: sí",
            "Skill activa: sample-skill.", "La aplicación local (chat-live o chat-ui)",
            "responde según este estado",
        ):
            self.assertIn(text, first)
        for text in (
            "Rostro digital integrado de 240×240: no.", "Modo de voz: v14 (GPU).",
            "Micrófono Push-to-Talk disponible: no", "Skill activa: ninguna.",
        ):
            self.assertIn(text, second)
        self.assertIn("Modo de voz: off.", third)

    def test_prompt_preserves_markdown_and_reports_mic_when_synthesis_is_off(self) -> None:
        markdown = "### Ejemplo\n\n```python\nprint('hola')\n```"
        response = json.dumps({"emotion": "neutral", "reply": markdown})
        self.transport.getresponse.return_value.read.return_value = json.dumps({
            "choices": [{"message": {"content": response}}],
        }).encode("utf-8")
        config = self.root / "configuracion-privada.toml"
        config.write_bytes(VOICE_CONFIG.read_bytes())
        bridge = self.bridge(
            voice_mode="off", voice_config=config, offline_voice=True,
            mic_recorder=Mock(), stt_engine=Mock(),
        )

        self.assertEqual(bridge.process_turn("Dame un ejemplo con código.").reply, markdown)
        system, = self.system_prompts()
        for text in (
            "un objeto JSON válido", "en español claro", "Dentro de reply puedes usar Markdown",
            "bloques de código", "Síntesis de voz: desactivada",
            "Micrófono Push-to-Talk disponible: sí",
        ):
            self.assertIn(text, system)
        self.assertNotIn("No uses Markdown", system)
        self.assertNotIn(str(config), system)
        self.assertNotIn(config.name, system)

    def test_skill_transitions_clear_history_only_when_context_changes(self) -> None:
        skills = self.root / ".agents" / "skills"
        _write_skill(skills, "first-skill", "Use the first format.")
        _write_skill(skills, "second-skill", "Use the second format.")
        bridge = self.bridge()
        bridge.process_turn("Contexto sin skill")
        bridge.activate_skill("first-skill")
        self.assertEqual(bridge.chat_client.history, ())
        bridge.process_turn("Contexto inicial de la skill")
        bridge.activate_skill("first-skill")
        self.assertEqual(len(bridge.chat_client.history), 2)
        with self.assertRaises(ConversationBridgeError):
            bridge.activate_skill("missing-skill")
        self.assertEqual(len(bridge.chat_client.history), 2)
        bridge.activate_skill("second-skill")
        self.assertEqual(bridge.chat_client.history, ())
        bridge.process_turn("Otro contexto")
        bridge.deactivate_skill()
        self.assertEqual(bridge.chat_client.history, ())
        bridge.process_turn("Contexto nuevo sin skill")
        bridge.deactivate_skill()
        self.assertEqual(len(bridge.chat_client.history), 2)

    def test_skill_repl_discovery_activation_and_recovery(self) -> None:
        skills_root = self.root / ".agents" / "skills"
        instructions = "Label all connections. " + "x" * 4_000 + " beyond the limit"
        _write_skill(skills_root, "diagram-design", instructions)
        _write_skill(skills_root, "other-skill", "Prefer plain diagrams.")
        bridge = self.bridge()

        output = self.repl(
            bridge,
            "/skills",
            "/skill diagram-design",
            "Primer turno",
            "/skill private-path",
            "/memory",
            "Segundo turno",
            "/skill other-skill",
            "Tercer turno",
            "/skill off",
            "/skills",
            "Cuarto turno",
        )
        listing = json.loads(output[0])
        self.assertEqual(listing["available"][0], {
            "name": "diagram-design", "description": "Design clear technical diagrams."
        })
        self.assertIsNone(listing["active"])
        self.assertEqual(output[1], "skill=diagram-design")
        self.assertEqual(json.loads(output[3])["error_code"], "invalid_skill")
        self.assertNotIn("private-path", output[3])
        active = json.loads(output[4])["skill"]
        self.assertEqual(active, {"name": "diagram-design", "instructions": instructions[:4000]})
        first, second, third, fourth = self.system_prompts()
        self.assertIn(instructions[:4000], first)
        self.assertNotIn("beyond the limit", first)
        self.assertIn("no concede permisos de ejecución ni omite políticas de seguridad", first)
        self.assertEqual(first, second)
        self.assertIn("Prefer plain diagrams.", third)
        self.assertNotIn("Label all connections.", third)
        self.assertIn("skill=off", output)
        self.assertIsNone(json.loads(output[-2])["active"])
        self.assertIn("Skill activa: ninguna.", fourth)
        self.assertNotIn("Prefer plain diagrams.", fourth)

        (skills_root / "other-skill" / "SKILL.md").write_text("Invalid", encoding="utf-8")
        output = self.repl(bridge, "/skill other-skill", "La sesión continúa")
        self.assertEqual(json.loads(output[0])["error_code"], "invalid_skill")
        self.assertIn("Listo", output[1])

    def test_profile_is_optional_sanitized_and_bounded(self) -> None:
        self.assertIsNone(self.bridge().profile_context)
        path = self.root / ".ai-workspace" / "USER_PROFILE.md"
        path.parent.mkdir()
        address = "example" + "@" + "example.invalid"
        text = f"Voz directa. {address}\n" + "x" * 2_000 + " beyond the limit"
        path.write_text(text, encoding="utf-8")
        bridge = self.bridge()
        snapshot, _ = self.repl(bridge, "/memory", "Usa el perfil")
        profile = json.loads(snapshot)["profile"]
        self.assertEqual(len(profile), 2_000)
        self.assertTrue(profile.startswith("Voz directa. [REDACTED]"))
        prompt, = self.system_prompts()
        self.assertIn(profile, prompt)
        self.assertNotIn(address, prompt)
        self.assertNotIn("beyond the limit", prompt)
        self.assertEqual(path.read_text(encoding="utf-8"), text)

        with self.assertRaises(ConversationBridgeError) as missing:
            self.bridge(profile_path=self.root / "private-path.md")
        self.assertEqual(missing.exception.code, "profile_not_found")
        self.assertNotIn("private-path", str(missing.exception))
        path.write_bytes(b"x" * 3_000 + b"\xff")
        for invalid in (path, path.parent):
            with self.subTest(invalid=invalid), self.assertRaises(ConversationBridgeError) as error:
                self.bridge(profile_path=invalid)
            self.assertEqual(error.exception.code, "invalid_profile")

    def test_auditable_memory_repl_persistence_privacy_and_forget(self) -> None:
        state = self.root / ".ai-workspace"
        state.mkdir()
        audit = state / "audit.jsonl"
        audit.write_bytes(b'{"sentinel":true}\n')
        notes_file = state / "chat_memory.json"
        profile = self.root / "style.md"
        profile.write_text("Responde de forma técnica.", encoding="utf-8")
        bridge = self.bridge(profile_path=profile, workspace_summary="Contexto resumido")

        sensitive = "pass" + "word" + ": illustrative-value"
        address = "example" + "@" + "example.invalid"
        output = self.repl(
            bridge,
            "/remember Preferencia técnica",
            f"/recordar Contacto {address}",
            f"/remember {sensitive}",
            "/memoria",
            "Usa el contexto",
        )
        first_id = output[0].removeprefix("note=")
        second_id = output[1].removeprefix("note=")
        self.assertNotEqual(first_id, second_id)
        self.assertEqual(json.loads(output[2])["error_code"], "invalid_note")
        self.assertNotIn(sensitive, output[2])
        snapshot = json.loads(output[3])
        self.assertEqual(snapshot["profile"], "Responde de forma técnica.")
        self.assertEqual(snapshot["workspace_summary"], "Contexto resumido")
        self.assertEqual(snapshot["notes_in_prompt"], [second_id, first_id])
        payload = json.loads(notes_file.read_text(encoding="utf-8"))
        self.assertEqual(payload["schema_version"], "1.0")
        self.assertEqual(payload["notes"], snapshot["notes"])
        self.assertEqual(payload["notes"][1]["text"], "Contacto [REDACTED]")
        self.assertEqual(AuditableMemoryStore(notes_file).list_notes()[0].id, first_id)

        second_bridge = self.bridge(notes_file=notes_file)
        output = self.repl(
            second_bridge, f"/forget {first_id}", "/memory", "Después de olvidar una nota",
            "/olvidar all", "/memory", "Después de borrar todas",
        )
        self.assertEqual(output[0], "forgotten=1")
        self.assertEqual([note["id"] for note in json.loads(output[1])["notes"]], [second_id])
        self.assertEqual(output[3], "forgotten=1")
        self.assertEqual(json.loads(output[4])["notes"], [])
        original, after_one, after_all = self.system_prompts()
        self.assertIn("Preferencia técnica", original)
        self.assertIn("Contexto resumido", original)
        self.assertIn(second_id, after_one)
        self.assertNotIn(first_id, after_one)
        self.assertNotIn("Notas locales", after_all)
        self.assertNotIn(address, original)
        self.assertEqual(AuditableMemoryStore(notes_file).list_notes(), ())
        self.assertEqual(audit.read_bytes(), b'{"sentinel":true}\n')
        with self.assertRaises(ConversationBridgeError):
            self.bridge(notes_file=audit)

    def test_memory_prompt_is_bounded_and_invalid_notes_fail_closed(self) -> None:
        bridge = self.bridge()
        notes_path = bridge.notes_store.path
        for index in range(9):
            bridge.notes_store.remember(f"Nota {index} " + "x" * 290)
        with self.assertRaisesRegex(ConversationBridgeError, "300 caracteres"):
            bridge.notes_store.remember("x" * 301)
        snapshot, _ = self.repl(bridge, "/memory", "Usa notas recientes")
        memory = json.loads(snapshot)
        self.assertEqual(len(memory["notes"]), 9)
        self.assertEqual(len(memory["notes_in_prompt"]), 5)
        prompt, = self.system_prompts()
        self.assertNotIn("Nota 0 ", prompt)
        self.assertIn("Nota 8 ", prompt)
        self.assertLessEqual(len(prompt.split("referencia.\n", 1)[1]), 2_000)

        notes_path.write_text('{"schema_version":"1.0","notes":[{}]}', encoding="utf-8")
        with self.assertRaises(ConversationBridgeError) as error:
            self.bridge()
        self.assertEqual(error.exception.code, "invalid_notes_file")

    def test_cli_dry_run_reports_only_context_metadata(self) -> None:
        skills = self.root / "skills"
        _write_skill(skills, "diagram-design", "Private skill instructions.")
        profile = self.root / "profile.md"
        profile.write_text("Private profile text.", encoding="utf-8")
        notes_file = self.root / "notes.json"
        store = AuditableMemoryStore(notes_file)
        note = store.remember("Private stored note.")
        arguments = [
            "chat-live", "--dry-run", "--no-face", "--local-llm-config", str(self.config),
            "--skills-root", str(skills), "--skill", "diagram-design",
            "--profile", str(profile), "--notes-file", str(notes_file),
        ]
        before = notes_file.read_bytes()
        with redirect_stdout(StringIO()) as stream:
            self.assertEqual(cli.main(arguments), 0)
        output = stream.getvalue()
        payload = json.loads(output)
        self.assertEqual(payload["skill"], {"active": "diagram-design", "available": 1})
        self.assertEqual(payload["profile"], {"loaded": True, "chars": 21})
        self.assertEqual(payload["notes"], {"count": 1})
        self.assertNotIn("Private", output)
        self.assertNotIn(note.id, output)
        self.assertNotIn(str(self.root), output)
        self.assertEqual(notes_file.read_bytes(), before)
        with redirect_stdout(StringIO()) as stream:
            self.assertEqual(cli.main([*arguments, "--profile", str(self.root / "missing")]), 2)
        self.assertEqual(json.loads(stream.getvalue())["error_code"], "profile_not_found")
        self.assertNotIn(str(self.root), stream.getvalue())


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

    def test_parse_fenced_json_repairs_only_literal_string_whitespace(self) -> None:
        fence = chr(96) * 3
        answer = (
            'Lista:\n- uno\r\n- dos\n\n' + fence + 'python\n'
            + '\tprint(\\"hola\\")\n' + fence + '\nRuta lógica: C:\\\\demo'
        )
        raw = fence + 'json\r\n{\n\t"emotion": "happy",\n"reply": "' + answer + '"\n}\n' + fence
        parsed = parse_assistant_reply(raw)
        self.assertEqual(parsed.reply, answer.replace('\\"', '"').replace('\\\\', '\\'))
        self.assertEqual(parsed.emotion, "happy")
        self.assertFalse(parsed.fallback_applied)

        invalid = '{"emotion":"happy","reply":null,"next":{"emotion":"happy","reply":"nested"}}'
        fallback = parse_assistant_reply(invalid)
        self.assertEqual(fallback.reply, invalid)
        self.assertEqual(fallback.emotion, "neutral")
        self.assertTrue(fallback.fallback_applied)

    def test_incomplete_json_sends_only_clean_reply_to_chat_and_v14(self) -> None:
        engine = Mock(synthesize=Mock(return_value=_pcm_wav()))
        answer = "[1] Conviene mantener la productividad"
        visible = Mock()
        evaluations = (
            ('{"emotion":"neutral","reply":"' + answer + '"]', "neutral", answer, answer + "."),
            ('{"reply":"¿Todo listo?","emotion":"neutral"]', "neutral", "¿Todo listo?", "¿Todo listo?"),
            ('{"emotion":"happy","reply":"Hola amigo, ¿qué onda?', "happy", "Hola amigo, ¿qué onda?", "Hola amigo, ¿qué onda?"),
            ('```json\n{"emotion":"happy","reply":"Dijo: \\"hola\\".\n```', "happy", 'Dijo: "hola".', 'Dijo: "hola".'),
        )
        for raw, emotion, reply, spoken in evaluations:
            with self.subTest(raw=raw):
                engine.reset_mock()
                visible.reset_mock()
                bridge = LiveConversationBridge(
                    _FakeChat(raw), voice_mode="v14", tts_engine_factory=lambda _: engine,
                    audio_player=Mock(), face_enabled=False,
                )

                turn = bridge.process_turn("Habla", on_reply=visible)

                self.assertEqual((turn.emotion, turn.reply), (emotion, reply))
                self.assertFalse(turn.fallback_applied)
                visible.assert_called_once_with(reply)
                engine.synthesize.assert_called_once_with(spoken, emotion=emotion)

    def test_parse_pseudo_json_recovers_svg_and_sanitizes_contacts(self) -> None:
        svg = '<svg viewBox="0 0 240 240" width="240"><title>Ejemplo</title></svg>'
        for raw in (
            '{"emotion":"focused","reply":"' + svg + '"}',
            '{"reply":"' + svg + '","emotion":"focused"}',
            chr(96) * 3 + 'json\n{"emotion":"focused","reply":"' + svg + '"}\n' + chr(96) * 3,
        ):
            with self.subTest(raw=raw):
                parsed = parse_assistant_reply(raw)
                self.assertEqual(parsed.reply, svg)
                self.assertEqual(parsed.emotion, "focused")
                self.assertFalse(parsed.fallback_applied)

        contact = "Contacto demo@example.test / +52 55 1234 5678 / Bearer " + "secretfixture"
        parsed = parse_assistant_reply(
            '{"emotion":"invented","reply":"' + svg + '\n0 0 240 240\n' + contact + '"}'
        )
        self.assertEqual(
            parsed.reply, svg + "\n0 0 240 240\nContacto [REDACTED] / [REDACTED] / [REDACTED]"
        )
        self.assertEqual(parsed.emotion, "neutral")
        self.assertTrue(parsed.fallback_applied)

        valid = parse_assistant_reply(json.dumps({"emotion": "focused", "reply": contact}))
        self.assertEqual(valid.reply, "Contacto [REDACTED] / [REDACTED] / [REDACTED]")

        self.assertEqual(
            parse_assistant_reply('<svg viewBox="+52 55 1234 5678">').reply,
            '<svg viewBox="[REDACTED]">',
        )
        self.assertEqual(
            parse_assistant_reply('<svg viewBox="0 0 1920 1080">').reply,
            '<svg viewBox="0 0 1920 1080">',
        )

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

    def test_voice_face_timeline_tracks_playback_and_recovers_from_failures(self) -> None:
        wav = _pcm_wav()
        for mode, fault in (
            ("off", None),
            *((mode, fault) for mode in ("piper", "v14")
              for fault in (None, "load", "synthesize", "invalid_audio", "play")),
        ):
            with self.subTest(mode=mode, fault=fault):
                timeline = []
                private_error = "private backend detail"

                def synthesize(text, **kwargs):
                    timeline.append("synthesize")
                    if fault == "synthesize":
                        raise RuntimeError(private_error)
                    return b"" if fault == "invalid_audio" else wav

                engine = Mock(synthesize=Mock(side_effect=synthesize))

                def load_engine(voice_mode):
                    self.assertEqual(voice_mode, mode)
                    self.assertEqual(timeline, ["thinking"])
                    if fault == "load":
                        raise RuntimeError(private_error)
                    return engine

                def play(audio):
                    timeline.append("play")
                    self.assertEqual(audio, wav)
                    if fault == "play":
                        raise RuntimeError(private_error)

                factory = Mock(side_effect=load_engine)
                player = Mock(side_effect=play)
                bridge = LiveConversationBridge(
                    _FakeChat(), voice_mode=mode, tts_engine_factory=factory,
                    audio_player=player,
                )
                session = WebChatSession(
                    bridge, model="test-local",
                    expression=create_expression_state(operational_state="idle", emotion="neutral"),
                )
                contracts = []
                original_send = session.send

                def send(contract):
                    contracts.append(contract)
                    timeline.append(contract.operational_state)
                    return original_send(contract)

                with (
                    patch.object(session, "send", side_effect=send),
                    patch("socket.socket", side_effect=AssertionError("unexpected socket")),
                ):
                    result = bridge.process_turn("Hola")

                expected = ["thinking"]
                if mode != "off" and fault != "load":
                    expected.append("synthesize")
                if mode == "off" or fault in (None, "play"):
                    expected.append("speaking")
                if mode != "off" and fault in (None, "play"):
                    expected.append("play")
                expected.append("idle")
                self.assertEqual(timeline, expected)
                self.assertEqual(
                    [(c.operational_state, c.emotion, c.speaking) for c in contracts],
                    [("thinking", "thinking", False)]
                    + ([("speaking", "happy", True)] if "speaking" in expected else [])
                    + [("idle", "happy", False)],
                )
                self.assertTrue(result.face_connected)
                self.assertEqual(result.voice_played, mode != "off" and fault is None)
                self.assertEqual(result.emotion, "happy")
                if mode == "off":
                    factory.assert_not_called()
                else:
                    factory.assert_called_once_with(mode)
                if "synthesize" in expected:
                    kwargs = {"emotion": "happy"} if mode == "v14" else {}
                    engine.synthesize.assert_called_once_with("Hola." if mode == "v14" else "Hola", **kwargs)
                else:
                    engine.synthesize.assert_not_called()
                if "play" in expected:
                    player.assert_called_once_with(wav)
                else:
                    player.assert_not_called()
                payload = session.turn_payload(result)
                if fault is not None:
                    self.assertIsInstance(payload["voice_warning"], str)
                    self.assertIn("Piper" if mode == "piper" else "V14", payload["voice_warning"])
                    self.assertNotIn(private_error, json.dumps(payload))
                else:
                    self.assertIsNone(payload["voice_warning"])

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
