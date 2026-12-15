from __future__ import annotations

from contextlib import redirect_stdout
from hashlib import sha256
from io import BytesIO, StringIO
import json
import math
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import wave

from ai_workspace.cli import main
from ai_workspace.voice_emotion import (
    EMOTION_CATALOG,
    EMOTION_PRESETS,
    OPERATIONAL_STATES,
    ExpressionStateContract,
    VoiceEmotionContractError,
    create_expression_state,
    resolve_emotion,
)
from ai_workspace.voice_pipeline import Qwen3TtsEngine


ROOT = Path(__file__).resolve().parents[1]
VOICE_CONFIG = ROOT / "config" / "voice.toml"


def make_wav() -> bytes:
    output = BytesIO()
    with wave.open(output, "wb") as wav_file:
        wav_file.setnchannels(1)
        wav_file.setsampwidth(2)
        wav_file.setframerate(24_000)
        wav_file.writeframes(b"\x00\x00\x01\x00")
    return output.getvalue()


class CatalogTests(unittest.TestCase):
    def test_closed_catalogs_are_exact_and_independent(self) -> None:
        self.assertEqual(
            (
                "neutral",
                "happy",
                "excited",
                "curious",
                "thinking",
                "focused",
                "surprised",
                "concerned",
                "empathetic",
                "sad",
                "wink",
                "confused",
                "serious",
                "sleepy",
                "alert",
            ),
            EMOTION_CATALOG,
        )
        self.assertEqual(
            (
                "idle",
                "listening",
                "thinking",
                "generating",
                "speaking",
                "executing",
                "completed",
                "error",
                "suspended",
                "offline",
            ),
            OPERATIONAL_STATES,
        )
        contract = create_expression_state(
            operational_state="executing", emotion="happy", intensity=0.7
        )
        self.assertEqual("executing", contract.operational_state)
        self.assertEqual("happy", contract.emotion)

    def test_presets_are_complete_and_immutable(self) -> None:
        self.assertEqual(set(EMOTION_CATALOG), set(EMOTION_PRESETS))
        with self.assertRaises(TypeError):
            EMOTION_PRESETS["neutral"] = EMOTION_PRESETS["happy"]

    def test_emotion_resolution_is_exact_and_fail_closed(self) -> None:
        resolved = resolve_emotion("happy")
        self.assertEqual("happy", resolved.emotion)
        self.assertFalse(resolved.fallback_applied)
        for invalid in (
            None,
            "",
            " happy",
            "happy ",
            "HAPPY",
            "happy;execute",
            7,
            True,
            ["happy"],
        ):
            with self.subTest(invalid=invalid):
                fallback = resolve_emotion(invalid)
                self.assertEqual("neutral", fallback.emotion)
                self.assertTrue(fallback.fallback_applied)


class ExpressionStateContractTests(unittest.TestCase):
    def test_round_trip_has_only_sanitized_v1_fields(self) -> None:
        contract = create_expression_state(
            operational_state="speaking",
            emotion="empathetic",
            intensity=0.65,
            transition_ms=300,
            speaking=True,
        )
        payload = contract.to_dict()
        self.assertEqual(
            {
                "schema_version",
                "operational_state",
                "emotion",
                "intensity",
                "transition_ms",
                "speaking",
                "fallback_applied",
            },
            set(payload),
        )
        self.assertEqual(contract, ExpressionStateContract.from_dict(payload))
        serialized = json.dumps(payload, sort_keys=True)
        for forbidden in ("prompt", "transcript", "audio", "secret"):
            self.assertNotIn(forbidden, serialized)

    def test_unknown_emotion_falls_back_in_safe_construction_and_parsing(self) -> None:
        contract = create_expression_state(
            operational_state="error", emotion="untrusted value", intensity=0.4
        )
        self.assertEqual("neutral", contract.emotion)
        self.assertTrue(contract.fallback_applied)

        payload = contract.to_dict()
        payload["emotion"] = "not-catalogued"
        payload["fallback_applied"] = False
        parsed = ExpressionStateContract.from_dict(payload)
        self.assertEqual("neutral", parsed.emotion)
        self.assertTrue(parsed.fallback_applied)

    def test_schema_state_and_fields_are_strict(self) -> None:
        valid = create_expression_state(
            operational_state="idle", emotion="neutral", intensity=0.5
        ).to_dict()
        for field, value in (
            ("schema_version", "2.0"),
            ("operational_state", "unknown"),
        ):
            with self.subTest(field=field):
                payload = dict(valid)
                payload[field] = value
                with self.assertRaises(VoiceEmotionContractError):
                    ExpressionStateContract.from_dict(payload)

        for extra in ("prompt", "transcript", "audio", "private_note"):
            with self.subTest(extra=extra):
                payload = dict(valid)
                payload[extra] = "must be rejected"
                with self.assertRaises(VoiceEmotionContractError):
                    ExpressionStateContract.from_dict(payload)

    def test_intensity_is_finite_float_in_closed_range(self) -> None:
        for value in (0.0, 1.0, 0.25):
            with self.subTest(value=value):
                contract = create_expression_state(
                    operational_state="idle", intensity=value
                )
                self.assertEqual(value, contract.intensity)
        for invalid in (True, False, 0, 1, -0.01, 1.01, math.nan, math.inf, -math.inf):
            with self.subTest(invalid=invalid):
                with self.assertRaises(VoiceEmotionContractError):
                    create_expression_state(
                        operational_state="idle", intensity=invalid
                    )

    def test_transition_and_booleans_are_strict(self) -> None:
        for value in (100, 250, 1000):
            with self.subTest(value=value):
                contract = create_expression_state(
                    operational_state="idle", intensity=0.5, transition_ms=value
                )
                self.assertEqual(value, contract.transition_ms)
        for invalid in (True, 99, 1001, 250.0):
            with self.subTest(invalid=invalid):
                with self.assertRaises(VoiceEmotionContractError):
                    create_expression_state(
                        operational_state="idle",
                        intensity=0.5,
                        transition_ms=invalid,
                    )
        with self.assertRaises(VoiceEmotionContractError):
            create_expression_state(
                operational_state="idle", intensity=0.5, speaking=1
            )


