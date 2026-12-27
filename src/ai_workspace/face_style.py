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
from tempfile import NamedTemporaryFile
from types import MappingProxyType
from typing import Mapping
from unicodedata import category
from urllib.parse import quote
from xml.etree import ElementTree

from .local_paths import UnsafePathError, canonical_unredirected_path, is_link
from .voice_emotion import EMOTION_CATALOG


EYE_SHAPES = (
    "rounded_rect", "circle", "pill", "visor", "pixel", "anime_shonen",
    "comic_eyes", "manga_hero", "chibi_meme",
)
EYEWEAR_STYLES = ("none", "glasses_round", "glasses_rect", "sunglasses", "monocle")
HEADWEAR_STYLES = ("none", "headphones", "cap", "bow", "cat_ears", "crown")
RENDER_MODES = ("eyes", "pack")
PERFORMANCE_PROFILES = ("desktop", "embedded", "lite")
LAYER_CONTRACT_VERSION = "1.0"
LAYER_ARTBOARD = 240
LAYER_ORDER = (
    "sprite", "lite_sprite", "base", "sclera", "iris", "iris_left", "iris_right",
    "highlights", "eyelids", "eyelid_upper", "eyelid_lower", "brows", "effects",
    "mouth", "speaking_mouth", "status_indicator",
)
LAYER_NAMES = frozenset(LAYER_ORDER) - {"sprite"}
MAX_LAYER_SLOTS = 16
_LAYER_RANK = {role: index for index, role in enumerate(LAYER_ORDER)}
_LAYER_Z_RANGE = (-100, 100)
_LAYER_SCALE_RANGE = (0.25, 4.0)
_LAYER_PIVOTS = {
    "iris_left": (0.25, 0.5), "iris_right": (0.75, 0.5), "brows": (0.5, 0.325),
    "mouth": (0.5, 0.8), "speaking_mouth": (0.5, 0.8),
}
_BLINK_ROLES = frozenset({
    "base", "sclera", "iris", "iris_left", "iris_right", "highlights",
    "eyelids", "eyelid_upper", "eyelid_lower",
})
_ANIMATED_ROLES = _BLINK_ROLES | {"brows", "mouth", "speaking_mouth"}


@dataclass(frozen=True, slots=True)
class LayerBudget:
    fps: int
    max_active: int
    max_animated: int
    max_compositions: int
    omitted: tuple[str, ...]
    frozen: tuple[str, ...]


LAYER_BUDGETS = MappingProxyType({
    "desktop": LayerBudget(60, 11, 9, 2, ("lite_sprite",), ()),
    "embedded": LayerBudget(30, 10, 8, 2, ("lite_sprite", "effects"), ("brows",)),
    "lite": LayerBudget(15, 9, 7, 1, ("sprite", "effects", "highlights"), ("brows",)),
})


def layer_render_policy() -> dict[str, object]:
    """The shared browser policy is serialized from the validator's limits."""
    return {
        "version": LAYER_CONTRACT_VERSION, "artboard": LAYER_ARTBOARD, "order": LAYER_ORDER,
        "profiles": {name: asdict(budget) for name, budget in LAYER_BUDGETS.items()},
        "blink_roles": sorted(_BLINK_ROLES), "animated_roles": sorted(_ANIMATED_ROLES),
        "z_range": _LAYER_Z_RANGE, "scale_range": _LAYER_SCALE_RANGE,
    }
MOTION_LIMITS = MappingProxyType({
    "max_iris_shift_px": (14, 8),
    "max_brow_shift_px": (12, 6),
    "max_brow_tilt_deg": (18, 10),
})
DEFAULT_PACKS_DIR = Path(".ai-workspace/face/packs")
REFERENCE_PACKS_DIR = Path("examples/character-packs")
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


