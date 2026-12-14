"""Local, push-to-talk voice processing with sanitized audit metadata."""

from __future__ import annotations

from dataclasses import dataclass, field
from hashlib import sha256
from io import BytesIO
import math
from pathlib import Path
import re
import tomllib
from typing import Callable, Protocol
import wave

from .execution_audit import AuditEvent, AuditExecution, AuditUsage, ExecutionAuditLedger


ZERO_SHA256 = "0" * 64
VOICE_EVENT_TYPES = (
    "voice_stt_completed",
    "voice_tts_completed",
    "voice_rejected",
)
_SECRET_PATTERN = re.compile(
    r"(?i)\b(?:api[_-]?key|token|password|secret)\b\s*[:=]\s*\S+"
)


class VoiceConfigurationError(ValueError):
    """Raised when voice configuration violates the local privacy boundary."""


class VoiceValidationError(ValueError):
    """Raised when a voice request is rejected before engine execution."""


class VoiceDependencyError(RuntimeError):
    """Raised when an optional voice dependency is unavailable."""


class VoicePipelineError(RuntimeError):
    """Raised when a voice engine cannot process audio safely."""


@dataclass(frozen=True, slots=True)
class QwenTtsConfig:
    model: str
    device: str
    dtype: str
    attn_implementation: str
    language: str
    profile: str
    instruct: str

    def __post_init__(self) -> None:
        for name in self.__dataclass_fields__:
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise VoiceConfigurationError(
                    f"voice.qwen_tts.{name} must be a non-empty string"
                )


@dataclass(frozen=True, slots=True)
class VoiceConfig:
    version: str
    mode: str
    language: str
    stt_backend: str
    stt_model: str
    stt_device: str
    tts_backend: str
    tts_device: str
    max_audio_bytes: int
    max_audio_duration_ms: int
    max_tts_chars: int
    persist_audio: bool
    persist_transcript: bool
    qwen_tts: QwenTtsConfig | None = None

    def __post_init__(self) -> None:
        expected = {
            "version": "1.0",
            "mode": "push_to_talk",
            "stt_backend": "faster_whisper",
        }
        for name, value in expected.items():
            if getattr(self, name) != value:
                raise VoiceConfigurationError(f"{name} must be {value!r}")
        if self.tts_backend not in {"piper", "qwen_tts"}:
            raise VoiceConfigurationError(
                "tts_backend must be 'piper' or 'qwen_tts'"
            )
        if self.tts_backend == "qwen_tts" and self.qwen_tts is None:
            raise VoiceConfigurationError(
                "voice.qwen_tts is required for the qwen_tts backend"
            )
        for name in ("language", "stt_model", "stt_device", "tts_device"):
            if not isinstance(getattr(self, name), str) or not getattr(self, name):
                raise VoiceConfigurationError(f"{name} must be a non-empty string")
        for name in (
            "max_audio_bytes",
            "max_audio_duration_ms",
            "max_tts_chars",
        ):
            value = getattr(self, name)
            if type(value) is not int or value < 1:
                raise VoiceConfigurationError(f"{name} must be a positive integer")
        for name in ("persist_audio", "persist_transcript"):
            value = getattr(self, name)
            if type(value) is not bool or value:
                raise VoiceConfigurationError(f"{name} must be false")

    @classmethod
    def from_file(cls, path: str | Path) -> "VoiceConfig":
        with Path(path).open("rb") as stream:
            data = tomllib.load(stream)
        voice_section = data.pop("voice", None)
        qwen_tts = None
        if voice_section is not None:
            if not isinstance(voice_section, dict) or set(voice_section) != {
                "qwen_tts"
            }:
                raise VoiceConfigurationError(
                    "voice configuration section does not match schema"
                )
            qwen_data = voice_section["qwen_tts"]
            if not isinstance(qwen_data, dict) or set(qwen_data) != set(
                QwenTtsConfig.__dataclass_fields__
            ):
                raise VoiceConfigurationError(
                    "voice.qwen_tts configuration does not match schema"
                )
            try:
                qwen_tts = QwenTtsConfig(**qwen_data)
            except TypeError as error:
                raise VoiceConfigurationError(
                    "voice.qwen_tts configuration has invalid fields"
                ) from error
        expected_fields = set(cls.__dataclass_fields__)
        expected_fields.remove("qwen_tts")
        if set(data) != expected_fields:
            raise VoiceConfigurationError("voice configuration fields do not match schema")
        try:
            return cls(**data, qwen_tts=qwen_tts)
        except TypeError as error:
            raise VoiceConfigurationError("voice configuration has invalid fields") from error

    def sanitized(self) -> dict[str, object]:
        return {
            "version": self.version,
            "mode": self.mode,
            "language": self.language,
            "stt_backend": self.stt_backend,
            "stt_model": self.stt_model,
            "stt_device": self.stt_device,
            "tts_backend": self.tts_backend,
            "tts_device": self.tts_device,
            "tts_profile": self.qwen_tts.profile if self.qwen_tts else None,
            "limits": {
                "max_audio_bytes": self.max_audio_bytes,
                "max_audio_duration_ms": self.max_audio_duration_ms,
                "max_tts_chars": self.max_tts_chars,
            },
            "persist_audio": self.persist_audio,
            "persist_transcript": self.persist_transcript,
        }


