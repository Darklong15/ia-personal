from base64 import b64decode
from contextlib import redirect_stdout
from html.parser import HTMLParser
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
        self.server = FaceSimulatorServer(FaceSimulatorConfig(port=0, packs_dir=self.packs_dir, state_dir=self.packs_dir))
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
        self.assertIn("Avatar Studio", html)
        for control in ("pack-gallery", "packs-diagnostics", "pack_tint_enabled",
                        "reset-pack-style", "refresh-style", "pack_id", "layer-editor", "reset-layers",
                        "emotion", "operational_state", "intensity", "speaking"):
            self.assertIn('id="' + control + '"', html)
        for removed in ("studio-preview", "studio-emotion", "studio-intensity",
                        "studio-speaking", "studio-live", "Probar expresión",
                        "Volver al estado real", "previewStudio", "endStudioPreview"):
            self.assertNotIn(removed, html)
        studio = html.split('id="style-title"', 1)[1].split("</section>", 1)[0]
        self.assertIn("Restaurar valores del pack", studio)
        self.assertIn("Actualizar packs", studio)
        self.assertRegex(studio, r'<div class="actions"><button id="reset-pack-style"[^>]*>[^<]+</button>\s*<button id="refresh-style"')
        self.assertIn('class="wide pack-tint-toggle"', html)
        self.assertRegex(html, r"\.style-grid label\.pack-tint-toggle\s*\{\s*justify-content:\s*flex-start;")
        self.assertIn('id="performance_profile"', html)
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

    def test_lip_sync_demo_shares_the_expression_actions_row(self) -> None:
        class LayoutParser(HTMLParser):
            def __init__(self):
                super().__init__()
                self.stack = []
                self.columns = []
                self.parents = {}

            def handle_starttag(self, tag, attributes):
                attrs = dict(attributes)
                if self.stack and self.stack[-1][1].get("class") == "layout":
                    self.columns.append(tag)
                if "id" in attrs:
                    self.parents[attrs["id"]] = tuple(self.stack)
                if tag not in {"meta", "link", "input"}:
                    self.stack.append((tag, attrs))

            def handle_endtag(self, tag):
                if self.stack and self.stack[-1][0] == tag:
                    self.stack.pop()

        parser = LayoutParser()
        parser.feed(self.request("GET", "/")[2].decode("utf-8"))
        self.assertEqual(parser.columns, ["figure", "aside"])
        row = parser.parents["lip-sync-demo"]
        self.assertEqual(row[-1], ("div", {"class": "actions"}))
        self.assertTrue(any(tag == "aside" for tag, _ in row))
        self.assertIs(row[-1], parser.parents["fallback"][-1])
        self.assertIs(row[-1], parser.parents["speaking"][-2])

    def test_demo_has_strong_pulses_and_keeps_server_expression_intact(self) -> None:
        self.post({"operational_state": "listening", "emotion": "curious"})
        before = self.server.expression
        headers = {"Content-Type": "application/json", "Origin": self.server.url}
        status, _, raw = self.request("POST", "/api/lip-sync/demo", "{}", headers)
        self.assertEqual(status, 200)
        track = json.loads(raw)["track"]
        self.assertEqual(track["duration_ms"], 2500)
        self.assertEqual(track["elapsed_ms"], 0)
        self.assertEqual(track["amplitudes"][6:20], [1.] * 14)
        self.assertEqual(track["amplitudes"][20:35], [0.] * 15)
        self.assertEqual(track["amplitudes"][42:55], [.95] * 13)
        self.assertEqual(self.request("POST", "/api/lip-sync/demo", "{}", headers)[0], 409)
        with patch("ai_workspace.lip_sync.perf_counter", return_value=track["started_at"] + 2.501):
            self.assertIsNone(json.loads(self.request("GET", "/api/lip-sync")[2])["track"])
        self.assertEqual(self.server.expression, before)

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

    @unittest.skipUnless(which("node"), "Node.js unavailable")
    def test_layered_canvas_composition_motion_profiles_and_visibility(self):
        from ai_workspace.face_simulator import render_face_script

        script = render_face_script(start=False, before_face="  previewOnly = editorOnly;")
        directory = install_pack(self.packs_dir)
        path = "/api/packs/robot"
        flat_contract = json.loads(self.request("GET", path)[2])["layer_contract"]
        roles = ("base", "sclera", "iris_left", "iris_right", "highlights", "eyelids",
                 "brows", "effects", "mouth", "speaking_mouth", "status_indicator", "lite_sprite")
        manifest_path = directory / "pack.json"
        manifest = {
            "schema_version": "2.0", "name": "Layers",
            "layers": dict.fromkeys(roles, "face.png"),
            "emotion_overrides": {
                "happy": {"sprite": "face.png"},
                "focused": {"iris": "face.png", "eyelid_upper": "face.png", "eyelid_lower": "face.png"},
            },
        }
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        layered_contract = json.loads(self.request("GET", path)[2])["layer_contract"]
        manifest["layer_contract"] = {"version": "1.0", "layers": [
            {"role": "effects", "layer_id": "behind", "base": {"z_index": -100}},
            {"role": "iris_right", "layer_id": "right-eye", "base": {"visible": False}},
            {"role": "speaking_mouth", "layer_id": "speech",
             "base": {"anchor": [0.6, 0.9], "pivot": [0.5, 0.75], "scale": 0.75}},
        ]}
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        edited_contract = json.loads(self.request("GET", path)[2])["layer_contract"]
        status, _, studio_payload = self.post_style({"render_mode": "pack", "pack_id": "robot"})
        self.assertEqual(200, status)
        harness = (f"const normalizedFlat = {json.dumps(flat_contract)};\n"
                   f"const normalizedLayered = {json.dumps(layered_contract)};\n"
                   f"const normalizedEdited = {json.dumps(edited_contract)};\n"
                   f"const studioPayload = {studio_payload.decode('utf-8')};\n") + """
const assert = require("node:assert/strict");
let editorOnly = false;
let clock = 0, randomValue = .5;
globalThis.performance = {now: () => clock};
Math.random = () => randomValue;
const timers = new Map();
let timerId = 0;
globalThis.setTimeout = (callback, delay) => {
  const id = ++timerId;
  timers.set(id, {callback, delay});
  return id;
};
globalThis.clearTimeout = id => timers.delete(id);
const media = {matches: false, addEventListener(type, callback) { listeners["media-" + type] = callback; }};
globalThis.matchMedia = () => media;
let operations = [], listeners = {}, nodes = new Map(), raf = new Map(), sequence = 0;
function mockContext(name) {
  const context = new Proxy({}, {
    get(target, key) {
      if (key in target) return target[key];
      if (key === "createRadialGradient" || key === "createLinearGradient")
        return () => ({addColorStop() {}});
      return (...args) => operations.push([name, key, ...args.map(v => v?.src || v)]);
    }
  });
  context.canvas = {src: name};
  context.getImageData = () => ({data: new Uint8ClampedArray([100, 100, 100, 123])});
  context.putImageData = pixels => {
    assert.equal(pixels.data[3], 123);
    const [r, g, b] = pixels.data;
    assert(Math.abs(.2126*r + .7152*g + .0722*b - 100) < 1);
  };
  return context;
}
const mainContext = mockContext("main");
const editorPreviewContext = mockContext("editor-preview");
const mockCanvas = {getContext: () => mainContext, addEventListener(type, callback) {
  listeners[type] = callback;
}, getBoundingClientRect: () => ({left: 0, top: 0, width: 240, height: 240})};
function createNode() {
  return {value: "", textContent: "", checked: false, append() {}, setAttribute() {},
    replaceChildren() {}, options: [{}, {}], selectedIndex: 0};
}
globalThis.document = {
  visibilityState: "visible", querySelector: () => mockCanvas,
  getElementById(id) {
    if (id === "layer-preview") return {getContext: () => editorPreviewContext};
    if (!nodes.has(id)) nodes.set(id, createNode());
    return nodes.get(id);
  },
  createElement(kind) {
    if (kind !== "canvas") return createNode();
    const context = mockContext("surface" + (++sequence));
    return {getContext: () => context};
  },
  addEventListener(type, callback) { listeners[type] = callback; }
};
globalThis.fetch = () => new Promise(() => {});
globalThis.requestAnimationFrame = callback => { const id = ++sequence; raf.set(id, callback); return id; };
globalThis.cancelAnimationFrame = id => raf.delete(id);
globalThis.Image = class {
  set src(value) { this.url = value; this.complete = true; this.naturalWidth = this.naturalHeight = 240; }
  get src() { return this.url; }
};
""" + script + """
const prefix = "/api/packs/test/sprites/";
const url = name => prefix + name + ".png";
const layerNames = ["base", "iris_left", "iris_right", "highlights", "eyelids", "brows",
  "effects", "speaking_mouth", "lite_sprite"];
const layerIndex = normalized => new Map(normalized.layers.map(layer => [layer.role, layer]));
packManifest = {render_mode: "layered", prefix, images: new Map(), readySince: new Map(),
  layer_contract: normalizedLayered, layerByRole: layerIndex(normalizedLayered),
  layers: Object.fromEntries(layerNames.map(name => [name, url(name)])),
  emotion_overrides: {happy: {sprite: url("happy")}, wink: {brows: url("wink")}},
  motion: {max_iris_shift_px: 14, max_brow_shift_px: 12, max_brow_tilt_deg: 18}};
style = {...style, render_mode: "pack", performance_profile: "desktop", show_mouth: true};
contract = {...initial, speaking: true};
currentPad = [.3, .8, -.6];
currentVariants = {neutral: 1};
assert.equal(safePackUrl("https://outside.invalid/x.png"), false);
assert.equal(safePackUrl(prefix + "%2e%2e/x.png"), false);
assert.equal(safePackUrl(prefix + "a%2fb.png"), false);
assert.equal(safePackUrl(prefix + "a%20b.png"), true);
listeners.pointermove({clientX: 240, clientY: 170});
advancePointer(100);
const blinkPose = {...stillBehavior, blink: [0, .8]};
const motion = layerMotion(blinkPose, 0, {idle: 1});
assert(motion.dx > 0 && Math.hypot(motion.dx, motion.dy) <= 14.00001);
assert(motion.scale > 1 && motion.browY < 0 && motion.browTilt < 0);
assert(motion.open[0] > motion.open[1]);
assert.deepEqual(layerPixels([0, 1]), [0, 240]);
assert.deepEqual(layerPixels([.125, .75]), [30, 180]);
const authoredPivot = {auto_pivot: false, base: {anchor: [1, .25], pivot: [.25, .5], scale: 2}};
transformLayer(ctx, authoredPivot, () => ctx.drawImage("geometry"),
  {dx: 4, dy: -3, scaleY: .5, angle: .2, pivot: [180, 78]});
assert.deepEqual(operations.map(([, ...op]) => op), [
  ["save"], ["translate", 244, 57], ["rotate", .2], ["scale", 1, .5], ["translate", -240, -60],
  ["translate", 240, 60], ["scale", 2, 2], ["translate", -60, -120], ["drawImage", "geometry"], ["restore"],
]);
operations = [];
transformLayer(ctx, {...authoredPivot, auto_pivot: true}, () => {},
  {scaleX: 2, pivot: [180, 78]});
assert.deepEqual(operations[1].slice(1), ["translate", 480, -24]);
operations = [];
const drawNames = () => operations.filter(op => op[1] === "drawImage").map(op => op[2]);
assert(drawPack(100, 1, blinkPose, 0));
let names = drawNames();
assert(names.indexOf(url("base")) < names.indexOf(url("iris_left")));
assert(names.indexOf(url("iris_left")) < names.indexOf(url("highlights")));
assert(names.indexOf(url("highlights")) < names.indexOf(url("eyelids")));
assert(names.indexOf(url("eyelids")) < names.indexOf(url("brows")));
assert(names.indexOf(url("brows")) < names.indexOf(url("effects")));
assert(names.indexOf(url("effects")) < names.indexOf(url("speaking_mouth")));
assert(names.includes(url("iris_right")));
assert(operations.some(op => op[1] === "rotate" && op[2] !== 0));
assert(operations.some(op => op[1] === "scale" && op[3] < .5));
assert.equal(drawNames().includes(url("lite_sprite")), false);
const missing = loadedSprite(url("highlights"));
missing.naturalWidth = 0;
operations = [];
assert(drawPack(120, 1, stillBehavior, 0));
assert(!drawNames().includes(url("highlights")));
assert(drawNames().includes(url("iris_left")));
const base = loadedSprite(url("base"));
base.naturalWidth = 0;
assert.equal(drawPack(140, 1, stillBehavior, 0), false);
assert.match($("pack-render-status").textContent, /procedurales/);
base.naturalWidth = 240;
// D4: independent tint LRU, geometry, and accessory drawing.
style = {...style, pack_tint_enabled: true, eye_scale: 1.2, eye_spacing: 1.3,
  eyewear: "glasses_round", headwear: "cat_ears", show_blush: true, accessory_color: "#FA1234"};
const source = loadedSprite(url("iris_left"));
const tinted = tintedLayer(source, "#FF0000");
assert.notEqual(tinted, source);
assert.equal(tintedLayer(source, "#FF0000"), tinted);
assert.equal(packManifest.tints.size, 1);
operations = [];
assert(drawPack(150, 1, stillBehavior, 0));
assert(operations.some(op => op[1] === "scale" && op[2] === 1.2 && op[3] === 1.2));
assert(operations.some(op => op[1] === "translate" && Math.abs(op[2] - 7.5) < .001));
assert(operations.some(op => op[1] === "stroke"));
style = {...style, pack_tint_enabled: false, eye_scale: 1, eye_spacing: 1,
  eyewear: "none", headwear: "none", show_blush: false};
assert.equal(tintedLayer(source, "#FF0000"), source);
style.performance_profile = "embedded";
advancePointer(16);
operations = [];
assert(drawPack(160, 1, stillBehavior, 0));
assert(!drawNames().includes(url("effects")));
assert.equal(pointer.x, 0);
style.performance_profile = "lite";
operations = [];
assert(drawPack(180, 1, stillBehavior, 0));
assert.deepEqual(drawNames(), [url("lite_sprite"), url("speaking_mouth")]);
delete packManifest.layers.lite_sprite;
operations = [];
assert(drawPack(200, 1, stillBehavior, 0));
assert(!drawNames().includes(url("effects")) && !drawNames().includes(url("highlights")));
style.performance_profile = "desktop";
currentVariants = {happy: 1};
operations = [];
assert(drawPack(300, 1, stillBehavior, 0));
assert(!drawNames().includes(url("happy")));
operations = [];
assert(drawPack(380, 1, stillBehavior, 0));
assert(drawNames().includes(url("happy")) && drawNames().includes(url("base")));
operations = [];
assert(drawPack(500, 1, stillBehavior, 0));
assert.deepEqual(drawNames(), [url("happy"), url("speaking_mouth")]);

// D3.1: independent mouths and lightweight status overlays on every visual branch.
Object.assign(packManifest.layers, {mouth: url("mouth"), status_indicator: url("status"),
  lite_sprite: url("lite_sprite")});
packManifest.emotion_overrides.alert = {status_indicator: url("alert"),
  lite_sprite: url("alert_lite"), brows: url("alert_brows")};
packManifest.emotion_overrides.happy.lite_sprite = url("happy_lite");
currentVariants = {neutral: 1};
for (const name of ["desktop", "embedded", "lite"]) {
  style.performance_profile = name;
  for (const speaking of [false, true]) {
    contract = {...contract, speaking};
    operations = [];
    assert(drawPack(520, 1, stillBehavior, 0));
    assert(drawNames().includes(url("status")));
    assert(drawNames().includes(url(speaking ? "speaking_mouth" : "mouth")));
    assert(!drawNames().includes(url(speaking ? "mouth" : "speaking_mouth")));
    assert.equal(drawNames().includes(url("effects")), name === "desktop");
  }
}
style.performance_profile = "lite";
currentVariants = {alert: 1};
drawPack(550, 1, stillBehavior, 0);
operations = [];
assert(drawPack(750, 1, stillBehavior, 0));
assert.deepEqual(drawNames(), [url("alert_lite"), url("speaking_mouth"), url("alert")]);
style.performance_profile = "embedded";
operations = [];
assert(drawPack(760, 1, blinkPose, 0));
assert(drawNames().includes(url("alert")) && drawNames().includes(url("alert_brows")));
assert(drawNames().includes(url("iris_left")));
assert(!drawNames().includes(url("effects")));
assert(!operations.some(op => op[1] === "rotate" && op[2] !== 0)); // Frozen brows.
assert(operations.some(op => op[1] === "scale" && op[3] < .5));

// Three eligible compositions during a transition. Keep two on desktop/embedded
// and only the strongest in lite. Essential mouth and status survive degradation.
currentVariants = {happy: .45, alert: .33};
for (const name of ["desktop", "embedded", "lite"]) {
  style.performance_profile = name;
  operations = [];
  assert(drawPack(765, 1, blinkPose, 0));
  const drawn = drawNames();
  assert(drawn.includes(url(name === "lite" ? "happy_lite" : "happy")));
  assert.equal(drawn.includes(url("alert")), name !== "lite");
  assert.equal(drawn.filter(source => source === url("speaking_mouth")).length,
    layerPolicy.profiles[name].max_compositions);
  assert(drawn.includes(url("status")));
}

// Flat override with a lite variant, missing variants, and essential-layer fallback.
style.performance_profile = "lite";
currentVariants = {happy: 1};
loadedSprite(url("happy")).complete = false;
operations = [];
assert(drawPack(770, 1, stillBehavior, 0));
assert.deepEqual(drawNames(), [url("happy_lite"), url("speaking_mouth"), url("status")]);
packManifest.images.get(url("happy")).complete = true;
loadedSprite(url("happy_lite")).naturalWidth = 0;
operations = [];
assert(drawPack(780, 1, stillBehavior, 0));
assert(drawNames().includes(url("lite_sprite")) && !drawNames().includes(url("happy")));
delete packManifest.layers.lite_sprite;
operations = [];
assert(drawPack(790, 1, stillBehavior, 0));
assert(drawNames().includes(url("base")) && !drawNames().includes(url("happy")));
delete packManifest.layers.speaking_mouth;
operations = [];
assert(drawPack(800, 1, stillBehavior, 0));
assert(drawNames().includes(url("mouth")));
packManifest.layers.speaking_mouth = url("speaking_mouth");
style.show_mouth = false; contract.speaking = false; operations = [];
assert(drawPack(810, 1, stillBehavior, 0));
assert(!drawNames().includes(url("mouth")));
style.show_mouth = true;

// PAD and state cues work with layered overrides and respect configured bounds.
style.performance_profile = "embedded";
currentPad = [0, 0, 0]; currentEmotions = {};
const idleMotion = layerMotion(stillBehavior, 0, {idle: 1});
const attentive = layerMotion(avatarBehavior(0, {listening: 1}), 0, {listening: 1});
const reflective = layerMotion(avatarBehavior(0, {thinking: 1}), 0, {thinking: 1});
const worried = layerMotion(stillBehavior, 0, {error: 1});
assert(attentive.open[0] > idleMotion.open[0]);
assert(reflective.dx > idleMotion.dx && reflective.dy < idleMotion.dy);
assert(worried.browAngles[0] < idleMotion.browAngles[0]);
currentEmotions = {surprised: 1};
const surprise = layerMotion(stillBehavior, 0, {});
assert(surprise.open[0] > idleMotion.open[0] && surprise.scale < idleMotion.scale);
currentEmotions = {sleepy: .5};
const halfSleep = layerMotion(stillBehavior, 0, {});
currentEmotions = {sleepy: 1};
const fullSleep = layerMotion(stillBehavior, 0, {});
assert(fullSleep.open[0] < halfSleep.open[0] && halfSleep.open[0] < idleMotion.open[0]);
assert(fullSleep.centerY > halfSleep.centerY);
currentEmotions = {curious: 1};
const curiosity = layerMotion(stillBehavior, 0, {});
assert.notEqual(curiosity.browOffsets[0], curiosity.browOffsets[1]);
assert.notEqual(curiosity.open[0], curiosity.open[1]);
currentPad = [1, 1, -1];
const bounded = layerMotion(avatarBehavior(2, {thinking: 1}), 0, {error: 1, thinking: 1});
assert(Math.hypot(bounded.dx, bounded.dy) <= 14.00001);
assert(bounded.browOffsets.every(value => Math.abs(value) <= 12));
assert(bounded.browAngles.every(value => Math.abs(value) <= Math.PI / 10));
style.performance_profile = "lite";
assert.deepEqual(layerMotion(avatarBehavior(1, {thinking: 1}), 0, {thinking: 1}),
  layerMotion(avatarBehavior(2, {thinking: 1}), 0, {thinking: 1}));
style.performance_profile = "desktop";
media.matches = true;
const staticMotion = layerMotion(avatarBehavior(1, {thinking: 1}), 0);
assert.equal(staticMotion.dx, 0);
assert.equal(staticMotion.dy, 0);
media.matches = false;
for (const [name, {fps}] of Object.entries(layerPolicy.profiles)) {
  style.performance_profile = name; nextFrame = null;
  let count = 0;
  for (let i = 0; i < 1440; i++) if (frameDue(i * 1000 / 144)) count++;
  assert.equal(count, fps * 10, name);
}
media.matches = true;
style.performance_profile = "desktop"; nextFrame = null;
let count = 0;
for (let i = 0; i < 1440; i++) if (frameDue(i * 1000 / 144)) count++;
assert.equal(count, 150);
media.matches = false;
nextFrame = previousDraw = null;
style = {...style, render_mode: "pack"};
contract = null;
apply(initial);
startFaceRender();
assert.equal(raf.size, 1);
document.visibilityState = "hidden";
listeners.visibilitychange();
assert.equal(raf.size, 0);
operations = [];
render(1000);
assert.equal(operations.length, 0);
assert.equal(raf.size, 0);
document.visibilityState = "visible";
listeners.visibilitychange();
assert.equal(raf.size, 1);
base.naturalWidth = 0;
style.background_color = "#123456";
const [id, tick] = [...raf][0];
raf.delete(id);
clock = 1100;
tick(clock);
assert(operations.some(op => op[0] === "main" && op[1] === "fillRect"));
assert(operations.some(op => op[0] === "main" && op[1] === "fill"));
style.show_fps = false;
resetFpsMonitor();
$("fps-monitor").textContent = "unchanged";
measureFps(0); measureFps(1000);
assert.equal($("fps-monitor").textContent, "unchanged");
style.show_fps = true;
style.performance_profile = "embedded";
packManifest.tints = new Map([["a", {}]]);
for (let i = 0; i <= 30; i++) measureFps(i * 1000 / 30);
assert($("fps-monitor").textContent.includes("30/30 FPS"));
assert($("fps-monitor").textContent.includes("embedded"));
assert($("fps-monitor").textContent.includes("1/24"));
media.matches = true; resetFpsMonitor();
for (let i = 0; i <= 15; i++) measureFps(i * 1000 / 15);
assert($("fps-monitor").textContent.includes("15/15 FPS"));

// The track follows monotonic time at each render rate, including after a long pause.
media.matches = false;
const playback = {playback_id: "a".repeat(32), duration_ms: 125, frame_ms: 25,
  elapsed_ms: 0, amplitudes: [.25, .8, 0, .4, 0]};
acceptLipTrack(playback, 2000, 2000);
assert.equal(mouthOpening(2005), .25);
assert.equal(mouthOpening(2030), .8);
assert.equal(mouthOpening(2060), 0);
const {amplitudes, ...timing} = playback;
acceptLipTrack({...timing, elapsed_ms: 51}, 2070, 2070);
assert.equal(mouthOpening(2070), 0); // Delayed response cannot rewind playback.
assert.equal(mouthOpening(2095), .4);
assert.equal(mouthOpening(2300), 0);
acceptLipTrack({...playback, playback_id: "b".repeat(32), amplitudes: [0, .9, 0, .1, 0]},
  2310, 2310);
assert.equal(mouthOpening(2310), 0);
assert.equal(mouthOpening(2340), .9);
media.matches = true;
assert.equal(mouthOpening(2340), .9);
media.matches = false;
assert.equal(mouthOpening(2390), .1);
acceptLipTrack(null, 2390, 2390);
assert.equal(mouthOpening(2390), 0);

style.show_mouth = true;
operations = [];
drawDetails(0, 1, 39, true, false, .75);
assert(operations.some(op => op[1] === "ellipse" && op[2] === 120 && op[5] === 9.5));
operations = [];
drawDetails(0, 1, 39, true, false, 0);
assert(!operations.some(op => op[1] === "ellipse"));
assert(operations.some(op => op[1] === "quadraticCurveTo"));
base.naturalWidth = 240;
currentVariants = {};
// Match Anime Violet's shallow, full-artboard speaking asset.
let mouthReads = 0;
const probe = new Uint8ClampedArray(240 * 240 * 4);
for (let y = 188; y < 194; y++) {
  for (let x = 105; x < 135; x++) probe[(y * 240 + x) * 4 + 3] = 255;
}
mouthSurface = mockContext("mouth-probe");
mouthSurface.getImageData = () => { mouthReads++; return {data: probe}; };
for (const performanceProfile of ["desktop", "embedded", "lite"]) {
  style.performance_profile = performanceProfile;
  for (const [amplitude, height] of [[.5, 11.5], [1, 20]]) {
    operations = [];
    assert(drawPack(2410, 0, stillBehavior, 0, undefined, amplitude));
    assert(drawNames().includes(url("speaking_mouth")));
    assert(operations.some(op => op[0] === "main" && op[1] === "scale"
      && op[2] === 1 && Math.abs(op[3] * 6 - height) < 1e-9));
  }
}
assert.equal(mouthReads, 1);
operations = [];
assert(drawPack(2420, 0, stillBehavior, 0, undefined, 0));
assert(drawNames().includes(url("mouth")) && !drawNames().includes(url("speaking_mouth")));
const proceduralMouth = () => operations.filter(op => op[1] === "ellipse"
  && op[2] === 120 && op[3] === 192);
for (const key of ["empty", "dot", "absent"]) {
  packManifest.layers.speaking_mouth = key === "absent" ? undefined : url(key);
  probe.fill(0);
  if (key === "dot") probe[(192 * 240 + 120) * 4 + 3] = 255;
  operations = [];
  assert(drawPack(2430, 0, stillBehavior, 0, undefined, 1));
  assert.equal(proceduralMouth()[0][5], 12);
  assert(!operations.some(op => op[0] !== "mouth-probe" && op[1] === "drawImage"
    && [url(key), url("mouth")].includes(op[2])));
  operations = [];
  assert(drawPack(2440, 0, stillBehavior, 0, undefined, 0));
  assert.equal(proceduralMouth().length, 0);
  assert(drawNames().includes(url("mouth")));
}
packManifest.layers.speaking_mouth = url("speaking_mouth");
style.show_mouth = false;
operations = [];
assert(drawPack(2450, 0, stillBehavior, 0, undefined, .5));
assert(!drawNames().includes(url("mouth")) && !drawNames().includes(url("speaking_mouth")));
assert.equal(proceduralMouth().length, 0);

// The renderer consumes authored z-order, visibility and the WAV pivot sent by the registry.
const defaultManifest = packManifest;
packManifest = {...packManifest, layer_contract: normalizedEdited, layerByRole: layerIndex(normalizedEdited)};
style = {...style, performance_profile: "desktop", show_mouth: true};
operations = [];
assert(drawPack(2460, 0, blinkPose, 0, undefined, .5));
assert(drawNames().indexOf(url("effects")) < drawNames().indexOf(url("base")));
assert(!drawNames().includes(url("iris_right")));
const mouthDraw = operations.findIndex(op => op[1] === "drawImage" && op[2] === url("speaking_mouth"));
assert(mouthDraw >= 6);
assert.deepEqual(operations.slice(mouthDraw - 6, mouthDraw).map(([, ...op]) => op), [
  ["translate", 144, 216], ["scale", 1, 11.5 / 6], ["translate", -144, -216],
  ["translate", 144, 216], ["scale", .75, .75], ["translate", -120, -180],
]);
packManifest = defaultManifest;

const layeredManifest = packManifest;
packManifest = {prefix, images: new Map(), sprites: {neutral: url("rest")},
  layer_contract: normalizedFlat, layerByRole: layerIndex(normalizedFlat),
  speaking_sprites: {neutral: url("speaking")}};
operations = [];
assert(drawFlatPack(0, .5));
assert(drawFlatPack(0, 0));
assert.deepEqual(drawNames(), [url("speaking"), url("rest")]);

style = {...style, render_mode: "eyes", performance_profile: "desktop", shape: "rounded"};
apply({...initial, operational_state: "speaking", speaking: true});
acceptLipTrack({...playback, elapsed_ms: 25}, 3000, 3000);
const frame = now => {
  clock = now;
  nextFrame = null;
  operations = [];
  render(now);
};
const speakingBars = () => operations.filter((op, i) => op[1] === "moveTo"
  && [104, 112, 120, 128, 136].includes(op[2])
  && operations[i + 1]?.[1] === "lineTo" && operations[i + 1][2] === op[2]
  && Math.abs(op[3] + operations[i + 1][3] - 330) < 1e-6);
style.show_mouth = true;
frame(3005);
assert.equal(proceduralMouth()[0][5], 10);
assert.equal(speakingBars().length, 0);
style.show_mouth = false;
frame(3010);
assert.equal(proceduralMouth().length, 0);
assert.equal(speakingBars().length, 5);
frame(3030);
assert.equal(speakingBars().length, 0);

// Browser playback follows AudioContext even when RAF jumps or audio pauses.
const audioCtx = {currentTime: 9.99};
startAudioLipSync(playback, audioCtx, 10, () => assert.fail("Unexpected retirement"));
assert.equal(mouthOpening(9000), 0);
audioCtx.currentTime = 10.031;
assert.equal(mouthOpening(12000), .8);
assert.equal(mouthOpening(50000), .8);
acceptLipTrack({...playback, elapsed_ms: 70}, 50000, 50000);
assert.equal(mouthOpening(51000), .8);
stopLipRequest();
lipTrack = null;
assert.equal(mouthOpening(52000), .8);
reducedMotion.matches = true;
assert.equal(mouthOpening(52000), .8);
reducedMotion.matches = false;
audioCtx.currentTime = 10.051;
assert.equal(mouthOpening(53000), 0);
audioCtx.currentTime = 10.076;
assert.equal(mouthOpening(54000), .4);
audioCtx.currentTime = 10.126;
assert.equal(mouthOpening(54000), 0);
stopAudioLipSync(playback.playback_id);
acceptLipTrack({...playback, elapsed_ms: 25}, 55000, 55000);
assert.equal(mouthOpening(55001), .8);

// Use fixed random inputs for the autonomous movement scenarios.
style.performance_profile = "desktop";
currentEmotions = {};
resetBehavior();
const atRest = now => avatarBehavior(now, {idle: 1});
const samples = Array.from({length: 101}, (_, i) => atRest(i * 50));
assert(samples.every(pose => Math.abs(pose.bob) <= 1.4));
assert(samples[20].bob > 1 && samples[60].bob < -1);
const cycleEnd = samples.findIndex((pose, i) => i > 60 && pose.bob >= 0) * 50;
assert(cycleEnd >= 3500 && cycleEnd <= 4500);
assert.equal(samples[80].x, 0);
assert(Math.abs(samples[84].x) > .1 && Math.abs(samples[84].x) < .25);
assert.equal(samples[92].x, 0);
operations = [];
shiftEyeLayers(ctx, samples[20].bob);
const inset = operations.find(op => op[1] === "translate")[3];
const verticalScale = operations.find(op => op[1] === "scale")[3];
assert(inset > 0 && inset + 240 * verticalScale <= 240.000001);
assert(Math.abs(inset + 120 * verticalScale - 120 - samples[20].bob) < 1e-9);

for (const [name, amplitude] of [["embedded", .65], ["lite", 0]]) {
  style.performance_profile = name;
  resetBehavior();
  atRest(0);
  assert.equal(atRest(1000).bob, amplitude);
  assert.equal(atRest(4200).x, 0);
}
style.performance_profile = "desktop";
resetBehavior();
randomValue = 0;
const listeningAt = now => avatarBehavior(now, {listening: 1});
assert.deepEqual(listeningAt(0).blink, [0, 0]);
assert.deepEqual(listeningAt(2790).blink, [0, 0]);
assert.equal(listeningAt(2865).blink[0], 1);
assert.deepEqual(listeningAt(3000).blink, [0, 0]);
assert.equal(listeningAt(3085).blink[0], 1);
for (const emotion of ["sleepy", "wink", "happy"]) {
  currentEmotions = {[emotion]: 1};
  assert.deepEqual(listeningAt(3085).blink, [0, 0]);
  currentEmotions = {};
  assert.deepEqual(listeningAt(4000).blink, [0, 0]);
  assert.equal(listeningAt(6865).blink[0], 1);
}
randomValue = .99;
resetBehavior();
listeningAt(0);
assert.deepEqual(listeningAt(5400).blink, [0, 0]);
assert.equal(listeningAt(5538).blink[0], 1);
assert.deepEqual(listeningAt(5758).blink, [0, 0]);
for (const operational_state of ["thinking", "generating", "executing"]) {
  const look = avatarBehavior(6000, {[operational_state]: 1});
  assert(look.x > 0 && look.y < 0);
}

// Drive the real render path through state changes with an active audio sample.
clock = 60000;
nextFrame = previousDraw = null;
resetBehavior();
style.show_mouth = true;
apply({...initial, operational_state: "thinking"});
const activeAudio = {currentTime: 10.031};
startAudioLipSync(playback, activeAudio, 10, () => assert.fail("Unexpected retirement"));
const leftEye = () => operations.find(op => op[0] === "main" && op[1] === "translate"
  && op[2] > 60 && op[2] < 100 && op[3] > 95 && op[3] < 120).slice(2);
frame(60500);
const thinkingEye = leftEye();
assert(thinkingEye[0] > 120 - 39 && thinkingEye[1] < 110);
assert.equal(proceduralMouth()[0][5], 10);
apply({...initial, operational_state: "listening"});
frame(60500);
assert.deepEqual(leftEye(), thinkingEye);
frame(60600);
assert(leftEye()[0] < thinkingEye[0] && leftEye()[0] > 120 - 39);
frame(61000);
const listeningEye = leftEye();
assert.deepEqual(listeningEye, [120 - 39, 108.8]);
assert.equal(proceduralMouth()[0][5], 10);
const speaking = {...initial, operational_state: "speaking", speaking: true};
apply(speaking);
frame(61500);
assert.deepEqual(leftEye(), [120 - 39, 110]);
assert.equal(proceduralMouth()[0][5], 10);
assert.deepEqual(JSON.parse($("contract").textContent), speaking);

packManifest = layeredManifest;
style.render_mode = "pack";
apply({...initial, operational_state: "idle"});
frame(62000);
frame(63000);
assert(operations.some(op => op[0] === "main" && op[1] === "scale"
  && op[2] === 1 && op[3] > .98 && op[3] < 1));
assert(operations.some(op => op[0] === "main" && op[1] === "scale"
  && op[2] === 1 && Math.abs(op[3] * 6 - 16.6) < 1e-9));

media.matches = true;
listeners["media-change"]();
assert.deepEqual(avatarBehavior(63000, {idle: 1}), stillBehavior);
assert.deepEqual(avatarBehavior(68000, {thinking: 1}), stillBehavior);
style.render_mode = "eyes";
frame(64000);
const reducedFrame = operations;
frame(68500);
assert.deepEqual(operations, reducedFrame);
assert.equal(proceduralMouth()[0][5], 10);
activeAudio.currentTime = 10.06;
frame(68600);
assert.equal(proceduralMouth().length, 0);
media.matches = false;
listeners["media-change"]();
stopAudioLipSync(playback.playback_id);
randomValue = .5;
nextFrame = previousDraw = null;
style.show_mouth = false;

// Returning from a hidden tab drops cached samples and fetches a fresh offset.
(async () => {
  const prior = {...initial, operational_state: "listening"};
  apply(prior);
  globalThis.fetch = async (route, options) => {
    assert.equal(route, "/api/lip-sync/demo");
    assert.equal(options.method, "POST");
    return {ok: true, json: async () => ({track: {...playback, playback_id: "d".repeat(32),
      duration_ms: 2500, amplitudes: [...Array(10).fill(1), ...Array(90).fill(0)]}})};
  };
  await $("lip-sync-demo").onclick();
  const demoStart = lipTrack.anchor;
  frame(demoStart + 100);
  assert.equal($("speaking").checked, true);
  assert.equal(JSON.parse($("contract").textContent).operational_state, "speaking");
  assert.equal(proceduralMouth()[0][5], 12);
  assert.equal(speakingBars().length, 0);
  assert.equal(style.show_mouth, false);
  assert.equal(contract, prior);
  frame(demoStart + 400);
  assert.equal(proceduralMouth().length, 0);
  assert.equal($("speaking").checked, true);
  frame(demoStart + 2501);
  assert.deepEqual(JSON.parse($("contract").textContent), prior);
  assert.equal($("speaking").checked, false);

  let requests = 0;
  globalThis.fetch = async route => {
    assert.equal(route, "/api/lip-sync");
    requests++;
    return {ok: true, json: async () => ({track: {...playback, playback_id: "e".repeat(32), elapsed_ms: 66}})};
  };
  lipPolling = true;
  document.visibilityState = "hidden";
  listeners.visibilitychange();
  assert.equal(lipTrack, null);
  document.visibilityState = "visible";
  listeners.visibilitychange();
  await new Promise(setImmediate);
  assert.deepEqual([...timers.values()].map(timer => timer.delay), [100]);
  clearTimeout(lipTimer);
  assert.equal(requests, 1);
  assert.equal(lipTrack.playback_id, "e".repeat(32));
  // The response reports 66 ms. Only advancing the fake clock reaches the 75 ms sample.
  assert.equal(mouthOpening(performance.now()), 0);
  clock += 9;
  assert.equal(mouthOpening(performance.now()), .4);

  // Real editor handlers share the same confirmed style snapshots as Undo/Redo.
  styleWrites = Promise.resolve();
  style = studioPayload.style;
  packManifest = {...layeredManifest, layer_contract: normalizedEdited,
    layerByRole: layerIndex(normalizedEdited)};
  let serverLayers = {}, rejectEdit = false;
  globalThis.fetch = async (route, options) => {
    assert.equal(route, "/api/style");
    const body = JSON.parse(options.body);
    if (body.layer_edits) {
      assert.equal(body.pack_id, "robot");
      if (rejectEdit) return {ok: false};
      for (const [id, values] of Object.entries(body.layer_edits)) {
        if (values === null) delete serverLayers[id];
        else serverLayers[id] = {...serverLayers[id], ...values};
      }
    } else {
      serverLayers = body.reset_layers ? {} : structuredClone(body.layer_overrides);
    }
    return {ok: true, json: async () => ({...studioPayload, layer_overrides: structuredClone(serverLayers)})};
  };
  acceptStyle(studioPayload);
  assert.equal($("layer-editor").hidden, false);
  const speech = layerRows.get("speech");
  const anchorX = speech.sliders[0].input;
  anchorX.value = "0.7";
  anchorX.oninput();
  assert.deepEqual(serverLayers, {});
  assert.equal(styleHistory.peek(-1), undefined);
  assert.deepEqual(effectiveLayers().byRole.get("speaking_mouth").base.anchor, [.7, .9]);
  currentPad = [.3, .8, -.6];
  operations = [];
  assert(drawPack(3100, 0, blinkPose, 0, undefined, .5));
  assert(operations.some(op => op[1] === "translate" && Math.abs(op[2] - 168) < 1e-8 && op[3] === 216));
  assert(operations.some(op => op[1] === "scale" && Math.abs(op[3] - 11.5 / 6) < 1e-8));
  assert(operations.some(op => op[1] === "rotate" && op[2] !== 0));
  frame(clock + 20);
  assert(operations.some(op => op[0] === "editor-preview" && op[1] === "drawImage" && op[2] === mockCanvas));
  editorOnly = true;
  frame(clock + 30);
  assert(operations.some(op => op[0] === "editor-preview" && op[1] === "drawImage" && op[2] === url("base")));
  assert(!operations.some(op => op[0] === "main"));
  editorOnly = false;
  anchorX.onchange();
  await styleWrites;
  assert.deepEqual(serverLayers.speech.anchor, [.7, .9]);
  $("style-undo").onclick();
  await styleWrites;
  assert.deepEqual(effectiveLayers().byRole.get("speaking_mouth").base.anchor, [.6, .9]);
  $("style-redo").onclick();
  await styleWrites;
  assert.deepEqual(effectiveLayers().byRole.get("speaking_mouth").base.anchor, [.7, .9]);
  const beforeOrder = effectiveLayers().slots.map(layer => layer.layer_id);
  speech.up.onclick();
  await styleWrites;
  assert.equal(effectiveLayers().slots.indexOf(effectiveLayers().byRole.get("speaking_mouth")),
    beforeOrder.indexOf("speech") + 1);
  speech.visible.checked = false;
  speech.visible.onchange();
  await styleWrites;
  assert.equal(effectiveLayers().byRole.get("speaking_mouth").base.visible, false);
  speech.reset.onclick();
  await styleWrites;
  assert.equal(effectiveLayers().byRole.get("speaking_mouth").base.visible, true);
  assert(!Object.hasOwn(serverLayers, "speech"));
  $("reset-layers").onclick();
  await styleWrites;
  assert.deepEqual(serverLayers, {});
  rejectEdit = true;
  anchorX.value = "0.1";
  anchorX.oninput();
  anchorX.onchange();
  await styleWrites;
  assert.equal(Number(anchorX.value), .6);
  assert.match($("style-status").textContent, /No se pudo/);

  for (const [name, active, animated] of [["desktop", 11, 9], ["embedded", 10, 8], ["lite", 9, 7]]) {
    applyStyle({...studioPayload, style: {...studioPayload.style, performance_profile: name}}, false);
    assert.match($("layer-budget").textContent, new RegExp(active + " capas activas / " + animated + " animadas"));
    assert.equal(layerRows.get("behind").status.hidden, name === "desktop");
    assert.equal(layerRows.get("brows").status.hidden, name === "desktop");
  }
  const limits = new Map();
  const fullPlan = effectiveLayers().slots.filter(layer => layerPolicy.animated_roles.includes(layer.role)
    || layer.role === "status_indicator");
  const capped = capLayerPlan(fullPlan, layerBudget(), limits);
  assert(capped.plan.length <= 9);
  assert(capped.plan.some(layer => layer.role === "status_indicator"));
  assert([...limits.values()].some(flags => flags.has("omitted")));
  assert([...limits.values()].some(flags => flags.has("frozen")));
})().catch(error => { console.error(error); process.exitCode = 1; });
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

    def test_profile_persistence_switch_reset_and_import(self):
        import shutil
        install_pack(self.packs_dir)
        shutil.copytree(self.packs_dir / "robot", self.packs_dir / "other")
        self.assertEqual(200, self.post_style({"render_mode": "pack", "pack_id": "robot"})[0])
        self.assertEqual(200, self.post_style({"left_color": "#123456", "eye_scale": 1.3,
                                              "show_fps": True})[0])
        self.assertEqual(200, self.post_style({"render_mode": "pack", "pack_id": "other"})[0])
        self.assertEqual(200, self.post_style({"glow": 0.9})[0])
        style = json.loads(self.post_style({"render_mode": "pack", "pack_id": "robot"})[2])["style"]
        self.assertEqual("#123456", style["left_color"])
        self.assertEqual(1.3, style["eye_scale"])
        with FaceSimulatorServer(self.server.config) as second:
            self.assertEqual(style, second.style.to_dict())
        self.assertEqual(200, self.post_style({"reset_pack_style": True})[0])
        status, headers, raw = self.request("GET", "/api/style/profile/export", all_headers=True)
        self.assertEqual(200, status)
        self.assertIn("attachment", headers["Content-Disposition"])
        profile = json.loads(raw)
        self.assertEqual(1, profile["pack_overrides"]["robot"]["eye_scale"])
        self.assertEqual(0.9, profile["pack_overrides"]["other"]["glow"])
        self.assertTrue(profile["active_style"]["show_fps"])
        self.assertNotIn(str(self.packs_dir), raw.decode())
        profile["active_style"]["pack_id"] = "absent"
        profile["pack_overrides"]["absent"] = {"eye_scale": 1.2}
        headers = {"Content-Type": "application/json", "Origin": self.server.url}
        status, _, raw = self.request("POST", "/api/style/profile/import", json.dumps(profile), headers)
        self.assertEqual(200, status)
        self.assertEqual(["absent"], json.loads(raw)["warnings"])
        self.assertEqual("eyes", json.loads(raw)["style"]["render_mode"])
        before = self.request("GET", "/api/style/profile/export")[2]
        for invalid in (b"{", json.dumps(profile | {"schema_version": "9"}).encode(),
                        json.dumps(profile | {"pack_overrides": {"../escape": {}}}).encode(),
                        b"x" * (128 * 1024 + 1)):
            self.assertEqual(400, self.request("POST", "/api/style/profile/import", invalid, headers)[0])
        self.assertEqual(400, self.request("POST", "/api/style/profile/import", json.dumps(profile),
                                         headers | {"Origin": "null"})[0])
        self.assertEqual(before, self.request("GET", "/api/style/profile/export")[2])

    def test_named_crud_and_preview_dry_run(self):
        install_pack(self.packs_dir)
        self.post_style({"render_mode": "pack", "pack_id": "robot", "glow": 0.7})
        headers = {"Content-Type": "application/json", "Origin": self.server.url}
        base = "/api/style/profile/"
        def post(action, payload, origin=headers):
            return self.request("POST", base + action, json.dumps(payload), origin)

        name = {"pack_id": "robot", "name": "Mi perfil"}
        self.assertEqual(200, post("save", name)[0])
        self.post_style({"glow": 0.1})
        self.assertEqual(0.7, json.loads(post("apply", name)[2])["style"]["glow"])
        self.assertEqual(400, post("delete", name, headers | {"Origin": "null"})[0])
        self.assertEqual(400, post("apply", name | {"pack_id": "other"})[0])
        before = self.server.store.path.read_bytes()
        active = self.server.style
        profile = json.loads(before)
        profile["named_profiles"]["missing"] = {"Otro": {"glow": 0.2}}
        status, _, result = post("preview", profile)
        self.assertEqual(200, status)
        self.assertEqual(["robot"], json.loads(result)["present_packs"])
        self.assertEqual(["missing"], json.loads(result)["missing_packs"])
        self.assertEqual(2, json.loads(result)["named_profiles"])
        self.assertEqual(before, self.server.store.path.read_bytes())
        self.assertEqual(active, self.server.style)
        self.assertEqual(400, post("preview", profile, headers | {"Origin": "null"})[0])
        self.assertEqual(400, post("preview", profile | {"named_profiles": {"../bad": {}}})[0])
        self.assertEqual(200, post("delete", name)[0])
        self.assertEqual([], json.loads(self.request("GET", STYLE_PATH)[2])["named_profiles"])

    def test_companion_read_only_route(self):
        status, headers, html = self.request("GET", "/companion", all_headers=True)
        self.assertEqual(200, status)
        self.assertEqual("no-store", headers["Cache-Control"])
        self.assertEqual("nosniff", headers["X-Content-Type-Options"])
        self.assertIn("script-src 'self'", headers["Content-Security-Policy"])
        self.assertIn(b'<canvas width="240" height="240"', html)
        self.assertNotIn(b'id="style-title"', html)
        script = self.request("GET", "/assets/companion.js")[2]
        self.assertNotIn(b"innerHTML", script)
        self.assertIn(b"dockPollExpression", script)
        self.assertIn(b"dockPollStyle", script)
        self.assertEqual(400, self.request("GET", "/companion", headers={"Host": "bad"})[0])

    def test_style_api_validates_presets_and_partial_changes_independently(self) -> None:
        expression = self.request("GET", EXPRESSION_PATH)[2]
        status, _, body = self.request("GET", STYLE_PATH)
        self.assertEqual(200, status)
        self.assertEqual({
            "style": FACE_STYLE_PRESETS["cyber_cyan"].to_dict(), "layer_overrides": {},
            "presets": list(FACE_STYLE_PRESETS), "shapes": list(EYE_SHAPES), "packs": [],
            "eyewear_styles": list(EYEWEAR_STYLES), "headwear_styles": list(HEADWEAR_STYLES),
            "performance_profiles": ["desktop", "embedded", "lite"],
            "named_profiles": [],
            "packs_diagnostics": {"directory_status": "ready", "valid_count": 0,
                                  "invalid_count": 0, "codes": []},
        }, json.loads(body))
        self.assertEqual(400, self.post_style({"pack_tint_enabled": 1})[0])
        status, _, body = self.post_style({"pack_tint_enabled": True})
        self.assertEqual(200, status)
        self.assertTrue(json.loads(body)["style"]["pack_tint_enabled"])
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

    def test_layer_edit_persistence_profiles_import_and_reset(self):
        directory = install_pack(self.packs_dir)
        manifest = {
            "schema_version": "2.0", "name": "Layer editor",
            "layers": {"base": "face.png", "brows": "face.png"},
            "layer_contract": {"version": "1.0", "layers": [
                {"layer_id": "face-art", "role": "base", "base": {"scale": 0.8}},
            ]},
        }
        (directory / "pack.json").write_text(json.dumps(manifest), encoding="utf-8")
        before_manifest = self.request("GET", "/api/packs/robot")[2]
        self.assertEqual(200, self.post_style({"render_mode": "pack", "pack_id": "robot"})[0])
        body = {"pack_id": "robot", "layer_edits": {"face-art": {"z_index": -99, "visible": False,
                "anchor": [0.2, 0.9], "pivot": [0.1, 0.7], "scale": 1.4}, "brows": {"scale": 0.8}}}
        status, _, raw = self.post_style(body)
        self.assertEqual(200, status)
        self.assertEqual(body["layer_edits"], json.loads(raw)["layer_overrides"])
        status, _, raw = self.post_style({"pack_id": "robot", "layer_edits": {"brows": {"visible": False}}})
        self.assertEqual(200, status)
        updated = body["layer_edits"] | {"brows": {"scale": 0.8, "visible": False}}
        self.assertEqual(updated, json.loads(raw)["layer_overrides"])
        exported_path = "/api/style/profile/export"
        headers = {"Content-Type": "application/json", "Origin": self.server.url}

        def post_profile(action, values):
            return self.request("POST", "/api/style/profile/" + action, json.dumps(values), headers)

        name = {"pack_id": "robot", "name": "Mi pose"}
        self.assertEqual(200, post_profile("save", name)[0])
        saved = self.request("GET", exported_path)[2]
        exported = json.loads(saved)
        self.assertEqual(updated, exported["pack_overrides"]["robot"]["layer_overrides"])
        self.assertEqual(updated, exported["named_profiles"]["robot"]["Mi pose"]["layer_overrides"])
        for invalid in ({"pack_id": "other", "layer_edits": {"brows": {"scale": 1}}},
                        {"pack_id": "robot", "layer_edits": {"base": {"visible": True}}},
                        {"pack_id": "robot", "layer_edits": {"face-art": {"z_index": 101}}},
                        {"pack_id": "robot", "reset_layers": 1}):
            self.assertEqual(400, self.post_style(invalid)[0])
            self.assertEqual(saved, self.request("GET", exported_path)[2])

        self.assertEqual(200, self.post_style({"render_mode": "eyes"})[0])
        self.assertEqual({}, json.loads(self.request("GET", STYLE_PATH)[2])["layer_overrides"])
        self.assertEqual(400, self.post_style(body)[0])
        status, _, raw = self.post_style({"render_mode": "pack", "pack_id": "robot"})
        self.assertEqual(200, status)
        self.assertEqual(updated, json.loads(raw)["layer_overrides"])
        status, _, raw = self.post_style({"pack_id": "robot", "layer_edits": {"face-art": None}})
        self.assertEqual(200, status)
        self.assertEqual({"brows": updated["brows"]}, json.loads(raw)["layer_overrides"])
        status, _, raw = self.post_style({"pack_id": "robot", "reset_layers": True})
        self.assertEqual(200, status)
        reset = json.loads(raw)
        self.assertEqual({}, reset["layer_overrides"])
        self.assertEqual(200, post_profile("apply", name)[0])
        self.assertEqual(updated, json.loads(self.request("GET", STYLE_PATH)[2])["layer_overrides"])
        status, _, raw = self.post_style(reset["style"] | {"layer_overrides": {}})
        self.assertEqual(200, status)
        self.assertEqual({}, json.loads(raw)["layer_overrides"])
        before_preview = self.server.store.path.read_bytes()
        status, _, raw = post_profile("preview", exported)
        self.assertEqual(200, status)
        summary = json.loads(raw)
        self.assertEqual((2, 2), (summary["layer_overrides"], summary["named_layer_overrides"]))
        exported["pack_overrides"]["robot"]["layer_overrides"]["unknown"] = {"visible": True}
        self.assertEqual(400, post_profile("preview", exported)[0])
        self.assertEqual(400, post_profile("import", exported)[0])
        self.assertEqual(before_preview, self.server.store.path.read_bytes())
        self.assertEqual(200, post_profile("import", json.loads(saved))[0])
        self.assertEqual(updated, json.loads(self.request("GET", STYLE_PATH)[2])["layer_overrides"])
        self.assertEqual(before_manifest, self.request("GET", "/api/packs/robot")[2])
        self.assertNotIn(b'id="layer-editor"', self.request("GET", "/companion")[2])

    def test_performance_profile_and_layered_api(self):
        for profile in ("embedded", "lite", "desktop"):
            status, _, raw = self.post_style({"performance_profile": profile})
            self.assertEqual(200, status)
            style = json.loads(raw)["style"]
            self.assertEqual(profile, style["performance_profile"])
            self.assertEqual("cyber_cyan", style["preset"])
        self.assertEqual(200, self.post_style({"performance_profile": "lite"})[0])
        self.assertEqual("lite", json.loads(self.post_style({"preset": "lofi_dev"})[2])
                         ["style"]["performance_profile"])
        before = self.request("GET", STYLE_PATH)[2]
        for profile in ("unknown", [], True, None):
            self.assertEqual(400, self.post_style({"performance_profile": profile})[0])
        self.assertEqual(before, self.request("GET", STYLE_PATH)[2])
        directory = install_pack(self.packs_dir)
        (directory / "pack.json").write_text(json.dumps({
            "schema_version": "2.0", "name": "Layers",
            "layers": {"sclera": "face.png", "iris": "speaking/open mouth.svg",
                       "speaking_mouth": "face.png"},
            "emotion_overrides": {"happy": {"sprite": "face.png"}},
            "motion": {"max_brow_tilt_deg": 0},
        }), encoding="utf-8")
        raw = self.post_style({"render_mode": "pack", "pack_id": "robot"})[2]
        metadata, = json.loads(raw)["packs"]
        self.assertEqual("layered", metadata["render_mode"])
        self.assertEqual("2.0", metadata["schema_version"])
        self.assertEqual("/api/packs/robot/sprites/face.png", metadata["layers"]["sclera"])
        manifest = json.loads(self.request("GET", "/api/packs/robot")[2])
        self.assertEqual(metadata["motion"], manifest["motion"])
        self.assertEqual(metadata["emotion_overrides"], manifest["emotion_overrides"])
        self.assertEqual(metadata["layer_contract"], manifest["layer_contract"])
        self.assertEqual("1.0", manifest["layer_contract"]["version"])
        self.assertEqual({"sclera", "iris", "speaking_mouth", "sprite"},
                         {layer["layer_id"] for layer in manifest["layer_contract"]["layers"]})
        status, headers, body = self.request("GET", manifest["layers"]["iris"], all_headers=True)
        self.assertEqual(200, status)
        self.assertEqual(SVG, body)
        self.assertEqual("nosniff", headers["X-Content-Type-Options"])
        self.assertEqual("no-store", headers["Cache-Control"])
        self.assertEqual(404, self.request("GET", "/api/packs/robot/sprites/unlisted.png")[0])
        (directory / "face.png").unlink()
        self.assertEqual("eyes", json.loads(self.request("GET", STYLE_PATH)[2])["style"]["render_mode"])

    def test_refined_pack_manifest_and_semantic_assets_are_served(self) -> None:
        directory = install_pack(self.packs_dir)
        for filename in ("mouth.svg", "status.svg", "alert.svg", "happy-lite.svg"):
            (directory / filename).write_bytes(SVG)
        (directory / "pack.json").write_text(json.dumps({
            "schema_version": "2.0", "name": "Refined",
            "layers": {"base": "face.png", "mouth": "mouth.svg",
                       "speaking_mouth": "speaking/open mouth.svg", "status_indicator": "status.svg"},
            "emotion_overrides": {
                "alert": {"layers": {"status_indicator": "alert.svg"}},
                "happy": {"lite_sprite": "happy-lite.svg"},
            },
        }), encoding="utf-8")
        status, _, raw = self.post_style({"render_mode": "pack", "pack_id": "robot",
                                         "performance_profile": "lite"})
        self.assertEqual(200, status)
        pack, = json.loads(raw)["packs"]
        manifest = json.loads(self.request("GET", "/api/packs/robot")[2])
        self.assertEqual(pack["layers"], manifest["layers"])
        self.assertEqual(pack["emotion_overrides"], manifest["emotion_overrides"])
        for url in (manifest["layers"]["mouth"], manifest["layers"]["speaking_mouth"],
                    manifest["layers"]["status_indicator"],
                    manifest["emotion_overrides"]["alert"]["status_indicator"],
                    manifest["emotion_overrides"]["happy"]["lite_sprite"]):
            self.assertEqual(SVG, self.request("GET", url)[2])
        (directory / "alert.svg").write_text("<svg><script/></svg>", encoding="utf-8")
        self.assertEqual(404, self.request("GET", manifest["emotion_overrides"]["alert"]
                                          ["status_indicator"])[0])

    def test_pack_metadata_selection_and_degradation(self) -> None:
        status, _, body = self.post_style({"render_mode": "pack", "pack_id": "missing"})
        self.assertEqual(200, status)
        self.assertEqual("eyes", json.loads(body)["style"]["render_mode"])
        directory = install_pack(self.packs_dir)
        status, _, body = self.post_style({"render_mode": "pack", "pack_id": "robot"})
        self.assertEqual(200, status)
        data = json.loads(body)
        self.assertEqual("pack", data["style"]["render_mode"])
        metadata, = data["packs"]
        self.assertEqual({
            "pack_id": "robot", "name": "Robot 01", "emotions_available": ["neutral"],
            "has_speaking_variants": True,
        }, {key: metadata[key] for key in (
            "pack_id", "name", "emotions_available", "has_speaking_variants",
        )})
        self.assertEqual("flat", metadata["render_mode"])
        self.assertEqual("1.0", metadata["schema_version"])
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