class _PackValidationError(FaceStyleError):
    """A sanitized diagnostic shared by the registry and the offline validator."""

    def __init__(self, code: str, message: str, filename: str | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.filename = filename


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
    pack_tint_enabled: bool = False
    show_fps: bool = False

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
        for field in ("show_blush", "show_mouth", "pack_tint_enabled", "show_fps"):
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
    try:
        path = (directory / filename).resolve(strict=True)
    except FileNotFoundError:
        raise _PackValidationError("missing_file", "Referenced file is missing", filename) from None
    if not path.is_relative_to(directory) or path == directory:
        raise _PackValidationError("unsafe_path", "File resolves outside pack", filename)
    info = path.stat()
    if not stat.S_ISREG(info.st_mode):
        raise _PackValidationError("invalid_file_type", "Expected a regular file", filename)
    if not 0 < info.st_size <= limit:
        raise _PackValidationError("file_size_invalid", "File is empty or exceeds size limit", filename)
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
        if "sprite" in value:
            override = _asset_map(value, {"sprite", "lite_sprite"})
        elif "layers" in value:
            if value.keys() - {"layers", "lite_sprite"}:
                raise FaceStyleError("invalid emotion override fields")
            layers = _layer_map(value["layers"])
            extra = _asset_map({key: val for key, val in value.items() if key != "layers"},
                               {"lite_sprite"})
            if layers.keys() & extra.keys():
                raise FaceStyleError("duplicate lite sprite override")
            override = MappingProxyType(dict(layers) | dict(extra))
        else:
            override = _layer_map(value)
        if not override:
            raise FaceStyleError("empty emotion override")
        overrides[emotion] = override
    return MappingProxyType(overrides)


@dataclass(frozen=True, slots=True)
class LayerBase:
    anchor: tuple[float, float]
    pivot: tuple[float, float]
    scale: float
    visible: bool
    z_index: int


@dataclass(frozen=True, slots=True)
class PackLayer:
    layer_id: str
    role: str
    base: LayerBase
    auto_pivot: bool


def _layer_error(code: str, message: str) -> _PackValidationError:
    return _PackValidationError(code, message, "pack.json")


def _layer_point(value: object) -> tuple[float, float]:
    if type(value) not in (list, tuple) or len(value) != 2 or any(
        type(coordinate) not in (int, float) or not 0 <= coordinate <= 1
        for coordinate in value
    ):
        raise _layer_error("invalid_layer_geometry", "Layer anchor and pivot must be points in [0, 1]")
    return float(value[0]), float(value[1])


def _layer_base_fields(data: object) -> dict[str, object]:
    if type(data) is not dict or data.keys() - LayerBase.__dataclass_fields__.keys():
        raise _layer_error("invalid_layer_geometry", "Invalid base layer fields")
    fields = dict(data)
    for key in fields.keys() & {"anchor", "pivot"}:
        fields[key] = _layer_point(fields[key])
    for key, (minimum, maximum), types in (
        ("scale", _LAYER_SCALE_RANGE, (int, float)), ("z_index", _LAYER_Z_RANGE, (int,)),
    ):
        if key in fields and (type(fields[key]) not in types or not minimum <= fields[key] <= maximum):
            raise _layer_error("invalid_layer_geometry", "Invalid layer scale or z-index")
    if "scale" in fields:
        fields["scale"] = float(fields["scale"])
    if "visible" in fields and type(fields["visible"]) is not bool:
        raise _layer_error("invalid_layer_geometry", "Invalid layer visibility")
    return fields


def _normalize_layers(data: object, roles: set[str]) -> tuple[PackLayer, ...]:
    if type(data) is not dict or data.keys() != {"version", "layers"}:
        raise _layer_error("invalid_layer_contract", "Expected layer contract version and layers")
    if data["version"] != LAYER_CONTRACT_VERSION or type(data["layers"]) is not list:
        raise _layer_error("invalid_layer_contract", "Unsupported layer contract version or layer list")
    if len(data["layers"]) > MAX_LAYER_SLOTS or len(roles) > MAX_LAYER_SLOTS:
        raise _layer_error("layer_budget_exceeded", "Layer slot limit exceeded")

    edits = {}
    ids = set()
    for entry in data["layers"]:
        if type(entry) is not dict or entry.keys() - {"layer_id", "role", "base"}:
            raise _layer_error("invalid_layer_contract", "Invalid layer fields")
        role, layer_id = entry.get("role"), entry.get("layer_id")
        if type(role) is not str or role not in _LAYER_RANK:
            raise _layer_error("invalid_layer_role", "Unknown layer role")
        if not _valid_pack_id(layer_id):
            raise _layer_error("invalid_layer_id", "Invalid layer ID")
        if layer_id in ids:
            raise _layer_error("duplicate_layer_id", "Duplicate layer ID")
        if role not in roles or role in edits:
            raise _layer_error("invalid_layer_role", "Layer role must be declared by an asset and edited once")
        edits[role] = entry
        ids.add(layer_id)

    result = []
    for role in sorted(roles, key=_LAYER_RANK.__getitem__):
        entry = edits.get(role, {})
        layer_id = entry.get("layer_id", role)
        if not entry and layer_id in ids:
            raise _layer_error("duplicate_layer_id", "Layer ID conflicts with a default layer ID")
        base = _layer_base_fields(entry.get("base", {}))
        pivot = base.get("pivot", _LAYER_PIVOTS.get(role, (0.5, 0.5)))
        defaults = LayerBase(pivot, pivot, 1.0, True, _LAYER_RANK[role])
        result.append(PackLayer(layer_id, role, replace(defaults, **base), "pivot" not in base))
    return tuple(sorted(result, key=lambda layer: (layer.base.z_index, _LAYER_RANK[layer.role])))


def _layer_profile_usage(pack: CharacterPack) -> dict[str, dict[str, int]]:
    visible = {layer.role for layer in pack.layer_contract if layer.base.visible}
    usage = {}
    for profile, budget in LAYER_BUDGETS.items():
        active = animated = 0
        if pack.render_mode == "flat":
            active = animated = int("sprite" in visible)
        else:
            for override in ({}, *pack.emotion_overrides.values()):
                roles = ((pack.layers.keys() | override.keys()) & visible) - set(budget.omitted)
                # A frame can temporarily retain the base artwork while override assets load.
                # Each eye uses one iris and lids use either the combined or split group.
                for combined, split in (
                    ("iris", {"iris_left", "iris_right"}),
                    ("eyelids", {"eyelid_upper", "eyelid_lower"}),
                ):
                    if split <= roles:
                        roles.discard(combined)
                    elif combined == "eyelids" and combined in roles:
                        roles -= split
                alternatives = roles & {"lite_sprite", "sprite"}
                roles -= alternatives | {"mouth", "speaking_mouth"}
                # Reserve one mouth slot, including the procedural WAV fallback.
                active = max(active, len(roles) + 1)
                if alternatives:
                    active = max(active, 2 + int("status_indicator" in roles))
                animated = max(animated, len((roles & _ANIMATED_ROLES) - set(budget.frozen)) + 1)
        if active > budget.max_active or animated > budget.max_animated:
            raise _layer_error("layer_budget_exceeded", "Layer composition exceeds a profile budget")
        usage[profile] = {"active_per_composition": active, "animated_per_composition": animated}
    return usage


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
                   "animate", "animatecolor", "animatetransform", "animatemotion", "set", "discard"}:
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
            # Strip CSS comments before inspecting static declarations/URLs.
            value = re.sub(r"/\*.*?\*/", "", value, flags=re.S)
            if "\\" in value or re.search(
                r"@\s*(?:import|(?:-[a-z]+-)?keyframes)\b|\b(?:image-set|cross-fade)\s*\(",
                value, re.I,
            ):
                raise FaceStyleError("external SVG reference")
            for match in re.finditer(r"url\s*\(\s*([^)]*)\)", value, re.I):
                if not match[1].strip().strip("\"'").startswith("#"):
                    raise FaceStyleError("external SVG reference")