class SttEngine(Protocol):
    backend: str

    def transcribe(self, audio_bytes: bytes, *, language: str) -> str:
        """Return a transcript without persisting input or output."""


class TtsEngine(Protocol):
    backend: str

    def synthesize(self, text: str) -> bytes:
        """Return encoded audio bytes without persisting them."""


class FasterWhisperEngine:
    backend = "faster_whisper"

    def __init__(self, model: str = "small", device: str = "auto") -> None:
        try:
            from faster_whisper import WhisperModel
        except ImportError as error:
            raise VoiceDependencyError(
                "faster-whisper is unavailable; install the voice extra"
            ) from error
        self._model = WhisperModel(model, device=device)

    def transcribe(self, audio_bytes: bytes, *, language: str) -> str:
        audio_input = _decode_wav_to_16k_mono_float32(audio_bytes)
        if audio_input is None:
            audio_input = BytesIO(audio_bytes)
        segments, _ = self._model.transcribe(audio_input, language=language)
        return "".join(segment.text for segment in segments).strip()


class PiperTtsEngine:
    backend = "piper"

    def __init__(self, model_path: str | Path) -> None:
        try:
            from piper import PiperVoice
        except ImportError as error:
            raise VoiceDependencyError(
                "piper-tts is unavailable; install the voice extra"
            ) from error
        self._voice = PiperVoice.load(str(model_path))

    def synthesize(self, text: str) -> bytes:
        output = BytesIO()
        with wave.open(output, "wb") as wav_file:
            self._voice.synthesize_wav(text, wav_file)
        return output.getvalue()


