from __future__ import annotations

import contextlib
from datetime import datetime, timezone
from decimal import Decimal
from hashlib import sha256
from http.client import HTTPConnection
import io
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import sys
import tempfile
from threading import Event, Thread
from time import monotonic, sleep
import unittest
from unittest.mock import patch
from uuid import uuid4

from ai_workspace.cli import main
from ai_workspace import cli, face_style
from ai_workspace.desktop_instance import DesktopInstance, DesktopRegistry
from ai_workspace.approval_records import (
    ApprovalAuthority,
    ApprovalScope,
    write_approval_record,
)
from ai_workspace.gemini_cli_execution import GeminiCliCommand
from ai_workspace.local_llm_execution import LocalLlmHttpResponse
from test_voice_pipeline import write_local_v14_config


class CliTests(unittest.TestCase):
    def test_launch_dry_run_does_not_inspect_or_create_instance_state(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(
            cli, "DEFAULT_MEMORY_ROOT", Path(temp) / ".ai-workspace",
        ), patch.object(cli, "DesktopRegistry") as registry, patch(
            "socket.socket", side_effect=AssertionError("unexpected socket"),
        ), patch("subprocess.Popen", side_effect=AssertionError("unexpected process")):
            outputs = []
            for _ in range(2):
                with contextlib.redirect_stdout(io.StringIO()) as output:
                    self.assertEqual(0, main(["launch", "--dry-run", "--port", "8767"]))
                outputs.append(output.getvalue())
            self.assertEqual(*outputs)
            self.assertEqual("http://127.0.0.1:8767", json.loads(outputs[0])["url"])
            self.assertEqual([], list(Path(temp).iterdir()))
            registry.assert_not_called()

    def test_desktop_replaces_stale_record_reuses_chat_and_cleans_up_after_post(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(
            cli, "DEFAULT_MEMORY_ROOT", Path(temp),
        ), contextlib.redirect_stdout(io.StringIO()) as output:
            registry = DesktopRegistry(Path(temp))
            with socket.socket() as bound:
                bound.bind(("127.0.0.1", 0))
                stale = DesktopInstance("127.0.0.1", bound.getsockname()[1], uuid4().hex)
            with registry.locked():
                registry.publish(stale)
            servers = []
            started = Event()
            results = []
            build = cli._build_desktop_server

            def capture_server(*args):
                server = build(*args)
                servers.append(server)
                started.set()
                return server

            with patch.object(cli, "_build_desktop_server", side_effect=capture_server) as factory:
                worker = Thread(target=lambda: results.append(
                    main(["chat-ui", "--no-browser", "--port", "0"])
                ), daemon=True)
                worker.start()
                try:
                    self.assertTrue(started.wait(5))
                    server = servers[0]
                    deadline = monotonic() + 5
                    while not registry.path.exists() and monotonic() < deadline:
                        sleep(.01)
                    self.assertTrue(registry.path.exists())
                    with patch.object(cli, "_desktop_launch_plan") as plan, patch.object(
                        cli, "open_app_window",
                    ) as browser:
                        self.assertEqual(0, main(["launch", "--json", "--port", "54321"]))
                    plan.assert_not_called()
                    browser.assert_called_once_with(server.url)
                    factory.assert_called_once()
                    reused = json.loads(output.getvalue().splitlines()[-1])
                    self.assertTrue(reused["reused"])
                    self.assertEqual(server.url, reused["url"])
                    self.assertNotEqual(stale.instance_id, server.instance.instance_id)
                    connection = HTTPConnection("127.0.0.1", server.server_port, timeout=3)
                    try:
                        connection.request(
                            "POST", "/api/shutdown", json.dumps({"instance_id": server.instance.instance_id}),
                            headers={"Origin": server.url, "Content-Type": "application/json"},
                        )
                        with connection.getresponse() as response:
                            self.assertEqual(200, response.status)
                            self.assertEqual({"stopping": True}, json.load(response))
                    finally:
                        connection.close()
                    worker.join(5)
                    self.assertFalse(worker.is_alive())
                    self.assertEqual([0], results)
                    self.assertFalse(registry.path.exists())
                    self.assertFalse(server.instance.is_running())
                finally:
                    if worker.is_alive() and servers:
                        servers[0].request_stop()
                        worker.join(5)

    def test_desktop_signals_and_keyboard_interrupt_remove_instance(self):
        def interrupt(server):
            if signum is None:
                raise KeyboardInterrupt
            signal.raise_signal(signum)
            service_actions(server)

        service_actions = cli.WebChatServer.service_actions
        handlers = {signum: signal.getsignal(signum) for signum in (signal.SIGINT, signal.SIGTERM)}
        for signum in (*handlers, None):
            with self.subTest(signum=signum), tempfile.TemporaryDirectory() as temp, patch.object(
                cli, "DEFAULT_MEMORY_ROOT", Path(temp),
            ), patch.object(cli.WebChatServer, "service_actions", interrupt), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(0, main(["chat-ui", "--no-browser", "--port", "0"]))
                self.assertFalse(DesktopRegistry(Path(temp)).path.exists())
                self.assertEqual(handlers, {signum: signal.getsignal(signum) for signum in handlers})

    def test_default_face_pack_validation_in_clean_checkout(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            project = Path(folder).resolve()
            module = project / "src" / "ai_workspace" / "face_style.py"
            module.parent.mkdir(parents=True)
            (project / "pyproject.toml").touch()
            local = project / ".ai-workspace" / "face" / "packs"
            bundled = project / "examples" / "character-packs"
            source = Path(__file__).resolve().parents[1] / "examples" / "character-packs"
            shutil.copytree(source, bundled)

            def validate(*options):
                with contextlib.redirect_stdout(io.StringIO()) as output:
                    code = main(["face-packs", "validate", *options])
                return code, json.loads(output.getvalue())

            with patch.object(face_style, "__file__", str(module)):
                self.assertFalse((project / ".ai-workspace").exists())
                code, report = validate()
                self.assertEqual(0, code)
                self.assertTrue(report["valid"])
                self.assertEqual([], report["issues"])
                self.assertEqual([
                    "anime_violet_v2", "chibi_spark_v2", "cosmic_star_v2", "cyber_hud_v2", "shonen_v2_demo",
                ], [pack["pack_id"] for pack in report["packs"]])
                self.assertEqual({"2.0"}, {pack["schema_version"] for pack in report["packs"]})
                store = face_style.AvatarStudioStore(face_style.CharacterPackRegistry())
                self.assertEqual(local.parent / "avatar-studio-state.json", store.path)
                self.assertFalse((project / ".ai-workspace").exists())

                code, report = validate("--packs-dir", str(local))
                self.assertEqual(1, code)
                self.assertFalse(report["valid"])
                self.assertEqual(["packs_directory_missing"], [issue["code"] for issue in report["issues"]])

                local.parent.mkdir(parents=True)
                local.touch()
                code, report = validate()
                self.assertEqual(2, code)
                self.assertFalse(report["valid"])
                self.assertEqual(["packs_directory_unreadable"], [issue["code"] for issue in report["issues"]])

    def test_face_pack_validation_json_exit_codes_and_privacy(self) -> None:
        with tempfile.TemporaryDirectory(prefix="private-pack-root-") as folder:
            root = Path(folder)
            for slug, data in (
                ("legacy", {"schema_version": "1.0", "name": "Legacy",
                            "sprites": {"neutral": "face.svg"}}),
                ("layered", {"schema_version": "2.0", "name": "Layered",
                             "layers": {"base": "face.svg", "lite_sprite": "face.svg"}}),
            ):
                pack = root / slug
                pack.mkdir()
                (pack / "face.svg").write_text("<svg/>", encoding="utf-8")
                (pack / "pack.json").write_text(json.dumps(data), encoding="utf-8")
            (root / "notes.txt").write_text("ignored", encoding="utf-8")

            def validate(path):
                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    code = main(["face-packs", "validate", "--packs-dir", str(path)])
                self.assertNotIn("private-pack-root-", output.getvalue())
                return code, json.loads(output.getvalue())

            before = {p.relative_to(root): p.read_bytes() for p in root.rglob("*") if p.is_file()}
            code, report = validate(root)
            self.assertEqual(0, code)
            self.assertTrue(report["valid"])
            self.assertEqual(["layered", "legacy"], [p["pack_id"] for p in report["packs"]])
            self.assertEqual(["2.0", "1.0"], [p["schema_version"] for p in report["packs"]])
            self.assertEqual(before, {p.relative_to(root): p.read_bytes()
                                      for p in root.rglob("*") if p.is_file()})
            (root / "layered" / "face.svg").write_text("<svg><script/></svg>", encoding="utf-8")
            (root / "invalid").mkdir()
            (root / "invalid" / "pack.json").write_text("{", encoding="utf-8")
            (root / "invalid directory").mkdir()
            code, report = validate(root)
            self.assertEqual(2, code)
            self.assertFalse(report["valid"])
            self.assertEqual(["legacy"], [p["pack_id"] for p in report["packs"]])
            self.assertEqual({"unsafe_svg", "invalid_manifest", "invalid_pack_id"},
                             {i["code"] for i in report["issues"]})
            code, report = validate(root / "missing")
            self.assertEqual(1, code)
            self.assertFalse(report["valid"])
            self.assertEqual(["packs_directory_missing"], [issue["code"] for issue in report["issues"]])

    def test_desktop_commands_share_local_voice_config_and_explicit_priority(self) -> None:
        def run(command, *options):
            args = [command, *options]
            if command != "voice-status":
                args.append("--dry-run")
            with contextlib.redirect_stdout(io.StringIO()) as output:
                code = main(args)
            self.assertNotIn(str(root), output.getvalue())
            self.assertNotIn("secreto-de-prueba", output.getvalue())
            return code, json.loads(output.getvalue())

        def model(report):
            return report["stt"]["model"] if "stt" in report else report["stt_model"]

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            local = root / "voice.local.toml"
            explicit = root / "explicit.toml"
            source = cli.DEFAULT_VOICE_CONFIG.read_text(encoding="utf-8")
            explicit.write_text(source.replace('stt_model = "small"', 'stt_model = "base"'), encoding="utf-8")
            with patch.object(cli, "DEFAULT_MEMORY_ROOT", root):
                for command in ("chat-live", "chat-ui", "voice-status"):
                    with self.subTest(command=command):
                        local.unlink(missing_ok=True)
                        code, report = run(command)
                        self.assertEqual((code, model(report)), (0, "small"))
                        local.write_text(source.replace('stt_model = "small"', 'stt_model = "tiny"'), encoding="utf-8")
                        code, report = run(command)
                        self.assertEqual((code, model(report)), (0, "tiny"))
                        local.write_text("[secreto-de-prueba", encoding="utf-8")
                        code, report = run(command)
                        self.assertEqual(code, 2)
                        self.assertEqual(report.get("error_code", report["error"]), "invalid_voice_config")
                        code, report = run(command, "--voice-config", str(explicit))
                        self.assertEqual((code, model(report)), (0, "base"))
                        code, report = run(command, "--voice-config", str(root / "missing.toml"))
                        self.assertEqual(code, 2)
                        self.assertEqual(report.get("error_code", report["error"]), "invalid_voice_config")

    def test_desktop_v14_dry_run_checks_local_assets_without_loading_models(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            config = write_local_v14_config(root)
            with contextlib.ExitStack() as stack:
                stack.enter_context(patch.object(cli, "ROOT", root))
                stack.enter_context(patch.object(cli, "DEFAULT_MEMORY_ROOT", config.parent))
                for target in (
                    "socket.socket", "ai_workspace.conversation_bridge.build_tts_engine",
                    "ai_workspace.voice_pipeline.FasterWhisperEngine",
                    "ai_workspace.voice_pipeline.PiperTtsEngine",
                    "ai_workspace.conversation_bridge.SoundDevicePttRecorder.record",
                ):
                    stack.enter_context(patch(target, side_effect=AssertionError(target)))

                for expected in (0, 2):
                    for command in ("chat-live", "chat-ui"):
                        with self.subTest(command=command, expected=expected), contextlib.redirect_stdout(io.StringIO()) as output:
                            code = main([command, "--voice", "v14", "--voice-config", str(config), "--dry-run"])
                            self.assertEqual(code, expected, output.getvalue())
                            self.assertNotIn(str(root), output.getvalue())
                            report = json.loads(output.getvalue())
                            if expected == 0:
                                self.assertFalse(report["models_loaded"])
                                self.assertFalse(report["microphone_opened"])
                            else:
                                self.assertEqual(report["error_code"], "local_voice_model_required")
                    if expected == 0:
                        (config.parent / "qwen-base" / "model.safetensors").unlink()

                for command in ("chat-live", "chat-ui"):
                    for mode in ("off", "piper"):
                        with self.subTest(command=command, mode=mode), contextlib.redirect_stdout(io.StringIO()) as output:
                            code = main([command, "--voice", mode, "--voice-config", str(config), "--dry-run"])
                            self.assertEqual(code, 0, output.getvalue())
                            self.assertEqual(json.loads(output.getvalue())["voice"]["mode"], mode)

    def test_invalid_voice_config_blocks_interactive_and_web_startup(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "voice.local.toml").mkdir()
            with (
                patch.object(cli, "DEFAULT_MEMORY_ROOT", root),
                patch.object(cli, "run_interactive_session") as interactive,
                patch.object(cli, "WebChatServer") as server,
            ):
                for command in ("chat-live", "chat-ui"):
                    with self.subTest(command=command), contextlib.redirect_stdout(io.StringIO()) as output:
                        self.assertEqual(main([command]), 2)
                        self.assertEqual(json.loads(output.getvalue())["error_code"], "invalid_voice_config")
                        self.assertNotIn(str(root), output.getvalue())
                interactive.assert_not_called()
                server.assert_not_called()

    def test_voice_status_is_machine_readable_and_private(self) -> None:
        output = io.StringIO()
        with patch(
            "ai_workspace.cli.find_spec", return_value=None
        ), contextlib.redirect_stdout(output):
            exit_code = main(["voice-status"])

        result = json.loads(output.getvalue())
        self.assertEqual(0, exit_code)
        self.assertTrue(result["valid"])
        self.assertFalse(result["persist_audio"])
        self.assertFalse(result["persist_transcript"])
        self.assertEqual(
            {"faster_whisper": False, "piper": False},
            result["dependencies"],
        )

    def test_voice_simulate_runs_offline_and_returns_sanitized_metrics(self) -> None:
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            exit_code = main(["voice-simulate"])

        payload = output.getvalue()
        result = json.loads(payload)
        self.assertEqual(0, exit_code)
        self.assertTrue(result["simulated"])
        self.assertEqual("memory_only", result["storage"])
        self.assertEqual(64, len(result["stt"]["audio_sha256"]))
        self.assertEqual(64, len(result["tts"]["audio_sha256"]))
        self.assertNotIn("ciclo local determinista", payload)
        self.assertEqual(2, len(result["audit_events"]))

    def test_api_serve_dry_run_is_sanitized_and_opens_no_server(self) -> None:
        credential = "cli-device-token-for-dry-run"
        output = io.StringIO()
        with patch.dict(os.environ, {"AI_WORKSPACE_API_TOKEN": credential}), patch(
            "ai_workspace.cli.run_uvicorn"
        ) as run, contextlib.redirect_stdout(output):
            exit_code = main(["api-serve", "--dry-run"])

        payload = output.getvalue()
        result = json.loads(payload)
        self.assertEqual(0, exit_code)
        self.assertTrue(result["dry_run"])
        self.assertEqual("127.0.0.1", result["bind"]["effective_host"])
        self.assertTrue(result["authentication"]["configured"])
        self.assertNotIn(credential, payload)
        run.assert_not_called()

    def test_context_memory_commands_dispatch_dedicated_handlers(self) -> None:
        cases = (
            (
                [
                    "summary", "save", "--workspace", "personal",
                    "--input", "summary.json",
                ],
                "_run_summary",
            ),
            (
                [
                    "memory", "index", "--workspace", "personal",
                    "--project-dir", ".",
                ],
                "_run_memory",
            ),
            (
                [
                    "memory", "search", "--workspace", "personal",
                    "--query", "needle",
                ],
                "_run_memory",
            ),
            (["resume", "--workspace", "personal"], "_run_resume"),
        )
        for arguments, handler in cases:
            with self.subTest(command=arguments[:2]), patch(
                f"ai_workspace.cli.{handler}", return_value=0
            ) as run:
                self.assertEqual(0, main(arguments))
                run.assert_called_once()

    def test_orchestrate_run_dispatches_dedicated_command(self) -> None:
        with patch("ai_workspace.cli._run_orchestrate", return_value=0) as run:
            exit_code = main(
                [
                    "orchestrate-run",
                    "--risk",
                    "low",
                    "--scope",
                    "small",
                    "--depth",
                    "basic",
                    "--branch",
                    "feature/execution-orchestrator",
                    "--task-id",
                    "cli-orchestrator-001",
                    "--prompt-file",
                    "prompt.txt",
                    "--allow-fallback",
                    "--interactive-approval",
                    "--use-cache",
                ]
            )
        self.assertEqual(0, exit_code)
        self.assertTrue(run.call_args.args[0].allow_fallback)
        self.assertTrue(run.call_args.args[0].interactive_approval)
        self.assertTrue(run.call_args.args[0].use_cache)

    def test_cache_stats_and_clear_are_machine_readable(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            cache_dir = Path(directory) / "cache"
            cache_dir.mkdir()
            (cache_dir / ("a" * 64 + ".json")).write_text("{}", encoding="utf-8")
            stats_output = io.StringIO()
            with contextlib.redirect_stdout(stats_output):
                stats_exit = main(
                    ["cache", "stats", "--cache-dir", str(cache_dir)]
                )
            (cache_dir / ("b" * 64 + ".json")).write_text("{}", encoding="utf-8")
            clear_output = io.StringIO()
            with contextlib.redirect_stdout(clear_output):
                clear_exit = main(
                    ["cache", "clear", "--cache-dir", str(cache_dir)]
                )

        self.assertEqual(0, stats_exit)
        self.assertEqual(1, json.loads(stats_output.getvalue())["invalid_removed"])
        self.assertEqual(0, clear_exit)
        self.assertEqual(1, json.loads(clear_output.getvalue())["removed"])

    def test_requested_case_is_machine_readable_and_blocked_pending_approval(self) -> None:
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            exit_code = main(
                [
                    "classify",
                    "--risk",
                    "high",
                    "--scope",
                    "large",
                    "--depth",
                    "advanced",
                    "--critical",
                ]
            )
        result = json.loads(output.getvalue())
        self.assertEqual(2, exit_code)
        self.assertEqual("quality", result["mode"])
        self.assertTrue(result["approval_required"])

    def test_skill_catalog_lists_built_in_skills(self) -> None:
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            exit_code = main(["skills", "list"])
        result = json.loads(output.getvalue())
        self.assertEqual(0, exit_code)
        self.assertEqual(
            [
                "automatic-mode",
                "diagram-design",
                "infra-cpanel-dns-migration",
                "infra-nas-docker-ops",
                "network-wifi-readonly-audit",
                "repository-development",
                "skill-creator",
            ],
            [skill["name"] for skill in result],
        )

    def test_skill_validation_is_machine_readable(self) -> None:
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            exit_code = main(["skills", "validate"])
        result = json.loads(output.getvalue())
        self.assertEqual(0, exit_code)
        self.assertTrue(result["valid"])
        self.assertEqual([], result["issues"])

    def test_doctor_is_machine_readable_and_read_only_by_default(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            ledger = Path(directory) / "missing.jsonl"
            output = io.StringIO()
            openai_secret = "cli-openai-secret"
            gemini_secret = "cli-gemini-secret"
            with patch(
                "ai_workspace.doctor.current_git_branch",
                return_value="feature/doctor-cli",
            ), patch.dict(
                os.environ,
                {
                    "OPENAI_API_KEY": openai_secret,
                    "GEMINI_API_KEY": gemini_secret,
                },
            ), contextlib.redirect_stdout(output):
                exit_code = main(["doctor", "--audit-ledger", str(ledger)])

        payload = output.getvalue()
        result = json.loads(payload)
        self.assertEqual(0, exit_code)
        self.assertEqual("warn", result["overall_status"])
        self.assertFalse(ledger.exists())
        self.assertNotIn(openai_secret, payload)
        self.assertNotIn(gemini_secret, payload)
        self.assertTrue(result["checks"])

    def test_provider_catalog_is_machine_readable(self) -> None:
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            exit_code = main(["providers", "list"])
        result = json.loads(output.getvalue())
        self.assertEqual(0, exit_code)
        self.assertEqual(
            ["chatgpt", "gemini_cli", "local", "local_llm"],
            [provider["name"] for provider in result],
        )

    def test_execution_plan_selects_local_llm_for_private_context(self) -> None:
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            exit_code = main(
                [
                    "plan",
                    "--risk",
                    "low",
                    "--scope",
                    "small",
                    "--depth",
                    "basic",
                    "--branch",
                    "feature/provider-orchestration",
                    "--capability",
                    "private-context",
                    "--local-only",
                ]
            )
        result = json.loads(output.getvalue())
        self.assertEqual(0, exit_code)
        self.assertTrue(result["execution_allowed"])
        self.assertEqual("local_llm", result["routing"]["primary"]["name"])

    def test_dry_run_prepares_local_invocation_without_echoing_prompt(self) -> None:
        prompt = "contenido privado que no debe aparecer"
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "prompt.txt"
            path.write_text(prompt, encoding="utf-8")
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                exit_code = main(
                    [
                        "dry-run",
                        "--risk",
                        "low",
                        "--scope",
                        "small",
                        "--depth",
                        "basic",
                        "--branch",
                        "feature/provider-adapters",
                        "--capability",
                        "private-context",
                        "--local-only",
                        "--task-id",
                        "cli-local-001",
                        "--prompt-file",
                        str(path),
                    ]
                )
        payload = output.getvalue()
        result = json.loads(payload)
        self.assertEqual(0, exit_code)
        self.assertEqual("prepared", result["status"])
        self.assertFalse(result["executed"])
        self.assertEqual("local_llm", result["invocation"]["provider"])
        self.assertNotIn(prompt, payload)

    def test_dry_run_rejects_plan_waiting_for_approval(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "prompt.txt"
            path.write_text("test", encoding="utf-8")
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                exit_code = main(
                    [
                        "dry-run",
                        "--risk",
                        "high",
                        "--scope",
                        "large",
                        "--depth",
                        "advanced",
                        "--branch",
                        "feature/provider-adapters",
                        "--task-id",
                        "cli-blocked-001",
                        "--prompt-file",
                        str(path),
                    ]
                )
        result = json.loads(output.getvalue())
        self.assertEqual(2, exit_code)
        self.assertIn("signed approval record", result["error"])

    def test_audit_commands_record_verify_and_summarize_usage(self) -> None:
        month = datetime.now(timezone.utc).strftime("%Y-%m")
        with tempfile.TemporaryDirectory() as directory:
            ledger = Path(directory) / "audit.jsonl"
            record_output = io.StringIO()
            with contextlib.redirect_stdout(record_output):
                record_exit = main(
                    [
                        "audit",
                        "record",
                        "--ledger",
                        str(ledger),
                        "--task-id",
                        "cli-audit-001",
                        "--task-sha256",
                        "a" * 64,
                        "--provider",
                        "local",
                        "--mode",
                        "quality",
                        "--status",
                        "succeeded",
                        "--approval-status",
                        "approved",
                        "--approval-reference",
                        "approval-cli-001",
                        "--input-tokens",
                        "120",
                        "--output-tokens",
                        "30",
                        "--cache-read-tokens",
                        "20",
                        "--cost-usd",
                        "0.50",
                        "--rounds",
                        "2",
                        "--reason-code",
                        "human_approval_recorded",
                    ]
                )
            verify_output = io.StringIO()
            with contextlib.redirect_stdout(verify_output):
                verify_exit = main(
                    ["audit", "verify", "--ledger", str(ledger)]
                )
            summary_output = io.StringIO()
            with contextlib.redirect_stdout(summary_output):
                summary_exit = main(
                    [
                        "audit",
                        "summary",
                        "--ledger",
                        str(ledger),
                        "--month",
                        month,
                    ]
                )

        recorded = json.loads(record_output.getvalue())
        verified = json.loads(verify_output.getvalue())
        summary = json.loads(summary_output.getvalue())
        self.assertEqual(0, record_exit)
        self.assertTrue(recorded["recorded"])
        self.assertEqual(0, verify_exit)
        self.assertTrue(verified["valid"])
        self.assertEqual(0, summary_exit)
        self.assertEqual("0.5", summary["cost_usd"])
        self.assertEqual(150, summary["total_tokens"])

    def test_audit_command_rejects_unapproved_success(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                exit_code = main(
                    [
                        "audit",
                        "record",
                        "--ledger",
                        str(Path(directory) / "audit.jsonl"),
                        "--task-id",
                        "cli-audit-blocked",
                        "--task-sha256",
                        "a" * 64,
                        "--provider",
                        "local",
                        "--mode",
                        "quality",
                        "--status",
                        "succeeded",
                        "--approval-status",
                        "required",
                    ]
                )

        result = json.loads(output.getvalue())
        self.assertEqual(2, exit_code)
        self.assertIn("unapproved", result["error"])

    def test_signed_approval_unlocks_matching_quality_dry_run(self) -> None:
        prompt = "tarea sensible aprobada"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            key_path = root / "approval.key"
            key_path.write_bytes(b"k" * 32)
            prompt_path = root / "prompt.txt"
            prompt_path.write_text(prompt, encoding="utf-8")
            approval_path = root / "approval.json"
            scope = ApprovalScope(
                task_id="approved-cli-001",
                task_sha256=sha256(prompt.encode("utf-8")).hexdigest(),
                branch="feature/approval-records",
                provider="chatgpt",
                mode="quality",
                policy_version="1.0",
                registry_version="1.1",
                capabilities=(),
                allow_remote=True,
                risk="high",
                scope="large",
                depth="advanced",
                critical=False,
                external_write=False,
                destructive_action=False,
                secret_access=False,
                estimated_input_tokens=1000,
                estimated_output_tokens=250,
                estimated_cost_usd=Decimal("1.25"),
            )
            record = ApprovalAuthority(key_path.read_bytes()).issue(
                scope, "owner-001"
            )
            write_approval_record(approval_path, record)
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                exit_code = main(
                    [
                        "dry-run",
                        "--risk",
                        "high",
                        "--scope",
                        "large",
                        "--depth",
                        "advanced",
                        "--branch",
                        "feature/approval-records",
                        "--estimated-input-tokens",
                        "1000",
                        "--estimated-output-tokens",
                        "250",
                        "--estimated-cost-usd",
                        "1.25",
                        "--task-id",
                        "approved-cli-001",
                        "--prompt-file",
                        str(prompt_path),
                        "--approval-file",
                        str(approval_path),
                        "--approval-key-file",
                        str(key_path),
                    ]
                )

        result = json.loads(output.getvalue())
        self.assertEqual(0, exit_code)
        self.assertEqual("prepared", result["status"])
        self.assertTrue(result["plan"]["execution_allowed"])
        self.assertNotIn(prompt, output.getvalue())

    def test_signed_approval_rejects_changed_budget(self) -> None:
        prompt = "tarea aprobada con presupuesto exacto"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            key_path = root / "approval.key"
            key_path.write_bytes(b"k" * 32)
            prompt_path = root / "prompt.txt"
            prompt_path.write_text(prompt, encoding="utf-8")
            approval_path = root / "approval.json"
            approved_scope = ApprovalScope(
                task_id="changed-budget-001",
                task_sha256=sha256(prompt.encode("utf-8")).hexdigest(),
                branch="feature/approval-records",
                provider="chatgpt",
                mode="quality",
                policy_version="1.0",
                registry_version="1.1",
                capabilities=(),
                allow_remote=True,
                risk="high",
                scope="large",
                depth="advanced",
                critical=False,
                external_write=False,
                destructive_action=False,
                secret_access=False,
                estimated_input_tokens=1000,
                estimated_output_tokens=250,
                estimated_cost_usd=Decimal("1.25"),
            )
            write_approval_record(
                approval_path,
                ApprovalAuthority(key_path.read_bytes()).issue(
                    approved_scope, "owner-001"
                ),
            )
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                exit_code = main(
                    [
                        "dry-run",
                        "--risk",
                        "high",
                        "--scope",
                        "large",
                        "--depth",
                        "advanced",
                        "--branch",
                        "feature/approval-records",
                        "--estimated-input-tokens",
                        "1000",
                        "--estimated-output-tokens",
                        "250",
                        "--estimated-cost-usd",
                        "1.26",
                        "--task-id",
                        "changed-budget-001",
                        "--prompt-file",
                        str(prompt_path),
                        "--approval-file",
                        str(approval_path),
                        "--approval-key-file",
                        str(key_path),
                    ]
                )

        result = json.loads(output.getvalue())
        self.assertEqual(2, exit_code)
        self.assertIn("scope_mismatch", result["error"])

    def test_approval_commands_generate_issue_and_verify_record(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            key_path = root / "approval.key"
            record_path = root / "approval.json"
            key_output = io.StringIO()
            with contextlib.redirect_stdout(key_output):
                key_exit = main(
                    ["approvals", "keygen", "--key-file", str(key_path)]
                )
            scope_arguments = [
                "--task-id",
                "cli-approval-001",
                "--task-sha256",
                "a" * 64,
                "--branch",
                "feature/approval-records",
                "--provider",
                "chatgpt",
                "--mode",
                "quality",
                "--risk",
                "high",
                "--scope",
                "large",
                "--depth",
                "advanced",
                "--estimated-input-tokens",
                "1000",
                "--estimated-output-tokens",
                "250",
                "--estimated-cost-usd",
                "1.25",
            ]
            issue_output = io.StringIO()
            with contextlib.redirect_stdout(issue_output):
                issue_exit = main(
                    [
                        "approvals",
                        "issue",
                        "--key-file",
                        str(key_path),
                        "--output",
                        str(record_path),
                        "--approver-reference",
                        "owner-001",
                        *scope_arguments,
                    ]
                )
            verify_output = io.StringIO()
            with contextlib.redirect_stdout(verify_output):
                verify_exit = main(
                    [
                        "approvals",
                        "verify",
                        "--key-file",
                        str(key_path),
                        "--record",
                        str(record_path),
                        *scope_arguments,
                    ]
                )

        key_result = json.loads(key_output.getvalue())
        issue_result = json.loads(issue_output.getvalue())
        verify_result = json.loads(verify_output.getvalue())
        self.assertEqual(0, key_exit)
        self.assertTrue(key_result["created"])
        self.assertNotIn("key", key_result)
        self.assertEqual(0, issue_exit)
        self.assertTrue(issue_result["issued"])
        self.assertEqual(0, verify_exit)
        self.assertTrue(verify_result["valid"])

    def test_local_run_simulation_is_machine_readable_and_sanitized(self) -> None:
        prompt = "contenido local que no debe aparecer"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            prompt_path = root / "prompt.txt"
            prompt_path.write_text(prompt, encoding="utf-8")
            ledger_path = root / "audit.jsonl"
            output = io.StringIO()
            with patch(
                "ai_workspace.local_execution.current_git_branch",
                return_value="feature/local-execution",
            ), contextlib.redirect_stdout(output):
                exit_code = main(
                    [
                        "local-run",
                        "--risk",
                        "low",
                        "--scope",
                        "small",
                        "--depth",
                        "basic",
                        "--branch",
                        "feature/local-execution",
                        "--task-id",
                        "cli-local-run-001",
                        "--prompt-file",
                        str(prompt_path),
                        "--audit-ledger",
                        str(ledger_path),
                        "--simulate",
                    ]
                )

        payload = output.getvalue()
        result = json.loads(payload)
        self.assertEqual(0, exit_code)
        self.assertEqual("succeeded", result["status"])
        self.assertTrue(result["simulated"])
        self.assertNotIn(prompt, payload)

    def test_gemini_run_is_machine_readable_and_sanitized(self) -> None:
        prompt = "contenido remoto que no debe aparecer"
        fake_cli = Path(__file__).resolve().parent / "fake_gemini_cli.py"
        command = GeminiCliCommand(
            Path(sys.executable).resolve(),
            (str(fake_cli), "success", "0.71.1"),
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            prompt_path = root / "prompt.txt"
            prompt_path.write_text(prompt, encoding="utf-8")
            output = io.StringIO()
            with patch(
                "ai_workspace.gemini_cli_execution.current_git_branch",
                return_value="feature/gemini-cli-execution",
            ), patch(
                "ai_workspace.gemini_cli_execution.resolve_gemini_cli",
                return_value=command,
            ), contextlib.redirect_stdout(output):
                exit_code = main(
                    [
                        "gemini-run",
                        "--risk",
                        "low",
                        "--scope",
                        "small",
                        "--depth",
                        "basic",
                        "--branch",
                        "feature/gemini-cli-execution",
                        "--task-id",
                        "cli-gemini-001",
                        "--prompt-file",
                        str(prompt_path),
                        "--audit-ledger",
                        str(root / "audit.jsonl"),
                    ]
                )

        payload = output.getvalue()
        result = json.loads(payload)
        self.assertEqual(0, exit_code)
        self.assertEqual("succeeded", result["status"])
        self.assertEqual("gemini-cli", result["adapter"])
        self.assertNotIn(prompt, payload)

    def test_chatgpt_run_requires_signed_approval_despite_boolean_flag(self) -> None:
        prompt = "contenido remoto que no debe aparecer"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            prompt_path = root / "prompt.txt"
            prompt_path.write_text(prompt, encoding="utf-8")
            output = io.StringIO()
            with patch(
                "ai_workspace.chatgpt_execution.current_git_branch",
                return_value="feature/chatgpt-execution",
            ), contextlib.redirect_stdout(output):
                exit_code = main(
                    [
                        "chatgpt-run",
                        "--risk",
                        "high",
                        "--scope",
                        "large",
                        "--depth",
                        "advanced",
                        "--branch",
                        "feature/chatgpt-execution",
                        "--task-id",
                        "cli-chatgpt-approval-001",
                        "--prompt-file",
                        str(prompt_path),
                        "--human-approved",
                    ]
                )

        payload = output.getvalue()
        result = json.loads(payload)
        self.assertEqual(2, exit_code)
        self.assertEqual("approval_required", result["error_code"])
        self.assertNotIn(prompt, payload)

    def test_chatgpt_run_missing_credential_is_machine_readable(self) -> None:
        prompt = "contenido remoto que no debe aparecer"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            prompt_path = root / "prompt.txt"
            prompt_path.write_text(prompt, encoding="utf-8")
            output = io.StringIO()
            with patch(
                "ai_workspace.chatgpt_execution.current_git_branch",
                return_value="feature/chatgpt-execution",
            ), patch.dict(
                os.environ, {"OPENAI_API_KEY": ""}
            ), contextlib.redirect_stdout(output):
                exit_code = main(
                    [
                        "chatgpt-run",
                        "--risk",
                        "low",
                        "--scope",
                        "small",
                        "--depth",
                        "basic",
                        "--branch",
                        "feature/chatgpt-execution",
                        "--task-id",
                        "cli-chatgpt-credential-001",
                        "--prompt-file",
                        str(prompt_path),
                    ]
                )

        payload = output.getvalue()
        result = json.loads(payload)
        self.assertEqual(2, exit_code)
        self.assertEqual("credential_missing", result["error_code"])
        self.assertNotIn(prompt, payload)
        self.assertNotIn("private fake response", payload)

    def test_local_llm_run_is_private_machine_readable_and_zero_cost(self) -> None:
        prompt = "contenido privado local que no debe aparecer"
        response = LocalLlmHttpResponse(
            status=200,
            headers={"content-type": "application/json"},
            body=json.dumps(
                {
                    "choices": [
                        {"message": {"content": "respuesta privada efimera"}}
                    ],
                    "usage": {"prompt_tokens": 12, "completion_tokens": 5},
                }
            ).encode("utf-8"),
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            prompt_path = root / "prompt.txt"
            prompt_path.write_text(prompt, encoding="utf-8")
            output = io.StringIO()
            with patch(
                "ai_workspace.local_llm_execution.current_git_branch",
                return_value="feature/local-llm-backend",
            ), patch(
                "ai_workspace.local_llm_execution.LoopbackHttpTransport.send",
                return_value=response,
            ), contextlib.redirect_stdout(output):
                exit_code = main(
                    [
                        "local-llm-run",
                        "--risk",
                        "low",
                        "--scope",
                        "small",
                        "--depth",
                        "basic",
                        "--branch",
                        "feature/local-llm-backend",
                        "--capability",
                        "private-context",
                        "--local-only",
                        "--task-id",
                        "cli-local-llm-001",
                        "--prompt-file",
                        str(prompt_path),
                        "--audit-ledger",
                        str(root / "audit.jsonl"),
                    ]
                )

        payload = output.getvalue()
        result = json.loads(payload)
        self.assertEqual(0, exit_code)
        self.assertEqual("succeeded", result["status"])
        self.assertEqual("local-llm", result["adapter"])
        self.assertEqual("0", result["usage"]["cost_usd"])
        self.assertEqual("provider-reported", result["usage"]["token_source"])
        self.assertNotIn(prompt, payload)
        self.assertNotIn("respuesta privada efimera", payload)

    def test_local_llm_run_requires_signed_approval_despite_boolean_flag(self) -> None:
        prompt = "contenido privado sensible"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            prompt_path = root / "prompt.txt"
            prompt_path.write_text(prompt, encoding="utf-8")
            output = io.StringIO()
            with patch(
                "ai_workspace.local_llm_execution.current_git_branch",
                return_value="feature/local-llm-backend",
            ), contextlib.redirect_stdout(output):
                exit_code = main(
                    [
                        "local-llm-run",
                        "--risk",
                        "high",
                        "--scope",
                        "large",
                        "--depth",
                        "advanced",
                        "--branch",
                        "feature/local-llm-backend",
                        "--capability",
                        "private-context",
                        "--local-only",
                        "--task-id",
                        "cli-local-llm-approval-001",
                        "--prompt-file",
                        str(prompt_path),
                        "--human-approved",
                    ]
                )

        payload = output.getvalue()
        result = json.loads(payload)
        self.assertEqual(2, exit_code)
        self.assertEqual("approval_required", result["error_code"])
        self.assertNotIn(prompt, payload)


if __name__ == "__main__":
    unittest.main()