def _validate_assets(
    directory: Path, filenames: frozenset[str], manifest_size: int, *, check_svg: bool = False,
) -> None:
    total = manifest_size
    for filename in sorted(filenames):
        target = _regular_file(directory, filename, MAX_SPRITE_BYTES)
        if _sprite_suffix(filename) != _sprite_suffix(target.name):
            raise _PackValidationError("invalid_file_type", "Sprite extension mismatch", filename)
        total += target.stat().st_size
        if total > MAX_PACK_BYTES:
            raise _PackValidationError("pack_size_exceeded", "Pack exceeds total size limit")
        if check_svg and _sprite_suffix(filename) == ".svg":
            try:
                _safe_svg(_read_limited(target, MAX_SPRITE_BYTES))
            except (ValueError, ElementTree.ParseError):
                raise _PackValidationError("unsafe_svg", "Invalid or unsafe SVG", filename) from None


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
    layer_contract: tuple[PackLayer, ...] = ()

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

        metadata = {
            "schema_version": self.schema_version, "render_mode": self.render_mode,
            "layer_contract": {
                "version": LAYER_CONTRACT_VERSION,
                "layers": [asdict(layer) for layer in self.layer_contract],
            },
        }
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


def _checkout_root() -> Path | None:
    # Source/editable installs share the project root with CLI configuration.
    # A wheel has no associated checkout: keep its local working-directory default.
    module = Path(__file__).resolve()
    root = module.parents[2]
    if module.parent.parent.name == "src" and (root / "pyproject.toml").is_file():
        return root
    return None