class Qwen3TtsEngine:
    """Optional Qwen3-TTS adapter that keeps model work behind synthesis."""

    backend = "qwen_tts"
    _LANGUAGES = {
        "es": "Spanish",
        "spanish": "Spanish",
        "en": "English",
        "english": "English",
    }

    def __init__(
        self,
        model: str | object = "Qwen/Qwen3-TTS-12Hz-1.7B-VoiceDesign",
        *,
        device: str = "cuda:0",
        dtype: str = "bfloat16",
        attn_implementation: str = "sdpa",
        language: str = "Spanish",
        instruct: str = "",
        profile: str = "",
        model_instance: object | None = None,
        model_loader: Callable[..., object] | None = None,
    ) -> None:
        if isinstance(model, str):
            self.model_name = model
            self._model = model_instance
        else:
            if model_instance is not None:
                raise ValueError("provide only one injected model")
            self.model_name = "injected"
            self._model = model
        self.device = device
        self.dtype = dtype
        self.attn_implementation = attn_implementation
        self.language = language
        self.instruct = instruct
        self.profile = profile
        self._model_loader = model_loader

    def synthesize(
        self,
        text: str,
        *,
        language: str | None = None,
        instruct: str | None = None,
    ) -> bytes:
        if not isinstance(text, str) or not text.strip():
            raise VoicePipelineError("Qwen3-TTS text must not be empty")
        try:
            model = self._load_model()
            generated = model.generate_voice_design(
                text=text,
                language=self._resolve_language(language or self.language),
                instruct=self.instruct if instruct is None else instruct,
            )
            samples, sample_rate = self._unpack_audio(generated)
            return _float_samples_to_pcm16_wav(samples, sample_rate)
        except VoicePipelineError:
            raise
        except Exception:
            raise VoicePipelineError("Qwen3-TTS synthesis failed") from None

    def _load_model(self) -> object:
        if self._model is not None:
            return self._model
        if self._model_loader is not None:
            try:
                self._model = self._model_loader(
                    self.model_name,
                    device_map=self.device,
                    dtype=self.dtype,
                    attn_implementation=self.attn_implementation,
                )
            except Exception:
                raise VoicePipelineError(
                    "Qwen3-TTS model could not be loaded"
                ) from None
            return self._model
        try:
            import torch
            from qwen_tts import Qwen3TTSModel
        except (ImportError, ModuleNotFoundError):
            raise VoicePipelineError("Qwen3-TTS backend is unavailable") from None

        resolved_dtype = getattr(torch, self.dtype, None)
        if resolved_dtype is None:
            raise VoicePipelineError("Qwen3-TTS dtype is unsupported")
        try:
            self._model = Qwen3TTSModel.from_pretrained(
                self.model_name,
                device_map=self.device,
                dtype=resolved_dtype,
                attn_implementation=self.attn_implementation,
            )
        except Exception:
            raise VoicePipelineError("Qwen3-TTS model could not be loaded") from None
        return self._model

    @classmethod
    def _resolve_language(cls, language: str) -> str:
        normalized = language.strip()
        return cls._LANGUAGES.get(normalized.casefold(), normalized)

    @staticmethod
    def _unpack_audio(generated: object) -> tuple[object, int]:
        if not isinstance(generated, tuple) or len(generated) != 2:
            raise VoicePipelineError("Qwen3-TTS returned invalid audio")
        samples, sample_rate = generated
        if type(sample_rate) is not int or sample_rate < 1:
            raise VoicePipelineError("Qwen3-TTS returned invalid audio")
        if isinstance(samples, (list, tuple)) and len(samples) == 1:
            first = samples[0]
            if not isinstance(first, (int, float)):
                samples = first
        return samples, sample_rate


def build_tts_engine(
    config: VoiceConfig,
    *,
    piper_model_path: str | Path | None = None,
    qwen_model: object | None = None,
    qwen_model_loader: Callable[..., object] | None = None,
) -> TtsEngine:
    """Resolve the configured TTS adapter without importing optional backends."""
    if config.tts_backend == "piper":
        if piper_model_path is None:
            raise VoicePipelineError("Piper model path is required")
        return PiperTtsEngine(piper_model_path)
    if config.tts_backend == "qwen_tts" and config.qwen_tts is not None:
        qwen = config.qwen_tts
        return Qwen3TtsEngine(
            qwen.model,
            device=qwen.device,
            dtype=qwen.dtype,
            attn_implementation=qwen.attn_implementation,
            language=qwen.language,
            instruct=qwen.instruct,
            profile=qwen.profile,
            model_instance=qwen_model,
            model_loader=qwen_model_loader,
        )
    raise VoicePipelineError("configured TTS backend is unavailable")


