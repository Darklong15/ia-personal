from base64 import b64decode
from contextlib import redirect_stdout
from http.client import HTTPConnection
from io import StringIO
import json
from pathlib import Path
from shutil import which
import subprocess
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import patch

from ai_workspace import (
    EMOTION_CATALOG,
    EYE_SHAPES,
    EYEWEAR_STYLES,
    FACE_STYLE_PRESETS,
    HEADWEAR_STYLES,
    OPERATIONAL_STATES,
    ExpressionStateContract,
    FaceSimulatorConfig,
    FaceSimulatorError,
    FaceSimulatorServer,
    create_expression_state,
)
from ai_workspace.cli import main
from ai_workspace.face_simulator import (
    EMOTION_PAD, MAX_EXPRESSION_BYTES, emotion_pad, interpolate_pad,
)


EXPRESSION_PATH = "/api/expression"
STYLE_PATH = "/api/style"
PNG = b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR"
                "42mP8/x8AAwMCAO+jRfkAAAAASUVORK5CYII=")
SVG = b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1 1"><circle r="1"/></svg>'


def install_pack(packs_dir: Path) -> Path:
    directory = packs_dir / "robot"
    directory.mkdir()
    (directory / "face.png").write_bytes(PNG)
    (directory / "speaking").mkdir()
    (directory / "speaking" / "open mouth.svg").write_bytes(SVG)
    (directory / "unlisted.png").write_bytes(PNG)
    (directory / "pack.json").write_text(json.dumps({
        "schema_version": "1.0", "name": "Robot <01>",
        "sprites": {"neutral": "face.png"},
        "speaking_sprites": {"neutral": "speaking/open mouth.svg"},
    }), encoding="utf-8")
    return directory


class ExpressionPadTests(unittest.TestCase):
    def test_pad_covers_exactly_the_closed_catalog(self) -> None:
        self.assertEqual(set(EMOTION_CATALOG), set(EMOTION_PAD))
        self.assertEqual(15, len(EMOTION_PAD))
        self.assertEqual((0.0, 0.0, 0.0), emotion_pad("neutral"))
        for emotion in EMOTION_CATALOG:
            with self.subTest(emotion=emotion):
                vector = emotion_pad(emotion)
                self.assertEqual(3, len(vector))
                self.assertTrue(all(-1.0 <= value <= 1.0 for value in vector))
                self.assertEqual(EMOTION_PAD[emotion], vector)
        self.assertGreater(emotion_pad("happy")[0], 0)
        self.assertLess(emotion_pad("sad")[0], 0)
        self.assertGreater(emotion_pad("alert")[1], emotion_pad("sleepy")[1])

    def test_unknown_values_fail_closed(self) -> None:
        for value in ("angry", "calm", "Neutral", "constructor", "__proto__", None, [], {}):
            with self.subTest(value=value):
                self.assertEqual((0.0, 0.0, 0.0), emotion_pad(value))

    def test_interpolation_endpoints_ease_out_and_cross_pole(self) -> None:
        start = (-1.0, 1.0, -0.5)
        end = (1.0, -1.0, 0.5)
        self.assertEqual(start, interpolate_pad(start, end, 0.0))
        self.assertEqual((0.75, -0.75, 0.375), interpolate_pad(start, end, 0.5))
        self.assertEqual(end, interpolate_pad(start, end, 1.0))
        self.assertEqual(start, interpolate_pad(start, end, -1.0))
        self.assertEqual(end, interpolate_pad(start, end, 2.0))
        previous = start[0]
        for i in range(101):
            point = interpolate_pad(start, end, i / 100)
            self.assertGreaterEqual(point[0], previous)
            self.assertTrue(all(-1.0 <= value <= 1.0 for value in point))
            previous = point[0]
        self.assertAlmostEqual(0.0, interpolate_pad(start, end, 1 - .5 ** (1 / 3))[0])
        with self.assertRaises(ValueError):
            interpolate_pad(start, end, float("nan"))
        with self.assertRaises(ValueError):
            interpolate_pad((2.0, 0.0, 0.0), end, 0.5)


