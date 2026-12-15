from dataclasses import FrozenInstanceError, replace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from ai_workspace import (
    EYE_SHAPES,
    EYEWEAR_STYLES,
    FACE_STYLE_PRESETS,
    HEADWEAR_STYLES,
    RENDER_MODES,
    CharacterPackRegistry,
    FaceStyleConfig,
    FaceStyleError,
)
from ai_workspace.face_style import MAX_PACK_MANIFEST_BYTES, MAX_SPRITE_BYTES


class FaceStyleTests(unittest.TestCase):
    def test_catalogs_and_presets_are_immutable_and_round_trip(self) -> None:
        self.assertEqual(
            ("rounded_rect", "circle", "pill", "visor", "pixel", "anime_shonen",
             "comic_eyes", "manga_hero", "chibi_meme"),
            EYE_SHAPES,
        )
        self.assertEqual(("eyes", "pack"), RENDER_MODES)
        self.assertEqual(
            ("cyber_cyan", "minimal_white", "amber_retro", "emerald_hud",
             "violet_neon", "shonen_aura", "shonen_spark", "lofi_dev", "chibi_fun", "comic_clean"),
            tuple(FACE_STYLE_PRESETS),
        )
        self.assertEqual(FaceStyleConfig(), FACE_STYLE_PRESETS["cyber_cyan"])
        for config in FACE_STYLE_PRESETS.values():
            with self.subTest(preset=config.preset):
                self.assertEqual(config, FaceStyleConfig.from_dict(config.to_dict()))
        self.assertEqual("anime_shonen", FACE_STYLE_PRESETS["shonen_aura"].shape)
        self.assertGreaterEqual(FACE_STYLE_PRESETS["shonen_aura"].glow, .8)
        with self.assertRaises(TypeError):
            FACE_STYLE_PRESETS["custom"] = FaceStyleConfig()
        with self.assertRaises(FrozenInstanceError):
            FACE_STYLE_PRESETS["cyber_cyan"].glow = 0.0

    def test_accessory_catalogs_and_legacy_style_defaults(self) -> None:
        self.assertEqual(
            ("none", "glasses_round", "glasses_rect", "sunglasses", "monocle"), EYEWEAR_STYLES
        )
        self.assertEqual(("none", "headphones", "cap", "bow", "cat_ears", "crown"), HEADWEAR_STYLES)
        defaults = {
            "eyewear": "none", "headwear": "none", "accessory_color": "#F8FAFC",
            "show_blush": False, "show_mouth": False,
        }
        for name in ("cyber_cyan", "minimal_white", "amber_retro",
                     "emerald_hud", "violet_neon", "shonen_aura"):
            with self.subTest(preset=name):
                existing = FACE_STYLE_PRESETS[name]
                legacy = {key: value for key, value in existing.to_dict().items()
                          if key not in defaults}
                self.assertEqual(existing.to_dict(), legacy | defaults)
                self.assertEqual(existing, FaceStyleConfig.from_dict(legacy))
        for eyewear in EYEWEAR_STYLES:
            self.assertEqual(eyewear, FaceStyleConfig(eyewear=eyewear).eyewear)
        for headwear in HEADWEAR_STYLES:
            self.assertEqual(headwear, FaceStyleConfig(headwear=headwear).headwear)
        self.assertEqual("#beE012", FaceStyleConfig(accessory_color="#beE012").accessory_color)

    def test_combined_presets_configure_eyes_and_accessories(self) -> None:
        for name, expected in {
            "shonen_spark": ("manga_hero", "none", "none", False, True),
            "lofi_dev": ("comic_eyes", "glasses_round", "headphones", False, False),
            "chibi_fun": ("chibi_meme", "none", "cat_ears", True, True),
            "comic_clean": ("comic_eyes", "none", "none", False, False),
        }.items():
            with self.subTest(preset=name):
                style = FACE_STYLE_PRESETS[name]
                self.assertEqual(expected, (
                    style.shape, style.eyewear, style.headwear, style.show_blush, style.show_mouth,
                ))

    def test_custom_style_accepts_hex_slug_and_numeric_boundaries(self) -> None:
        for shape in EYE_SHAPES:
            with self.subTest(shape=shape):
                config = FaceStyleConfig.from_dict({
                    "preset": "custom", "shape": shape, "render_mode": "pack",
                    "pack_id": "robot_01-a", "left_color": "#beE012", "right_color": "#beE012",
                    "alert_color": "#ffa038", "background_color": "#000000",
                    "glow": 0, "eye_scale": 1.4, "eye_spacing": .7, "corner_radius": 1,
                })
                self.assertEqual(shape, config.shape)
                self.assertEqual(config.left_color, config.right_color)
                self.assertIs(type(config.glow), float)
                self.assertIs(type(config.corner_radius), float)

    def test_rejects_invalid_fields_without_echoing_input(self) -> None:
        invalid = {
            "shape": ["private-value", []],
            "preset": ["private-value"],
            "schema_version": ["2.0"],
            "render_mode": ["private-value"],
            "pack_id": ["../private-value", "x" * 49, "Upper", "a/b", "a\\b"],
            "left_color": ["private-value", "#AFF", "#01234567", "#00GG00", "#000000\n", None],
            "right_color": [""],
            "alert_color": ["123456"],
            "background_color": ["# xyz12"],
            "accessory_color": ["private-value", "#FFF", "#FF0011AA", "#FF0011\n", "#ZZ0011", 0],
            "eyewear": ["private-value", [], False],
            "headwear": ["private-value", {}, 1],
            "show_blush": [0, 1, "false", None],
            "show_mouth": [0, 1, "true", None],
            "glow": [-.1, 1.1, True, float("nan"), float("inf"), 10**400, "0.5"],
            "eye_scale": [.59, 1.41, False],
            "eye_spacing": [.69, 1.41, float("-inf")],
            "corner_radius": [-.01, 1.01],
        }
        for field, values in invalid.items():
            for value in values:
                with self.subTest(field=field, value=value):
                    with self.assertRaises(FaceStyleError) as error:
                        FaceStyleConfig.from_dict({field: value})
                    self.assertNotIn("private-value", str(error.exception))
        for data in ({"private-field": "private-value"}, [], None):
            with self.assertRaisesRegex(FaceStyleError, "^invalid style fields$"):
                FaceStyleConfig.from_dict(data)


