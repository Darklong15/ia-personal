"""Local-first live conversation bridge with RAM-only session state."""

from __future__ import annotations

from concurrent.futures import Future
from dataclasses import dataclass, replace
from http.client import HTTPConnection, HTTPException
from importlib.util import find_spec
from io import BytesIO
import json
import os
from pathlib import Path
import re
import socket
import sys
from threading import Event, Thread
from time import monotonic
from typing import Callable, Protocol
from urllib.parse import urlparse
import wave

from .local_llm_execution import LocalLlmConfig, LocalLlmExecutionError
from .local_memory import LocalMemory, LocalMemoryError
from .voice_emotion import (
    EMOTION_CATALOG,
    EMOTION_PRESETS,
    ExpressionStateContract,
    create_expression_state,
    resolve_emotion,
)
from .voice_pipeline import SttEngine, VoiceConfig


LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
VOICE_MODES = frozenset({"off", "piper", "v14"})
FACE_EXPRESSION_PATH = "/api/expression"
LOCAL_CHAT_PATH = "/v1/chat/completions"
DEFAULT_MEMORY_CONTEXT_CHARS = 4_000
DEFAULT_HISTORY_MESSAGES = 10
DEFAULT_FACE_TIMEOUT_SECONDS = 1.5
V14_PROFILE = "v14_fusion_equilibrada"
MIC_SAMPLE_RATE = 16_000
MIC_SAMPLE_WIDTH = 2
PCM_WAV_HEADER_BYTES = 44
MIC_UNAVAILABLE = (
    "Micrófono no disponible. Revisa el dispositivo e instala el extra [voice] (sounddevice)."
)