class CharacterPackRegistry:
    """Discover packs under a local root. Invalid packs are unavailable."""

    def __init__(self, packs_dir: Path | str | None = None) -> None:
        # Omission and an explicit relative override are deliberately distinct.
        # Anchor the chosen directory once, not on each HTTP request.
        if packs_dir is None:
            checkout = _checkout_root()
            local = (checkout or Path.cwd()) / DEFAULT_PACKS_DIR
        else:
            checkout = None
            local = Path(packs_dir).absolute()
        self.packs_dir = local
        self.state_dir = local.parent
        if checkout is not None:
            try:
                canonical_unredirected_path(local)
            except FileNotFoundError:
                self.packs_dir = checkout / REFERENCE_PACKS_DIR
            except (OSError, ValueError, RuntimeError):
                # An unsafe or unreadable local directory must reach validation.
                pass

    def _directory(self, pack_id: str) -> Path:
        root = canonical_unredirected_path(self.packs_dir)
        directory = root / pack_id
        info = directory.lstat()
        if is_link(info) or not stat.S_ISDIR(info.st_mode) or directory.resolve(strict=True) != directory:
            raise _PackValidationError("unsafe_path", "Pack directory is not a local directory")
        return directory

    def _load(self, pack_id: str, directory: Path, *, check_svg: bool = False) -> CharacterPack:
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
        layer_data = data.get("layer_contract", {"version": LAYER_CONTRACT_VERSION, "layers": []})
        if data["schema_version"] == "1.0":
            if data.keys() - {"schema_version", "name", "sprites", "speaking_sprites", "layer_contract"}:
                raise FaceStyleError("invalid pack manifest fields")
            sprites = _asset_map(data.get("sprites"), set(EMOTION_CATALOG))
            if "neutral" not in sprites:
                raise FaceStyleError("neutral sprite is required")
            speaking = _asset_map(data.get("speaking_sprites", {}), set(EMOTION_CATALOG))
            pack = CharacterPack(pack_id, name, sprites, speaking)
            roles = {"sprite"}
        else:
            if data.keys() - {"schema_version", "name", "layers", "emotion_overrides", "motion", "layer_contract"}:
                raise FaceStyleError("invalid pack manifest fields")
            pack = CharacterPack(
                pack_id, name, empty, empty, "2.0",
                _layer_map(data.get("layers"), require_base=True),
                _overrides(data.get("emotion_overrides", {})),
                _motion(data.get("motion", {})),
            )
            roles = set(pack.layers).union(*(override.keys() for override in pack.emotion_overrides.values()))
        pack = replace(pack, layer_contract=_normalize_layers(layer_data, roles))
        _layer_profile_usage(pack)
        _validate_assets(directory, pack.filenames, len(raw), check_svg=check_svg)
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
            entries = sorted(path.name for path in canonical_unredirected_path(self.packs_dir).iterdir())
        except (OSError, ValueError):
            return ()
        return tuple(pack for pack_id in entries if (pack := self.load(pack_id)) is not None)

    def validate(self, *, _loaded: list[CharacterPack] | None = None) -> dict[str, object]:
        """Inspect every candidate pack without writing files or revealing OS paths."""
        packs: list[dict[str, object]] = []
        issues: list[dict[str, object]] = []
        warnings: list[dict[str, object]] = []

        def issue(pack_id: str | None, code: str, message: str, **details: object) -> None:
            issues.append({"pack_id": pack_id, "code": code, "message": message, **details})

        try:
            entries = sorted(canonical_unredirected_path(self.packs_dir).iterdir())
        except FileNotFoundError:
            issue(None, "packs_directory_missing", "Packs directory does not exist")
            entries = []
        except (OSError, ValueError, RuntimeError):
            issue(None, "packs_directory_unreadable", "Cannot read packs directory")
            entries = []
        for entry in entries:
            pack_id = entry.name if _valid_pack_id(entry.name) else None
            try:
                # Ignore loose files, but do not silently ignore a linked directory.
                if not (entry.is_dir() or entry.is_symlink()):
                    continue
                if pack_id is None:
                    issue(None, "invalid_pack_id", "Directory name is not a valid pack ID")
                    continue
                directory = self._directory(pack_id)
                pack = self._load(pack_id, directory, check_svg=True)
            except _PackValidationError as error:
                details = {"file": error.filename} if error.filename is not None else {}
                issue(pack_id, error.code, str(error), **details)
                continue
            except FaceStyleError as error:
                # Manifest parsing raises fixed, input-independent messages only.
                issue(pack_id, "invalid_manifest", str(error), file="pack.json")
                continue
            except FileNotFoundError:
                issue(pack_id, "missing_file", "Referenced file or directory is missing")
                continue
            except (ValueError, RecursionError):
                issue(pack_id, "invalid_manifest", "Manifest is not valid UTF-8 JSON")
                continue
            except (OSError, RuntimeError):
                issue(pack_id, "pack_unreadable", "Pack file or directory is unreadable")
                continue
            if _loaded is not None:
                _loaded.append(pack)
            packs.append({
                "pack_id": pack.pack_id, "schema_version": pack.schema_version,
                "render_mode": pack.render_mode, "layer_count": len(pack.layers),
                "override_count": len(pack.emotion_overrides),
                "sprite_count": len(pack.sprites) + len(pack.speaking_sprites),
                "layer_contract_version": LAYER_CONTRACT_VERSION,
                "layer_slot_count": len(pack.layer_contract),
                "layer_usage": _layer_profile_usage(pack),
            })
            if pack.render_mode != "layered":
                continue

            def warn(code: str, message: str, **details: object) -> None:
                warnings.append({"pack_id": pack.pack_id, "code": code, "message": message, **details})

            if "lite_sprite" not in pack.layers:
                warn("missing_lite_sprite", "Lite uses simplified layers without a base lite sprite")
            for emotion, override in ((None, pack.layers), *pack.emotion_overrides.items()):
                details = {"emotion": emotion} if emotion is not None else {}
                if "sprite" in override:
                    warn("flat_emotion_override", "Flat sprite freezes independently moving eye layers",
                         **details)
                if emotion is None or {"mouth", "speaking_mouth"} & override.keys():
                    effective = dict(pack.layers) | dict(override)
                    if "mouth" not in effective and "speaking_mouth" in effective:
                        warn("missing_rest_mouth", "No resting mouth is declared (may be intentional)",
                             **details)
                    if effective.get("mouth") and effective["mouth"] == effective.get("speaking_mouth"):
                        warn("duplicate_mouth_asset", "Resting and speaking mouth use the same asset",
                             **details)
        return {"valid": not issues, "packs": packs, "issues": issues, "warnings": warnings,
                "layer_budgets": layer_render_policy()["profiles"]}

    def studio_snapshot(self) -> tuple[list[CharacterPack], dict[str, object]]:
        """One strict scan; expose only fixed codes and aggregate counts."""
        loaded: list[CharacterPack] = []
        report = self.validate(_loaded=loaded)
        codes = [issue["code"] for issue in report["issues"]]
        status = next((code for code in codes if code.startswith("packs_directory_")), "ready")
        invalid = sum(not code.startswith("packs_directory_") for code in codes)
        return loaded, {
            "directory_status": status,
            "valid_count": len(loaded),
            "invalid_count": invalid,
            "codes": sorted(set(codes)),
        }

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