class CharacterPackTests(unittest.TestCase):
    def setUp(self) -> None:
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.pack_dir = self.root / "packs" / "robot_01"
        self.pack_dir.mkdir(parents=True)
        self.registry = CharacterPackRegistry(self.pack_dir.parent)
        (self.pack_dir / "rest.png").write_bytes(b"\x89PNG\r\n\x1a\n")
        (self.pack_dir / "faces").mkdir()
        (self.pack_dir / "faces" / "open mouth.svg").write_text("<svg/>", encoding="utf-8")
        self.data = {
            "schema_version": "1.0", "name": "Robot <01>\n",
            "sprites": {"neutral": "rest.png", "happy": "rest.png"},
            "speaking_sprites": {"neutral": "faces/open mouth.svg", "excited": "faces/open mouth.svg"},
        }
        self.write_manifest()

    def write_manifest(self) -> None:
        (self.pack_dir / "pack.json").write_text(json.dumps(self.data), encoding="utf-8")

    def test_detects_pack_and_resolves_resting_and_speaking_sprites(self) -> None:
        pack, = self.registry.list_packs()
        self.assertEqual({
            "pack_id": "robot_01", "name": "Robot 01",
            "emotions_available": ["neutral", "happy"], "has_speaking_variants": True,
        }, pack.to_dict())
        self.assertEqual("rest.png", pack.resolve_sprite("sad"))
        self.assertEqual("rest.png", pack.resolve_sprite("happy", speaking=True))
        for emotion in ("neutral", "excited", "sad"):
            self.assertEqual("faces/open mouth.svg", pack.resolve_sprite(emotion, speaking=True))
        self.assertEqual(("image/svg+xml", b"<svg/>"),
                         self.registry.read_sprite("robot_01", "faces/open mouth.svg"))
        self.assertEqual("image/png", self.registry.read_sprite("robot_01", "rest.png")[0])
        (self.pack_dir / "unlisted.png").write_bytes(b"data")
        self.assertIsNone(self.registry.read_sprite("robot_01", "unlisted.png"))

    def test_rejects_traversal_absolute_paths_urls_and_other_extensions(self) -> None:
        for filename in (
            "../outside.png", "faces/../rest.png", "/rest.png", r"C:\rest.png",
            "C:/rest.png", r"..\rest.png", "//host/rest.png", "https://example.invalid/rest.png",
            "rest.png:other", "rest.js", "rest.html",
        ):
            with self.subTest(filename=filename):
                self.data["speaking_sprites"] = {"neutral": filename}
                self.write_manifest()
                self.assertIsNone(self.registry.load("robot_01"))
                self.assertIsNone(self.registry.read_sprite("robot_01", "rest.png"))

    def test_rejects_resolved_paths_outside_pack_even_if_names_are_valid(self) -> None:
        outside = self.root / "outside"
        outside.mkdir()
        resolve = Path.resolve
        for source, destination in (
            (self.pack_dir, outside),
            (self.pack_dir / "pack.json", outside / "pack.json"),
            (self.pack_dir / "rest.png", outside / "rest.png"),
        ):
            def resolve_alias(path, *args, **kwargs):
                return destination if path == source else resolve(path, *args, **kwargs)

            with self.subTest(source=source.name), patch.object(Path, "resolve", resolve_alias):
                self.assertIsNone(self.registry.load("robot_01"))
                self.assertIsNone(self.registry.read_sprite("robot_01", "rest.png"))

    def test_rejects_outward_symlinks_for_sprite_manifest_and_pack_directory(self) -> None:
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "external.png").write_bytes(b"data")
        manifest = self.pack_dir / "pack.json"
        (outside / "pack.json").write_bytes(manifest.read_bytes())
        try:
            (self.pack_dir / "link.png").symlink_to(outside / "external.png")
        except (OSError, NotImplementedError) as error:
            self.skipTest(f"symlinks unavailable: {type(error).__name__}")
        self.data["sprites"]["neutral"] = "link.png"
        self.write_manifest()
        self.assertIsNone(self.registry.load("robot_01"))
        manifest.unlink()
        manifest.symlink_to(outside / "pack.json")
        self.assertIsNone(self.registry.load("robot_01"))
        (outside / "rest.png").write_bytes(b"data")
        (outside / "faces").mkdir()
        (outside / "faces" / "open mouth.svg").write_bytes(b"<svg/>")
        (self.pack_dir.parent / "alias").symlink_to(outside, target_is_directory=True)
        self.assertIsNone(self.registry.load("alias"))

    def test_enforces_size_limits_and_rejects_invalid_manifest(self) -> None:
        sprite = self.pack_dir / "rest.png"
        sprite.write_bytes(b"x" * MAX_SPRITE_BYTES)
        self.assertIsNotNone(self.registry.load("robot_01"))
        sprite.write_bytes(b"x" * (MAX_SPRITE_BYTES + 1))
        self.assertIsNone(self.registry.load("robot_01"))
        sprite.write_bytes(b"x")
        manifest = self.pack_dir / "pack.json"
        valid = json.dumps(self.data).encode()
        padded = valid.ljust(MAX_PACK_MANIFEST_BYTES, b" ")
        manifest.write_bytes(padded)
        self.assertIsNotNone(self.registry.load("robot_01"))
        manifest.write_bytes(padded + b" ")
        self.assertIsNone(self.registry.load("robot_01"))
        for changes in (
            {"sprites": {}}, {"speaking_sprites": {"unknown": "rest.png"}},
            {"speaking_sprites": None}, {"schema_version": "2.0"},
            {"name": "a" * 49}, {"extra": True},
        ):
            with self.subTest(changes=changes):
                manifest.write_text(json.dumps(self.data | changes), encoding="utf-8")
                self.assertIsNone(self.registry.load("robot_01"))
        manifest.write_bytes(valid.replace(b'"schema_version":', b'"name": "first", "schema_version":'))
        self.assertIsNone(self.registry.load("robot_01"))

    def test_selecting_an_unavailable_pack_degrades_to_eyes(self) -> None:
        style = replace(FACE_STYLE_PRESETS["shonen_aura"], render_mode="pack", pack_id="robot_01")
        self.assertIs(style, self.registry.effective_style(style))
        for pack_id in ("missing", None):
            requested = replace(style, pack_id=pack_id)
            self.assertEqual(
                replace(style, render_mode="eyes", pack_id=None),
                self.registry.effective_style(requested),
            )
        self.assertIsNone(self.registry.load("../robot_01"))