class FaceSimulatorConfigTests(unittest.TestCase):
    def test_only_literal_loopback_hosts_are_allowed(self) -> None:
        for host in ("0.0.0.0", "::", "192.168.1.5", "8.8.8.8", "localhost"):
            with self.subTest(host=host):
                with self.assertRaisesRegex(
                    FaceSimulatorError, r"^host must be 127\.0\.0\.1 or ::1$"
                ):
                    FaceSimulatorConfig(host=host)
        self.assertEqual("127.0.0.1", FaceSimulatorConfig().host)
        self.assertEqual("[::1]", FaceSimulatorConfig(host="::1").url_host)

    def test_port_validation(self) -> None:
        for port in (-1, 65536, True, "8766"):
            with self.subTest(port=port):
                with self.assertRaisesRegex(
                    FaceSimulatorError, "^port is outside the allowed range$"
                ):
                    FaceSimulatorConfig(port=port)
        self.assertEqual(0, FaceSimulatorConfig(port=0).port)
        self.assertEqual(65535, FaceSimulatorConfig(port=65535).port)


class FaceSimulatorHttpTests(unittest.TestCase):
    def setUp(self) -> None:
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.packs_dir = Path(folder.name)
        self.server = FaceSimulatorServer(FaceSimulatorConfig(port=0, packs_dir=self.packs_dir))
        self.addCleanup(self.server.server_close)
        thread = threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        )
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)

    def request(self, method, path, body=None, headers=None, *, all_headers=False):
        connection = HTTPConnection("127.0.0.1", self.server.server_port, timeout=3)
        try:
            connection.request(method, path, body=body, headers=headers or {})
            response = connection.getresponse()
            response_headers = dict(response.getheaders()) if all_headers else response.getheader(
                "Content-Type"
            )
            return response.status, response_headers, response.read()
        finally:
            connection.close()

    def post(self, payload):
        return self.request(
            "POST", EXPRESSION_PATH, json.dumps(payload),
            {"Content-Type": "application/json"},
        )

    def test_html_is_self_contained_and_contains_the_full_catalog(self) -> None:
        status, content_type, body = self.request("GET", "/")
        self.assertEqual(200, status)
        self.assertEqual("text/html; charset=utf-8", content_type)
        html = body.decode("utf-8")
        self.assertIn('<canvas width="240" height="240"', html)
        self.assertIn("requestAnimationFrame(render)", html)
        self.assertIn("Estilo y Character Pack", html)
        self.assertIn("img-src 'self'", self.request("GET", "/", all_headers=True)[1][
            "Content-Security-Policy"
        ])
        for shape in EYE_SHAPES:
            self.assertIn(f'"{shape}"', html)
        self.assertIn("#000000", html)
        self.assertNotRegex(html, r"https?://|(?:src|href)\s*=\s*['\"]//")
        for label in (*EMOTION_CATALOG, *OPERATIONAL_STATES):
            with self.subTest(label=label):
                self.assertIn(f'"{label}"', html)

    @unittest.skipUnless(which("node"), "Node.js unavailable")
    def test_generated_canvas_script_passes_node_check(self) -> None:
        html = self.request("GET", "/")[2].decode("utf-8")
        script = html.split("<script>", 1)[1].split("</script>", 1)[0]
        checked = subprocess.run(
            ["node", "--check", "-"], input=script.encode("utf-8"),
            capture_output=True, timeout=10, check=False,
        )
        self.assertEqual(0, checked.returncode, checked.stderr.decode("utf-8"))

    @unittest.skipUnless(which("node"), "Node.js unavailable")
    def test_canvas_pad_samples_retarget_without_a_jump_and_reduce_motion(self) -> None:
        html = self.request("GET", "/")[2].decode("utf-8")
        self.assertNotIn("innerHTML", html)
        self.assertIn('id="pad-halftone"', html)
        script = html.split("<script>", 1)[1].split("function apply(data)", 1)[0]
        harness = """
const assert = require("node:assert/strict");
const media = {matches: false};
globalThis.matchMedia = query => { assert.equal(query, "(prefers-reduced-motion: reduce)"); return media; };
globalThis.document = {querySelector: () => ({getContext: () => ({})})};
""" + script + """
assert.deepEqual(padFor("constructor"), [0, 0, 0]);
assert.deepEqual(padFor("angry"), [0, 0, 0]);
assert.deepEqual(Object.keys(padCatalog).sort(), [...emotionNames].sort());
assert.deepEqual(interpolatePad([-1, 1, -.5], [1, -1, .5], .5), [.75, -.75, .375]);
const sad = {...initial, emotion: "sad", intensity: 1};
const happy = {...initial, emotion: "happy", intensity: 1};
from = visual(sad); target = visual(happy); started = 100; duration = 400;
assert.deepEqual(sample(100).pad, padFor("sad"));
const mid = sample(300);
assert(mid.pad[0] > 0 && mid.pad[0] < target.pad[0]);
assert(mid.eyes[1][0] !== target.eyes[1][0]);
assert.deepEqual(sample(500).pad, padFor("happy"));
from = mid; target = visual({...initial, emotion: "alert"}); started = 300;
assert.deepEqual(sample(300), mid);
media.matches = true;
assert.deepEqual(sample(301), target);
media.matches = false; duration = 0;
assert.deepEqual(sample(301), target);
"""
        checked = subprocess.run(
            ["node", "-"], input=harness.encode("utf-8"), capture_output=True, timeout=10,
        )
        self.assertEqual(0, checked.returncode, checked.stderr.decode("utf-8"))

    def test_manga_and_anime_dispatch_to_distinct_eye_renderers(self) -> None:
        html = self.request("GET", "/")[2].decode("utf-8")
        for shape, renderer in (("manga_hero", "mangaEye"), ("anime_shonen", "animeEye")):
            with self.subTest(shape=shape):
                self.assertRegex(html, rf'case "{shape}":\s*{renderer}\(')

    def post_style(self, payload):
        return self.request(
            "POST", STYLE_PATH, json.dumps(payload), {"Content-Type": "application/json"}
        )

    def test_style_api_validates_presets_and_partial_changes_independently(self) -> None:
        expression = self.request("GET", EXPRESSION_PATH)[2]
        status, _, body = self.request("GET", STYLE_PATH)
        self.assertEqual(200, status)
        self.assertEqual({
            "style": FACE_STYLE_PRESETS["cyber_cyan"].to_dict(),
            "presets": list(FACE_STYLE_PRESETS), "shapes": list(EYE_SHAPES), "packs": [],
            "eyewear_styles": list(EYEWEAR_STYLES), "headwear_styles": list(HEADWEAR_STYLES),
        }, json.loads(body))
        status, _, body = self.post_style({"preset": "shonen_aura"})
        self.assertEqual(200, status)
        self.assertEqual(FACE_STYLE_PRESETS["shonen_aura"].to_dict(), json.loads(body)["style"])
        status, _, body = self.post_style({"glow": 1, "right_color": "#010203"})
        self.assertEqual(200, status)
        style = json.loads(body)["style"]
        self.assertEqual("custom", style["preset"])
        self.assertEqual("anime_shonen", style["shape"])
        self.assertEqual("#010203", style["right_color"])
        self.assertEqual(1.0, style["glow"])
        self.assertEqual(expression, self.request("GET", EXPRESSION_PATH)[2])

    def test_style_api_updates_accessories_and_can_reset_them_with_a_preset(self) -> None:
        status, _, body = self.post_style({"preset": "lofi_dev"})
        self.assertEqual(200, status)
        self.assertEqual(FACE_STYLE_PRESETS["lofi_dev"].to_dict(), json.loads(body)["style"])
        changes = {
            "eyewear": "sunglasses", "headwear": "crown", "accessory_color": "#E8BD43",
            "show_blush": True, "show_mouth": True,
        }
        status, _, body = self.post_style(changes)
        self.assertEqual(200, status)
        expected = FACE_STYLE_PRESETS["lofi_dev"].to_dict() | changes | {"preset": "custom"}
        self.assertEqual(expected, json.loads(body)["style"])
        self.assertEqual(expected, json.loads(self.request("GET", STYLE_PATH)[2])["style"])
        status, _, body = self.post_style({"preset": "comic_clean"})
        self.assertEqual(200, status)
        self.assertEqual(FACE_STYLE_PRESETS["comic_clean"].to_dict(), json.loads(body)["style"])

    def test_style_api_rejects_invalid_and_cross_origin_posts(self) -> None:
        original = self.request("GET", STYLE_PATH)[2]
        for changes in (
            {"unexpected": "private input"}, {"shape": "private input"},
            {"pack_id": "../private"}, {"glow": True}, {"glow": float("nan")},
            {"preset": "private input"}, {"background_color": "a" * 1024},
            {"eyewear": "private input"}, {"headwear": "private input"},
            {"accessory_color": "#123"}, {"show_blush": 1}, {"show_mouth": "true"},
        ):
            with self.subTest(changes=list(changes)):
                status, _, body = self.post_style(changes)
                self.assertEqual(400, status)
                self.assertEqual({"error": "invalid request"}, json.loads(body))
        for data, headers in (
            ('{"glow":0,"glow":1}', {}),
            ('{"preset":"shonen_aura"}', {"Origin": "null"}),
            ('{"preset":"shonen_aura"}', {"Host": "external.invalid"}),
        ):
            status, _, body = self.request(
                "POST", STYLE_PATH, data, {"Content-Type": "application/json"} | headers
            )
            self.assertEqual(400, status)
            self.assertEqual({"error": "invalid request"}, json.loads(body))
        self.assertEqual(original, self.request("GET", STYLE_PATH)[2])

    def test_pack_metadata_selection_and_degradation(self) -> None:
        status, _, body = self.post_style({"render_mode": "pack", "pack_id": "missing"})
        self.assertEqual(200, status)
        self.assertEqual("eyes", json.loads(body)["style"]["render_mode"])
        directory = install_pack(self.packs_dir)
        status, _, body = self.post_style({"render_mode": "pack", "pack_id": "robot"})
        self.assertEqual(200, status)
        data = json.loads(body)
        self.assertEqual("pack", data["style"]["render_mode"])
        self.assertEqual([{
            "pack_id": "robot", "name": "Robot 01", "emotions_available": ["neutral"],
            "has_speaking_variants": True,
        }], data["packs"])
        status, _, body = self.request("GET", "/api/packs/robot")
        self.assertEqual(200, status)
        manifest = json.loads(body)
        self.assertEqual("/api/packs/robot/sprites/face.png", manifest["sprites"]["concerned"])
        self.assertEqual("/api/packs/robot/sprites/speaking/open%20mouth.svg",
                         manifest["speaking_sprites"]["concerned"])
        (directory / "face.png").unlink()
        self.assertEqual("eyes", json.loads(self.request("GET", STYLE_PATH)[2])["style"]["render_mode"])
        self.assertEqual(404, self.request("GET", "/api/packs/robot")[0])

    def test_sprite_responses_have_safe_headers_and_reject_traversal(self) -> None:
        install_pack(self.packs_dir)
        prefix = "/api/packs/robot/sprites/"
        for filename, content_type, expected in (
            ("face.png", "image/png", PNG),
            ("speaking/open%20mouth.svg", "image/svg+xml", SVG),
        ):
            with self.subTest(filename=filename):
                status, headers, body = self.request("GET", prefix + filename, all_headers=True)
                self.assertEqual(200, status)
                self.assertEqual(expected, body)
                self.assertEqual(content_type, headers["Content-Type"])
                self.assertEqual("nosniff", headers["X-Content-Type-Options"])
                self.assertEqual("no-store", headers["Cache-Control"])
                self.assertEqual("same-origin", headers["Cross-Origin-Resource-Policy"])
                if filename.endswith(".svg"):
                    self.assertEqual("default-src 'none'; style-src 'unsafe-inline'",
                                     headers["Content-Security-Policy"])
        for filename in (
            "../face.png", "%2E%2E/face.png", "%2Fface.png", "%5Cface.png",
            "unlisted.png", "pack.json", "https://other.invalid/face.png",
        ):
            with self.subTest(filename=filename):
                status, _, body = self.request("GET", prefix + filename)
                self.assertIn(status, (400, 404))
                self.assertEqual({"error": "invalid request"}, json.loads(body))
        status, _, _ = self.request("GET", prefix + "face.png", headers={"Host": "external.invalid"})
        self.assertEqual(400, status)

    def test_get_and_post_preserve_the_versioned_contract(self) -> None:
        status, content_type, body = self.request("GET", EXPRESSION_PATH)
        self.assertEqual(200, status)
        self.assertEqual("application/json", content_type)
        self.assertEqual(
            create_expression_state(operational_state="idle").to_dict(), json.loads(body)
        )
        state = create_expression_state(
            operational_state="speaking", emotion="happy", intensity=1.0,
            transition_ms=1000, speaking=True,
        ).to_dict()
        state["intensity"] = 1
        status, _, body = self.post(state)
        self.assertEqual(200, status)
        parsed = ExpressionStateContract.from_dict(json.loads(body))
        self.assertEqual(state, parsed.to_dict())
        self.assertIs(type(parsed.intensity), float)
        self.assertEqual(body, self.request("GET", EXPRESSION_PATH)[2])

    def test_unknown_emotion_degrades_to_neutral(self) -> None:
        status, _, body = self.post(
            {"operational_state": "thinking", "emotion": "uncatalogued expression"}
        )
        self.assertEqual(200, status)
        self.assertEqual(
            {
                "schema_version": "1.0",
                "operational_state": "thinking",
                "emotion": "neutral",
                "intensity": 0.5,
                "transition_ms": 250,
                "speaking": False,
                "fallback_applied": True,
            },
            json.loads(body),
        )
        self.assertEqual(body, self.request("GET", EXPRESSION_PATH)[2])

    def test_invalid_payloads_are_sanitized_and_leave_state_intact(self) -> None:
        previous = self.request("GET", EXPRESSION_PATH)[2]
        for changes in (
            {"transcript": "untrusted text"},
            {"emotion": "x" * MAX_EXPRESSION_BYTES},
            {"emotion": ["happy"]},
            {"operational_state": "untrusted state"},
            {"schema_version": "2.0"},
            {"intensity": True},
            {"intensity": float("nan")},
            {"transition_ms": 99},
            {"speaking": 1},
            {"fallback_applied": 1},
        ):
            with self.subTest(fields=list(changes)):
                status, _, body = self.post({"operational_state": "idle"} | changes)
                self.assertEqual(400, status)
                self.assertEqual({"error": "invalid request"}, json.loads(body))
        for body in ("[]", "incomplete", '{"operational_state":"idle","emotion":"wink","emotion":"sad"}'):
            with self.subTest(body=body):
                status, _, payload = self.request(
                    "POST", EXPRESSION_PATH, body, {"Content-Type": "application/json"}
                )
                self.assertEqual(400, status)
                self.assertEqual({"error": "invalid request"}, json.loads(payload))
        self.assertEqual(previous, self.request("GET", EXPRESSION_PATH)[2])

    def test_browser_requests_must_be_same_origin_json(self) -> None:
        valid_body = json.dumps({"operational_state": "completed"})
        for headers in (
            {"Origin": "null", "Content-Type": "application/json"},
            {"Host": "external.invalid", "Content-Type": "application/json"},
            {"Content-Type": "text/plain"},
        ):
            with self.subTest(headers=headers):
                status, _, body = self.request("POST", EXPRESSION_PATH, valid_body, headers)
                self.assertEqual(400, status)
                self.assertEqual({"error": "invalid request"}, json.loads(body))
        status, _, _ = self.request(
            "POST", EXPRESSION_PATH, valid_body,
            {"Origin": self.server.url, "Content-Type": "application/json"},
        )
        self.assertEqual(200, status)