class ConversationBridgeError(RuntimeError):
    """Sanitized configuration or local transport failure."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True, slots=True)
class AssistantReply:
    """Validated assistant text and closed-catalog emotion."""

    emotion: str
    reply: str
    fallback_applied: bool

    def to_dict(self) -> dict[str, object]:
        return {
            "emotion": self.emotion,
            "reply": self.reply,
            "fallback_applied": self.fallback_applied,
        }


@dataclass(frozen=True, slots=True)
class ConversationTurn:
    """Sanitized result of one in-memory turn."""

    emotion: str
    reply: str
    fallback_applied: bool
    face_connected: bool
    voice_played: bool

    def to_dict(self) -> dict[str, object]:
        return {
            "emotion": self.emotion,
            "reply": self.reply,
            "fallback_applied": self.fallback_applied,
            "face_connected": self.face_connected,
            "voice_played": self.voice_played,
        }


class ChatClient(Protocol):
    """Minimal interface used by the live bridge and offline tests."""

    def chat(self, prompt: str) -> str:
        """Return one local model response."""

    def reset(self) -> None:
        """Discard in-memory conversation history."""

    def set_model(self, model: str) -> None:
        """Replace only the in-memory model identifier."""


class TtsEngine(Protocol):
    def synthesize(self, text: str, **kwargs: object) -> bytes:
        """Return encoded audio without persisting it."""


class MicRecorder(Protocol):
    """One bounded push-to-talk capture, returned as in-memory PCM WAV."""

    def record(
        self,
        *,
        max_audio_bytes: int,
        max_audio_duration_ms: int,
        stop: Event,
        on_started: Callable[[], None] | None = None,
    ) -> bytes:
        """Capture until stop is set or a limit is reached."""


def _mic_frame_limit(max_audio_bytes: int, max_audio_duration_ms: int) -> int:
    return min(
        max(0, max_audio_bytes - PCM_WAV_HEADER_BYTES) // MIC_SAMPLE_WIDTH,
        max_audio_duration_ms * MIC_SAMPLE_RATE // 1_000,
    )


class SoundDevicePttRecorder:
    """Open the default microphone only for the duration of a PTT capture."""

    def record(
        self,
        *,
        max_audio_bytes: int,
        max_audio_duration_ms: int,
        stop: Event,
        on_started: Callable[[], None] | None = None,
    ) -> bytes:
        frame_limit = _mic_frame_limit(max_audio_bytes, max_audio_duration_ms)
        if frame_limit == 0 or stop.is_set():
            return b""
        byte_limit = frame_limit * MIC_SAMPLE_WIDTH
        pcm = bytearray()
        input_failed = Event()
        try:
            import sounddevice

            deadline = monotonic() + max_audio_duration_ms / 1_000

            def collect(data, _frames, _time_info, status):
                if stop.is_set() or monotonic() >= deadline:
                    stop.set()
                    raise sounddevice.CallbackAbort
                if status:
                    input_failed.set()
                    stop.set()
                    raise sounddevice.CallbackAbort
                remaining = byte_limit - len(pcm)
                pcm.extend(data[:remaining])
                if len(pcm) >= byte_limit:
                    stop.set()
                    raise sounddevice.CallbackAbort

            with sounddevice.RawInputStream(
                samplerate=MIC_SAMPLE_RATE,
                channels=1,
                dtype="int16",
                callback=collect,
            ):
                try:
                    if on_started is not None:
                        on_started()
                    stop.wait(max(0.0, deadline - monotonic()))
                finally:
                    stop.set()
            if input_failed.is_set():
                raise OSError
        except Exception:
            raise ConversationBridgeError("mic_unavailable", MIC_UNAVAILABLE) from None

        if not pcm:
            return b""
        output = BytesIO()
        with wave.open(output, "wb") as wav_file:
            wav_file.setparams((1, MIC_SAMPLE_WIDTH, MIC_SAMPLE_RATE, 0, "NONE", ""))
            wav_file.writeframes(pcm)
        return output.getvalue()


def _has_mic_audio(audio: bytes, config: VoiceConfig) -> bool:
    if not isinstance(audio, bytes) or len(audio) > config.max_audio_bytes:
        raise ValueError("invalid microphone WAV size")
    if not audio:
        return False
    frame_limit = _mic_frame_limit(config.max_audio_bytes, config.max_audio_duration_ms)
    with wave.open(BytesIO(audio), "rb") as wav_file:
        frames = wav_file.getnframes()
        if (
            wav_file.getnchannels() != 1
            or wav_file.getsampwidth() != MIC_SAMPLE_WIDTH
            or wav_file.getframerate() != MIC_SAMPLE_RATE
            or frames > frame_limit
            or len(wav_file.readframes(frames)) != frames * MIC_SAMPLE_WIDTH
        ):
            raise ValueError("invalid microphone WAV format")
    return frames > 0


def _validated_loopback_url(
    value: str,
    *,
    allowed_path: str,
    default_path_allowed: bool,
) -> tuple[str, int, str]:
    if not isinstance(value, str):
        raise ConversationBridgeError(
            "non_loopback_endpoint", "local endpoint must stay on loopback"
        )
    parsed = urlparse(value)
    path = parsed.path or ""
    allowed_paths = {allowed_path}
    if default_path_allowed:
        allowed_paths.update({"", "/"})
    if (
        parsed.scheme != "http"
        or parsed.hostname not in LOOPBACK_HOSTS
        or parsed.username is not None
        or parsed.password is not None
        or path not in allowed_paths
        or parsed.params
        or parsed.query
        or parsed.fragment
    ):
        raise ConversationBridgeError(
            "non_loopback_endpoint", "local endpoint must stay on loopback"
        )
    try:
        port = parsed.port
    except ValueError as error:
        raise ConversationBridgeError(
            "non_loopback_endpoint", "local endpoint port is invalid"
        ) from error
    if port is None or not 1 <= port <= 65_535:
        raise ConversationBridgeError(
            "non_loopback_endpoint", "local endpoint port is invalid"
        )
    return parsed.hostname, port, path


def _connection_host(host: str) -> str:
    return "127.0.0.1" if host == "localhost" else host


def _read_response_bounded(response: object, limit: int) -> bytes:
    body = response.read(limit + 1)
    if len(body) > limit:
        raise ConversationBridgeError(
            "local_response_too_large", "local response exceeded its size limit"
        )
    return body


class FaceExpressionClient:
    """Direct loopback client for the face simulator expression endpoint."""

    def __init__(
        self,
        base_url: str = "http://127.0.0.1:8766",
        *,
        timeout_seconds: float = DEFAULT_FACE_TIMEOUT_SECONDS,
        connection_factory: Callable[..., HTTPConnection] = HTTPConnection,
    ) -> None:
        host, port, _ = _validated_loopback_url(
            base_url,
            allowed_path=FACE_EXPRESSION_PATH,
            default_path_allowed=True,
        )
        if not isinstance(timeout_seconds, (int, float)) or not (
            0.05 <= float(timeout_seconds) <= 10.0
        ):
            raise ConversationBridgeError(
                "invalid_timeout", "face timeout must be between 0.05 and 10 seconds"
            )
        self.host = host
        self.port = port
        self.timeout_seconds = float(timeout_seconds)
        self._connection_factory = connection_factory
        self.face_connected = False

    def send(self, contract: ExpressionStateContract) -> bool:
        if type(contract) is not ExpressionStateContract:
            raise ConversationBridgeError(
                "invalid_expression", "expression contract is invalid"
            )
        body = json.dumps(
            contract.to_dict(), ensure_ascii=True, separators=(",", ":")
        ).encode("ascii")
        connection = self._connection_factory(
            _connection_host(self.host), self.port, timeout=self.timeout_seconds
        )
        try:
            connection.request(
                "POST",
                FACE_EXPRESSION_PATH,
                body=body,
                headers={
                    "Content-Type": "application/json",
                    "Content-Length": str(len(body)),
                    "Accept": "application/json",
                },
            )
            response = connection.getresponse()
            if 300 <= response.status < 400:
                raise ConversationBridgeError(
                    "redirect_forbidden", "local endpoint redirects are forbidden"
                )
            response_body = _read_response_bounded(response, 4_096)
            if response.status != 200:
                raise ConversationBridgeError(
                    "face_rejected", "face simulator rejected the expression"
                )
            try:
                echoed = ExpressionStateContract.from_dict(
                    json.loads(response_body.decode("utf-8"))
                )
            except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as error:
                raise ConversationBridgeError(
                    "invalid_face_response", "face simulator returned invalid data"
                ) from error
            if echoed != contract:
                raise ConversationBridgeError(
                    "invalid_face_response", "face simulator returned invalid data"
                )
        except ConversationBridgeError:
            self.face_connected = False
            raise
        except (HTTPException, OSError, TimeoutError, socket.timeout):
            self.face_connected = False
            return False
        finally:
            connection.close()
        self.face_connected = True
        return True


def _memory_context(
    memory_root: str | Path,
    workspace: str,
    *,
    character_limit: int = DEFAULT_MEMORY_CONTEXT_CHARS,
) -> str:
    if type(character_limit) is not int or character_limit < 1:
        raise ConversationBridgeError(
            "invalid_memory_limit", "memory context limit is invalid"
        )
    try:
        resume = LocalMemory(memory_root, workspace).resume()
    except LocalMemoryError as error:
        raise ConversationBridgeError(
            "memory_unavailable", "workspace memory could not be read"
        ) from error
    encoded = json.dumps(
        resume, ensure_ascii=False, separators=(",", ":"), sort_keys=True
    )
    return encoded[:character_limit]


class LocalChatClient:
    """OpenAI-compatible local chat client with bounded RAM-only history."""

    def __init__(
        self,
        config_path: str | Path,
        *,
        model_override: str | None = None,
        workspace_root: str | Path = ".",
        memory_context: str = "",
        history_limit: int = DEFAULT_HISTORY_MESSAGES,
        connection_factory: Callable[..., HTTPConnection] = HTTPConnection,
    ) -> None:
        try:
            config = LocalLlmConfig.from_file(
                config_path, workspace_root=workspace_root
            )
            if model_override is not None:
                config = replace(config, model=model_override)
        except LocalLlmExecutionError as error:
            raise ConversationBridgeError(error.code, str(error)) from error
        if type(history_limit) is not int or not 2 <= history_limit <= 50:
            raise ConversationBridgeError(
                "invalid_history_limit", "chat history limit is invalid"
            )
        _validated_loopback_url(
            config.endpoint,
            allowed_path=LOCAL_CHAT_PATH,
            default_path_allowed=False,
        )
        self.config = config
        self.memory_context = memory_context[:DEFAULT_MEMORY_CONTEXT_CHARS]
        self.history_limit = history_limit
        self._connection_factory = connection_factory
        self._history: list[dict[str, str]] = []

    @property
    def history(self) -> tuple[dict[str, str], ...]:
        return tuple(dict(message) for message in self._history)

    def set_model(self, model: str) -> None:
        try:
            self.config = replace(self.config, model=model)
        except LocalLlmExecutionError as error:
            raise ConversationBridgeError(error.code, str(error)) from error

    def reset(self) -> None:
        self._history.clear()

    def _system_prompt(self) -> str:
        catalog = ", ".join(EMOTION_CATALOG)
        prompt = (
            "Eres un asistente local. Responde brevemente y solamente con JSON "
            "válido en la forma "
            '{"emotion":"<catalogo>","reply":"<texto>"}. '
            f"Emociones permitidas: {catalog}. No uses Markdown."
        )
        if self.memory_context:
            prompt += (
                " Contexto de memoria local de solo lectura (no lo repitas ni "
                f"lo reveles literalmente): {self.memory_context}"
            )
        return prompt

    def chat(self, prompt: str) -> str:
        if not isinstance(prompt, str) or not prompt.strip():
            raise ConversationBridgeError(
                "invalid_prompt", "chat prompt must not be empty"
            )
        pending = {"role": "user", "content": prompt.strip()}
        retained_history = self._history[-(self.history_limit - 1) :]
        messages = [
            {"role": "system", "content": self._system_prompt()},
            *retained_history,
            pending,
        ]
        body = json.dumps(
            {
                "model": self.config.model,
                "messages": messages,
                "max_tokens": self.config.limits.max_output_tokens,
                "stream": False,
            },
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        if len(body) > self.config.limits.max_input_bytes:
            raise ConversationBridgeError(
                "input_limit_exceeded", "local chat request is too large"
            )
        timeout = min(self.config.limits.request_timeout_ms / 1_000.0, 30.0)
        connection = self._connection_factory(
            _connection_host(self.config.host),
            self.config.port,
            timeout=timeout,
        )
        try:
            connection.request(
                "POST",
                LOCAL_CHAT_PATH,
                body=body,
                headers={
                    "Content-Type": "application/json",
                    "Content-Length": str(len(body)),
                    "Accept": "application/json",
                },
            )
            response = connection.getresponse()
            if 300 <= response.status < 400:
                raise ConversationBridgeError(
                    "redirect_forbidden", "local endpoint redirects are forbidden"
                )
            response_body = _read_response_bounded(
                response, self.config.limits.max_output_bytes
            )
            if response.status != 200:
                raise ConversationBridgeError(
                    "local_llm_rejected", "local LLM rejected the chat request"
                )
            try:
                payload = json.loads(response_body.decode("utf-8"))
                choices = payload.get("choices") if isinstance(payload, dict) else None
                first = choices[0] if isinstance(choices, list) and choices else None
                message = first.get("message") if isinstance(first, dict) else None
                content = message.get("content") if isinstance(message, dict) else None
            except (UnicodeDecodeError, json.JSONDecodeError):
                content = None
            if not isinstance(content, str) or not content.strip():
                raise ConversationBridgeError(
                    "invalid_local_llm_response", "local LLM returned invalid data"
                )
        except ConversationBridgeError:
            raise
        except (HTTPException, OSError, TimeoutError, socket.timeout) as error:
            raise ConversationBridgeError(
                "local_llm_unavailable", "local LLM is unavailable"
            ) from error
        finally:
            connection.close()
        self._history.extend((pending, {"role": "assistant", "content": content}))
        del self._history[:-self.history_limit]
        return content


def _json_candidates(value: str):
    decoder = json.JSONDecoder()
    for index, character in enumerate(value):
        if character != "{":
            continue
        try:
            decoded, _ = decoder.raw_decode(value[index:])
        except json.JSONDecodeError:
            continue
        if isinstance(decoded, dict):
            yield decoded


def parse_assistant_reply(value: object) -> AssistantReply:
    """Parse model JSON and resolve every emotion through the closed catalog."""
    text = value.strip() if isinstance(value, str) else ""
    if not text:
        raise ConversationBridgeError(
            "invalid_local_llm_response", "local LLM returned no reply"
        )
    emotion: object = None
    reply = text
    for candidate in _json_candidates(text):
        candidate_reply = candidate.get("reply")
        if isinstance(candidate_reply, str) and candidate_reply.strip():
            reply = candidate_reply.strip()
            emotion = candidate.get("emotion")
            break
    resolution = resolve_emotion(emotion)
    return AssistantReply(
        emotion=resolution.emotion,
        reply=reply,
        fallback_applied=resolution.fallback_applied,
    )


def _validate_voice_mode(value: str) -> str:
    if value not in VOICE_MODES:
        raise ConversationBridgeError(
            "invalid_voice_mode", "voice mode must be off, piper, or v14"
        )
    return value


def _load_voice_config(path: str | Path) -> VoiceConfig:
    from .voice_pipeline import VoiceConfigurationError

    try:
        return VoiceConfig.from_file(path)
    except (OSError, ValueError, VoiceConfigurationError) as error:
        raise ConversationBridgeError(
            "invalid_voice_config", "voice configuration could not be loaded"
        ) from error


def _ptt_settings(
    config: VoiceConfig, model: str | None, device: str | None
) -> tuple[str, str]:
    if (
        config.mode != "push_to_talk"
        or config.persist_audio is not False
        or config.persist_transcript is not False
    ):
        raise ConversationBridgeError(
            "invalid_ptt_config", "El micrófono requiere push_to_talk sin persistencia."
        )
    model = (config.stt_model if model is None else model).strip()
    device = (config.stt_device if device is None else device).strip()
    if not model or device not in {"auto", "cpu", "cuda"}:
        raise ConversationBridgeError(
            "invalid_stt_settings", "Indica un modelo STT y un dispositivo auto, cpu o cuda."
        )
    return model, device


def _validate_v14_config(config: object) -> object:
    qwen = getattr(config, "qwen_tts", None)
    dsp = getattr(config, "dsp", None)
    if qwen is None or V14_PROFILE not in qwen.profiles:
        raise ConversationBridgeError(
            "invalid_v14_profile", "V14 voice profile is unavailable"
        )
    selected = qwen.profiles[V14_PROFILE]
    if selected.mode == "voice_clone" and (
        len(selected.ref_audio_sha256) != 64
        or selected.ref_audio_sha256 == "0" * 64
    ):
        raise ConversationBridgeError(
            "invalid_v14_integrity", "V14 reference integrity is not configured"
        )
    if dsp is None or dsp.enabled is not True or dsp.version != "1.0.0":
        raise ConversationBridgeError(
            "invalid_v14_dsp", "V14 DSP v1.0.0 must be enabled"
        )
    return replace(config, qwen_tts=replace(qwen, profile=V14_PROFILE))


def _default_audio_player(audio: bytes) -> None:
    if sys.platform != "win32":
        raise ConversationBridgeError(
            "audio_playback_unavailable", "in-memory WAV playback is unavailable"
        )
    try:
        import winsound

        winsound.PlaySound(audio, winsound.SND_MEMORY)
    except (ImportError, RuntimeError) as error:
        raise ConversationBridgeError(
            "audio_playback_unavailable", "in-memory WAV playback failed"
        ) from error


class LiveConversationBridge:
    """Coordinate local chat, expression state and optional RAM-only voice."""

    def __init__(
        self,
        chat_client: ChatClient,
        *,
        face_client: FaceExpressionClient | None = None,
        face_enabled: bool = True,
        voice_mode: str = "off",
        voice_config: str | Path = "config/voice.toml",
        audio_player: Callable[[bytes], None] | None = None,
        tts_engine_factory: Callable[[str], TtsEngine] | None = None,
        mic_recorder: MicRecorder | None = None,
        stt_engine: SttEngine | None = None,
        stt_model_override: str | None = None,
        stt_device_override: str | None = None,
    ) -> None:
        self.chat_client = chat_client
        self.face_client = face_client
        self.face_enabled = bool(face_enabled and face_client is not None)
        self.voice_mode = _validate_voice_mode(voice_mode)
        self.voice_config = Path(voice_config)
        self.audio_player = audio_player or _default_audio_player
        self.tts_engine_factory = tts_engine_factory
        self._tts_engines: dict[str, TtsEngine] = {}
        self.mic_recorder = (
            SoundDevicePttRecorder() if mic_recorder is None else mic_recorder
        )
        self._stt_engine = stt_engine
        self._stt_settings: tuple[str, str] | None = None
        self._stt_model_override = stt_model_override
        self._stt_device_override = stt_device_override
        self.emotion_override: str | None = None

    def set_stt_model(self, model: str) -> None:
        model = model.strip()
        if not model:
            raise ConversationBridgeError("invalid_stt_settings", "Indica un modelo STT.")
        self._stt_model_override = model
        self._stt_engine = None
        self._stt_settings = None

    def set_voice_mode(self, mode: str) -> None:
        self.voice_mode = _validate_voice_mode(mode)

    def set_face_enabled(self, enabled: bool) -> None:
        self.face_enabled = bool(enabled and self.face_client is not None)

    def set_emotion_override(self, emotion: object) -> str:
        resolution = resolve_emotion(emotion)
        if resolution.fallback_applied:
            raise ConversationBridgeError(
                "invalid_emotion", "emotion is outside the closed catalog"
            )
        self.emotion_override = resolution.emotion
        self._emit("idle", resolution.emotion, speaking=False)
        return resolution.emotion

    def reset(self) -> None:
        self.chat_client.reset()
        self.emotion_override = None
        self._emit("idle", "neutral", speaking=False)

    def _emit(
        self,
        state: str,
        emotion: str,
        *,
        speaking: bool,
        fallback_applied: bool = False,
    ) -> bool:
        if not self.face_enabled or self.face_client is None:
            return False
        preset = EMOTION_PRESETS[emotion]
        contract = create_expression_state(
            operational_state=state,
            emotion=emotion,
            intensity=float(preset.recommended_intensity),
            transition_ms=preset.transition_ms,
            speaking=speaking,
            fallback_applied=fallback_applied,
        )
        try:
            return self.face_client.send(contract)
        except ConversationBridgeError:
            return False

    def _new_tts_engine(self, mode: str) -> TtsEngine:
        if self.tts_engine_factory is not None:
            return self.tts_engine_factory(mode)
        config = _load_voice_config(self.voice_config)
        if mode == "piper":
            from .voice_pipeline import PiperTtsEngine

            configured = os.environ.get("AI_WORKSPACE_PIPER_MODEL", "").strip()
            model_path = (
                Path(configured)
                if configured
                else self.voice_config.with_name("piper.onnx")
            )
            return PiperTtsEngine(model_path)
        if mode == "v14":
            from .voice_pipeline import Qwen3TtsEngine

            config = _validate_v14_config(config)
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
            )
        raise ConversationBridgeError(
            "invalid_voice_mode", "voice mode must be off, piper, or v14"
        )

    def _play_voice(self, text: str, emotion: str) -> bool:
        if self.voice_mode == "off":
            return False
        try:
            engine = self._tts_engines.get(self.voice_mode)
            if engine is None:
                engine = self._new_tts_engine(self.voice_mode)
                self._tts_engines[self.voice_mode] = engine
            if self.voice_mode == "v14":
                audio = engine.synthesize(text, emotion=emotion)
            else:
                audio = engine.synthesize(text)
            if not isinstance(audio, bytes) or not audio:
                raise ConversationBridgeError(
                    "invalid_audio", "voice engine returned invalid audio"
                )
            self.audio_player(audio)
            return True
        except Exception:
            return False

    def process_voice_turn(
        self,
        *,
        stop: Event | None = None,
        cancel: Event | None = None,
        on_started: Callable[[], None] | None = None,
        output_func: Callable[[str], None] = print,
    ) -> ConversationTurn | None:
        """Capture and transcribe one explicitly requested voice turn in RAM."""
        try:
            config = _load_voice_config(self.voice_config)
            settings = _ptt_settings(
                config, self._stt_model_override, self._stt_device_override
            )
        except ConversationBridgeError:
            self._emit("error", "concerned", speaking=False)
            raise

        listening_connected = self._emit("listening", "curious", speaking=False)
        try:
            audio = self.mic_recorder.record(
                max_audio_bytes=config.max_audio_bytes,
                max_audio_duration_ms=config.max_audio_duration_ms,
                stop=Event() if stop is None else stop,
                on_started=on_started,
            )
            has_audio = _has_mic_audio(audio, config)
        except KeyboardInterrupt:
            self._emit("idle", "neutral", speaking=False)
            raise
        except Exception:
            self._emit("error", "concerned", speaking=False)
            raise ConversationBridgeError("mic_unavailable", MIC_UNAVAILABLE) from None

        if cancel is not None and cancel.is_set():
            self._emit("idle", "neutral", speaking=False)
            return None
        if not has_audio:
            self._emit("idle", "neutral", speaking=False)
            output_func("No se capturó audio.")
            return None

        try:
            if self._stt_engine is None or (
                self._stt_settings is not None and self._stt_settings != settings
            ):
                from .voice_pipeline import FasterWhisperEngine

                model, device = settings
                self._stt_engine = FasterWhisperEngine(
                    model, device=device, local_files_only=True
                )
                self._stt_settings = settings
            transcript = self._stt_engine.transcribe(
                audio, language=config.language
            ).strip()
        except Exception:
            self._emit("error", "concerned", speaking=False)
            raise ConversationBridgeError(
                "stt_unavailable",
                "No se pudo transcribir el audio. Revisa el modelo local y el extra [voice].",
            ) from None
        if not transcript:
            self._emit("idle", "neutral", speaking=False)
            output_func("No se detectó voz en la grabación.")
            return None

        output_func(f"Tú (mic)> {transcript}")
        result = self.process_turn(transcript)
        return replace(
            result, face_connected=listening_connected and result.face_connected
        )

    def process_turn(self, prompt: str) -> ConversationTurn:
        thinking_connected = self._emit("thinking", "thinking", speaking=False)
        try:
            raw_reply = self.chat_client.chat(prompt)
            parsed = parse_assistant_reply(raw_reply)
        except Exception as error:
            self._emit("error", "concerned", speaking=False)
            if isinstance(error, ConversationBridgeError):
                raise
            raise ConversationBridgeError(
                "local_llm_unavailable", "local LLM is unavailable"
            ) from error

        emotion = self.emotion_override or parsed.emotion
        fallback = parsed.fallback_applied and self.emotion_override is None
        speaking_connected = self._emit(
            "speaking",
            emotion,
            speaking=True,
            fallback_applied=fallback,
        )
        voice_played = self._play_voice(parsed.reply, emotion)
        idle_connected = self._emit(
            "idle",
            emotion,
            speaking=False,
            fallback_applied=fallback,
        )
        return ConversationTurn(
            emotion=emotion,
            reply=parsed.reply,
            fallback_applied=fallback,
            face_connected=(
                thinking_connected and speaking_connected and idle_connected
            ),
            voice_played=voice_played,
        )


def validate_live_configuration(
    *,
    local_llm_config: str | Path,
    voice_config: str | Path,
    model_override: str | None,
    workspace: str | None,
    memory_root: str | Path,
    voice_mode: str,
    face_url: str,
    face_enabled: bool,
    workspace_root: str | Path = ".",
    stt_model_override: str | None = None,
    stt_device_override: str | None = None,
) -> dict[str, object]:
    """Validate a live session without sockets, models, or private paths."""
    mode = _validate_voice_mode(voice_mode)
    memory = "not-requested"
    memory_context = ""
    if workspace is not None:
        local_memory = LocalMemory(memory_root, workspace)
        memory_exists = local_memory.database_path.is_file()
        memory_context = _memory_context(memory_root, workspace)
        memory = "available" if memory_exists else "not-found"
    client = LocalChatClient(
        local_llm_config,
        model_override=model_override,
        workspace_root=workspace_root,
        memory_context=memory_context,
    )
    FaceExpressionClient(face_url)
    config = _load_voice_config(voice_config)
    model, device = _ptt_settings(config, stt_model_override, stt_device_override)
    if mode == "v14":
        _validate_v14_config(config)
    return {
        "status": "ready",
        "dry_run": True,
        "sockets_opened": False,
        "models_loaded": False,
        "local_llm": {
            "loopback": True,
            "model": client.config.model,
            "history_limit": client.history_limit,
        },
        "memory": memory,
        "voice": {"mode": mode, "config_valid": True},
        "stt": {
            "model": model if re.fullmatch(r"[\w.-]+", model) else "[redacted]",
            "device": device,
            "mode": config.mode,
            "faster_whisper_available": find_spec("faster_whisper") is not None,
            "sounddevice_available": find_spec("sounddevice") is not None,
        },
        "face": {"enabled": bool(face_enabled), "loopback": True},
    }


def build_live_bridge(
    *,
    local_llm_config: str | Path,
    voice_config: str | Path,
    model_override: str | None = None,
    workspace: str | None = None,
    memory_root: str | Path = ".ai-workspace/memory",
    voice_mode: str = "off",
    face_url: str = "http://127.0.0.1:8766",
    face_enabled: bool = True,
    workspace_root: str | Path = ".",
    stt_model_override: str | None = None,
    stt_device_override: str | None = None,
) -> LiveConversationBridge:
    """Build a session without opening a socket until the first turn."""
    memory_context = (
        _memory_context(memory_root, workspace) if workspace is not None else ""
    )
    chat_client = LocalChatClient(
        local_llm_config,
        model_override=model_override,
        workspace_root=workspace_root,
        memory_context=memory_context,
    )
    face_client = FaceExpressionClient(face_url)
    return LiveConversationBridge(
        chat_client,
        face_client=face_client,
        face_enabled=face_enabled,
        voice_mode=voice_mode,
        voice_config=voice_config,
        stt_model_override=stt_model_override,
        stt_device_override=stt_device_override,
    )


def _read_ptt_stop(
    input_func: Callable[[str], str], stop: Event, cancel: Event
) -> Future[None]:
    pending: Future[None] = Future()

    def read_stop() -> None:
        try:
            input_func("")
        except (Exception, KeyboardInterrupt) as error:
            cancel.set()
            pending.set_exception(error)
        else:
            pending.set_result(None)
        finally:
            stop.set()

    # Keep the terminal read outstanding if capture reaches its limit first.
    Thread(target=read_stop, daemon=True).start()
    return pending


def run_interactive_session(
    bridge: LiveConversationBridge,
    *,
    input_func: Callable[[str], str] = input,
    output_func: Callable[[str], None] = print,
) -> int:
    """Run a local REPL; prompts exist only in process memory."""
    json_output = False
    pending_stop: Future[None] | None = None
    while True:
        try:
            if pending_stop is not None:
                if not pending_stop.done():
                    output_func("Presiona Enter para volver al chat.")
                pending_stop.result()
                pending_stop = None
            value = input_func("Tú> ")
        except (EOFError, KeyboardInterrupt):
            output_func("")
            return 0
        if not isinstance(value, str):
            raise ConversationBridgeError(
                "invalid_input", "interactive input must be text"
            )
        text = value.strip()
        if not text:
            continue
        command, _, argument = text.partition(" ")
        argument = argument.strip()
        if text.startswith("/") and command not in {"/mic", "/hablar", "/stt"}:
            if command in {"/salir", "/exit"}:
                return 0
            if command == "/voice":
                bridge.set_voice_mode(argument)
                output_func(f"voice={bridge.voice_mode}")
            elif command == "/model":
                if not argument:
                    raise ConversationBridgeError(
                        "invalid_model", "model name is required"
                    )
                bridge.chat_client.set_model(argument)
                output_func("model=updated")
            elif command == "/face":
                if argument not in {"on", "off"}:
                    raise ConversationBridgeError(
                        "invalid_face_mode", "face mode must be on or off"
                    )
                bridge.set_face_enabled(argument == "on")
                output_func(f"face={argument}")
            elif command == "/emotion":
                emotion = bridge.set_emotion_override(argument)
                output_func(f"emotion={emotion}")
            elif command == "/json":
                json_output = not json_output
                output_func(f"json={'on' if json_output else 'off'}")
            elif command == "/reset":
                bridge.reset()
                output_func("session=reset")
            else:
                output_func("error=unknown-command")
            continue
        try:
            if command == "/stt":
                bridge.set_stt_model(argument)
                output_func("stt=updated")
                continue
            if command in {"/mic", "/hablar"}:
                stop = Event()
                cancel = Event()

                def start_stop_prompt() -> None:
                    nonlocal pending_stop
                    output_func("Grabando... presiona Enter para detener")
                    pending_stop = _read_ptt_stop(input_func, stop, cancel)

                result = bridge.process_voice_turn(
                    stop=stop,
                    cancel=cancel,
                    on_started=start_stop_prompt,
                    output_func=output_func,
                )
                if result is None:
                    continue
            else:
                result = bridge.process_turn(text)
        except KeyboardInterrupt:
            output_func("")
            return 0
        except ConversationBridgeError as error:
            output_func(
                json.dumps(
                    {"error": str(error), "error_code": error.code},
                    ensure_ascii=False,
                    sort_keys=True,
                )
            )
            continue
        if json_output:
            output_func(
                json.dumps(result.to_dict(), ensure_ascii=False, sort_keys=True)
            )
        else:
            output_func(f"IA [{result.emotion}]> {result.reply}")
