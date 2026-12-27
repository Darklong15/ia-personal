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
from ai_workspace.face_style import (
    LAYER_BUDGETS, LAYER_CONTRACT_VERSION, MAX_LAYER_SLOTS,
    MAX_PACK_BYTES, MAX_PACK_MANIFEST_BYTES, MAX_SPRITE_BYTES, PERFORMANCE_PROFILES,
)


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

    def test_pack_tint_legacy_default_and_strict_boolean(self):
        self.assertFalse(FaceStyleConfig.from_dict({"shape": "circle"}).pack_tint_enabled)
        self.assertTrue(FaceStyleConfig.from_dict({"pack_tint_enabled": True}).pack_tint_enabled)
        for value in (0, 1, "true", None, []):
            with self.subTest(value=value), self.assertRaises(FaceStyleError):
                FaceStyleConfig.from_dict({"pack_tint_enabled": value})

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

    def test_performance_profile_is_closed_and_defaults_for_legacy(self) -> None:
        self.assertEqual(("desktop", "embedded", "lite"), PERFORMANCE_PROFILES)
        self.assertEqual("desktop", FaceStyleConfig.from_dict({"shape": "circle"}).performance_profile)
        for profile in PERFORMANCE_PROFILES:
            style = FaceStyleConfig(performance_profile=profile)
            self.assertEqual(style, FaceStyleConfig.from_dict(style.to_dict()))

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
            "performance_profile": ["private-value", "Desktop", None, True, []],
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
        self.root = Path(folder.name).resolve(strict=True)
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
        metadata = pack.to_dict()
        self.assertEqual({
            "pack_id": "robot_01", "name": "Robot 01",
            "emotions_available": ["neutral", "happy"], "has_speaking_variants": True,
        }, {key: metadata[key] for key in (
            "pack_id", "name", "emotions_available", "has_speaking_variants",
        )})
        self.assertEqual("1.0", metadata["schema_version"])
        self.assertEqual("flat", metadata["render_mode"])
        self.assertEqual("/api/packs/robot_01/sprites/rest.png", metadata["sprites"]["neutral"])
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

    def install_layered(self):
        self.data = {
            "schema_version": "2.0", "name": "Layered",
            "layers": {"base": "rest.png", "iris_left": "rest.png",
                       "iris_right": "faces/open mouth.svg", "brows": "rest.png",
                       "speaking_mouth": "faces/open mouth.svg"},
            "emotion_overrides": {
                "happy": {"sprite": "faces/open mouth.svg"},
                "wink": {"layers": {"eyelids": "rest.png"}},
                "sad": {"brows": "rest.png"},
            },
            "motion": {"max_iris_shift_px": 14, "max_brow_shift_px": 0, "max_brow_tilt_deg": 18},
        }
        self.write_manifest()

    def test_layered_pack_metadata_assets_and_defaults(self):
        self.install_layered()
        pack = self.registry.load("robot_01")
        self.assertIsNotNone(pack)
        self.assertEqual("2.0", pack.schema_version)
        self.assertEqual("layered", pack.render_mode)
        self.assertEqual(14.0, pack.motion["max_iris_shift_px"])
        self.assertEqual(("rest.png", "faces/open mouth.svg"),
                         (pack.layers["base"], pack.emotion_overrides["happy"]["sprite"]))
        metadata = pack.to_dict()
        self.assertEqual(["happy", "sad", "wink"], metadata["emotions_available"])
        self.assertTrue(metadata["has_speaking_variants"])
        self.assertEqual("/api/packs/robot_01/sprites/faces/open%20mouth.svg",
                         metadata["emotion_overrides"]["happy"]["sprite"])
        self.assertEqual("/api/packs/robot_01/sprites/rest.png",
                         metadata["emotion_overrides"]["wink"]["eyelids"])
        self.assertNotIn("neutral", metadata["emotion_overrides"])
        with self.assertRaises(TypeError):
            pack.layers["iris"] = "rest.png"
        self.data = {"schema_version": "2.0", "name": "Minimal", "layers": {"sclera": "rest.png"}}
        self.write_manifest()
        self.assertEqual(8.0, self.registry.load("robot_01").motion["max_iris_shift_px"])

    def test_layer_contract_normalizes_legacy_packs_and_preserves_ids(self):
        manifest = (self.pack_dir / "pack.json").read_bytes()
        flat = self.registry.load("robot_01").manifest_payload()["layer_contract"]
        self.assertEqual(LAYER_CONTRACT_VERSION, flat["version"])
        self.assertEqual(["sprite"], [layer["layer_id"] for layer in flat["layers"]])
        self.assertEqual((0.5, 0.5), flat["layers"][0]["base"]["anchor"])
        self.assertEqual(manifest, (self.pack_dir / "pack.json").read_bytes())

        self.install_layered()
        self.data["layer_contract"] = {"version": "1.0", "layers": [
            {"layer_id": "right-eye", "role": "iris_right",
             "base": {"anchor": [0, 1], "pivot": [0.25, 0.75], "scale": 2,
                      "visible": False, "z_index": -14}},
            {"layer_id": "face", "role": "base", "base": {"z_index": -14}},
        ]}
        self.data["layers"]["iris_right"] = "rest.png"
        self.data["emotion_overrides"]["sad"] = {"iris_right": "faces/open mouth.svg"}
        self.write_manifest()
        metadata = self.registry.load("robot_01").manifest_payload()
        layers = metadata["layer_contract"]["layers"]
        self.assertEqual(["face", "right-eye"], [layer["layer_id"] for layer in layers[:2]])
        self.assertEqual({
            "anchor": (0.0, 1.0), "pivot": (0.25, 0.75), "scale": 2.0,
            "visible": False, "z_index": -14,
        }, layers[1]["base"])
        self.assertFalse(layers[1]["auto_pivot"])
        by_role = {layer["role"]: layer for layer in layers}
        self.assertEqual("sprite", by_role["sprite"]["layer_id"])
        self.assertTrue(by_role["brows"]["auto_pivot"])
        self.assertEqual((0.5, 0.325), by_role["brows"]["base"]["pivot"])
        self.data["layers"]["iris_right"] = "faces/open mouth.svg"
        self.write_manifest()
        self.assertEqual(layers, self.registry.load("robot_01").manifest_payload()["layer_contract"]["layers"])

    def test_layer_contract_rejects_invalid_fields_and_budget_overflow(self):
        self.install_layered()
        base = {"layer_id": "a", "role": "base"}
        for version, entries, code in (
            ("2.0", [], "invalid_layer_contract"),
            ("1.0", [base, dict(base, role="brows")], "duplicate_layer_id"),
            ("1.0", [dict(base, layer_id="brows")], "duplicate_layer_id"),
            ("1.0", [dict(base, layer_id="../private")], "invalid_layer_id"),
            ("1.0", [dict(base, role="background")], "invalid_layer_role"),
            ("1.0", [dict(base, role="status_indicator")], "invalid_layer_role"),
            ("1.0", [base, dict(base, layer_id="b")], "invalid_layer_role"),
            ("1.0", [dict(base, base={"anchor": [-0.01, 1]})], "invalid_layer_geometry"),
            ("1.0", [dict(base, base={"pivot": [1.01, 0]})], "invalid_layer_geometry"),
            ("1.0", [dict(base, base={"pivot": [True, 0]})], "invalid_layer_geometry"),
            ("1.0", [dict(base, base={"scale": float("nan")})], "invalid_layer_geometry"),
            ("1.0", [dict(base, base={"scale": 4.01})], "invalid_layer_geometry"),
            ("1.0", [dict(base, base={"z_index": -101})], "invalid_layer_geometry"),
            ("1.0", [dict(base, base={"visible": 1})], "invalid_layer_geometry"),
            ("1.0", [dict(base, base={"dx": 1})], "invalid_layer_geometry"),
            ("1.0", [base] * (MAX_LAYER_SLOTS + 1), "layer_budget_exceeded"),
        ):
            with self.subTest(version=version, entries=entries):
                self.data["layer_contract"] = {"version": version, "layers": entries}
                self.write_manifest()
                report = self.registry.validate()
                self.assertFalse(report["valid"])
                self.assertEqual((code, "pack.json"),
                                 (report["issues"][0]["code"], report["issues"][0]["file"]))
                self.assertIsNone(self.registry.load("robot_01"))
                self.assertIsNone(self.registry.read_sprite("robot_01", "rest.png"))

    def test_profile_budgets_cover_overrides_alternatives_and_legacy_assets(self):
        self.install_layered()
        roles = ("base", "sclera", "iris_left", "iris_right", "highlights", "eyelid_upper",
                 "eyelid_lower", "brows", "effects", "mouth", "speaking_mouth", "status_indicator",
                 "lite_sprite")
        self.data["layers"] = dict.fromkeys(roles, "rest.png")
        self.data["emotion_overrides"] = {
            "happy": {"sprite": "rest.png"},
            "wink": {"iris": "rest.png", "eyelids": "rest.png"},
        }
        self.write_manifest()
        report = self.registry.validate()
        self.assertTrue(report["valid"])
        self.assertEqual(MAX_LAYER_SLOTS, report["packs"][0]["layer_slot_count"])
        for profile, (fps, active, animated, compositions) in {
            "desktop": (60, 11, 9, 2), "embedded": (30, 10, 8, 2), "lite": (15, 9, 7, 1),
        }.items():
            metrics = report["packs"][0]["layer_usage"][profile]
            self.assertEqual({"active_per_composition": active, "animated_per_composition": animated},
                             metrics)
            budget = report["layer_budgets"][profile]
            self.assertEqual((fps, active, animated, compositions),
                             tuple(budget[key] for key in ("fps", "max_active", "max_animated", "max_compositions")))
        for limit in ("max_active", "max_animated"):
            budget = dict(LAYER_BUDGETS)
            budget["embedded"] = replace(budget["embedded"], **{limit: 1})
            with self.subTest(limit=limit), patch("ai_workspace.face_style.LAYER_BUDGETS", budget):
                self.assertEqual("layer_budget_exceeded", self.registry.validate()["issues"][0]["code"])

    def test_refined_layers_and_lite_override_formats(self):
        self.install_layered()
        self.data["layers"].update(mouth="rest.png", status_indicator="rest.png",
                                   lite_sprite="rest.png")
        self.data["emotion_overrides"].update({
            "happy": {"layers": {"mouth": "rest.png"}, "lite_sprite": "faces/open mouth.svg"},
            "alert": {"layers": {"status_indicator": "faces/open mouth.svg"}},
            "surprised": {"sprite": "rest.png", "lite_sprite": "faces/open mouth.svg"},
            "curious": {"lite_sprite": "faces/open mouth.svg"},
        })
        self.write_manifest()
        pack = self.registry.load("robot_01")
        self.assertIsNotNone(pack)
        self.assertEqual("rest.png", pack.layers["mouth"])
        self.assertEqual("rest.png", pack.layers["status_indicator"])
        self.assertEqual("rest.png", pack.emotion_overrides["happy"]["mouth"])
        url = "/api/packs/robot_01/sprites/faces/open%20mouth.svg"
        overrides = pack.manifest_payload()["emotion_overrides"]
        for emotion in ("happy", "surprised", "curious"):
            self.assertEqual(url, overrides[emotion]["lite_sprite"])
        self.assertEqual(url, overrides["alert"]["status_indicator"])
        self.assertEqual("rest.png", pack.emotion_overrides["wink"]["eyelids"])
        for override in (
            {"layers": {"lite_sprite": "rest.png"}, "lite_sprite": "rest.png"},
            {"sprite": "rest.png", "mouth": "rest.png"},
            {"layers": {"mouth": "rest.png"}, "status_indicator": "rest.png"},
            {"lite_sprite": "../rest.png"},
            {"lite_sprite": "missing.svg"},
        ):
            with self.subTest(override=override):
                self.data["emotion_overrides"]["happy"] = override
                self.write_manifest()
                self.assertIsNone(self.registry.load("robot_01"))

    def test_pack_validation_diagnostics_and_creator_warnings(self):
        self.install_layered()
        self.data["layers"]["speaking_mouth"] = "rest.png"
        self.data["emotion_overrides"]["sad"] = {"mouth": "rest.png"}
        self.write_manifest()
        report = self.registry.validate()
        self.assertTrue(report["valid"])
        self.assertEqual(1, len(report["packs"]))
        self.assertEqual(len(self.data["layers"]), report["packs"][0]["layer_count"])
        self.assertEqual(len(self.data["emotion_overrides"]), report["packs"][0]["override_count"])
        self.assertEqual({"missing_lite_sprite", "missing_rest_mouth", "flat_emotion_override",
                          "duplicate_mouth_asset"}, {warning["code"] for warning in report["warnings"]})
        svg = self.pack_dir / "faces" / "open mouth.svg"
        for body in ('<svg><script/></svg>', '<svg><image href="https://example.invalid/a.svg"/></svg>',
                     '<svg><style>@keyframes blink {}</style></svg>', '<svg>'):
            with self.subTest(body=body):
                svg.write_text(body, encoding="utf-8")
                report = self.registry.validate()
                self.assertFalse(report["valid"])
                self.assertEqual("unsafe_svg", report["issues"][0]["code"])
                self.assertEqual("faces/open mouth.svg", report["issues"][0]["file"])
                self.assertIsNone(self.registry.read_sprite("robot_01", "faces/open mouth.svg"))
        svg.write_text("<svg/>", encoding="utf-8")
        sprite = self.pack_dir / "rest.png"
        sprite.write_bytes(b"x" * (MAX_SPRITE_BYTES + 1))
        self.assertEqual("file_size_invalid", self.registry.validate()["issues"][0]["code"])
        with patch("ai_workspace.face_style.MAX_PACK_BYTES", 1):
            self.assertEqual("pack_size_exceeded", self.registry.validate()["issues"][0]["code"])
        sprite.unlink()
        self.assertEqual("missing_file", self.registry.validate()["issues"][0]["code"])
        self.data["layers"]["base"] = "../private-value.png"
        self.write_manifest()
        report = self.registry.validate()
        self.assertEqual("invalid_manifest", report["issues"][0]["code"])
        self.assertNotIn("private-value", json.dumps(report))
        self.assertNotIn(str(self.root), json.dumps(report))

    def test_studio_snapshot_sanitizes_invalid_directory_and_svg(self):
        packs, diagnostic = self.registry.studio_snapshot()
        self.assertEqual(1, len(packs))
        self.assertEqual(1, diagnostic["valid_count"])
        (self.pack_dir / "faces" / "open mouth.svg").write_text(
            "<svg><script/></svg>", encoding="utf-8")
        packs, diagnostic = self.registry.studio_snapshot()
        self.assertEqual([], packs)
        self.assertEqual({"directory_status": "ready", "valid_count": 0,
                          "invalid_count": 1, "codes": ["unsafe_svg"]}, diagnostic)
        self.assertNotIn(str(self.root), json.dumps(diagnostic))
        _, diagnostic = CharacterPackRegistry(self.root / "missing").studio_snapshot()
        self.assertEqual("packs_directory_missing", diagnostic["directory_status"])

    def test_layered_rejects_invalid_fields_missing_files_and_traversal(self):
        self.install_layered()
        valid = self.data
        for change in (
            {"layers": {"iris": "rest.png"}},
            {"layers": {"base": "missing.png"}},
            {"layers": {"base": "../rest.png"}},
            {"layers": {"base": "https://example.invalid/eye.png"}},
            {"layers": {"base": "rest.png", "effects": "missing.svg"}},
            {"layers": {"base": "rest.png", "unknown": "rest.png"}},
            {"layers": {"base": "rest.png", "iris": "rest.png", "iris_left": "rest.png"}},
            {"layers": {"base": "rest.png", "eyelids": "rest.png", "eyelid_upper": "rest.png"}},
            {"emotion_overrides": {"angry": {"sprite": "rest.png"}}},
            {"emotion_overrides": {"happy": {"sprite": "missing.png"}}},
            {"emotion_overrides": {"happy": {"sprite": "../rest.png"}}},
            {"emotion_overrides": {"happy": {"layers": {}}}},
            {"emotion_overrides": {"happy": {"sprite": "rest.png", "brows": "rest.png"}}},
            {"emotion_overrides": {"happy": None}},
            {"motion": {"max_iris_shift_px": 14.01}},
            {"motion": {"max_brow_shift_px": -1}},
            {"motion": {"max_brow_tilt_deg": True}},
            {"motion": {"max_brow_tilt_deg": float("nan")}},
            {"motion": {"unknown": 0}},
            {"sprites": {"neutral": "rest.png"}},
        ):
            with self.subTest(change=change):
                self.data = valid | change
                self.write_manifest()
                self.assertIsNone(self.registry.load("robot_01"))
                self.assertIsNone(self.registry.read_sprite("robot_01", "rest.png"))

    def test_layered_limits_total_unique_assets_and_rejects_outward_link(self):
        self.install_layered()
        outside = self.root / "outside.png"
        outside.write_bytes(b"data")
        resolve = Path.resolve

        def resolve_alias(path, *args, **kwargs):
            return outside if path == self.pack_dir / "rest.png" else resolve(path, *args, **kwargs)

        with patch.object(Path, "resolve", resolve_alias):
            self.assertIsNone(self.registry.load("robot_01"))
        (self.pack_dir / "rest.png").write_bytes(b"x" * MAX_SPRITE_BYTES)
        self.assertIsNotNone(self.registry.load("robot_01"))
        with patch("ai_workspace.face_style.MAX_PACK_BYTES", MAX_SPRITE_BYTES):
            self.assertIsNone(self.registry.load("robot_01"))
        self.assertGreaterEqual(MAX_PACK_BYTES, MAX_SPRITE_BYTES)
        with self.subTest("filesystem symlink"):
            try:
                (self.pack_dir / "outside.png").symlink_to(outside)
            except (OSError, NotImplementedError):
                self.skipTest("filesystem symlinks unavailable")
            self.data["layers"]["iris_left"] = "outside.png"
            self.write_manifest()
            self.assertIsNone(self.registry.load("robot_01"))

    def test_svg_external_and_active_content_is_not_served(self):
        self.install_layered()
        svg = self.pack_dir / "faces" / "open mouth.svg"
        for invalid in (
            '<svg><image href="https://example.invalid/a.png"/></svg>',
            '<svg><script>void(0)</script></svg>',
            '<svg onload="void(0)"/>',
            '<svg><rect fill="url(https://example.invalid/a.svg)"/></svg>',
            '<svg><style>@import "https://example.invalid/a.css";</style></svg>',
            '<!DOCTYPE svg><svg/>',
            '<svg>',
        ):
            with self.subTest(invalid=invalid):
                svg.write_text(invalid, encoding="utf-8")
                self.assertIsNone(self.registry.read_sprite("robot_01", "faces/open mouth.svg"))
        svg.write_text('<svg><rect fill="url(#gradient)"/></svg>', encoding="utf-8")
        self.assertIsNotNone(self.registry.read_sprite("robot_01", "faces/open mouth.svg"))


