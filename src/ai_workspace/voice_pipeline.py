"""Local, push-to-talk voice processing with sanitized audit metadata."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from hashlib import file_digest, sha256
from io import BytesIO
import json
import math
import os
from pathlib import Path, PureWindowsPath
import re
import stat
from struct import iter_unpack
import sys
import tomllib
from typing import Callable, Protocol
import wave

from .execution_audit import AuditEvent, AuditExecution, AuditUsage, ExecutionAuditLedger
from .voice_emotion import EMOTION_PRESETS, resolve_emotion


ZERO_SHA256 = "0" * 64
V14_PROFILE = "v14_fusion_equilibrada"
VOICE_EVENT_TYPES = (
    "voice_stt_completed",
    "voice_tts_completed",
    "voice_rejected",
)
_SECRET_PATTERN = re.compile(
    r"(?i)\b(?:api[_-]?key|token|password|secret)\b\s*[:=]\s*\S+"
)
IDENTIDAD_V14 = (
    "An exceptionally pleasant and sophisticated "
    "young adult male voice around 23 years old. "
    "A clean, natural medium-light tenor with "
    "smooth, gently rounded and luminous resonance. "
    "Speaking authentic neutral Latin American "
    "Mexican Spanish with relaxed natural pronunciation, "
    "strictly no Castilian accent. "
    "A balanced combination of an advanced futuristic "
    "AI assistant and a warm, intelligent personal "
    "companion. "
    "Intelligent, precise, elegant, friendly, "
    "approachable and quietly confident. "
    "A subtle natural smile in the voice, "
    "with genuine curiosity and positive energy. "
    "Precise and effortless articulation, "
    "soft consonants, rounded vowels and "
    "clean comfortable s-sounds. "
    "Smooth conversational pacing around "
    "145 words per minute. "
    "Natural melodic variation, engaging intonation "
    "and subtle emphasis on important words. "
    "A youthful and sophisticated futuristic presence "
    "without sounding artificial or robotic. "
    "Communicate intelligence through clarity, "
    "precision and confidence rather than deep pitch. "
    "Maintain a comfortable and consistent vocal "
    "identity suitable for extended conversations. "
    "Energetic without being exhausting. "
    "Elegant without being excessively formal. "
    "Friendly without sounding childish. "
    "Confident without sounding intimidating. "
    "Avoid deep bass, heavy baritone, mature vocal "
    "texture, vocal fry, nasal harshness, excessive "
    "breathiness, metallic effects, theatrical acting "
    "and commercial announcer delivery."
)


class VoiceConfigurationError(ValueError):
    """Raised when voice configuration violates the local privacy boundary."""

    def __init__(self, message: str, *, code: str = "invalid_voice_config") -> None:
        super().__init__(message)
        self.code = code


class VoiceValidationError(ValueError):
    """Raised when a voice request is rejected before engine execution."""


class VoiceDependencyError(RuntimeError):
    """Raised when an optional voice dependency is unavailable."""


class VoicePipelineError(RuntimeError):
    """Raised when a voice engine cannot process audio safely."""


class QwenTtsError(VoicePipelineError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True, slots=True)
class QwenVoiceProfile:
    model: str
    mode: str
    instruct: str
    ref_audio_path: str
    ref_audio_sha256: str
    ref_text_path: str
    ref_text: str

    def __post_init__(self) -> None:
        if not isinstance(self.model, str) or not self.model.strip():
            raise VoiceConfigurationError("voice profile model must be non-empty")
        if self.mode not in {"voice_design", "voice_clone"}:
            raise VoiceConfigurationError(
                "voice profile mode must be 'voice_design' or 'voice_clone'"
            )
        for name in (
            "instruct",
            "ref_audio_path",
            "ref_audio_sha256",
            "ref_text_path",
            "ref_text",
        ):
            if not isinstance(getattr(self, name), str):
                raise VoiceConfigurationError(f"voice profile {name} must be a string")
        if self.ref_audio_sha256 and not re.fullmatch(
            r"[0-9a-fA-F]{64}", self.ref_audio_sha256
        ):
            raise VoiceConfigurationError("ref_audio_sha256 must be a SHA-256 hex digest")
        if self.mode == "voice_design" and not self.instruct.strip():
            raise VoiceConfigurationError("voice_design requires instruct")
        if self.mode == "voice_clone" and not self.ref_audio_path.strip():
            raise VoiceConfigurationError("voice_clone requires ref_audio_path", code="reference_unavailable")


@dataclass(frozen=True, slots=True)
class QwenTtsConfig:
    device: str
    dtype: str
    attn_implementation: str
    language: str
    profile: str
    profiles: dict[str, QwenVoiceProfile]

    def __post_init__(self) -> None:
        for name in ("device", "dtype", "attn_implementation", "language", "profile"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise VoiceConfigurationError(
                    f"voice.qwen_tts.{name} must be a non-empty string"
                )
        if not isinstance(self.profiles, dict) or not self.profiles:
            raise VoiceConfigurationError("voice.qwen_tts.profiles must not be empty")
        if self.profile not in self.profiles:
            raise VoiceConfigurationError("configured voice profile is undefined")

    @property
    def selected(self) -> QwenVoiceProfile:
        return self.profiles[self.profile]


@dataclass(frozen=True, slots=True)
class VoiceDspConfig:
    enabled: bool
    version: str
    dc_offset_removal: bool
    reflective_padding_ms: float
    eq_frequencies_hz: tuple[int, ...]
    eq_gains_db: tuple[float, ...]
    threshold_dbfs: float
    ratio: float
    attack_ms: float
    release_ms: float
    target_rms_dbfs: float
    maximum_gain_db: float
    peak_ceiling_dbfs: float

    def __post_init__(self) -> None:
        exact = {
            "version": "1.0.0",
            "dc_offset_removal": True,
            "reflective_padding_ms": 100.0,
            "eq_frequencies_hz": (0, 75, 130, 260, 500, 1500, 3200, 6500, 9500, 12000),
            "eq_gains_db": (-26.5, -8.5, -2.0, -0.5, -0.5, 1.25, 1.6, -1.25, 0.25, 0.25),
            "threshold_dbfs": -20.0,
            "ratio": 1.5,
            "attack_ms": 20.0,
            "release_ms": 150.0,
            "target_rms_dbfs": -19.0,
            "maximum_gain_db": 6.0,
            "peak_ceiling_dbfs": -2.0,
        }
        if type(self.enabled) is not bool:
            raise VoiceConfigurationError("voice.dsp.enabled must be boolean")
        for name, value in exact.items():
            if getattr(self, name) != value:
                raise VoiceConfigurationError(f"voice.dsp.{name} must match V14 v1.0.0")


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
    dsp: VoiceDspConfig | None = None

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
        dsp = None
        if voice_section is not None:
            if not isinstance(voice_section, dict) or set(voice_section) != {
                "qwen_tts",
                "dsp",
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
                profiles_data = qwen_data["profiles"]
                if not isinstance(profiles_data, dict):
                    raise TypeError
                profiles = {
                    name: QwenVoiceProfile(**profile_data)
                    for name, profile_data in profiles_data.items()
                }
                qwen_tts = QwenTtsConfig(**(qwen_data | {"profiles": profiles}))
            except TypeError as error:
                raise VoiceConfigurationError(
                    "voice.qwen_tts configuration has invalid fields"
                ) from error
            dsp_data = voice_section["dsp"]
            if not isinstance(dsp_data, dict) or set(dsp_data) != set(
                VoiceDspConfig.__dataclass_fields__
            ):
                raise VoiceConfigurationError(
                    "voice.dsp configuration does not match schema"
                )
            try:
                dsp = VoiceDspConfig(
                    **(
                        dsp_data
                        | {
                            "eq_frequencies_hz": tuple(dsp_data["eq_frequencies_hz"]),
                            "eq_gains_db": tuple(dsp_data["eq_gains_db"]),
                        }
                    )
                )
            except (KeyError, TypeError) as error:
                raise VoiceConfigurationError(
                    "voice.dsp configuration has invalid fields"
                ) from error
        expected_fields = set(cls.__dataclass_fields__)
        expected_fields.remove("qwen_tts")
        expected_fields.remove("dsp")
        if set(data) != expected_fields:
            raise VoiceConfigurationError("voice configuration fields do not match schema")
        try:
            return cls(**data, qwen_tts=qwen_tts, dsp=dsp)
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
            "tts_mode": self.qwen_tts.selected.mode if self.qwen_tts else None,
            "dsp_enabled": self.dsp.enabled if self.dsp else False,
            "dsp_version": self.dsp.version if self.dsp else None,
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

    def __init__(
        self,
        model: str = "small",
        device: str = "auto",
        *,
        local_files_only: bool = False,
    ) -> None:
        try:
            from faster_whisper import WhisperModel
        except ImportError as error:
            raise VoiceDependencyError(
                "faster-whisper is unavailable; install the voice extra"
            ) from error
        options = {"local_files_only": True} if local_files_only else {}
        self._model = WhisperModel(model, device=device, **options)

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


def checked_local_voice_path(path: Path, *, base: Path | None = None, directory: bool = False) -> Path:
    """Check an operator-configured path without following links or network paths."""
    windows = PureWindowsPath(path)
    if (
        windows.drive.startswith("\\\\") or str(path).startswith("//")
        or (windows.anchor and not path.is_absolute()) or ".." in windows.parts
        or windows.is_reserved() or any(":" in part for part in windows.parts[bool(windows.anchor):])
    ):
        raise ValueError("unsafe local voice path")
    path = (base / path if base is not None else path).absolute()
    for entry in (*reversed(path.parents), path):
        info = entry.lstat()
        if _is_voice_link(info):
            raise ValueError("linked local voice path")
    if not (stat.S_ISDIR if directory else stat.S_ISREG)(info.st_mode):
        raise ValueError("unexpected local voice file type")
    return path


def _is_voice_link(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _check_model_files(path: Path) -> None:
    for entry in path.iterdir():
        info = entry.lstat()
        if _is_voice_link(info):
            raise ValueError("linked model files")
        if stat.S_ISDIR(info.st_mode):
            _check_model_files(entry)
        elif not stat.S_ISREG(info.st_mode):
            raise ValueError("unexpected model file type")


def _check_model_weights(folder: Path) -> None:
    for filename in ("model.safetensors", "pytorch_model.bin"):
        index = folder / (filename + ".index.json")
        if index.is_file():
            weight_map = json.loads(index.read_text(encoding="utf-8"))["weight_map"]
            if not isinstance(weight_map, dict) or not weight_map:
                raise ValueError("invalid model index")
            for name in weight_map.values():
                shard = Path(name)
                if shard.anchor:
                    raise ValueError("invalid model shard")
                checked_local_voice_path(shard, base=folder)
    if not any((folder / filename).is_file() for filename in (
        "model.safetensors", "model.safetensors.index.json",
        "pytorch_model.bin", "pytorch_model.bin.index.json",
    )):
        raise ValueError("missing model weights")


def _read_clone_reference(
    audio: Path | None, expected_hash: str, transcript: Path | None, text: str,
) -> str:
    try:
        if audio is None or not audio.is_file():
            raise ValueError
        with audio.open("rb") as stream:
            audio_hash = file_digest(stream, "sha256").hexdigest()
    except (OSError, ValueError):
        raise QwenTtsError("reference_unavailable", "Qwen3-TTS reference audio is unavailable") from None
    if expected_hash and audio_hash != expected_hash.lower():
        raise QwenTtsError("reference_hash_mismatch", "Qwen3-TTS reference audio integrity check failed")
    if transcript is None:
        return text
    if text:
        raise QwenTtsError("reference_text_conflict", "Qwen3-TTS reference text is ambiguous")
    try:
        return transcript.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        raise QwenTtsError("reference_text_unavailable", "Qwen3-TTS reference text is unavailable") from None


def prepare_local_v14(
    config: VoiceConfig, config_path: Path, workspace_root: Path,
) -> tuple[VoiceConfig | None, list[str]]:
    """Resolve the same local assets for chat and voice-status without loading Qwen."""
    qwen = config.qwen_tts
    if qwen is None or V14_PROFILE not in qwen.profiles:
        return None, ["invalid_v14_profile"]
    profile = qwen.profiles[V14_PROFILE]
    issues = []
    if config.dsp is None or not config.dsp.enabled:
        issues.append("invalid_v14_dsp")

    audio = transcript = None
    if profile.mode == "voice_clone":
        try:
            audio = checked_local_voice_path(Path(profile.ref_audio_path), base=workspace_root)
        except (OSError, ValueError):
            issues.append("reference_unavailable")
        if not profile.ref_audio_sha256 or profile.ref_audio_sha256 == ZERO_SHA256:
            issues.append("invalid_v14_integrity")
        if profile.ref_text_path:
            try:
                transcript = checked_local_voice_path(Path(profile.ref_text_path), base=workspace_root)
            except (OSError, ValueError):
                issues.append("reference_text_unavailable")
        if audio is not None and "invalid_v14_integrity" not in issues and (
            not profile.ref_text_path or transcript is not None
        ):
            try:
                _read_clone_reference(audio, profile.ref_audio_sha256, transcript, profile.ref_text)
            except QwenTtsError as error:
                issues.append(error.code)

    try:
        model = checked_local_voice_path(Path(profile.model), base=config_path.parent, directory=True)
        for filename in ("config.json", "generation_config.json", "speech_tokenizer/config.json"):
            checked_local_voice_path(model / filename)
        _check_model_files(model)
        for folder in (model, model / "speech_tokenizer"):
            _check_model_weights(folder)
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        issues.append("local_voice_model_required")
    if issues:
        return None, issues
    resolved = replace(
        profile, model=str(model), ref_audio_path=str(audio) if audio else "",
        ref_text_path=str(transcript) if transcript else "",
    )
    return replace(
        config, tts_backend="qwen_tts",
        qwen_tts=replace(qwen, profile=V14_PROFILE, profiles=qwen.profiles | {V14_PROFILE: resolved}),
    ), []


def _qwen_runtime_error(error: Exception, device: str, code: str, message: str) -> QwenTtsError:
    cuda = getattr(sys.modules.get("torch"), "cuda", None)
    if device.startswith("cuda") and isinstance(error, getattr(cuda, "OutOfMemoryError", ())):
        return QwenTtsError("cuda_out_of_memory", "Qwen3-TTS ran out of CUDA memory")
    return QwenTtsError(code, message)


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
        mode: str = "voice_design",
        ref_audio_path: str | Path = "",
        ref_audio_sha256: str = "",
        ref_text_path: str | Path = "",
        ref_text: str = "",
        dsp: VoiceDspConfig | None = None,
        model_instance: object | None = None,
        model_loader: Callable[..., object] | None = None,
        local_files_only: bool = False,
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
        if mode not in {"voice_design", "voice_clone"}:
            raise VoiceConfigurationError("unsupported Qwen3-TTS mode")
        self.mode = mode
        self.ref_audio_path = Path(ref_audio_path) if ref_audio_path else None
        self.ref_audio_sha256 = ref_audio_sha256.lower()
        self.ref_text_path = Path(ref_text_path) if ref_text_path else None
        self.ref_text = ref_text
        self.dsp = dsp
        self._model_loader = model_loader
        self._local_files_only = local_files_only
        self._clone_prompt: object | None = None

    def synthesize(
        self,
        text: str,
        *,
        language: str | None = None,
        instruct: str | None = None,
        style: str | None = None,
        emotion: object | None = None,
    ) -> bytes:
        if not isinstance(text, str) or not text.strip():
            raise VoicePipelineError("Qwen3-TTS text must not be empty")
        try:
            resolved_language = self._resolve_language(language or self.language)
            resolved_style = self.instruct if instruct is None else instruct
            if style is not None:
                resolved_style = style
            if self.mode == "voice_design" and emotion is not None:
                resolved_emotion = resolve_emotion(emotion).emotion
                modifier = EMOTION_PRESETS[resolved_emotion].voice_design_modifier
                resolved_style = f"{resolved_style.rstrip()} {modifier}".strip()
            if self.mode == "voice_clone":
                if instruct is not None or style is not None:
                    raise VoicePipelineError(
                        "Qwen3-TTS style overrides require voice_design mode"
                    )
                prompt = self._get_clone_prompt()
                generated = self._load_model().generate_voice_clone(
                    text=text,
                    language=resolved_language,
                    voice_clone_prompt=prompt,
                )
            else:
                generated = self._load_model().generate_voice_design(
                    text=text,
                    language=resolved_language,
                    instruct=resolved_style,
                )
            samples, sample_rate = self._unpack_audio(generated)
            audio = _float_samples_to_pcm16_wav(samples, sample_rate)
            if self.dsp is not None and self.dsp.enabled:
                audio = process_v14_dsp(audio, self.dsp)
            elif self.profile == V14_PROFILE:
                audio = _ensure_v14_pcm_tail(audio)
            return audio
        except VoicePipelineError:
            raise
        except VoiceDependencyError:
            raise QwenTtsError("dsp_unavailable", "V14 DSP dependencies are unavailable") from None
        except Exception as error:
            raise _qwen_runtime_error(
                error, self.device, "qwen_synthesis_failed", "Qwen3-TTS synthesis failed"
            ) from None

    def _get_clone_prompt(self) -> object:
        if self._clone_prompt is not None:
            return self._clone_prompt
        reference_text = _read_clone_reference(
            self.ref_audio_path, self.ref_audio_sha256, self.ref_text_path, self.ref_text,
        )
        model = self._load_model()
        try:
            self._clone_prompt = model.create_voice_clone_prompt(
                ref_audio=str(self.ref_audio_path),
                ref_text=reference_text or None,
                x_vector_only_mode=not bool(reference_text),
            )
        except Exception as error:
            raise _qwen_runtime_error(
                error, self.device, "clone_prompt_failed", "Qwen3-TTS clone prompt could not be created"
            ) from None
        return self._clone_prompt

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
            except Exception as error:
                raise _qwen_runtime_error(
                    error, self.device, "qwen_model_load_failed", "Qwen3-TTS model could not be loaded"
                ) from None
            return self._model
        try:
            import torch
            from qwen_tts import Qwen3TTSModel
        except (ImportError, OSError):
            raise QwenTtsError("qwen_backend_unavailable", "Qwen3-TTS backend is unavailable") from None

        resolved_dtype = getattr(torch, self.dtype, None)
        if resolved_dtype is None:
            raise VoicePipelineError("Qwen3-TTS dtype is unsupported")
        try:
            self._model = Qwen3TTSModel.from_pretrained(
                self.model_name,
                device_map=self.device,
                dtype=resolved_dtype,
                attn_implementation=self.attn_implementation,
                local_files_only=self._local_files_only,
            )
        except Exception as error:
            raise _qwen_runtime_error(
                error, self.device, "qwen_model_load_failed", "Qwen3-TTS model could not be loaded"
            ) from None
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
    local_files_only: bool = False,
) -> TtsEngine:
    """Resolve the configured TTS adapter without importing optional backends."""
    if config.tts_backend == "piper":
        if piper_model_path is None:
            raise VoicePipelineError("Piper model path is required")
        return PiperTtsEngine(piper_model_path)
    if config.tts_backend == "qwen_tts" and config.qwen_tts is not None:
        qwen = config.qwen_tts
        selected = qwen.selected
        return Qwen3TtsEngine(
            selected.model,
            device=qwen.device,
            dtype=qwen.dtype,
            attn_implementation=qwen.attn_implementation,
            language=qwen.language,
            instruct=selected.instruct,
            profile=qwen.profile,
            mode=selected.mode,
            ref_audio_path=selected.ref_audio_path,
            ref_audio_sha256=selected.ref_audio_sha256,
            ref_text_path=selected.ref_text_path,
            ref_text=selected.ref_text,
            dsp=config.dsp,
            model_instance=qwen_model,
            model_loader=qwen_model_loader,
            local_files_only=local_files_only,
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

    return _mono_pcm16_wav(pcm, sample_rate)


def _mono_pcm16_wav(pcm: bytes | bytearray, sample_rate: int) -> bytes:
    output = BytesIO()
    with wave.open(output, "wb") as wav_file:
        wav_file.setparams((1, 2, sample_rate, 0, "NONE", ""))
        wav_file.writeframes(pcm)
    return output.getvalue()


def _ensure_v14_pcm_tail(audio: bytes) -> bytes:
    """Top up to 150 ms of quiet PCM for V14 playback with DSP disabled."""
    with wave.open(BytesIO(audio), "rb") as wav_file:
        rate = wav_file.getframerate()
        frames = wav_file.getnframes()
        minimum_tail = round(rate * .15)
        wav_file.setpos(max(0, frames - minimum_tail))
        tail = wav_file.readframes(minimum_tail)
        quiet_frames = 0
        # Count quiet source samples below approximately -60 dBFS.
        for (sample,) in iter_unpack("<h", tail):
            quiet_frames = quiet_frames + 1 if abs(sample) <= 32 else 0
        if quiet_frames == minimum_tail:
            return audio
        wav_file.rewind()
        pcm = wav_file.readframes(frames)
    return _mono_pcm16_wav(pcm + bytes(2 * (minimum_tail - quiet_frames)), rate)


def process_v14_dsp(audio_bytes: bytes, config: VoiceDspConfig) -> bytes:
    """Apply V14 DSP in memory, preserving the ending and appending PCM silence."""
    if not isinstance(audio_bytes, bytes) or not audio_bytes:
        raise VoicePipelineError("DSP input must be a non-empty PCM16 WAV")
    try:
        with wave.open(BytesIO(audio_bytes), "rb") as wav_file:
            channels = wav_file.getnchannels()
            sample_width = wav_file.getsampwidth()
            sample_rate = wav_file.getframerate()
            compression = wav_file.getcomptype()
            frame_count = wav_file.getnframes()
            raw_samples = wav_file.readframes(frame_count)
        if (
            compression != "NONE"
            or sample_width != 2
            or channels < 1
            or sample_rate < 1
            or frame_count < 1
            or len(raw_samples) != frame_count * channels * sample_width
        ):
            raise ValueError
    except (EOFError, OSError, TypeError, ValueError, wave.Error):
        raise VoicePipelineError("DSP input must be a valid PCM16 WAV") from None

    try:
        import numpy as np
    except ImportError as error:
        raise VoiceDependencyError(
            "numpy is unavailable; install a voice extra"
        ) from error

    source = np.frombuffer(raw_samples, dtype="<i2").reshape(-1, channels).mean(axis=1)
    source /= 32768.0
    samples = source - float(source.mean())
    padding = max(1, round(sample_rate * config.reflective_padding_ms / 1000.0))
    padded = np.pad(samples, (padding, padding), mode="reflect")

    spectrum = np.fft.rfft(padded)
    bins = np.fft.rfftfreq(len(padded), d=1.0 / sample_rate)
    gains_db = np.interp(
        bins,
        np.asarray(config.eq_frequencies_hz, dtype=np.float64),
        np.asarray(config.eq_gains_db, dtype=np.float64),
    )
    padded = np.fft.irfft(spectrum * np.power(10.0, gains_db / 20.0), len(padded))

    attack = math.exp(-1.0 / (sample_rate * config.attack_ms / 1000.0))
    release = math.exp(-1.0 / (sample_rate * config.release_ms / 1000.0))
    envelope = 0.0
    compressed = np.empty_like(padded)
    for index, sample in enumerate(padded):
        level = abs(float(sample))
        coefficient = attack if level > envelope else release
        envelope = coefficient * envelope + (1.0 - coefficient) * level
        envelope_db = 20.0 * math.log10(max(envelope, 1e-12))
        gain_db = 0.0
        if envelope_db > config.threshold_dbfs:
            compressed_db = config.threshold_dbfs + (
                envelope_db - config.threshold_dbfs
            ) / config.ratio
            gain_db = compressed_db - envelope_db
        compressed[index] = sample * math.pow(10.0, gain_db / 20.0)

    processed = compressed[padding:-padding]
    rms = float(np.sqrt(np.mean(np.square(processed))))
    if rms > 0.0:
        current_rms_dbfs = 20.0 * math.log10(rms)
        rms_gain_db = min(
            config.target_rms_dbfs - current_rms_dbfs,
            config.maximum_gain_db,
        )
        processed *= math.pow(10.0, rms_gain_db / 20.0)
    peak = float(np.max(np.abs(processed)))
    ceiling = math.pow(10.0, config.peak_ceiling_dbfs / 20.0)
    if peak > ceiling:
        processed *= ceiling / peak

    # The compressor can still be releasing as the last, quieter syllable plays.
    # Blend back to the source before that syllable, including when Qwen already
    # returned trailing silence. Keep the ceiling on both sides of the blend.
    active = np.flatnonzero(np.abs(source) > 32 / 32768.0)
    voice_end = int(active[-1]) + 1 if active.size else frame_count
    protected_frames = max(1, round(sample_rate * config.release_ms / 1000.0))
    protected_start = max(0, voice_end - protected_frames)
    blend_frames = min(protected_start, round(sample_rate * config.attack_ms / 1000.0))
    blend_start = protected_start - blend_frames
    source_tail = source[blend_start:]
    tail_peak = float(np.max(np.abs(source_tail)))
    if tail_peak > ceiling:
        source_tail = source_tail * (ceiling / tail_peak)
    weights = np.linspace(0.0, 1.0, blend_frames, endpoint=False)
    processed[blend_start:protected_start] *= 1.0 - weights
    processed[blend_start:protected_start] += source_tail[:blend_frames] * weights
    processed[protected_start:] = source_tail[blend_frames:]

    pcm = np.rint(np.clip(processed, -1.0, 1.0) * 32767.0).astype("<i2")
    silence = bytes(2 * round(sample_rate * 0.25))
    return _mono_pcm16_wav(pcm.tobytes() + silence, sample_rate)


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