class VoiceEmotionIntegrationTests(unittest.TestCase):
    class DesignModel:
        def __init__(self) -> None:
            self.calls = []

        def generate_voice_design(self, **kwargs):
            self.calls.append(kwargs)
            return ([0.0, 0.1, -0.1], 24_000)

    def test_voice_design_applies_only_closed_emotion_modifier(self) -> None:
        model = self.DesignModel()
        engine = Qwen3TtsEngine(
            model, mode="voice_design", instruct="base identity"
        )
        engine.synthesize("mensaje", emotion="happy")
        self.assertTrue(model.calls[0]["instruct"].startswith("base identity"))
        self.assertIn("happy", model.calls[0]["instruct"])

        engine.synthesize("mensaje", emotion="unknown free text")
        self.assertNotIn("unknown free text", model.calls[1]["instruct"])
        self.assertIn("neutral", model.calls[1]["instruct"])

    def test_voice_clone_ignores_emotion_and_keeps_fixed_identity(self) -> None:
        class CloneModel:
            def __init__(self) -> None:
                self.calls = []

            def create_voice_clone_prompt(self, **kwargs):
                return "fixed-prompt"

            def generate_voice_clone(self, **kwargs):
                self.calls.append(kwargs)
                return ([0.0, 0.1, -0.1], 24_000)

        reference = make_wav()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "reference.wav"
            path.write_bytes(reference)
            model = CloneModel()
            engine = Qwen3TtsEngine(
                model,
                mode="voice_clone",
                ref_audio_path=path,
                ref_audio_sha256=sha256(reference).hexdigest(),
                ref_text="reference words",
            )
            engine.synthesize("mensaje", emotion="happy")
        self.assertNotIn("instruct", model.calls[0])

    def test_status_reports_contract_metadata_without_loading_models(self) -> None:
        stream = StringIO()
        with (
            patch("ai_workspace.cli._optional_module_available", return_value=False),
            patch("ai_workspace.cli._passive_cuda_available", return_value=False),
            patch.object(
                Qwen3TtsEngine,
                "_load_model",
                side_effect=AssertionError("must remain passive"),
            ),
            redirect_stdout(stream),
        ):
            status = main(["voice-status", "--config", str(VOICE_CONFIG)])
        payload = json.loads(stream.getvalue())
        self.assertEqual(0, status)
        self.assertEqual("1.0", payload["emotion_contract_version"])
        self.assertEqual(15, payload["emotions_count"])
        self.assertEqual(10, payload["operational_states_count"])

    def test_expression_cli_is_offline_deterministic_and_fail_closed(self) -> None:
        stream = StringIO()
        with redirect_stdout(stream):
            status = main(
                [
                    "voice-expression",
                    "--state",
                    "speaking",
                    "--emotion",
                    "HAPPY",
                    "--intensity",
                    "0.75",
                    "--transition-ms",
                    "300",
                    "--speaking",
                ]
            )
        payload = json.loads(stream.getvalue())
        self.assertEqual(0, status)
        self.assertEqual("neutral", payload["emotion"])
        self.assertTrue(payload["fallback_applied"])
        self.assertTrue(payload["speaking"])

        stream = StringIO()
        with redirect_stdout(stream):
            status = main(
                [
                    "voice-expression",
                    "--state",
                    "invalid-state",
                    "--intensity",
                    "0.5",
                ]
            )
        self.assertEqual(2, status)
        self.assertEqual(
            {"error": "operational_state is invalid"},
            json.loads(stream.getvalue()),
        )


if __name__ == "__main__":
    unittest.main()