MAX_PROFILE_BYTES = 128 * 1024
PACK_OVERRIDE_FIELDS = frozenset(FaceStyleConfig.__dataclass_fields__) - {
    "schema_version", "render_mode", "pack_id", "preset", "show_fps",
}


def neutral_pack_style(style: FaceStyleConfig, pack_id: str | None) -> FaceStyleConfig:
    return replace(
        FaceStyleConfig(), preset="custom", render_mode="pack" if pack_id else "eyes",
        pack_id=pack_id, glow=0, show_mouth=True, show_fps=style.show_fps,
    )


MAX_NAMED_PROFILES = 20
PROCEDURAL_PROFILE_KEY = "__procedural__"
NAMED_OVERRIDE_FIELDS = PACK_OVERRIDE_FIELDS | {"preset"}


def _profile_name(name: object) -> str:
    if (type(name) is not str or not 1 <= len(name) <= 40 or name != name.strip()
            or not all(char.isalnum() or char in " _-" for char in name)):
        raise FaceStyleError("invalid profile name")
    return name


def _layer_overrides(data: object, *, allow_reset: bool = False) -> dict:
    if type(data) is not dict or len(data) > MAX_LAYER_SLOTS:
        raise FaceStyleError("invalid layer overrides")
    result = {}
    for layer_id, values in data.items():
        if not _valid_pack_id(layer_id):
            raise FaceStyleError("invalid layer ID")
        if values is None and allow_reset:
            result[layer_id] = None
        else:
            fields = _layer_base_fields(values)
            if not fields:
                raise FaceStyleError("empty layer override")
            result[layer_id] = fields
    return result


