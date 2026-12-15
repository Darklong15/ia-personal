"""Sanitized, dependency-free voice emotion and expression contract."""

from __future__ import annotations

from dataclasses import dataclass
import math
from types import MappingProxyType
from typing import Final


EMOTION_CONTRACT_VERSION: Final = "1.0"
EMOTION_CATALOG: Final = (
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
)
OPERATIONAL_STATES: Final = (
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
)


class VoiceEmotionContractError(ValueError):
    """Raised when sanitized expression metadata violates schema v1.0."""


@dataclass(frozen=True, slots=True)
class EmotionResolution:
    emotion: str
    fallback_applied: bool


@dataclass(frozen=True, slots=True)
class EmotionPreset:
    recommended_intensity: float
    transition_ms: int
    voice_design_modifier: str


_PRESETS = {
    "neutral": EmotionPreset(0.50, 250, "Maintain a balanced neutral delivery."),
    "happy": EmotionPreset(0.70, 250, "Use a warm, gently happy delivery."),
    "excited": EmotionPreset(0.85, 200, "Use an energetic, controlled delivery."),
    "curious": EmotionPreset(0.65, 250, "Use a curious, engaged delivery."),
    "thinking": EmotionPreset(0.45, 350, "Use a reflective, measured delivery."),
    "focused": EmotionPreset(0.65, 250, "Use a focused, precise delivery."),
    "surprised": EmotionPreset(0.80, 200, "Use a brief, natural surprised delivery."),
    "concerned": EmotionPreset(0.60, 300, "Use a calm, concerned delivery."),
    "empathetic": EmotionPreset(0.65, 300, "Use a warm, empathetic delivery."),
    "sad": EmotionPreset(0.50, 350, "Use a subdued, gentle delivery."),
    "wink": EmotionPreset(0.60, 200, "Use a subtly playful delivery."),
    "confused": EmotionPreset(0.55, 300, "Use a mildly uncertain delivery."),
    "serious": EmotionPreset(0.70, 250, "Use a composed, serious delivery."),
    "sleepy": EmotionPreset(0.35, 400, "Use a soft, low-energy delivery."),
    "alert": EmotionPreset(0.85, 150, "Use an alert, concise delivery."),
}
EMOTION_PRESETS: Final = MappingProxyType(_PRESETS)


def resolve_emotion(value: object) -> EmotionResolution:
    """Resolve only exact closed-catalog values, otherwise use neutral."""
    if type(value) is str and value in EMOTION_CATALOG:
        return EmotionResolution(value, False)
    return EmotionResolution("neutral", True)


def validate_operational_state(value: object) -> str:
    """Validate an operational state without coercion or free text."""
    if type(value) is not str or value not in OPERATIONAL_STATES:
        raise VoiceEmotionContractError("operational_state is invalid")
    return value


@dataclass(frozen=True, slots=True)
class ExpressionStateContract:
    schema_version: str
    operational_state: str
    emotion: str
    intensity: float
    transition_ms: int = 250
    speaking: bool = False
    fallback_applied: bool = False

    def __post_init__(self) -> None:
        if self.schema_version != EMOTION_CONTRACT_VERSION:
            raise VoiceEmotionContractError("schema_version is invalid")
        validate_operational_state(self.operational_state)
        if type(self.emotion) is not str or self.emotion not in EMOTION_CATALOG:
            raise VoiceEmotionContractError("emotion is invalid")
        if type(self.intensity) is not float or not math.isfinite(self.intensity):
            raise VoiceEmotionContractError("intensity must be a finite float")
        if not 0.0 <= self.intensity <= 1.0:
            raise VoiceEmotionContractError("intensity is outside the allowed range")
        if type(self.transition_ms) is not int:
            raise VoiceEmotionContractError("transition_ms must be an integer")
        if not 100 <= self.transition_ms <= 1000:
            raise VoiceEmotionContractError(
                "transition_ms is outside the allowed range"
            )
        if type(self.speaking) is not bool:
            raise VoiceEmotionContractError("speaking must be boolean")
        if type(self.fallback_applied) is not bool:
            raise VoiceEmotionContractError("fallback_applied must be boolean")

    def to_dict(self) -> dict[str, object]:
        return {
            "schema_version": self.schema_version,
            "operational_state": self.operational_state,
            "emotion": self.emotion,
            "intensity": self.intensity,
            "transition_ms": self.transition_ms,
            "speaking": self.speaking,
            "fallback_applied": self.fallback_applied,
        }

    @classmethod
    def from_dict(cls, data: object) -> "ExpressionStateContract":
        if type(data) is not dict or set(data) != {
            "schema_version",
            "operational_state",
            "emotion",
            "intensity",
            "transition_ms",
            "speaking",
            "fallback_applied",
        }:
            raise VoiceEmotionContractError("expression contract fields are invalid")
        if data["schema_version"] != EMOTION_CONTRACT_VERSION:
            raise VoiceEmotionContractError("schema_version is invalid")
        return create_expression_state(
            operational_state=data["operational_state"],
            emotion=data["emotion"],
            intensity=data["intensity"],
            transition_ms=data["transition_ms"],
            speaking=data["speaking"],
            fallback_applied=data["fallback_applied"],
        )


def create_expression_state(
    *,
    operational_state: object,
    emotion: object = "neutral",
    intensity: object = 0.5,
    transition_ms: object = 250,
    speaking: object = False,
    fallback_applied: object = False,
) -> ExpressionStateContract:
    """Build a sanitized contract while resolving emotion fail-closed."""
    resolved = resolve_emotion(emotion)
    if type(fallback_applied) is not bool:
        raise VoiceEmotionContractError("fallback_applied must be boolean")
    return ExpressionStateContract(
        schema_version=EMOTION_CONTRACT_VERSION,
        operational_state=validate_operational_state(operational_state),
        emotion=resolved.emotion,
        intensity=intensity,
        transition_ms=transition_ms,
        speaking=speaking,
        fallback_applied=fallback_applied or resolved.fallback_applied,
    )
