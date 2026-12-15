from __future__ import annotations

from contextlib import redirect_stdout
from dataclasses import replace
from hashlib import sha256
from io import BytesIO, StringIO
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
from ai_workspace.cli import main
from ai_workspace.voice_pipeline import (
    FasterWhisperEngine,
    IDENTIDAD_V14,
    InMemoryVoiceAuditRecorder,
    PiperTtsEngine,
    Qwen3TtsEngine,
    V2VoiceAuditRecorder,
    VoiceConfig,
    VoiceConfigurationError,
    VoiceDependencyError,
    VoicePipeline,
    VoicePipelineError,
    VoiceValidationError,
    build_tts_engine,
    _decode_wav_to_16k_mono_float32,
    process_v14_dsp,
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
        self.assertEqual("piper", config.tts_backend)
        self.assertIsNotNone(config.qwen_tts)
        self.assertEqual(
            "v14_fusion_equilibrada", config.qwen_tts.profile
        )
        self.assertEqual("cuda:0", config.qwen_tts.device)
        self.assertEqual("bfloat16", config.qwen_tts.dtype)
        self.assertEqual("sdpa", config.qwen_tts.attn_implementation)
        self.assertEqual("Spanish", config.qwen_tts.language)
        self.assertEqual("voice_clone", config.qwen_tts.selected.mode)
        self.assertEqual(IDENTIDAD_V14, config.qwen_tts.selected.instruct)
        self.assertEqual(
            "voice_design", config.qwen_tts.profiles["jarvis_clasico"].mode
        )
        self.assertIsNotNone(config.dsp)
        self.assertTrue(config.dsp.enabled)
        self.assertEqual("1.0.0", config.dsp.version)
        self.assertEqual(-2.0, config.dsp.peak_ceiling_dbfs)

    def test_config_fails_closed_for_unsafe_privacy_values(self) -> None:
        original = VOICE_CONFIG.read_text(encoding="utf-8")
        cases = (
            ("persist_audio = false", "persist_audio = true"),
            ("persist_transcript = false", "persist_transcript = true"),
            ('mode = "push_to_talk"', 'mode = "continuous"'),
            ('mode = "voice_clone"', 'mode = "invalid_mode"'),
            ('version = "1.0.0"', 'version = "1.0.1"'),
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


class Qwen3TtsEngineTests(unittest.TestCase):
    class FakeModel:
        def __init__(self, *, fails: bool = False) -> None:
            self.calls = []
            self.fails = fails

        def generate_voice_design(self, **kwargs):
            self.calls.append(kwargs)
            if self.fails:
                raise RuntimeError("backend detail must remain private")
            return ([-1.0, -0.25, 0.0, 0.25, 1.0], 24_000)

    def test_synthesis_is_cached_mapped_and_entirely_in_memory(self) -> None:
        fake_model = self.FakeModel()
        loads = []

        def fake_loader(model_name: str, **kwargs):
            loads.append((model_name, kwargs))
            return fake_model

        engine = Qwen3TtsEngine(
            "offline-model",
            language="es",
            instruct="perfil de prueba",
            model_loader=fake_loader,
        )
        previous_directory = Path.cwd()
        with tempfile.TemporaryDirectory() as directory:
            work_directory = Path(directory)
            before = set(work_directory.iterdir())
            try:
                os.chdir(work_directory)
                first = engine.synthesize("mensaje uno")
                second = engine.synthesize("mensaje dos")
            finally:
                os.chdir(previous_directory)
            after = set(work_directory.iterdir())

        self.assertEqual(before, after)
        self.assertEqual(1, len(loads))
        self.assertEqual("bfloat16", loads[0][1]["dtype"])
        self.assertEqual(2, len(fake_model.calls))
        self.assertEqual("Spanish", fake_model.calls[0]["language"])
        for audio in (first, second):
            self.assertEqual(b"RIFF", audio[:4])
            self.assertEqual(b"WAVE", audio[8:12])
            with wave.open(BytesIO(audio), "rb") as wav_file:
                self.assertEqual(1, wav_file.getnchannels())
                self.assertEqual(2, wav_file.getsampwidth())
                self.assertEqual(24_000, wav_file.getframerate())

    def test_injected_model_and_factory_need_no_optional_dependencies(self) -> None:
        config = VoiceConfig.from_file(VOICE_CONFIG)
        qwen_config = replace(
            config,
            tts_backend="qwen_tts",
            qwen_tts=replace(config.qwen_tts, profile="jarvis_clasico"),
            dsp=replace(config.dsp, enabled=False),
        )
        fake_model = self.FakeModel()

        engine = build_tts_engine(qwen_config, qwen_model=fake_model)

        self.assertIsInstance(engine, Qwen3TtsEngine)
        self.assertEqual(b"RIFF", engine.synthesize("mensaje")[:4])

    def test_public_style_override_keeps_voice_design_compatible(self) -> None:
        fake_model = self.FakeModel()
        engine = Qwen3TtsEngine(
            fake_model,
            instruct="default style",
            mode="voice_design",
        )

        engine.synthesize("mensaje", style="per-call style")

        self.assertEqual("per-call style", fake_model.calls[0]["instruct"])

    def test_voice_clone_prompt_is_verified_and_cached(self) -> None:
        class FakeCloneModel:
            def __init__(self) -> None:
                self.prompt_calls = []
                self.generate_calls = []

            def create_voice_clone_prompt(self, **kwargs):
                self.prompt_calls.append(kwargs)
                return "cached-clone-prompt"

            def generate_voice_clone(self, **kwargs):
                self.generate_calls.append(kwargs)
                return ([0.0, 0.1, -0.1], 24_000)

        reference_audio = make_wav()
        with tempfile.TemporaryDirectory() as directory:
            reference_path = Path(directory) / "reference.wav"
            reference_path.write_bytes(reference_audio)
            model = FakeCloneModel()
            engine = Qwen3TtsEngine(
                model,
                mode="voice_clone",
                ref_audio_path=reference_path,
                ref_audio_sha256=sha256(reference_audio).hexdigest(),
                ref_text="texto de referencia de prueba",
            )

            first = engine.synthesize("mensaje uno")
            second = engine.synthesize("mensaje dos")

        self.assertEqual(1, len(model.prompt_calls))
        self.assertIs(model.prompt_calls[0]["x_vector_only_mode"], False)
        self.assertEqual(2, len(model.generate_calls))
        self.assertEqual(
            "cached-clone-prompt",
            model.generate_calls[0]["voice_clone_prompt"],
        )
        self.assertEqual(b"RIFF", first[:4])
        self.assertEqual(b"RIFF", second[:4])

        with self.assertRaisesRegex(
            VoicePipelineError,
            "^Qwen3-TTS style overrides require voice_design mode$",
        ):
            engine.synthesize("mensaje", style="unsupported clone override")

    def test_voice_clone_fails_closed_for_missing_or_changed_reference(self) -> None:
        class FakeCloneModel:
            def create_voice_clone_prompt(self, **kwargs):
                raise AssertionError("must fail before model receives reference")

            def generate_voice_clone(self, **kwargs):
                raise AssertionError("must fail before synthesis")

        with tempfile.TemporaryDirectory() as directory:
            missing = Path(directory) / "missing.wav"
            engine = Qwen3TtsEngine(
                FakeCloneModel(), mode="voice_clone", ref_audio_path=missing
            )
            with self.assertRaisesRegex(
                VoicePipelineError, "^Qwen3-TTS reference audio is unavailable$"
            ):
                engine.synthesize("mensaje")

            reference = Path(directory) / "reference.wav"
            reference.write_bytes(make_wav())
            engine = Qwen3TtsEngine(
                FakeCloneModel(),
                mode="voice_clone",
                ref_audio_path=reference,
                ref_audio_sha256="0" * 64,
            )
            with self.assertRaisesRegex(
                VoicePipelineError,
                "^Qwen3-TTS reference audio integrity check failed$",
            ):
                engine.synthesize("mensaje")

    def test_empty_missing_backend_and_model_failures_are_sanitized(self) -> None:
        with self.assertRaisesRegex(
            VoicePipelineError, "^Qwen3-TTS text must not be empty$"
        ):
            Qwen3TtsEngine(self.FakeModel()).synthesize("  ")

        with patch.dict(sys.modules, {"torch": None, "qwen_tts": None}):
            with self.assertRaisesRegex(
                VoicePipelineError, "^Qwen3-TTS backend is unavailable$"
            ):
                Qwen3TtsEngine("unavailable-model").synthesize("mensaje")

        private_text = "contenido privado irrepetible"
        with self.assertRaisesRegex(
            VoicePipelineError, "^Qwen3-TTS synthesis failed$"
        ) as raised:
            Qwen3TtsEngine(self.FakeModel(fails=True)).synthesize(private_text)
        self.assertNotIn(private_text, str(raised.exception))
        self.assertNotIn("backend detail", str(raised.exception))


class VoiceDspTests(unittest.TestCase):
    @unittest.skipUnless(NUMPY_AVAILABLE, "numpy is not installed")
    def test_v14_dsp_is_in_memory_mono_pcm16_and_preserves_sample_rate(self) -> None:
        config = VoiceConfig.from_file(VOICE_CONFIG).dsp
        source = make_wav(sample_rate=22_050, channels=2)
        previous_directory = Path.cwd()
        with tempfile.TemporaryDirectory() as directory:
            work_directory = Path(directory)
            before = set(work_directory.iterdir())
            try:
                os.chdir(work_directory)
                output = process_v14_dsp(source, config)
            finally:
                os.chdir(previous_directory)
            after = set(work_directory.iterdir())

        self.assertEqual(before, after)
        with wave.open(BytesIO(output), "rb") as wav_file:
            self.assertEqual(1, wav_file.getnchannels())
            self.assertEqual(2, wav_file.getsampwidth())
            self.assertEqual(22_050, wav_file.getframerate())
            frames = wav_file.readframes(wav_file.getnframes())
        samples = struct.unpack("<" + "h" * (len(frames) // 2), frames)
        ceiling = round(32_767 * math.pow(10.0, -2.0 / 20.0))
        self.assertLessEqual(max(abs(sample) for sample in samples), ceiling + 1)

    def test_v14_dsp_rejects_invalid_input_and_missing_numpy_cleanly(self) -> None:
        config = VoiceConfig.from_file(VOICE_CONFIG).dsp
        with self.assertRaisesRegex(
            VoicePipelineError, "^DSP input must be a valid PCM16 WAV$"
        ):
            process_v14_dsp(b"not-a-wav", config)
        with patch.dict(sys.modules, {"numpy": None}):
            with self.assertRaises(VoiceDependencyError):
                process_v14_dsp(make_wav(), config)


class VoiceStatusTests(unittest.TestCase):
    def test_status_reports_backend_profile_and_passive_availability(self) -> None:
        stream = StringIO()
        with (
            patch(
                "ai_workspace.cli._optional_module_available",
                side_effect=lambda name: name == "qwen_tts",
            ),
            patch("ai_workspace.cli._passive_cuda_available", return_value=False),
            patch.object(
                Qwen3TtsEngine,
                "_load_model",
                side_effect=AssertionError("status must not load the model"),
            ),
            redirect_stdout(stream),
        ):
            status = main(["voice-status", "--config", str(VOICE_CONFIG)])

        payload = json.loads(stream.getvalue())
        self.assertEqual(0, status)
        self.assertEqual("piper", payload["tts_backend"])
        self.assertEqual("v14_fusion_equilibrada", payload["tts_profile"])
        self.assertEqual("voice_clone", payload["tts_mode"])
        self.assertEqual("1.0.0", payload["dsp_version"])
        self.assertIs(payload["availability"]["qwen_tts"], True)
        self.assertIs(payload["availability"]["dsp_numpy"], False)
        self.assertIs(payload["availability"]["cuda"], False)

    def test_voice_simulate_remains_memory_only(self) -> None:
        stream = StringIO()
        with redirect_stdout(stream):
            status = main(["voice-simulate", "--config", str(VOICE_CONFIG)])

        payload = json.loads(stream.getvalue())
        self.assertEqual(0, status)
        self.assertTrue(payload["simulated"])
        self.assertEqual("memory_only", payload["storage"])
        self.assertEqual(2, len(payload["audit_events"]))


if __name__ == "__main__":
    unittest.main()