def _profile_values(values: object, fields: frozenset[str], *, allow_layers: bool) -> dict:
    allowed = fields | {"layer_overrides"} if allow_layers else fields
    if type(values) is not dict or values.keys() - allowed:
        raise FaceStyleError("invalid profile fields")
    style = {key: values[key] for key in values if key != "layer_overrides"}
    normalized = FaceStyleConfig.from_dict(style).to_dict()
    result = {key: normalized[key] for key in style}
    if "layer_overrides" in values:
        result["layer_overrides"] = _layer_overrides(values["layer_overrides"])
    return result


def _check_layer_ids(pack: CharacterPack, overrides: dict) -> None:
    ids = {layer.layer_id for layer in pack.layer_contract} if pack.render_mode == "layered" else set()
    if overrides.keys() - ids:
        raise FaceStyleError("layer ID is not part of the v2 pack")


class AvatarStudioState:
    """Bounded, portable style state; no paths or arbitrary metadata in the schema."""

    def __init__(self, style: FaceStyleConfig, overrides: dict | None = None,
                 named_profiles: dict | None = None) -> None:
        self.style = style
        self.overrides = overrides or {}
        self.named_profiles = named_profiles or {}

    def to_dict(self) -> dict[str, object]:
        return {
            "schema_version": "1.0", "active_style": self.style.to_dict(),
            "pack_overrides": self.overrides, "named_profiles": self.named_profiles,
        }

    @classmethod
    def parse(cls, body: bytes) -> AvatarStudioState:
        if not 0 < len(body) <= MAX_PROFILE_BYTES:
            raise FaceStyleError("invalid profile size")
        data = json.loads(body.decode("utf-8"), object_pairs_hook=_unique_pack_fields)
        if (type(data) is not dict or set(data) - {"named_profiles"} != {
            "schema_version", "active_style", "pack_overrides"
        } or data["schema_version"] != "1.0"):
            raise FaceStyleError("invalid profile schema")
        active = data["active_style"]
        if type(active) is not dict or set(active) != set(FaceStyleConfig.__dataclass_fields__):
            raise FaceStyleError("invalid active style")
        style = FaceStyleConfig.from_dict(active)
        raw = data["pack_overrides"]
        if type(raw) is not dict:
            raise FaceStyleError("invalid pack overrides")
        overrides = {}
        for pack_id, values in raw.items():
            if not _valid_pack_id(pack_id):
                raise FaceStyleError("invalid pack overrides")
            overrides[pack_id] = _profile_values(values, PACK_OVERRIDE_FIELDS, allow_layers=True)
        named = data.get("named_profiles", {})
        if type(named) is not dict:
            raise FaceStyleError("invalid named profiles")
        validated = {}
        for pack_id, profiles in named.items():
            if ((pack_id != PROCEDURAL_PROFILE_KEY and not _valid_pack_id(pack_id))
                    or type(profiles) is not dict or len(profiles) > MAX_NAMED_PROFILES):
                raise FaceStyleError("invalid named profiles")
            validated[pack_id] = {}
            for name, values in profiles.items():
                _profile_name(name)
                validated[pack_id][name] = _profile_values(
                    values, NAMED_OVERRIDE_FIELDS, allow_layers=pack_id != PROCEDURAL_PROFILE_KEY,
                )
        return cls(style, overrides, validated)

    @property
    def active_profile_key(self) -> str:
        return self.style.pack_id if self.style.render_mode == "pack" and self.style.pack_id else PROCEDURAL_PROFILE_KEY

    def layer_overrides(self, pack: CharacterPack | None) -> dict:
        if pack is None or pack.render_mode != "layered":
            return {}
        saved = self.overrides.get(pack.pack_id, {}).get("layer_overrides", {})
        return {layer_id: saved[layer_id] for layer_id in sorted(saved.keys() & {
            layer.layer_id for layer in pack.layer_contract
        })}

    def set_layers(self, pack: CharacterPack, values: object, *, patch: bool = False) -> None:
        incoming = _layer_overrides(values, allow_reset=patch)
        _check_layer_ids(pack, incoming)
        overrides = self.layer_overrides(pack) if patch else {}
        for layer_id, fields in incoming.items():
            if fields is None:
                overrides.pop(layer_id, None)
            else:
                overrides[layer_id] = overrides.get(layer_id, {}) | fields
        self._store_layers(pack.pack_id, overrides)

    def _store_layers(self, pack_id: str, overrides: dict) -> None:
        values = dict(self.overrides.get(pack_id, {}))
        if overrides:
            values["layer_overrides"] = overrides
        else:
            values.pop("layer_overrides", None)
        self.overrides[pack_id] = values

    def named_action(self, action: str, name: object, pack_id: object,
                     pack: CharacterPack | None = None) -> None:
        name = _profile_name(name)
        key = self.active_profile_key
        if pack_id != key:
            raise FaceStyleError("active pack changed")
        profiles = self.named_profiles.setdefault(key, {})
        if action == "save":
            if name not in profiles and len(profiles) >= MAX_NAMED_PROFILES:
                raise FaceStyleError("too many profiles")
            values = self.style.to_dict()
            profiles[name] = {field: values[field] for field in sorted(NAMED_OVERRIDE_FIELDS)}
            layers = self.layer_overrides(pack)
            if layers:
                profiles[name]["layer_overrides"] = layers
        elif name not in profiles:
            raise FaceStyleError("unknown profile")
        elif action == "apply":
            baseline = neutral_pack_style(self.style, self.style.pack_id) if key != PROCEDURAL_PROFILE_KEY else replace(
                FaceStyleConfig(), show_fps=self.style.show_fps)
            values = dict(profiles[name])
            layers = values.pop("layer_overrides", {})
            if pack is not None:
                self.set_layers(pack, layers)
            self.style = replace(baseline, **values)
            self.remember()
        elif action == "delete":
            del profiles[name]
            if not profiles:
                del self.named_profiles[key]
        else:
            raise FaceStyleError("invalid profile action")

    def referenced_packs(self) -> set[str]:
        referenced = set(self.overrides) | (set(self.named_profiles) - {PROCEDURAL_PROFILE_KEY})
        if self.style.pack_id is not None:
            referenced.add(self.style.pack_id)
        return referenced

    def preview(self, packs: CharacterPackRegistry) -> dict[str, object]:
        referenced = self.referenced_packs()
        missing = self.reconcile(packs, validate_layers=True)
        summary = {
            "render_mode": self.style.render_mode,
            "pack_id": self.style.pack_id if self.style.render_mode == "pack" else None,
            "pack_overrides": len(self.overrides),
            "named_profiles": sum(map(len, self.named_profiles.values())),
            "layer_overrides": sum(len(values.get("layer_overrides", {})) for values in self.overrides.values()),
            "named_layer_overrides": sum(len(values.get("layer_overrides", {}))
                                         for profiles in self.named_profiles.values() for values in profiles.values()),
            "present_packs": sorted(referenced - set(missing)),
            "missing_packs": missing,
            "warnings": missing,
        }
        self.remember()
        self.serialized()
        return summary

    def serialized(self) -> bytes:
        body = json.dumps(self.to_dict(), ensure_ascii=True, sort_keys=True).encode("ascii")
        self.parse(body)
        return body

    def reconcile(self, packs: CharacterPackRegistry, *, validate_layers: bool = False) -> list[str]:
        referenced = self.referenced_packs()
        installed, _ = packs.studio_snapshot() if referenced else ([], {})
        missing = referenced - {pack.pack_id for pack in installed}
        if validate_layers:
            for pack in installed:
                for values in (self.overrides.get(pack.pack_id, {}), *self.named_profiles.get(pack.pack_id, {}).values()):
                    _check_layer_ids(pack, values.get("layer_overrides", {}))
        if self.style.pack_id in missing:
            self.style = replace(self.style, render_mode="eyes", pack_id=None)
        elif self.style.render_mode == "pack" and self.style.pack_id is None:
            self.style = replace(self.style, render_mode="eyes")
        return sorted(missing)

    def remember(self) -> None:
        if self.style.render_mode == "pack" and self.style.pack_id:
            values = self.style.to_dict()
            overrides = {
                key: values[key] for key in sorted(PACK_OVERRIDE_FIELDS)
            }
            layers = self.overrides.get(self.style.pack_id, {}).get("layer_overrides")
            if layers:
                overrides["layer_overrides"] = layers
            self.overrides[self.style.pack_id] = overrides


