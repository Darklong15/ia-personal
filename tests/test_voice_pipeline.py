from __future__ import annotations

from hashlib import sha256
from io import BytesIO
import importlib.util
import json
import math
import os
from pathlib import Path
import struct
import sys
import tempfile
import unittest
from unittest.mock import patch
import wave

from ai_workspace.execution_audit import ExecutionAuditLedger
from ai_workspace.voice_pipeline import (
    FasterWhisperEngine,
    InMemoryVoiceAuditRecorder,
    PiperTtsEngine,
    V2VoiceAuditRecorder,
    VoiceConfig,
    VoiceConfigurationError,
    VoiceDependencyError,
    VoicePipeline,
    VoicePipelineError,
    VoiceValidationError,
    _decode_wav_to_16k_mono_float32,
)


ROOT = Path(__file__).resolve().parents[1]
VOICE_CONFIG = ROOT / "config" / "voice.toml"
NUMPY_AVAILABLE = importlib.util.find_spec("numpy") is not None


def make_wav(*, sample_rate: int = 22_050, channels: int = 1) -> bytes:
    frame_count = sample_rate // 10
    frames = bytearray()
    for index in range(frame_count):
        sample = int(16_000 * math.sin(2 * math.pi * 440 * index / sample_rate))
        values = (sample,) if channels == 1 else (sample, -sample)
        frames.extend(struct.pack("<" + "h" * channels, *values))
    output = BytesIO()
    with wave.open(output, "wb") as wav_file:
        wav_file.setnchannels(channels)
        wav_file.setsampwidth(2)
        wav_file.setframerate(sample_rate)
        wav_file.writeframes(frames)
    return output.getvalue()


class FakeSttEngine:
    backend = "fake_stt"

    def __init__(self, transcript: str = "frase privada de prueba") -> None:
        self.transcript = transcript

    def transcribe(self, audio_bytes: bytes, *, language: str) -> str:
        return self.transcript


class FakeTtsEngine:
    backend = "fake_tts"

    def __init__(self, audio: bytes = b"private-synthesized-audio") -> None:
        self.audio = audio

    def synthesize(self, text: str) -> bytes:
        return self.audio


class VoiceConfigTests(unittest.TestCase):
    def test_default_config_is_strict_and_private(self) -> None:
        config = VoiceConfig.from_file(VOICE_CONFIG)

        self.assertEqual("1.0", config.version)
        self.assertEqual("push_to_talk", config.mode)
        self.assertFalse(config.persist_audio)
        self.assertFalse(config.persist_transcript)
        self.assertEqual(5_000_000, config.max_audio_bytes)
        self.assertEqual(60_000, config.max_audio_duration_ms)

    def test_config_fails_closed_for_unsafe_privacy_values(self) -> None:
        original = VOICE_CONFIG.read_text(encoding="utf-8")
        cases = (
            ("persist_audio = false", "persist_audio = true"),
            ("persist_transcript = false", "persist_transcript = true"),
            ('mode = "push_to_talk"', 'mode = "continuous"'),
        )
        for old, new in cases:
            with self.subTest(setting=new), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "voice.toml"
                path.write_text(original.replace(old, new), encoding="utf-8")
                with self.assertRaises(VoiceConfigurationError):
                    VoiceConfig.from_file(path)


