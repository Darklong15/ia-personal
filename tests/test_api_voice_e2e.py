from __future__ import annotations

import base64
from datetime import datetime, timezone
from decimal import Decimal
from hashlib import sha256
import json
from pathlib import Path
import tempfile
import unittest

from ai_workspace.api_server import ApiCore
from ai_workspace.approval_records import ApprovalAuthority, ApprovalScope
from ai_workspace.context_summaries import summary_from_mapping
from ai_workspace.execution_audit import ExecutionAuditLedger
from ai_workspace.local_memory import LocalMemory
from ai_workspace.network_guard import (
    BindDecision,
    TunnelVerification,
    resolve_bind_host,
)
from ai_workspace.voice_pipeline import (
    V2VoiceAuditRecorder,
    VoiceConfig,
    VoicePipeline,
)


DEVICE_VALUE = "-".join(("voice", "device", "value", "offline"))
FIXED_NOW = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
INPUT_AUDIO = b"private-audio-input"
PRIVATE_TRANSCRIPT = "brief alpha"


class FakeTunnelVerifier:
    def __init__(self, available: bool) -> None:
        self.available = available

    def verify(
        self, host: str, *, wireguard_interface: str | None
    ) -> TunnelVerification:
        return TunnelVerification(
            self.available,
            self.available,
            self.available,
            "tailscale0",
            "verified" if self.available else "tunnel_unavailable",
        )


class FakeSttEngine:
    backend = "offline-stt"

    def __init__(self, transcript: str = PRIVATE_TRANSCRIPT) -> None:
        self.transcript = transcript
        self.received: list[bytes] = []

    def transcribe(self, audio_bytes: bytes, *, language: str) -> str:
        self.received.append(audio_bytes)
        return self.transcript


class FakeTtsEngine:
    backend = "offline-tts"

    def __init__(self) -> None:
        self.received: list[str] = []

    def synthesize(self, text: str) -> bytes:
        self.received.append(text)
        return b"WAVE:" + text.encode("utf-8")


