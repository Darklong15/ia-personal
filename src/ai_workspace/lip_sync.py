"""Bounded PCM envelope and a RAM-only playback timeline."""

from collections.abc import Iterator
from dataclasses import dataclass
from io import BytesIO
import math
import re
from struct import error as StructError, iter_unpack
from threading import Event, Lock
from time import perf_counter
from uuid import uuid4
import wave


LIP_SYNC_PATH = "/api/lip-sync"
LIP_SYNC_DEMO_PATH = LIP_SYNC_PATH + "/demo"
LIP_SYNC_WAV_PATH = LIP_SYNC_PATH + "/wav"
LIP_SYNC_PLAYBACK_PATH = LIP_SYNC_PATH + "/playback"
BROWSER_WAV_TTL = 15.0
FRAME_MS = 25
MAX_WAV_BYTES = 16 * 1024 * 1024
MAX_DURATION_MS = 120_000
MAX_TRACK_BYTES = 32 * 1024
NOISE_GATE = .012
_ID = re.compile(r"[a-f0-9]{32}")


@dataclass(frozen=True)
class MouthEnvelope:
    duration_ms: int
    amplitudes: tuple[float, ...]

    def to_dict(self) -> dict[str, object]:
        return {"duration_ms": self.duration_ms, "frame_ms": FRAME_MS, "amplitudes": self.amplitudes}


def _pcm_samples(data: bytes, width: int) -> Iterator[int]:
    if width == 1:
        return (value - 128 for value in data)
    if width == 3:
        return (int.from_bytes(data[i:i + 3], "little", signed=True)
                for i in range(0, len(data), 3))
    return (value for (value,) in iter_unpack("<h" if width == 2 else "<i", data))


def wav_envelope(audio: bytes) -> MouthEnvelope | None:
    """Use the final PCM WAV bytes without changing them or touching disk."""
    if not isinstance(audio, bytes) or not 44 <= len(audio) <= MAX_WAV_BYTES:
        return None
    if int.from_bytes(audio[4:8], "little") + 8 != len(audio):
        return None
    try:
        with wave.open(BytesIO(audio), "rb") as reader:
            channels, width, rate, frames, encoding, _ = reader.getparams()
            if (encoding != "NONE" or channels not in (1, 2) or width not in (1, 2, 3, 4)
                or not 8000 <= rate <= 96000 or not 0 < frames * 1000 <= rate * MAX_DURATION_MS
                or frames * channels * width > len(audio)):
                return None
            duration_ms = (frames * 1000 + rate - 1) // rate
            full_scale = 1 << (8 * width - 1)
            levels = []
            offset = 0
            for end_ms in range(FRAME_MS, duration_ms + FRAME_MS, FRAME_MS):
                end = min(frames, end_ms * rate // 1000)
                samples = (end - offset) * channels
                data = reader.readframes(end - offset + (end == frames))
                if len(data) != samples * width:
                    return None
                power = sum(value * value for value in _pcm_samples(data, width))
                levels.append(math.sqrt(power / samples) / full_scale)
                offset = end
                if end == frames:
                    break
    except (wave.Error, EOFError, OSError, ValueError, OverflowError, StructError):
        return None

    reference = max(.10, max(levels)) - NOISE_GATE
    smoothed = 0.0
    amplitudes = []
    for level in levels:
        # Silence closes the mouth immediately, including after strong peaks.
        target = max(0.0, (level - NOISE_GATE) / reference)
        weight = .8 if target > smoothed else .45
        smoothed = 0.0 if target == 0.0 else smoothed + weight * (target - smoothed)
        amplitudes.append(round(smoothed, 3))
    return MouthEnvelope(duration_ms, tuple(amplitudes))


def valid_playback_id(value: object) -> bool:
    return isinstance(value, str) and _ID.fullmatch(value) is not None


@dataclass(frozen=True)
class MouthTrack:
    playback_id: str
    started_at: float
    envelope: MouthEnvelope

    def elapsed_ms(self, now: float) -> float:
        return (now - self.started_at) * 1000

    def to_dict(self) -> dict[str, object]:
        return {
            "playback_id": self.playback_id,
            "started_at": self.started_at,
            **self.envelope.to_dict(),
        }

    @classmethod
    def from_dict(cls, data: dict[str, object]) -> "MouthTrack":
        if data.keys() != {"playback_id", "started_at", "duration_ms", "frame_ms", "amplitudes"}:
            raise ValueError("invalid playback fields")
        playback_id, started_at = data["playback_id"], data["started_at"]
        duration, amplitudes = data["duration_ms"], data["amplitudes"]
        now = perf_counter()
        if (not valid_playback_id(playback_id) or type(started_at) not in (int, float)
            or not now - MAX_DURATION_MS / 1000 <= started_at <= now
            or type(duration) is not int or not 0 < duration <= MAX_DURATION_MS
            or type(data["frame_ms"]) is not int or data["frame_ms"] != FRAME_MS
            or type(amplitudes) is not list or len(amplitudes) != (duration + FRAME_MS - 1) // FRAME_MS
            or any(type(value) not in (int, float) or not 0 <= value <= 1 for value in amplitudes)):
            raise ValueError("invalid playback track")
        return cls(playback_id, started_at, MouthEnvelope(duration, tuple(amplitudes)))


class MouthTrackStore:
    def __init__(self) -> None:
        self._lock = Lock()
        self._track: MouthTrack | None = None
        self._cancel: Event | None = None
        self._latest_start = float("-inf")

    def publish(self, track: MouthTrack, cancel: Event | None = None) -> None:
        with self._lock:
            if track.started_at <= self._latest_start:
                return
            self._latest_start = track.started_at
            self._track, self._cancel = track, cancel

    def clear(self, playback_id: str, *, started_at: float | None = None) -> None:
        with self._lock:
            if started_at is not None:
                # Retire an in-flight start even when its relay arrived after this clear.
                self._latest_start = max(self._latest_start, started_at)
            if self._track is not None and self._track.playback_id == playback_id:
                self._track = self._cancel = None

    def snapshot(self, known_id: str | None = None) -> dict[str, object]:
        with self._lock:
            track = self._track
            if track is None:
                return {"track": None}
            elapsed = track.elapsed_ms(perf_counter())
            if elapsed >= track.envelope.duration_ms or (self._cancel is not None and self._cancel.is_set()):
                self._track = self._cancel = None
                return {"track": None}
            data = track.to_dict()
            data["elapsed_ms"] = max(0, round(elapsed, 2))
            if known_id == track.playback_id:
                del data["amplitudes"]
            return {"track": data}

    def demo(self) -> MouthTrack | None:
        amplitudes = (
            (0.,) * 2 + (.45,) * 4 + (1.,) * 14 + (0.,) * 15
            + (.65,) * 7 + (.95,) * 13 + (0.,) * 14
            + (.5,) * 5 + (1.,) * 14 + (0.,) * 12
        )
        envelope = MouthEnvelope(len(amplitudes) * FRAME_MS, amplitudes)
        with self._lock:
            now = perf_counter()
            if self._track is not None and self._track.elapsed_ms(now) < self._track.envelope.duration_ms:
                return None
            self._track, self._cancel = MouthTrack(uuid4().hex, now, envelope), None
            return self._track