class AvatarStudioStore:
    """An explicitly anchored, atomic local state file; unsafe paths fail closed."""

    def __init__(self, packs: CharacterPackRegistry, state_dir: Path | str | None = None) -> None:
        self.directory = Path(state_dir if state_dir is not None else packs.state_dir).absolute()
        self.path = self.directory / "avatar-studio-state.json"

    def _check_path(self) -> Path:
        try:
            path = canonical_unredirected_path(self.path, allow_missing=True)
        except UnsafePathError:
            raise FaceStyleError("unsafe avatar state location") from None
        if path.exists() and not path.is_file():
            raise FaceStyleError("unsafe avatar state file")
        return path

    def load(self, fallback: FaceStyleConfig) -> AvatarStudioState:
        try:
            return AvatarStudioState.parse(_read_limited(self._check_path(), MAX_PROFILE_BYTES))
        except (OSError, ValueError, RuntimeError, RecursionError):
            return AvatarStudioState(fallback)

    def save(self, state: AvatarStudioState) -> None:
        body = state.serialized()
        path = self._check_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        if self._check_path() != path:
            raise FaceStyleError("unsafe avatar state location")
        temporary = None
        try:
            with NamedTemporaryFile(dir=path.parent, prefix=".avatar-studio-", delete=False) as stream:
                temporary = Path(stream.name)
                stream.write(body)
                stream.flush()
                os.fsync(stream.fileno())
            if self._check_path() != path:
                raise FaceStyleError("unsafe avatar state location")
            os.replace(temporary, path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
