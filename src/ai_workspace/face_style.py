"""Validated simulator styles and local Character Pack manifests.

Install a pack under .ai-workspace/face/packs/<pack_id>/ with pack.json
and relative PNG or SVG files. The v1.0 manifest requires a display name
and a sprites map with a neutral entry. The optional speaking_sprites map
uses the same emotion keys. V2 instead uses transparent 240x240 layers,
optional emotion overrides and bounded motion. See docs/character-packs-v2.md.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field, replace
import json
import os
from pathlib import Path
import re
import stat
from types import MappingProxyType
from typing import Mapping
from unicodedata import category
from urllib.parse import quote
from xml.etree import ElementTree

from .voice_emotion import EMOTION_CATALOG


EYE_SHAPES = (
    "rounded_rect", "circle", "pill", "visor", "pixel", "anime_shonen",
    "comic_eyes", "manga_hero", "chibi_meme",
)
EYEWEAR_STYLES = ("none", "glasses_round", "glasses_rect", "sunglasses", "monocle")
HEADWEAR_STYLES = ("none", "headphones", "cap", "bow", "cat_ears", "crown")
RENDER_MODES = ("eyes", "pack")
PERFORMANCE_PROFILES = ("desktop", "embedded", "lite")
LAYER_NAMES = frozenset({
    "base", "sclera", "iris", "iris_left", "iris_right", "eyelids",
    "eyelid_upper", "eyelid_lower", "brows", "highlights", "effects",
    "speaking_mouth", "lite_sprite",
})
MOTION_LIMITS = MappingProxyType({
    "max_iris_shift_px": (14, 8),
    "max_brow_shift_px": (12, 6),
    "max_brow_tilt_deg": (18, 10),
})
DEFAULT_PACKS_DIR = Path(".ai-workspace/face/packs")
MAX_PACK_MANIFEST_BYTES = 16 * 1024
MAX_SPRITE_BYTES = 512 * 1024
MAX_PACK_BYTES = 16 * 1024 * 1024
SPRITE_TYPES = MappingProxyType({".png": "image/png", ".svg": "image/svg+xml"})
_PRESET_NAMES = (
    "cyber_cyan", "minimal_white", "amber_retro", "emerald_hud", "violet_neon",
    "shonen_aura", "shonen_spark", "lofi_dev", "chibi_fun", "comic_clean",
)
_COLOR = re.compile(r"#[0-9a-fA-F]{6}")
_PACK_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,47}")
STYLE_RANGES = MappingProxyType({
    "glow": (0.0, 1.0),
    "eye_scale": (0.6, 1.4),
    "eye_spacing": (0.7, 1.4),
    "corner_radius": (0.0, 1.0),
})


class FaceStyleError(ValueError):
    """Invalid face style or local Character Pack data."""


@dataclass(frozen=True, slots=True)
class FaceStyleConfig:
    schema_version: str = "1.0"
    render_mode: str = "eyes"
    preset: str = "cyber_cyan"
    shape: str = "rounded_rect"
    left_color: str = "#38F2FF"
    right_color: str = "#E6FBFF"
    alert_color: str = "#FF4D6D"
    background_color: str = "#000000"
    glow: float = 0.5
    eye_scale: float = 1.0
    eye_spacing: float = 1.0
    corner_radius: float = 0.6
    pack_id: str | None = None
    eyewear: str = "none"
    headwear: str = "none"
    accessory_color: str = "#F8FAFC"
    show_blush: bool = False
    show_mouth: bool = False
    performance_profile: str = "desktop"

    def __post_init__(self) -> None:
        for field, choices in (
            ("schema_version", ("1.0",)),
            ("render_mode", RENDER_MODES),
            ("preset", (*_PRESET_NAMES, "custom")),
            ("shape", EYE_SHAPES),
            ("eyewear", EYEWEAR_STYLES),
            ("headwear", HEADWEAR_STYLES),
            ("performance_profile", PERFORMANCE_PROFILES),
        ):
            value = getattr(self, field)
            if type(value) is not str or value not in choices:
                raise FaceStyleError(f"{field} is invalid")
        for field in (
            "left_color", "right_color", "alert_color", "background_color", "accessory_color",
        ):
            value = getattr(self, field)
            if type(value) is not str or not _COLOR.fullmatch(value):
                raise FaceStyleError(f"{field} must use #RRGGBB")
        for field in ("show_blush", "show_mouth"):
            if type(getattr(self, field)) is not bool:
                raise FaceStyleError(f"{field} must be a boolean")
        for field, (minimum, maximum) in STYLE_RANGES.items():
            value = getattr(self, field)
            if type(value) not in (int, float) or not minimum <= value <= maximum:
                raise FaceStyleError(f"{field} is outside the allowed range")
            object.__setattr__(self, field, float(value))
        if self.pack_id is not None and not _valid_pack_id(self.pack_id):
            raise FaceStyleError("pack_id is invalid")

    def to_dict(self) -> dict[str, object]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: object) -> FaceStyleConfig:
        if type(data) is not dict or data.keys() - cls.__dataclass_fields__.keys():
            raise FaceStyleError("invalid style fields")
        return cls(**data)


FACE_STYLE_PRESETS: Mapping[str, FaceStyleConfig] = MappingProxyType({
    "cyber_cyan": FaceStyleConfig(),
    "minimal_white": FaceStyleConfig(
        preset="minimal_white", shape="circle", left_color="#FFFFFF", right_color="#FFFFFF",
        glow=0.05,
    ),
    "amber_retro": FaceStyleConfig(
        preset="amber_retro", shape="pixel", left_color="#FFB547", right_color="#FFD186",
        background_color="#180F03", glow=0.34,
    ),
    "emerald_hud": FaceStyleConfig(
        preset="emerald_hud", shape="visor", left_color="#37FFAB", right_color="#B2FFDB",
        background_color="#03110C", glow=0.52,
    ),
    "violet_neon": FaceStyleConfig(
        preset="violet_neon", shape="pill", left_color="#A788FF", right_color="#F19EFF",
        background_color="#10081D", glow=0.76,
    ),
    "shonen_aura": FaceStyleConfig(
        preset="shonen_aura", shape="anime_shonen", left_color="#52ECFF", right_color="#FFAF55",
        background_color="#080918", glow=0.9,
    ),
    "shonen_spark": FaceStyleConfig(
        preset="shonen_spark", shape="manga_hero", left_color="#52ECFF", right_color="#FFD166",
        alert_color="#FF5C81", background_color="#0A1024", glow=0.82, show_mouth=True,
    ),
    "lofi_dev": FaceStyleConfig(
        preset="lofi_dev", shape="comic_eyes", left_color="#FFE2BE", right_color="#F7C9B6",
        background_color="#241B2B", glow=0.1, eyewear="glasses_round", headwear="headphones",
        accessory_color="#D8A0B2",
    ),
    "chibi_fun": FaceStyleConfig(
        preset="chibi_fun", shape="chibi_meme", left_color="#FFC9ED", right_color="#BDF8F0",
        background_color="#21163B", glow=0.28, headwear="cat_ears", accessory_color="#E9AEFF",
        show_blush=True, show_mouth=True,
    ),
    "comic_clean": FaceStyleConfig(
        preset="comic_clean", shape="comic_eyes", left_color="#FFFFFF", right_color="#FFFFFF",
        background_color="#101018", glow=0,
    ),
})


def _valid_pack_id(value: object) -> bool:
    return type(value) is str and _PACK_ID.fullmatch(value) is not None


def _sprite_suffix(filename: str) -> str:
    return Path(filename).suffix.lower()


def _valid_sprite_name(value: object) -> bool:
    if type(value) is not str or any(
        char in '\\:<>"|?*' or category(char).startswith("C") for char in value
    ):
        return False
    if any(not part or part in (".", "..") or part.endswith((" ", "."))
           for part in value.split("/")):
        return False
    return _sprite_suffix(value) in SPRITE_TYPES


def _unique_pack_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise FaceStyleError("invalid pack manifest")
    return fields


def _regular_file(directory: Path, filename: str, limit: int) -> Path:
    path = (directory / filename).resolve(strict=True)
    if not path.is_relative_to(directory) or path == directory:
        raise FaceStyleError("pack file is outside its directory")
    info = path.stat()
    if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= limit:
        raise FaceStyleError("pack file size or type is invalid")
    return path


def _read_limited(path: Path, limit: int) -> bytes:
    with path.open("rb") as stream:
        opened = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(opened.st_mode)
            or not 0 < opened.st_size <= limit
            or path.resolve(strict=True) != path
            or not os.path.samestat(opened, path.stat(follow_symlinks=False))
        ):
            raise FaceStyleError("pack file changed while opening")
        data = stream.read(limit + 1)
    if not 0 < len(data) <= limit:
        raise FaceStyleError("pack file size is invalid")
    return data


def _asset_map(data: object, keys: set[str] | frozenset[str]) -> Mapping[str, str]:
    if type(data) is not dict or data.keys() - keys:
        raise FaceStyleError("invalid asset map")
    if any(not _valid_sprite_name(filename) for filename in data.values()):
        raise FaceStyleError("invalid sprite file")
    return MappingProxyType(data)


def _layer_map(data: object, *, require_base: bool = False) -> Mapping[str, str]:
    layers = _asset_map(data, LAYER_NAMES)
    if require_base and not ({"base", "sclera"} & layers.keys()):
        raise FaceStyleError("base or sclera layer is required")
    if (
        "iris" in layers and {"iris_left", "iris_right"} & layers.keys()
        or "eyelids" in layers and {"eyelid_upper", "eyelid_lower"} & layers.keys()
    ):
        raise FaceStyleError("ambiguous layer group")
    return layers


def _overrides(data: object) -> Mapping[str, Mapping[str, str]]:
    if type(data) is not dict or data.keys() - set(EMOTION_CATALOG):
        raise FaceStyleError("invalid emotion overrides")
    overrides = {}
    for emotion, value in data.items():
        if type(value) is not dict or not value:
            raise FaceStyleError("invalid emotion override")
        if set(value) == {"sprite"}:
            override = _asset_map(value, {"sprite"})
        elif set(value) == {"layers"}:
            override = _layer_map(value["layers"])
        else:
            override = _layer_map(value)
        if not override:
            raise FaceStyleError("empty emotion override")
        overrides[emotion] = override
    return MappingProxyType(overrides)


def _motion(data: object) -> Mapping[str, float]:
    if type(data) is not dict or data.keys() - MOTION_LIMITS.keys():
        raise FaceStyleError("invalid pack motion")
    result = {}
    for key, (maximum, default) in MOTION_LIMITS.items():
        value = data.get(key, default)
        if type(value) not in (int, float) or not 0 <= value <= maximum:
            raise FaceStyleError("pack motion outside allowed range")
        result[key] = float(value)
    return MappingProxyType(result)


def _safe_svg(data: bytes) -> None:
    # SVGs are illustrations, not active documents or external-resource loaders.
    # Local fragment references (gradients, masks, clip paths) remain supported.
    source = data.decode("utf-8")
    if re.search(r"<!DOCTYPE|<!ENTITY|<\?(?!xml\s)", source, re.I):
        raise FaceStyleError("active SVG content")
    root = ElementTree.fromstring(source)
    if root.tag.rsplit("}", 1)[-1] != "svg":
        raise FaceStyleError("invalid SVG root")
    for node in root.iter():
        tag = node.tag.rsplit("}", 1)[-1].lower()
        if tag in {"script", "foreignobject", "iframe", "object", "embed",
                   "animate", "animatetransform", "animatemotion", "set"}:
            raise FaceStyleError("active SVG content")
        values = list(node.attrib.values())
        for name, value in node.attrib.items():
            attribute = name.rsplit("}", 1)[-1].lower()
            if attribute.startswith("on") or attribute == "base":
                raise FaceStyleError("active SVG attribute")
            if attribute in {"href", "src"} and not value.startswith("#"):
                raise FaceStyleError("external SVG reference")
        if tag == "style":
            values.append(node.text or "")
        for value in values:
            if "\\" in value or "@import" in value.lower():
                raise FaceStyleError("external SVG reference")
            for match in re.finditer(r"url\s*\(\s*([^)]*)\)", value, re.I):
                if not match[1].strip().strip("\"'").startswith("#"):
                    raise FaceStyleError("external SVG reference")


def _validate_assets(directory: Path, filenames: frozenset[str], manifest_size: int) -> None:
    total = manifest_size
    for filename in filenames:
        target = _regular_file(directory, filename, MAX_SPRITE_BYTES)
        if _sprite_suffix(filename) != _sprite_suffix(target.name):
            raise FaceStyleError("invalid sprite file")
        total += target.stat().st_size
        if total > MAX_PACK_BYTES:
            raise FaceStyleError("pack size exceeds limit")


@dataclass(frozen=True, slots=True)
class CharacterPack:
    pack_id: str
    name: str
    sprites: Mapping[str, str]
    speaking_sprites: Mapping[str, str]
    schema_version: str = "1.0"
    layers: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    emotion_overrides: Mapping[str, Mapping[str, str]] = field(
        default_factory=lambda: MappingProxyType({})
    )
    motion: Mapping[str, float] = field(default_factory=lambda: MappingProxyType({}))

    @property
    def render_mode(self) -> str:
        return "layered" if self.schema_version == "2.0" else "flat"

    @property
    def filenames(self) -> frozenset[str]:
        return frozenset((*self.sprites.values(), *self.speaking_sprites.values(),
                          *self.layers.values(), *(name for override in self.emotion_overrides.values()
                                                  for name in override.values())))

    def manifest_payload(self) -> dict[str, object]:
        prefix = f"/api/packs/{self.pack_id}/sprites/"

        def urls(mapping: Mapping[str, str]) -> dict[str, str]:
            return {key: prefix + quote(filename) for key, filename in mapping.items()}

        metadata = {"schema_version": self.schema_version, "render_mode": self.render_mode}
        if self.render_mode == "layered":
            return metadata | {
                "layers": urls(self.layers),
                "emotion_overrides": {
                    emotion: urls(override) for emotion, override in self.emotion_overrides.items()
                },
                "motion": dict(self.motion),
            }
        sprites = {emotion: self.resolve_sprite(emotion) for emotion in EMOTION_CATALOG}
        speaking = {emotion: self.resolve_sprite(emotion, speaking=True) for emotion in EMOTION_CATALOG}
        return metadata | {
            "sprites": urls(sprites),
            "speaking_sprites": urls({
                emotion: filename for emotion, filename in speaking.items()
                if filename != sprites[emotion]
            }),
        }

    def to_dict(self) -> dict[str, object]:
        return {
            "pack_id": self.pack_id,
            "name": self.name,
            "emotions_available": [
                emotion for emotion in EMOTION_CATALOG
                if emotion in self.sprites or emotion in self.emotion_overrides
            ],
            "has_speaking_variants": bool(self.speaking_sprites or self.layers.get("speaking_mouth")
                                          or any("speaking_mouth" in override
                                                 for override in self.emotion_overrides.values())),
        } | self.manifest_payload()

    def resolve_sprite(self, emotion: str, *, speaking: bool = False) -> str:
        if speaking:
            variant = self.speaking_sprites.get(emotion)
            if variant is None and emotion not in self.sprites:
                variant = self.speaking_sprites.get("neutral")
            if variant is not None:
                return variant
        return self.sprites.get(emotion, self.sprites["neutral"])


class CharacterPackRegistry:
    """Discover packs under a local root. Invalid packs are unavailable."""

    def __init__(self, packs_dir: Path | str = DEFAULT_PACKS_DIR) -> None:
        self.packs_dir = Path(packs_dir)

    def _directory(self, pack_id: str) -> Path:
        root = self.packs_dir.resolve()
        directory = root / pack_id
        if directory.resolve(strict=True) != directory or not directory.is_dir():
            raise FaceStyleError("invalid pack directory")
        return directory

    def _load(self, pack_id: str, directory: Path) -> CharacterPack:
        path = _regular_file(directory, "pack.json", MAX_PACK_MANIFEST_BYTES)
        raw = _read_limited(path, MAX_PACK_MANIFEST_BYTES)
        data = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_unique_pack_fields,
        )
        if (
            type(data) is not dict
            or data.get("schema_version") not in ("1.0", "2.0")
            or type(data.get("name")) is not str
            or len(data["name"]) > 48
        ):
            raise FaceStyleError("invalid pack manifest")
        name = "".join(char for char in data["name"] if char.isalnum() or char in " _-.'")
        name = " ".join(name.split())
        if not name:
            raise FaceStyleError("invalid pack name")
        empty = MappingProxyType({})
        if data["schema_version"] == "1.0":
            if data.keys() - {"schema_version", "name", "sprites", "speaking_sprites"}:
                raise FaceStyleError("invalid pack manifest fields")
            sprites = _asset_map(data.get("sprites"), set(EMOTION_CATALOG))
            if "neutral" not in sprites:
                raise FaceStyleError("neutral sprite is required")
            speaking = _asset_map(data.get("speaking_sprites", {}), set(EMOTION_CATALOG))
            pack = CharacterPack(pack_id, name, sprites, speaking)
        else:
            if data.keys() - {"schema_version", "name", "layers", "emotion_overrides", "motion"}:
                raise FaceStyleError("invalid pack manifest fields")
            pack = CharacterPack(
                pack_id, name, empty, empty, "2.0",
                _layer_map(data.get("layers"), require_base=True),
                _overrides(data.get("emotion_overrides", {})),
                _motion(data.get("motion", {})),
            )
        _validate_assets(directory, pack.filenames, len(raw))
        return pack

    def load(self, pack_id: str | None) -> CharacterPack | None:
        if not _valid_pack_id(pack_id):
            return None
        try:
            return self._load(pack_id, self._directory(pack_id))
        except (OSError, ValueError, RuntimeError):
            return None

    def list_packs(self) -> tuple[CharacterPack, ...]:
        try:
            entries = sorted(path.name for path in self.packs_dir.iterdir())
        except (OSError, ValueError):
            return ()
        return tuple(pack for pack_id in entries if (pack := self.load(pack_id)) is not None)

    def effective_style(self, style: FaceStyleConfig) -> FaceStyleConfig:
        if style.render_mode == "pack" and self.load(style.pack_id) is None:
            return replace(style, render_mode="eyes", pack_id=None)
        return style

    def read_sprite(self, pack_id: str, filename: str) -> tuple[str, bytes] | None:
        if not _valid_pack_id(pack_id) or not _valid_sprite_name(filename):
            return None
        try:
            directory = self._directory(pack_id)
            pack = self._load(pack_id, directory)
            if filename not in pack.filenames:
                return None
            path = _regular_file(directory, filename, MAX_SPRITE_BYTES)
            suffix = _sprite_suffix(filename)
            if suffix != _sprite_suffix(path.name):
                return None
            body = _read_limited(path, MAX_SPRITE_BYTES)
            if suffix == ".svg":
                _safe_svg(body)
            return SPRITE_TYPES[suffix], body
        except (OSError, ValueError, RuntimeError, ElementTree.ParseError):
            return None