@dataclass(frozen=True, slots=True)
class VoiceAuditEvent:
    event_type: str
    backend: str
    status: str
    input_bytes: int
    output_bytes: int
    duration_ms: int
    input_sha256: str
    output_sha256: str

    def __post_init__(self) -> None:
        if self.event_type not in VOICE_EVENT_TYPES:
            raise ValueError("unsupported voice audit event")

    def to_dict(self) -> dict[str, object]:
        return {
            "event_type": self.event_type,
            "backend": self.backend,
            "status": self.status,
            "input_bytes": self.input_bytes,
            "output_bytes": self.output_bytes,
            "duration_ms": self.duration_ms,
            "input_sha256": self.input_sha256,
            "output_sha256": self.output_sha256,
        }


class VoiceAuditRecorder(Protocol):
    def record(self, event: VoiceAuditEvent) -> None:
        """Record sanitized metadata only."""


@dataclass(slots=True)
class InMemoryVoiceAuditRecorder:
    events: list[VoiceAuditEvent] = field(default_factory=list)

    def record(self, event: VoiceAuditEvent) -> None:
        self.events.append(event)


class V2VoiceAuditRecorder:
    """Map voice metadata onto the existing tamper-evident v2 ledger."""

    def __init__(self, ledger: ExecutionAuditLedger) -> None:
        self._ledger = ledger

    def record(self, event: VoiceAuditEvent) -> None:
        self._ledger.append(
            AuditEvent(
                task_id=event.event_type,
                task_sha256=event.input_sha256,
                policy_version="voice-1.0",
                provider=event.backend,
                mode="balanced",
                status=event.status,
                approval_status="not-required",
                usage=AuditUsage(),
                reason_codes=(event.event_type,),
                summary_sha256=event.output_sha256,
                execution=AuditExecution(
                    duration_ms=event.duration_ms,
                    exit_code=0 if event.status == "succeeded" else None,
                    input_bytes=event.input_bytes,
                    stdout_bytes=event.output_bytes,
                    stdout_sha256=event.output_sha256,
                    simulated=False,
                ),
            )
        )


@dataclass(frozen=True, slots=True)
class SttResult:
    transcript: str = field(repr=False)
    audio_bytes: int
    duration_ms: int
    audio_sha256: str
    transcript_bytes: int
    transcript_sha256: str
    backend: str
    status: str = "succeeded"

    def sanitized(self) -> dict[str, object]:
        return {
            "audio_bytes": self.audio_bytes,
            "duration_ms": self.duration_ms,
            "audio_sha256": self.audio_sha256,
            "transcript_bytes": self.transcript_bytes,
            "transcript_sha256": self.transcript_sha256,
            "backend": self.backend,
            "status": self.status,
        }


@dataclass(frozen=True, slots=True)
class TtsResult:
    audio: bytes = field(repr=False)
    text_chars: int
    text_bytes: int
    text_sha256: str
    audio_bytes: int
    audio_sha256: str
    backend: str
    status: str = "succeeded"

    def sanitized(self) -> dict[str, object]:
        return {
            "text_chars": self.text_chars,
            "text_bytes": self.text_bytes,
            "text_sha256": self.text_sha256,
            "audio_bytes": self.audio_bytes,
            "audio_sha256": self.audio_sha256,
            "backend": self.backend,
            "status": self.status,
        }