class VoicePipelineTests(unittest.TestCase):
    def setUp(self) -> None:
        self.config = VoiceConfig.from_file(VOICE_CONFIG)
        self.audit = InMemoryVoiceAuditRecorder()
        self.pipeline = VoicePipeline(
            self.config,
            FakeSttEngine(),
            FakeTtsEngine(),
            self.audit,
        )

    def test_stt_rejects_inactive_push_to_talk_empty_and_limits(self) -> None:
        cases = (
            (b"audio", 10, False),
            (b"", 10, True),
            (b"a" * (self.config.max_audio_bytes + 1), 10, True),
            (b"audio", self.config.max_audio_duration_ms + 1, True),
        )
        for audio, duration_ms, active in cases:
            with self.subTest(size=len(audio), duration=duration_ms, active=active):
                with self.assertRaises(VoiceValidationError):
                    self.pipeline.transcribe_bytes(
                        audio,
                        duration_ms=duration_ms,
                        push_to_talk_active=active,
                    )
        self.assertEqual(4, len(self.audit.events))
        self.assertTrue(
            all(event.event_type == "voice_rejected" for event in self.audit.events)
        )

    def test_tts_rejects_empty_oversized_and_secret_like_text(self) -> None:
        secret_like = "api" + "_key" + ": " + "x" * 12
        for text in ("", "x" * (self.config.max_tts_chars + 1), secret_like):
            with self.subTest(length=len(text)):
                with self.assertRaises(VoiceValidationError):
                    self.pipeline.synthesize_text(text)
        self.assertEqual(3, len(self.audit.events))

    def test_complete_cycle_hashes_metrics_and_v2_ledger_are_sanitized(self) -> None:
        raw_audio = b"private-input-audio"
        transcript = "frase privada de prueba"
        synthesized = b"private-synthesized-audio"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            ledger_path = root / "audit.jsonl"
            pipeline = VoicePipeline(
                self.config,
                FakeSttEngine(transcript),
                FakeTtsEngine(synthesized),
                V2VoiceAuditRecorder(ExecutionAuditLedger(ledger_path)),
            )
            before = set(root.iterdir())
            stt = pipeline.transcribe_bytes(raw_audio, duration_ms=825)
            tts = pipeline.synthesize_text(stt.transcript)
            after = set(root.iterdir())
            ledger_text = ledger_path.read_text(encoding="utf-8")

        self.assertEqual(sha256(raw_audio).hexdigest(), stt.audio_sha256)
        self.assertEqual(
            sha256(transcript.encode("utf-8")).hexdigest(),
            stt.transcript_sha256,
        )
        self.assertEqual(825, stt.duration_ms)
        self.assertEqual(len(raw_audio), stt.audio_bytes)
        self.assertEqual(sha256(synthesized).hexdigest(), tts.audio_sha256)
        self.assertEqual(len(synthesized), tts.audio_bytes)
        self.assertNotIn(raw_audio.decode("utf-8"), ledger_text)
        self.assertNotIn(transcript, ledger_text)
        self.assertNotIn(synthesized.decode("utf-8"), ledger_text)
        self.assertEqual({ledger_path}, after - before)
        records = [json.loads(line) for line in ledger_text.splitlines()]
        self.assertEqual(
            ["voice_stt_completed", "voice_tts_completed"],
            [record["task_id"] for record in records],
        )
        self.assertEqual(2, records[-1]["schema_version"])
        self.assertTrue(ExecutionAuditLedger(ledger_path).verify().valid)

    def test_optional_dependencies_fail_in_a_controlled_way(self) -> None:
        with patch.dict(sys.modules, {"faster_whisper": None}):
            with self.assertRaises(VoiceDependencyError):
                FasterWhisperEngine()
        with patch.dict(sys.modules, {"piper": None}):
            with self.assertRaises(VoiceDependencyError):
                PiperTtsEngine("missing-model.onnx")


@unittest.skipUnless(NUMPY_AVAILABLE, "numpy is not installed")
class FasterWhisperEngineTests(unittest.TestCase):
    def test_wav_decoder_normalizes_mixes_and_resamples_without_files(self) -> None:
        previous_directory = Path.cwd()
        with tempfile.TemporaryDirectory() as directory:
            work_directory = Path(directory)
            before = set(work_directory.iterdir())
            try:
                os.chdir(work_directory)
                mono = _decode_wav_to_16k_mono_float32(make_wav(channels=1))
                stereo = _decode_wav_to_16k_mono_float32(make_wav(channels=2))
            finally:
                os.chdir(previous_directory)
            after = set(work_directory.iterdir())

        self.assertEqual(before, after)
        self.assertEqual("float32", mono.dtype.name)
        self.assertEqual(1_600, len(mono))
        self.assertLessEqual(float(abs(mono).max()), 1.0)
        self.assertEqual((1_600,), stereo.shape)
        self.assertLess(float(abs(stereo).max()), 0.0001)

    def test_transcribe_passes_decoded_wav_and_falls_back_for_other_formats(self) -> None:
        class FakeModel:
            def __init__(self) -> None:
                self.inputs = []

            def transcribe(self, audio_input, *, language: str):
                self.inputs.append((audio_input, language))
                return ([type("Segment", (), {"text": " texto "})()], None)

        engine = FasterWhisperEngine.__new__(FasterWhisperEngine)
        engine._model = FakeModel()

        self.assertEqual("texto", engine.transcribe(make_wav(), language="es"))
        self.assertEqual("texto", engine.transcribe(b"not-a-wav", language="es"))

        wav_input, wav_language = engine._model.inputs[0]
        fallback_input, fallback_language = engine._model.inputs[1]
        self.assertEqual("float32", wav_input.dtype.name)
        self.assertEqual((1_600,), wav_input.shape)
        self.assertEqual("es", wav_language)
        self.assertIsInstance(fallback_input, BytesIO)
        self.assertEqual(b"not-a-wav", fallback_input.getvalue())
        self.assertEqual("es", fallback_language)

    def test_corrupt_wav_raises_sanitized_pipeline_error(self) -> None:
        engine = FasterWhisperEngine.__new__(FasterWhisperEngine)
        engine._model = object()
        private_payload = b"private-audio-content"

        with self.assertRaisesRegex(
            VoicePipelineError, "^WAV audio could not be decoded$"
        ) as raised:
            engine.transcribe(
                b"RIFF\x00\x00\x00\x00WAVE" + private_payload,
                language="es",
            )

        self.assertNotIn(private_payload.decode("ascii"), str(raised.exception))


if __name__ == "__main__":
    unittest.main()