class AvatarStudioStoreTests(unittest.TestCase):
    def test_layer_overrides_validate_and_round_trip_without_pack_assets(self):
        from ai_workspace.face_style import AvatarStudioState, AvatarStudioStore

        with TemporaryDirectory() as folder:
            registry = CharacterPackRegistry(Path(folder) / "packs")
            store = AvatarStudioStore(registry)
            layers = {"left-eye": {"anchor": [0, 1], "pivot": [0.2, 0.8], "scale": 4,
                                   "z_index": -100, "visible": False}}
            state = AvatarStudioState(FaceStyleConfig(pack_id="robot", render_mode="pack"))
            profile = state.to_dict() | {
                "pack_overrides": {"robot": {"layer_overrides": layers}},
                "named_profiles": {"robot": {"Pose": {"layer_overrides": layers}}},
            }
            parsed = AvatarStudioState.parse(json.dumps(profile).encode())
            self.assertEqual((0.0, 1.0), parsed.overrides["robot"]["layer_overrides"]["left-eye"]["anchor"])
            store.save(parsed)
            self.assertEqual(parsed.to_dict(), store.load(FaceStyleConfig()).to_dict())
            summary = parsed.preview(registry)
            self.assertEqual(["robot"], summary["missing_packs"])
            self.assertEqual((1, 1), (summary["layer_overrides"], summary["named_layer_overrides"]))
            self.assertEqual("eyes", parsed.style.render_mode)
            for invalid in ([], {"../escape": {"visible": False}}, {"ok": None}, {"ok": {}},
                            {"ok": {"z_index": True}}, {"ok": {"z_index": 101}},
                            {"ok": {"anchor": [0]}}, {"ok": {"pivot": [False, 0]}},
                            {"ok": {"anchor": [-0.1, 1]}}, {"ok": {"scale": float("nan")}},
                            {"ok": {"scale": 0.24}}, {"ok": {"visible": 0}},
                            {"ok": {"role": "brows"}},
                            {f"layer-{i}": {"scale": 1} for i in range(MAX_LAYER_SLOTS + 1)}):
                with self.subTest(invalid=invalid), self.assertRaises(FaceStyleError):
                    AvatarStudioState.parse(json.dumps(profile | {
                        "pack_overrides": {"robot": {"layer_overrides": invalid}},
                    }).encode())
            with self.assertRaises(FaceStyleError):
                AvatarStudioState.parse(json.dumps(profile | {
                    "named_profiles": {"__procedural__": {"Pose": {"layer_overrides": layers}}},
                }).encode())

    def test_atomic_roundtrip_corruption_and_strict_schema(self):
        from ai_workspace.face_style import AvatarStudioState, AvatarStudioStore, MAX_PROFILE_BYTES

        with TemporaryDirectory() as folder:
            root = Path(folder)
            registry = CharacterPackRegistry(root / "packs")
            store = AvatarStudioStore(registry)
            style = replace(FaceStyleConfig(), render_mode="pack", pack_id="robot", show_fps=True)
            state = AvatarStudioState(style)
            state.remember()
            store.save(state)
            self.assertEqual(state.to_dict(), AvatarStudioStore(registry).load(FaceStyleConfig()).to_dict())
            self.assertEqual([store.path], list(root.iterdir()))
            for raw in (b"{", b"{}", b"x" * (MAX_PROFILE_BYTES + 1)):
                store.path.write_bytes(raw)
                self.assertEqual(FaceStyleConfig(), store.load(FaceStyleConfig()).style)
            for change in ({"schema_version": "2.0"}, {"pack_overrides": {"../bad": {}}},
                           {"pack_overrides": {"robot": {"eye_scale": 9}}},
                           {"pack_overrides": {"robot": {"path": "C:/private"}}}):
                with self.subTest(change=change), self.assertRaises(FaceStyleError):
                    AvatarStudioState.parse(json.dumps(state.to_dict() | change).encode())

    def test_redirected_state_file_cannot_be_read_or_replaced(self):
        from ai_workspace.face_style import AvatarStudioState, AvatarStudioStore

        with TemporaryDirectory() as folder, TemporaryDirectory() as outside:
            root = Path(folder)
            store = AvatarStudioStore(CharacterPackRegistry(root / "packs"))
            external = Path(outside) / "private.json"
            external.write_text("private", encoding="utf-8")
            try:
                store.path.symlink_to(external)
            except OSError:
                self.skipTest("filesystem symlinks unavailable")
            self.assertEqual(FaceStyleConfig(), store.load(FaceStyleConfig()).style)
            with self.assertRaises(FaceStyleError):
                store.save(AvatarStudioState(FaceStyleConfig()))
            self.assertEqual("private", external.read_text(encoding="utf-8"))

    def test_named_profiles_legacy_bounds_and_persistence(self):
        from ai_workspace.face_style import AvatarStudioState, AvatarStudioStore, PROCEDURAL_PROFILE_KEY

        with TemporaryDirectory() as folder:
            store = AvatarStudioStore(CharacterPackRegistry(Path(folder) / "packs"))
            state = AvatarStudioState(FaceStyleConfig(eye_scale=1.2))
            legacy = state.to_dict()
            del legacy["named_profiles"]
            state = AvatarStudioState.parse(json.dumps(legacy).encode())
            for index in range(20):
                state.named_action("save", f"Perfil {index}", PROCEDURAL_PROFILE_KEY)
            with self.assertRaises(FaceStyleError):
                state.named_action("save", "Extra", PROCEDURAL_PROFILE_KEY)
            for name in ("", " ", "a/b", "../bad", "a\n", "x" * 41, " a"):
                with self.subTest(name=name), self.assertRaises(FaceStyleError):
                    state.named_action("save", name, PROCEDURAL_PROFILE_KEY)
            state.style = replace(state.style, eye_scale=1)
            state.named_action("apply", "Perfil 0", PROCEDURAL_PROFILE_KEY)
            self.assertEqual(1.2, state.style.eye_scale)
            state.named_action("delete", "Perfil 1", PROCEDURAL_PROFILE_KEY)
            store.save(state)
            self.assertEqual(state.to_dict(), store.load(FaceStyleConfig()).to_dict())
            invalid = state.to_dict() | {"named_profiles": {"../bad": {"a": {}}}}
            with self.assertRaises(FaceStyleError):
                AvatarStudioState.parse(json.dumps(invalid).encode())
            for values in ({"path": "bad"}, {"eye_scale": 99}):
                invalid = state.to_dict() | {"named_profiles": {"robot": {"a": values}}}
                with self.assertRaises(FaceStyleError):
                    AvatarStudioState.parse(json.dumps(invalid).encode())