class FaceSimulatorCliTests(unittest.TestCase):
    def test_dry_run_is_deterministic_and_opens_no_socket_or_browser(self) -> None:
        args = [
            "face-simulate", "--dry-run", "--host", "::1", "--port", "0",
            "--state", "speaking", "--emotion", "unknown", "--preset", "shonen_aura",
        ]
        outputs = []
        with (
            TemporaryDirectory() as folder,
            patch("socket.socket", side_effect=AssertionError("unexpected socket")),
            patch("webbrowser.open", side_effect=AssertionError("unexpected browser")),
        ):
            args.extend(("--packs-dir", folder))
            for _ in range(2):
                stream = StringIO()
                with redirect_stdout(stream):
                    self.assertEqual(0, main(args))
                outputs.append(stream.getvalue())
        self.assertEqual(outputs[0], outputs[1])
        self.assertEqual(
            {
                "host": "::1",
                "port": 0,
                "style": FACE_STYLE_PRESETS["shonen_aura"].to_dict(),
                "packs_count": 0,
                "expression": create_expression_state(
                    operational_state="speaking", emotion="unknown"
                ).to_dict(),
            },
            json.loads(outputs[0]),
        )

    def test_shape_and_packs_dir_override_without_exposing_path(self) -> None:
        with TemporaryDirectory() as folder, redirect_stdout(StringIO()) as stream:
            install_pack(Path(folder))
            self.assertEqual(0, main([
                "face-simulate", "--dry-run", "--preset", "shonen_aura",
                "--shape", "circle", "--packs-dir", folder,
            ]))
            output = json.loads(stream.getvalue())
            self.assertEqual(1, output["packs_count"])
            self.assertEqual("circle", output["style"]["shape"])
            self.assertEqual("custom", output["style"]["preset"])
            self.assertEqual(FACE_STYLE_PRESETS["shonen_aura"].glow, output["style"]["glow"])
            self.assertNotIn("packs_dir", output)
            self.assertNotIn(json.dumps(folder), stream.getvalue())

    def test_accessory_flags_only_override_the_explicit_fields(self) -> None:
        for name, flags, expected in (
            ("lofi_dev", ["--eyewear", "sunglasses", "--mouth"], {
                "eyewear": "sunglasses", "show_mouth": True,
            }),
            ("chibi_fun", ["--headwear", "bow"], {"headwear": "bow"}),
            ("chibi_fun", ["--no-blush", "--no-mouth"], {"show_blush": False, "show_mouth": False}),
            ("comic_clean", ["--blush"], {"show_blush": True}),
        ):
            with self.subTest(name=name, flags=flags), redirect_stdout(StringIO()) as stream:
                self.assertEqual(0, main(["face-simulate", "--dry-run", "--preset", name, *flags]))
                style = FACE_STYLE_PRESETS[name].to_dict() | expected | {"preset": "custom"}
                self.assertEqual(style, json.loads(stream.getvalue())["style"])

    def test_dry_run_errors_are_sanitized(self) -> None:
        for args, message in (
            (["--host", "untrusted.invalid"], "host must be 127.0.0.1 or ::1"),
            (["--port", "untrusted"], "port must be an integer"),
            (["--state", "untrusted"], "operational_state is invalid"),
            (["--preset", "untrusted"], "preset is invalid"),
            (["--shape", "untrusted"], "shape is invalid"),
            (["--eyewear", "untrusted"], "eyewear is invalid"),
            (["--headwear", "untrusted"], "headwear is invalid"),
        ):
            with self.subTest(args=args), redirect_stdout(StringIO()) as stream:
                self.assertEqual(2, main(["face-simulate", "--dry-run", *args]))
                self.assertEqual({"error": message}, json.loads(stream.getvalue()))

    def test_no_browser_starts_server_without_opening_browser(self) -> None:
        with (
            patch("ai_workspace.cli.FaceSimulatorServer") as server_class,
            patch("ai_workspace.cli._open_face_browser") as open_browser,
            redirect_stdout(StringIO()) as stream,
        ):
            server = server_class.return_value.__enter__.return_value
            server.url = "http://127.0.0.1:8766"
            self.assertEqual(0, main(["face-simulate", "--no-browser"]))
        server_class.assert_called_once_with(FaceSimulatorConfig())
        server.serve_forever.assert_called_once_with()
        open_browser.assert_not_called()
        self.assertEqual({"url": server.url}, json.loads(stream.getvalue()))


if __name__ == "__main__":
    unittest.main()