class VoicePipeline:
    def __init__(
        self,
        config: VoiceConfig,
        stt_engine: SttEngine,
        tts_engine: TtsEngine,
        audit: VoiceAuditRecorder,
    ) -> None:
        self.config = config
        self.stt_engine = stt_engine
        self.tts_engine = tts_engine
        self.audit = audit

    def transcribe_bytes(
        self,
        audio_bytes: bytes,
        *,
        duration_ms: int,
        push_to_talk_active: bool = True,
    ) -> SttResult:
        audio_hash = _hash_bytes(audio_bytes) if audio_bytes else ZERO_SHA256
        try:
            if push_to_talk_active is not True:
                raise VoiceValidationError("push-to-talk must be active")
            if not isinstance(audio_bytes, bytes) or not audio_bytes:
                raise VoiceValidationError("audio must be non-empty bytes")
            if len(audio_bytes) > self.config.max_audio_bytes:
                raise VoiceValidationError("audio exceeds max_audio_bytes")
            if type(duration_ms) is not int or duration_ms < 0:
                raise VoiceValidationError("duration_ms must be a non-negative integer")
            if duration_ms > self.config.max_audio_duration_ms:
                raise VoiceValidationError("audio exceeds max_audio_duration_ms")
        except VoiceValidationError:
            self._record_rejection(
                backend=self.stt_engine.backend,
                input_bytes=len(audio_bytes) if isinstance(audio_bytes, bytes) else 0,
                duration_ms=duration_ms if type(duration_ms) is int and duration_ms >= 0 else 0,
                input_sha256=audio_hash,
            )
            raise

        transcript = self.stt_engine.transcribe(
            audio_bytes, language=self.config.language
        )
        if not isinstance(transcript, str):
            raise VoiceValidationError("STT engine returned an invalid transcript")
        transcript_data = transcript.encode("utf-8")
        transcript_hash = _hash_bytes(transcript_data)
        result = SttResult(
            transcript=transcript,
            audio_bytes=len(audio_bytes),
            duration_ms=duration_ms,
            audio_sha256=audio_hash,
            transcript_bytes=len(transcript_data),
            transcript_sha256=transcript_hash,
            backend=self.stt_engine.backend,
        )
        self.audit.record(
            VoiceAuditEvent(
                event_type="voice_stt_completed",
                backend=result.backend,
                status=result.status,
                input_bytes=result.audio_bytes,
                output_bytes=result.transcript_bytes,
                duration_ms=result.duration_ms,
                input_sha256=result.audio_sha256,
                output_sha256=result.transcript_sha256,
            )
        )
        return result

    def synthesize_text(self, text: str) -> TtsResult:
        text_data = text.encode("utf-8") if isinstance(text, str) else b""
        text_hash = _hash_bytes(text_data) if text_data else ZERO_SHA256
        try:
            if not isinstance(text, str) or not text.strip():
                raise VoiceValidationError("text must not be empty")
            if len(text) > self.config.max_tts_chars:
                raise VoiceValidationError("text exceeds max_tts_chars")
            if _SECRET_PATTERN.search(text):
                raise VoiceValidationError("text contains an evident secret pattern")
        except VoiceValidationError:
            self._record_rejection(
                backend=self.tts_engine.backend,
                input_bytes=len(text_data),
                duration_ms=0,
                input_sha256=text_hash,
            )
            raise

        audio = self.tts_engine.synthesize(text)
        if not isinstance(audio, bytes) or not audio:
            raise VoiceValidationError("TTS engine returned invalid audio")
        audio_hash = _hash_bytes(audio)
        result = TtsResult(
            audio=audio,
            text_chars=len(text),
            text_bytes=len(text_data),
            text_sha256=text_hash,
            audio_bytes=len(audio),
            audio_sha256=audio_hash,
            backend=self.tts_engine.backend,
        )
        self.audit.record(
            VoiceAuditEvent(
                event_type="voice_tts_completed",
                backend=result.backend,
                status=result.status,
                input_bytes=result.text_bytes,
                output_bytes=result.audio_bytes,
                duration_ms=0,
                input_sha256=result.text_sha256,
                output_sha256=result.audio_sha256,
            )
        )
        return result

    def _record_rejection(
        self,
        *,
        backend: str,
        input_bytes: int,
        duration_ms: int,
        input_sha256: str,
    ) -> None:
        self.audit.record(
            VoiceAuditEvent(
                event_type="voice_rejected",
                backend=backend,
                status="blocked",
                input_bytes=input_bytes,
                output_bytes=0,
                duration_ms=duration_ms,
                input_sha256=input_sha256,
                output_sha256=ZERO_SHA256,
            )
        )