class ApiVoiceE2ETests(unittest.TestCase):
    def test_private_tunnel_voice_brief_audio_and_hmac_replay_protection(self) -> None:
        verified = resolve_bind_host(
            "100.64.20.30",
            allow_private_tunnel=True,
            verifier=FakeTunnelVerifier(True),
        )
        degraded = resolve_bind_host(
            "100.64.20.30",
            allow_private_tunnel=True,
            verifier=FakeTunnelVerifier(False),
        )
        self.assertEqual("100.64.20.30", verified.effective_host)
        self.assertEqual("private_tunnel", verified.mode)
        self.assertEqual("127.0.0.1", degraded.effective_host)
        self.assertTrue(degraded.degraded)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self._index_workspace(root)
            ledger_path = root / "audit.jsonl"
            ledger = ExecutionAuditLedger(ledger_path)
            key_material = bytes(range(32, 64))
            authority = ApprovalAuthority(key_material)
            stt = FakeSttEngine()
            tts = FakeTtsEngine()
            core = self._core(
                root,
                verified,
                ledger,
                stt,
                tts,
                authority=authority,
            )
            before_voice = self._relative_files(root)

            command = core.handle(
                "POST",
                "/v1/voice/command",
                headers=self._headers(),
                client_id="tailscale-command",
                body=self._audio_body(),
            )

            self.assertEqual(200, command.status)
            self.assertEqual("brief", command.body["intent"])
            self.assertEqual("succeeded", command.body["status"])
            self.assertNotIn("transcript", command.body)
            self.assertEqual(INPUT_AUDIO, stt.received[0])
            response_audio = base64.b64decode(command.body["response_audio_b64"])
            self.assertTrue(response_audio.startswith(b"WAVE:"))
            self.assertEqual(before_voice, self._relative_files(root))

            scope = self._scope("voice-confirmation")
            record = authority.issue(
                scope, "reviewer", expires_in_minutes=1, now=FIXED_NOW
            )
            request = {
                "nonce": "voice-nonce-value01",
                "record": record.to_dict(),
                "expected_scope": scope.to_dict(),
            }
            accepted = core.handle(
                "POST",
                "/v1/approvals/verify",
                headers=self._headers(),
                client_id="tailscale-approval",
                body=request,
            )
            replay = core.handle(
                "POST",
                "/v1/approvals/verify",
                headers=self._headers(),
                client_id="tailscale-replay",
                body=request,
            )
            self.assertEqual(200, accepted.status)
            self.assertEqual(409, replay.status)
            self.assertEqual("nonce_replayed", replay.body["error"])

            audit = ledger_path.read_text(encoding="utf-8")
            combined = json.dumps([command.body, accepted.body, replay.body])
            for private_value in (
                DEVICE_VALUE,
                key_material.hex(),
                INPUT_AUDIO.decode("ascii"),
                PRIVATE_TRANSCRIPT,
            ):
                self.assertNotIn(private_value, audit)
            self.assertNotIn(DEVICE_VALUE, combined)
            self.assertNotIn(key_material.hex(), combined)
            reasons = {
                reason
                for line in audit.splitlines()
                for reason in json.loads(line)["reason_codes"]
            }
            self.assertTrue(
                {
                    "api_voice_transcribed",
                    "api_voice_synthesized",
                    "api_voice_command_completed",
                    "api_approval_verified",
                    "api_approval_replay_blocked",
                }
                <= reasons
            )
            self.assertTrue(ExecutionAuditLedger(ledger_path).verify().valid)
            private_names = {
                path.name
                for path in root.rglob("*")
                if path.is_file()
                and ("audio" in path.name.lower() or "transcript" in path.name.lower())
            }
            self.assertEqual(set(), private_names)

    def test_transcribe_and_synthesize_return_only_sanitized_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            ledger = ExecutionAuditLedger(root / "audit.jsonl")
            stt = FakeSttEngine("health")
            tts = FakeTtsEngine()
            core = self._core(root, self._loopback(), ledger, stt, tts)

            transcribed = core.handle(
                "POST",
                "/v1/voice/transcribe",
                headers=self._headers(),
                client_id="transcribe",
                body=self._audio_body(),
            )
            synthesized = core.handle(
                "POST",
                "/v1/voice/synthesize",
                headers=self._headers(),
                client_id="synthesize",
                body={"text": "Short safe response"},
            )

            self.assertEqual(200, transcribed.status)
            self.assertEqual(
                {
                    "audio_sha256",
                    "transcript_sha256",
                    "audio_bytes",
                    "duration_ms",
                    "backend",
                    "status",
                },
                set(transcribed.body),
            )
            self.assertEqual(200, synthesized.status)
            self.assertEqual(
                {
                    "audio_b64",
                    "text_sha256",
                    "audio_sha256",
                    "audio_bytes",
                    "backend",
                    "status",
                },
                set(synthesized.body),
            )
            self.assertEqual(
                b"WAVE:Short safe response",
                base64.b64decode(synthesized.body["audio_b64"]),
            )

    def test_voice_endpoints_fail_closed_for_invalid_or_unsafe_requests(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            ledger_path = root / "audit.jsonl"
            stt = FakeSttEngine("dance")
            core = self._core(
                root,
                self._loopback(),
                ExecutionAuditLedger(ledger_path),
                stt,
                FakeTtsEngine(),
            )
            inactive = core.handle(
                "POST",
                "/v1/voice/command",
                headers=self._headers(),
                client_id="inactive",
                body={**self._audio_body(), "push_to_talk_active": False},
            )
            invalid_b64 = core.handle(
                "POST",
                "/v1/voice/transcribe",
                headers=self._headers(),
                client_id="base64",
                body={**self._audio_body(), "audio_b64": "%%%"},
            )
            unknown = core.handle(
                "POST",
                "/v1/voice/command",
                headers=self._headers(),
                client_id="unknown",
                body=self._audio_body(),
            )
            stt.transcript = "delete workspace"
            destructive = core.handle(
                "POST",
                "/v1/voice/command",
                headers=self._headers(),
                client_id="destructive",
                body=self._audio_body(),
            )
            sensitive = core.handle(
                "POST",
                "/v1/voice/synthesize",
                headers=self._headers(),
                client_id="sensitive",
                body={"text": "secret" + ":" + "hidden-value"},
            )
            invalid_token = core.handle(
                "POST",
                "/v1/voice/transcribe",
                headers={"Authorization": "Bearer " + "-".join(("wrong", "value"))},
                client_id="invalid-token",
                body=self._audio_body(),
            )
            core.control.set_kill_switch(True)
            disabled = core.handle(
                "POST",
                "/v1/voice/transcribe",
                headers=self._headers(),
                client_id="disabled",
                body=self._audio_body(),
            )

            self.assertEqual(403, inactive.status)
            self.assertEqual(400, invalid_b64.status)
            self.assertEqual(400, unknown.status)
            self.assertEqual(403, destructive.status)
            self.assertEqual(400, sensitive.status)
            self.assertEqual(403, invalid_token.status)
            self.assertEqual(503, disabled.status)
            audit = ledger_path.read_text(encoding="utf-8")
            self.assertNotIn("delete workspace", audit)
            self.assertNotIn("hidden-value", audit)
            self.assertIn("api_voice_rejected", audit)

    @staticmethod
    def _voice_config() -> VoiceConfig:
        return VoiceConfig(
            version="1.0",
            mode="push_to_talk",
            language="en",
            stt_backend="faster_whisper",
            stt_model="test",
            stt_device="cpu",
            tts_backend="piper",
            tts_device="cpu",
            max_audio_bytes=1024,
            max_audio_duration_ms=5000,
            max_tts_chars=1000,
            persist_audio=False,
            persist_transcript=False,
        )

    def _core(
        self,
        root: Path,
        decision: BindDecision,
        ledger: ExecutionAuditLedger,
        stt: FakeSttEngine,
        tts: FakeTtsEngine,
        *,
        authority: ApprovalAuthority | None = None,
    ) -> ApiCore:
        pipeline = VoicePipeline(
            self._voice_config(), stt, tts, V2VoiceAuditRecorder(ledger)
        )
        return ApiCore(
            token=DEVICE_VALUE,
            bind_decision=decision,
            memory_root=root,
            doctor_handler=lambda: {"overall_status": "ok", "checks": []},
            rate_limit_requests=100,
            rate_limit_window_seconds=60,
            audit_ledger=ledger,
            approval_authority=authority,
            nonce_registry_path=root / "nonces.sqlite3",
            approval_clock=lambda: FIXED_NOW,
            voice_pipeline=pipeline,
        )

    @staticmethod
    def _headers() -> dict[str, str]:
        return {"Authorization": f"Bearer {DEVICE_VALUE}"}

    @staticmethod
    def _audio_body() -> dict[str, object]:
        return {
            "audio_b64": base64.b64encode(INPUT_AUDIO).decode("ascii"),
            "duration_ms": 750,
            "push_to_talk_active": True,
        }

    @staticmethod
    def _loopback() -> BindDecision:
        return resolve_bind_host("127.0.0.1", allow_private_tunnel=False)

    @staticmethod
    def _relative_files(root: Path) -> set[str]:
        return {
            path.relative_to(root).as_posix()
            for path in root.rglob("*")
            if path.is_file()
        }

    @staticmethod
    def _scope(task_id: str) -> ApprovalScope:
        return ApprovalScope(
            task_id=task_id,
            task_sha256=sha256(task_id.encode("utf-8")).hexdigest(),
            branch="feature/api-voice-e2e",
            provider="local",
            mode="balanced",
            policy_version="policy-1",
            registry_version="registry-1",
            capabilities=("api", "voice"),
            allow_remote=True,
            risk="medium",
            scope="medium",
            depth="advanced",
            critical=False,
            external_write=False,
            destructive_action=False,
            secret_access=False,
            estimated_input_tokens=100,
            estimated_output_tokens=100,
            estimated_cost_usd=Decimal("0"),
        )

    @staticmethod
    def _index_workspace(root: Path) -> None:
        summary = summary_from_mapping(
            {
                "workspace": "alpha",
                "task_id": "voice-brief",
                "created_at": "2026-01-02T03:04:05Z",
                "objective": "Prepare the offline release brief",
                "decisions": ["Keep voice processing in memory"],
                "constraints": ["No external services"],
                "approvals": [],
                "modified_files": [],
                "tests_run": [],
                "results": [],
                "pending_items": ["Review the brief"],
                "open_risks": ["None"],
            }
        )
        memory = LocalMemory(root, "alpha")
        memory.index_summary(summary, root / "alpha-summary.json")
        project = root / "project"
        project.mkdir()
        (project / "TASKS.md").write_text(
            "# Tasks\nOffline voice brief checklist\n", encoding="utf-8"
        )
        memory.index_markdown(project)


if __name__ == "__main__":
    unittest.main()