def _hash_bytes(value: bytes) -> str:
    return sha256(value).hexdigest()


def _float_samples_to_pcm16_wav(samples: object, sample_rate: int) -> bytes:
    if hasattr(samples, "detach"):
        samples = samples.detach()
    if hasattr(samples, "cpu"):
        samples = samples.cpu()
    if hasattr(samples, "tolist"):
        samples = samples.tolist()
    if not isinstance(samples, (list, tuple)):
        try:
            samples = list(samples)
        except TypeError:
            raise VoicePipelineError("Qwen3-TTS returned invalid audio") from None
    if len(samples) == 1 and isinstance(samples[0], (list, tuple)):
        samples = samples[0]
    if not samples:
        raise VoicePipelineError("Qwen3-TTS returned invalid audio")

    pcm = bytearray()
    try:
        for sample in samples:
            value = float(sample)
            if not math.isfinite(value):
                raise ValueError
            value = max(-1.0, min(1.0, value))
            integer = -32_768 if value == -1.0 else round(value * 32_767)
            pcm.extend(int(integer).to_bytes(2, "little", signed=True))
    except (OverflowError, TypeError, ValueError):
        raise VoicePipelineError("Qwen3-TTS returned invalid audio") from None

    output = BytesIO()
    with wave.open(output, "wb") as wav_file:
        wav_file.setnchannels(1)
        wav_file.setsampwidth(2)
        wav_file.setframerate(sample_rate)
        wav_file.writeframes(bytes(pcm))
    return output.getvalue()


def _decode_wav_to_16k_mono_float32(audio_bytes: bytes):
    """Decode in-memory PCM WAV audio, or return ``None`` for another format."""
    if not (
        isinstance(audio_bytes, bytes)
        and len(audio_bytes) >= 12
        and audio_bytes[:4] == b"RIFF"
        and audio_bytes[8:12] == b"WAVE"
    ):
        return None

    try:
        import numpy as np
    except ImportError as error:
        raise VoiceDependencyError(
            "numpy is unavailable; install the voice extra"
        ) from error

    try:
        with wave.open(BytesIO(audio_bytes), "rb") as wav_file:
            channels = wav_file.getnchannels()
            sample_width = wav_file.getsampwidth()
            sample_rate = wav_file.getframerate()
            compression = wav_file.getcomptype()
            frame_count = wav_file.getnframes()
            raw_samples = wav_file.readframes(frame_count)

        if compression != "NONE" or sample_width not in (1, 2, 4):
            raise ValueError("unsupported WAV encoding")
        if channels < 1 or sample_rate < 1 or frame_count < 1:
            raise ValueError("invalid WAV stream")
        expected_bytes = frame_count * sample_width * channels
        if len(raw_samples) != expected_bytes:
            raise ValueError("incomplete WAV frame")

        if sample_width == 1:
            samples = np.frombuffer(raw_samples, dtype=np.uint8).astype(np.float32)
            samples = (samples - 128.0) / 128.0
        elif sample_width == 2:
            samples = np.frombuffer(raw_samples, dtype="<i2").astype(np.float32)
            samples /= 32768.0
        else:
            samples = np.frombuffer(raw_samples, dtype="<i4").astype(np.float32)
            samples /= 2147483648.0

        samples = samples.reshape(-1, channels)
        mono = samples.mean(axis=1, dtype=np.float32)
        if sample_rate == 16_000:
            return mono

        target_length = max(1, round(len(mono) * 16_000 / sample_rate))
        source_positions = np.linspace(0.0, len(mono) - 1, num=len(mono))
        target_positions = np.linspace(0.0, len(mono) - 1, num=target_length)
        return np.interp(target_positions, source_positions, mono).astype(np.float32)
    except (
        EOFError,
        OSError,
        OverflowError,
        TypeError,
        ValueError,
        wave.Error,
    ) as error:
        raise VoicePipelineError("WAV audio could not be decoded") from error
