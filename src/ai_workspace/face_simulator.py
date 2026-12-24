"""Local loopback simulator for expressions, face styles and Character Packs."""

from __future__ import annotations

from dataclasses import dataclass, replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
from pathlib import Path
import socket
from socketserver import TCPServer
from threading import Lock
from types import MappingProxyType
from urllib.parse import quote, unquote

from .face_style import (
    DEFAULT_PACKS_DIR,
    EYE_SHAPES,
    EYEWEAR_STYLES,
    FACE_STYLE_PRESETS,
    HEADWEAR_STYLES,
    STYLE_RANGES,
    CharacterPackRegistry,
    FaceStyleConfig,
    FaceStyleError,
)

from .voice_emotion import (
    EMOTION_CATALOG,
    OPERATIONAL_STATES,
    ExpressionStateContract,
    create_expression_state,
)


DEFAULT_FACE_HOST = "127.0.0.1"
DEFAULT_FACE_PORT = 8766
MAX_EXPRESSION_BYTES = 1024
_EXPRESSION_PATH = "/api/expression"
_STYLE_PATH = "/api/style"
_PACKS_PATH = "/api/packs/"
_MAX_STYLE_BYTES = 1024
_DEFAULT_EXPRESSION = create_expression_state(operational_state="idle")


# PAD is presentation metadata, never part of ExpressionStateContract v1.0.
PadVector = tuple[float, float, float]
_NEUTRAL_PAD: PadVector = (0.0, 0.0, 0.0)
EMOTION_PAD = MappingProxyType({
    "neutral": _NEUTRAL_PAD,
    "happy": (0.85, 0.45, 0.45),
    "excited": (0.95, 0.9, 0.65),
    "curious": (0.35, 0.5, 0.15),
    "thinking": (0.05, -0.1, 0.3),
    "focused": (0.2, 0.35, 0.75),
    "surprised": (0.1, 0.95, -0.55),
    "concerned": (-0.55, 0.4, -0.35),
    "empathetic": (0.45, -0.2, 0.1),
    "sad": (-0.8, -0.55, -0.65),
    "wink": (0.7, 0.25, 0.55),
    "confused": (-0.35, 0.3, -0.6),
    "serious": (-0.15, 0.2, 0.65),
    "sleepy": (0.05, -0.95, -0.4),
    "alert": (-0.25, 0.85, 0.5),
})


def emotion_pad(emotion: object) -> PadVector:
    """Return the closed-catalog PAD vector, otherwise the neutral vector."""
    return EMOTION_PAD.get(emotion, _NEUTRAL_PAD) if type(emotion) is str else _NEUTRAL_PAD


def interpolate_pad(current: PadVector, target: PadVector, t: float) -> PadVector:
    """Interpolate bounded PAD coordinates with a monotonic cubic ease-out."""
    if not math.isfinite(t):
        raise ValueError("PAD progress must be finite")
    progress = max(0.0, min(1.0, t))
    eased = 1.0 - (1.0 - progress) ** 3
    if len(current) != 3 or len(target) != 3 or any(
        not math.isfinite(value) or not -1.0 <= value <= 1.0
        for value in (*current, *target)
    ):
        raise ValueError("PAD coordinates must be finite and bounded")
    if progress == 0.0:
        return current
    if progress == 1.0:
        return target
    p, a, d = (start + (end - start) * eased for start, end in zip(current, target))
    return (p, a, d)


class FaceSimulatorError(ValueError):
    """Invalid local simulator configuration."""


@dataclass(frozen=True, slots=True)
class FaceSimulatorConfig:
    host: str = DEFAULT_FACE_HOST
    port: int = DEFAULT_FACE_PORT
    expression: ExpressionStateContract = _DEFAULT_EXPRESSION
    style: FaceStyleConfig = FACE_STYLE_PRESETS["cyber_cyan"]
    packs_dir: Path | str = DEFAULT_PACKS_DIR

    def __post_init__(self) -> None:
        if type(self.host) is not str or self.host not in ("127.0.0.1", "::1"):
            raise FaceSimulatorError("host must be 127.0.0.1 or ::1")
        if type(self.port) is not int or not 0 <= self.port <= 65535:
            raise FaceSimulatorError("port is outside the allowed range")
        if type(self.expression) is not ExpressionStateContract:
            raise FaceSimulatorError("initial expression is invalid")
        if type(self.style) is not FaceStyleConfig:
            raise FaceSimulatorError("initial style is invalid")
        if not isinstance(self.packs_dir, (str, Path)):
            raise FaceSimulatorError("packs directory is invalid")

    @property
    def url_host(self) -> str:
        return "[::1]" if self.host == "::1" else self.host

    def to_dict(self) -> dict[str, object]:
        """Return the validated startup configuration without opening a socket."""
        packs = CharacterPackRegistry(self.packs_dir)
        return {
            "host": self.host,
            "port": self.port,
            "expression": self.expression.to_dict(),
            "style": packs.effective_style(self.style).to_dict(),
            "packs_count": len(packs.list_packs()),
        }


def _unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate JSON fields")
    return fields


def _parse_expression(body: bytes) -> ExpressionStateContract:
    data = json.loads(body.decode("utf-8"), object_pairs_hook=_unique_fields)
    if type(data) is not dict or "operational_state" not in data:
        raise ValueError("invalid expression fields")
    if type(data.get("emotion", "neutral")) is not str:
        raise ValueError("invalid emotion type")
    # JSON.stringify emits integers for the endpoints of the intensity slider.
    if type(data.get("intensity")) is int and data["intensity"] in (0, 1):
        data["intensity"] = float(data["intensity"])
    return ExpressionStateContract.from_dict(_DEFAULT_EXPRESSION.to_dict() | data)


def _parse_style(body: bytes, current: FaceStyleConfig) -> FaceStyleConfig:
    """Apply a preset or partial style fields to the current style."""
    data = json.loads(body.decode("utf-8"), object_pairs_hook=_unique_fields)
    if type(data) is not dict:
        raise FaceStyleError("invalid style fields")
    preset = data.get("preset")
    baseline = FACE_STYLE_PRESETS.get(preset, current) if type(preset) is str else current
    style = FaceStyleConfig.from_dict(baseline.to_dict() | data)
    reference = FACE_STYLE_PRESETS.get(style.preset)
    if reference is not None and replace(
        style, render_mode="eyes", pack_id=None
    ) != reference:
        style = replace(style, preset="custom")
    return style


class _FaceRequestHandler(BaseHTTPRequestHandler):
    server: FaceSimulatorServer
    timeout = 3

    def log_message(self, format: str, *args: object) -> None:
        # Request data never belongs in simulator logs.
        pass

    def send_error(
        self, code: int, message: str | None = None, explain: str | None = None
    ) -> None:
        self._json(code, {"error": "invalid request"})

    def _send(self, status: int, content_type: str, body: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if content_type.startswith("image/"):
            self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        if content_type == "image/svg+xml":
            policy = "default-src 'none'; style-src 'unsafe-inline'"
        else:
            policy = (
                "default-src 'none'; script-src 'unsafe-inline'; "
                "style-src 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'"
            )
            if content_type.startswith("text/html"):
                policy += "; img-src 'self'"
        self.send_header("Content-Security-Policy", policy)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status: int, data: dict[str, object]) -> None:
        self._send(status, "application/json", json.dumps(data).encode("ascii"))

    def _valid_authority(self) -> bool:
        # Reject browser requests to aliases, including DNS rebinding.
        authorities = [self.server.authority]
        if self.server.server_port == 80:
            authorities.append(self.server.config.url_host)
        return any(self.headers.get_all("Host") == [host] for host in authorities)

    def do_GET(self) -> None:
        if not self._valid_authority():
            self.send_error(400)
        elif self.path == "/":
            self._send(200, "text/html; charset=utf-8", _HTML)
        elif self.path == _EXPRESSION_PATH:
            self._json(200, self.server.expression.to_dict())
        elif self.path == _STYLE_PATH:
            self._send_style(self.server.style)
        elif self.path.startswith(_PACKS_PATH):
            self._serve_pack(self.path.removeprefix(_PACKS_PATH))
        else:
            self.send_error(404)

    def do_POST(self) -> None:
        if not self._valid_authority():
            self.send_error(400)
            return
        if self.path not in (_EXPRESSION_PATH, _STYLE_PATH):
            self.send_error(404)
            return
        limit = _MAX_STYLE_BYTES if self.path == _STYLE_PATH else MAX_EXPRESSION_BYTES
        origins = self.headers.get_all("Origin")
        lengths = self.headers.get_all("Content-Length", [])
        if (
            (origins is not None and origins != [self.server.url])
            or self.headers.get_all("Transfer-Encoding") is not None
            or self.headers.get_content_type() != "application/json"
            or len(lengths) != 1
            or not lengths[0].isascii()
            or not lengths[0].isdecimal()
            or len(lengths[0]) > len(str(limit))
        ):
            self.send_error(400)
            return
        size = int(lengths[0])
        if not 0 < size <= limit:
            self.send_error(400)
            return
        try:
            body = self.rfile.read(size)
            if len(body) != size:
                raise ValueError("incomplete request")
            if self.path == _STYLE_PATH:
                with self.server.style_lock:
                    style = _parse_style(body, self.server.style)
                    # A valid slug with an unavailable pack degrades to eyes.
                    # Malformed style fields are rejected during parsing.
                    style = self.server.packs.effective_style(style)
                    self.server.style = style
                self._send_style(style)
                return
            expression = _parse_expression(body)
        except (ValueError, RecursionError, TimeoutError):
            self.send_error(400)
            return
        # Replacing a single immutable contract also gives GET a coherent snapshot.
        self.server.expression = expression
        self._json(200, expression.to_dict())


    def _send_style(self, style: FaceStyleConfig) -> None:
        self._json(200, self._style_payload(style))

    def _style_payload(self, style: FaceStyleConfig) -> dict[str, object]:
        packs = self.server.packs.list_packs()
        if style.render_mode == "pack" and all(pack.pack_id != style.pack_id for pack in packs):
            style = replace(style, render_mode="eyes", pack_id=None)
        return {
            "style": style.to_dict(),
            "presets": list(FACE_STYLE_PRESETS),
            "shapes": EYE_SHAPES,
            "eyewear_styles": EYEWEAR_STYLES,
            "headwear_styles": HEADWEAR_STYLES,
            "packs": [pack.to_dict() for pack in packs],
        }

    def _serve_pack(self, path: str) -> None:
        pack_id, *parts = path.split("/")
        if not parts:
            pack = self.server.packs.load(pack_id)
            if pack is None:
                self.send_error(404)
                return
            prefix = f"{_PACKS_PATH}{pack_id}/sprites/"
            sprites = {emotion: pack.resolve_sprite(emotion) for emotion in EMOTION_CATALOG}
            speaking = {
                emotion: pack.resolve_sprite(emotion, speaking=True) for emotion in EMOTION_CATALOG
            }
            self._json(200, {
                "sprites": {emotion: prefix + quote(filename) for emotion, filename in sprites.items()},
                "speaking_sprites": {
                    emotion: prefix + quote(filename)
                    for emotion, filename in speaking.items()
                    if filename != sprites[emotion]
                },
            })
            return

        if len(parts) < 2 or parts[0] != "sprites":
            self.send_error(404)
            return
        try:
            segments = [unquote(part, errors="strict") for part in parts[1:]]
        except UnicodeError:
            self.send_error(400)
            return
        if any("/" in segment for segment in segments):
            self.send_error(400)
            return
        sprite = self.server.packs.read_sprite(pack_id, "/".join(segments))
        if sprite is None:
            self.send_error(404)
            return
        content_type, body = sprite
        self._send(200, content_type, body)


class FaceSimulatorServer(ThreadingHTTPServer):
    """Serve the face and its current expression on literal loopback only."""

    request_handler = _FaceRequestHandler

    def __init__(self, config: FaceSimulatorConfig) -> None:
        self.config = config
        self.expression = config.expression
        self.packs = CharacterPackRegistry(config.packs_dir)
        self.style = self.packs.effective_style(config.style)
        self.style_lock = Lock()
        if config.host == "::1":
            self.address_family = socket.AF_INET6
        try:
            super().__init__((config.host, config.port), self.request_handler)
        except OSError:
            raise FaceSimulatorError("could not bind the local simulator") from None

    def server_bind(self) -> None:
        # HTTPServer.server_bind does a reverse hostname lookup via getfqdn().
        # The literal address is sufficient and avoids any DNS dependency.
        TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]

    @property
    def authority(self) -> str:
        return f"{self.config.url_host}:{self.server_port}"

    @property
    def url(self) -> str:
        suffix = f":{self.server_port}" if self.server_port != 80 else ""
        return f"http://{self.config.url_host}{suffix}"


_FACE_TEMPLATE = (
    """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Digital eyes | IA Personal</title>
<style>
:root { color-scheme: dark; font: 15px system-ui, sans-serif; color: #e6fbff; }
body { margin: 0; background: #101619; }
main { max-width: 920px; margin: auto; padding: 28px 20px; }
h1 { margin: 0 0 22px; font-size: 1.5rem; }
h2 { margin: 0 0 9px; font-size: 1rem; }
.layout { display: flex; flex-wrap: wrap; align-items: flex-start; gap: 24px; }
.screen { flex: 0 1 auto; max-width: 100%; margin: 0; }
.viewport { max-width: min(480px, calc(100vw - 50px)); overflow: auto;
  width: max-content; padding: 3px; background: #26383e; border: 1px solid #45616b;
  border-radius: 8px; }
canvas { display: block; width: 240px; height: 240px; background: #000000; }
canvas.zoom { width: 480px; height: 480px; image-rendering: pixelated; }
figcaption { margin-top: 10px; display: flex; justify-content: space-between;
  align-items: center; gap: 14px; }
aside { flex: 1 1 320px; min-width: 0; }
section { margin-bottom: 18px; }
.buttons { display: flex; flex-wrap: wrap; gap: 6px; }
button { color: inherit; background: #1a272d; border: 1px solid #43606b;
  border-radius: 5px; padding: 5px 9px; cursor: pointer; font: inherit; }
button[aria-pressed="true"] { background: #16464d; border-color: #38F2FF; }
button:focus-visible, input:focus-visible { outline: 2px solid #38F2FF; }
label.slider { display: grid; grid-template-columns: 1fr auto; gap: 4px; margin: 10px 0; }
label.slider input { grid-column: 1 / -1; margin: 0; width: 100%; }
input { accent-color: #38F2FF; }
.actions { display: flex; flex-wrap: wrap; align-items: center; gap: 14px; }
pre { margin: 0; overflow: auto; padding: 10px; background: #0a1013;
  border: 1px solid #324851; border-radius: 5px; }
select { color: inherit; background: #1a272d; border: 1px solid #43606b;
  border-radius: 5px; padding: 4px 6px; font: inherit; min-width: 0; }
.style-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 8px 12px; margin: 10px 0; }
.style-grid label { display: flex; align-items: center; justify-content: space-between; gap: 6px; }
.style-grid .wide { grid-column: 1 / -1; }
.style-grid input[type="color"] { width: 32px; padding: 0; }
#pack-note { color: #b9ccd3; }
#style-status { color: #ffb295; }
#status { min-height: 1.3em; margin: 8px 0; color: #ffb295; }
__EXTRA_CSS__
</style>
</head>
<body>
<main>
<h1>Digital eyes</h1>
<div class="layout">
__AVATAR_START__
<figure class="screen">
<div class="viewport"><canvas width="240" height="240" aria-label="Digital eyes"></canvas></div>
<figcaption><span>240 × 240 px</span><button id="zoom" aria-pressed="false">Zoom 1x / 2x</button></figcaption>
<label><input id="pad-halftone" type="checkbox" checked> Trama suave</label>
</figure>
__CANVAS_CONTROLS__
<aside aria-label="Expression and style controls">
<section><h2 id="emotion-title">Emotion</h2>
<div class="buttons" id="emotion" role="group" aria-labelledby="emotion-title"></div></section>
<section><h2 id="state-title">Operational state</h2>
<div class="buttons" id="operational_state" role="group" aria-labelledby="state-title"></div></section>
<section>
<label class="slider">Intensity <output id="intensity-value"></output>
<input id="intensity" type="range" min="0" max="1" step="0.01"></label>
<label class="slider">Transition (ms) <output id="transition_ms-value"></output>
<input id="transition_ms" type="range" min="100" max="1000" step="1"></label>
<div class="actions"><label><input id="speaking" type="checkbox"> Speaking</label>
<button id="fallback">Test invalid emotion</button></div>
<p id="status" role="status"></p>
</section>
<section><h2>Expression JSON v1.0</h2><pre id="contract"></pre>
<p>PAD objetivo (P / A / D): <output id="pad-vector"></output></p></section>
<section aria-labelledby="style-title">
<h2 id="style-title">Estilo y Character Pack</h2>
<div class="buttons" id="presets" role="group" aria-label="Presets"></div>
<div class="style-grid">
<label>Modo <select id="render_mode" disabled>
<option value="eyes">Ojos</option><option value="pack">Character Pack</option>
</select></label>
<label>Forma <select id="shape"></select></label>
<label>Ojo izquierdo <input id="left_color" type="color"></label>
<label>Ojo derecho <input id="right_color" type="color"></label>
<label>Alerta <input id="alert_color" type="color"></label>
<label>Fondo <input id="background_color" type="color"></label>
<label>Lentes <select id="eyewear"></select></label>
<label>Accesorio superior <select id="headwear"></select></label>
<label>Color de accesorio <input id="accessory_color" type="color"></label>
<label>Rubor <input id="show_blush" type="checkbox"></label>
<label>Boca <input id="show_mouth" type="checkbox"></label>
<label class="wide">Character Pack <select id="pack_id"></select></label>
</div>
<div id="style-sliders"></div>
<p id="pack-note" hidden></p>
<div class="actions"><button id="refresh-style">Actualizar packs</button>
<span id="style-status" role="status"></span></div>
</section>
</aside>
__AVATAR_END__
</div>
</main>
<script>
"use strict";
const endpoint = "/api/expression";
const catalogs = __CATALOGS__;
const initial = __INITIAL__;
const padCatalog = __PAD_CATALOG__;
const reducedMotion = matchMedia("(prefers-reduced-motion: reduce)");
const neutralPad = [0, 0, 0];
const padFor = emotion => typeof emotion === "string" && Object.hasOwn(padCatalog, emotion)
  ? padCatalog[emotion] : neutralPad;
const padEase = t => 1 - (1 - Math.max(0, Math.min(1, t))) ** 3;
const interpolatePad = (current, target, t) => {
  if (t <= 0) return current.slice();
  if (t >= 1) return target.slice();
  const eased = padEase(t);
  return current.map((value, i) => value + (target[i] - value) * eased);
};
const emotionNames = catalogs.emotion;
// Eye parameters: width, height, vertical offset, slant, corner radius,
// upper and lower curve (positive shifts down). Each has a left/right value.
const poses = {
  neutral:   [[44,44],[50,50],[0,0],[0,0],[15,15],[0,0],[0,0]],
  happy:     [[56,56],[25,25],[1,1],[0,0],[11,11],[-10,-10],[-18,-18]],
  excited:   [[51,51],[67,67],[-8,-8],[-.13,.13],[21,21],[-8,-8],[-15,-15]],
  curious:   [[49,35],[69,34],[-11,8],[-.16,.16],[16,13],[0,6],[-3,0]],
  thinking:  [[47,43],[31,41],[-3,5],[.18,-.05],[11,15],[10,1],[0,-3]],
  focused:   [[57,57],[31,31],[2,2],[.18,-.18],[6,6],[6,6],[0,0]],
  surprised: [[55,55],[82,82],[-4,-4],[0,0],[26,26],[-14,-14],[8,8]],
  concerned: [[43,43],[47,47],[6,6],[-.27,.27],[12,12],[4,4],[5,5]],
  empathetic:[[51,51],[39,39],[2,2],[-.11,.11],[18,18],[-5,-5],[-10,-10]],
  sad:       [[39,39],[31,31],[15,15],[-.28,.28],[9,9],[8,8],[9,9]],
  wink:      [[48,54],[48,3],[0,7],[-.08,.04],[16,2],[0,-9],[-4,-9]],
  confused:  [[36,48],[32,58],[9,-7],[.27,.22],[7,15],[12,-3],[0,5]],
  serious:   [[53,53],[40,40],[3,3],[0,0],[4,4],[0,0],[0,0]],
  sleepy:    [[48,48],[15,15],[10,10],[-.06,.06],[6,6],[7,7],[-1,-1]],
  alert:     [[37,37],[72,72],[-7,-7],[.03,-.03],[7,7],[-4,-4],[0,0]]
};
const $ = id => document.getElementById(id);
const canvas = document.querySelector("canvas");
const ctx = canvas.getContext("2d");
let style = __DEFAULT_STYLE__;
let availablePacks = [];
let packManifest, packGeneration = 0;
const mix = (a, b, t) => a + (b - a) * t;
const ease = value => {
  const t = Math.max(0, Math.min(1, value));
  return t * t * (3 - 2 * t);
};
const states = catalogs.operational_state;
let contract, started, duration, from, target;
let currentPad = neutralPad;
let currentEmotions = Object.fromEntries(emotionNames.map(name => [name, 0]));
let currentVariants = currentEmotions;
const emotionWeight = name => currentEmotions[name] || 0;
const pupilScale = () => 1 + .15 * currentPad[1] - .08 * currentPad[2];
let emotionSince = -Infinity, shadesSince = -Infinity;
const lowerShades = data => data.emotion === "wink" || data.operational_state === "completed";
const frameInterval = 1000 / 60;
let nextFrame = 0;
let blinkAt = performance.now() + 2100;
let pending = 0, revision = 0, writes = Promise.resolve();

function visual(data) {
  const emotion = Object.hasOwn(poses, data.emotion) ? data.emotion : "neutral";
  const strength = emotion === "wink"
    ? 1 - (1 - data.intensity) ** 3 : data.intensity;
  const eyes = poses[emotion].map((pair, i) =>
    pair.map((value, side) => mix(poses.neutral[i][side], value, strength)));
  const pad = padFor(emotion).map(value => value * data.intensity);
  return {
    eyes,
    pad,
    emotions: emotionNames.map(name => name === emotion ? data.intensity : 0),
    variants: emotionNames.map(name => Number(name === emotion)),
    weights: states.map(state => Number(state === data.operational_state)),
    rhythm: Number(data.speaking || data.operational_state === "speaking")
  };
}

function sample(now) {
  const progress = reducedMotion.matches || duration === 0 ? 1 : (now - started) / duration;
  if (progress <= 0) return from;
  if (progress >= 1) return target;
  const t = padEase(progress);
  return {
    pad: interpolatePad(from.pad, target.pad, progress),
    emotions: from.emotions.map((v, i) => mix(v, target.emotions[i], t)),
    variants: from.variants.map((v, i) => mix(v, target.variants[i], t)),
    eyes: from.eyes.map((pair, i) => pair.map((v, side) => mix(v, target.eyes[i][side], t))),
    weights: from.weights.map((v, i) => mix(v, target.weights[i], t)),
    rhythm: mix(from.rhythm, target.rhythm, t)
  };
}

function apply(data) {
  const json = JSON.stringify(data, null, 2);
  if (json === $("contract").textContent) return;
  const now = performance.now();
  const next = visual(data);
  from = contract ? sample(now) : next;
  target = next;
  started = now;
  duration = reducedMotion.matches ? 0 : Math.max(350, Math.min(450, data.transition_ms));
  if (contract && data.emotion !== contract.emotion) emotionSince = now;
  if (contract && lowerShades(data) !== lowerShades(contract)) shadesSince = now;
  contract = data;
  $("contract").textContent = json;
  $("pad-vector").textContent = next.pad.map(value => value.toFixed(2)).join(" / ");
  for (const [field, values] of Object.entries(catalogs)) {
    for (const value of values) {
      $(field + "-" + value).setAttribute("aria-pressed", String(data[field] === value));
    }
  }
  for (const field of ["intensity", "transition_ms"]) {
    $(field).value = data[field];
    $(field + "-value").value = $(field).value;
  }
  $("speaking").checked = data.speaking;
}

reducedMotion.addEventListener("change", () => {
  if (contract) {
    from = target;
    duration = 0;
    started = performance.now();
  }
});

async function expressionRequest(options) {
  const response = await fetch(endpoint, {cache: "no-store", ...options});
  if (!response.ok) throw new Error("Expression request failed");
  return response.json();
}

async function poll() {
  const version = revision;
  try {
    if (!pending) {
      const data = await expressionRequest();
      if (version === revision) {
        apply(data);
        $("status").textContent = "";
      }
    }
  } catch {
    if (version === revision) $("status").textContent = "Connection unavailable";
  } finally {
    setTimeout(poll, 150);
  }
}

function update(change) {
  pending++;
  revision++;
  writes = writes.then(async () => {
    const {fallback_applied, ...current} = contract;
    try {
      apply(await expressionRequest({
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({...current, ...change})
      }));
      $("status").textContent = "";
    } catch {
      $("status").textContent = "Expression update failed";
    } finally {
      pending--;
    }
  });
}

for (const [field, values] of Object.entries(catalogs)) {
  for (const value of values) {
    const button = document.createElement("button");
    button.id = field + "-" + value;
    button.textContent = value;
    button.onclick = () => update({[field]: value});
    $(field).append(button);
  }
}
for (const field of ["intensity", "transition_ms"]) {
  $(field).oninput = event => { $(field + "-value").value = event.target.value; };
  $(field).onchange = event => update({[field]: Number(event.target.value)});
}
$("speaking").onchange = event => update({speaking: event.target.checked});
$("fallback").onclick = () => update({emotion: "invalid-emotion"});
$("zoom").onclick = event => {
  event.currentTarget.setAttribute("aria-pressed", String(canvas.classList.toggle("zoom")));
};

const styleEndpoint = "/api/style";
const styleSliders = __STYLE_RANGES__;
const styleLabels = {
  glow: "Brillo", eye_scale: "Tamaño", eye_spacing: "Separación", corner_radius: "Redondez"
};
const styleFields = [
  "shape", "eyewear", "headwear", "left_color", "right_color", "alert_color",
  "background_color", "accessory_color", "show_blush", "show_mouth", ...Object.keys(styleSliders)
];
let styleWrites = Promise.resolve();

function option(value, name = value) {
  const entry = document.createElement("option");
  entry.value = value;
  entry.textContent = name;
  return entry;
}

for (const [field, [min, max]] of Object.entries(styleSliders)) {
  const label = document.createElement("label");
  label.className = "slider";
  label.append(styleLabels[field]);
  const output = document.createElement("output");
  output.id = field + "-value";
  const input = document.createElement("input");
  Object.assign(input, {id: field, type: "range", min, max, step: .01});
  output.setAttribute("for", field);
  input.oninput = () => { output.value = input.value; };
  label.append(output, input);
  $("style-sliders").append(label);
}

function applyStyle(data, refreshPack) {
  const previousId = style.render_mode === "pack" ? style.pack_id : null;
  style = data.style;
  availablePacks = data.packs;
  $("presets").replaceChildren(...data.presets.map(preset => {
    const button = document.createElement("button");
    button.textContent = preset;
    button.setAttribute("aria-pressed", String(preset === style.preset));
    button.onclick = () => updateStyle({preset});
    return button;
  }));
  $("shape").replaceChildren(...data.shapes.map(value => option(value)));
  $("eyewear").replaceChildren(...data.eyewear_styles.map(value => option(value)));
  $("headwear").replaceChildren(...data.headwear_styles.map(value => option(value)));
  $("pack_id").replaceChildren(
    option("", "Seleccionar pack"), ...availablePacks.map(pack => option(pack.pack_id, pack.name))
  );
  $("pack_id").options[0].disabled = true;
  $("pack_id").disabled = availablePacks.length === 0;
  $("pack_id").value = style.pack_id || "";
  if ($("pack_id").selectedIndex < 0) $("pack_id").selectedIndex = 0;
  $("render_mode").disabled = false;
  $("render_mode").options[1].disabled = availablePacks.length === 0;
  $("render_mode").value = style.render_mode;
  $("pack-note").hidden = availablePacks.length !== 0;
  $("pack-note").textContent = "Instala un pack válido en .ai-workspace/face/packs/ " +
    "o en la carpeta indicada con --packs-dir.";
  for (const field of styleFields) {
    const input = $(field);
    input.disabled = false;
    if (input.type === "checkbox") input.checked = style[field];
    else input.value = style[field];
    if (field in styleSliders) $(field + "-value").value = input.value;
  }
  const id = style.render_mode === "pack" ? style.pack_id : null;
  if (id !== previousId || refreshPack) {
    packManifest = null;
    const generation = ++packGeneration;
    if (id) loadPack(id, generation);
  }
}

function updateStyle(change) {
  styleWrites = styleWrites.then(async () => {
    $("style-status").textContent = "";
    try {
      const options = change ? {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify(change)
      } : {};
      const response = await fetch(styleEndpoint, {cache: "no-store", ...options});
      if (!response.ok) throw new Error("Style request failed");
      const data = await response.json();
      applyStyle(data, !change);
      if (change?.render_mode === "pack" && style.render_mode === "eyes") {
        $("style-status").textContent = "Pack no disponible. Se muestran los ojos.";
      }
    } catch {
      $("style-status").textContent = "No se pudo actualizar el estilo.";
    }
  });
}

for (const field of styleFields) {
  $(field).disabled = true;
  $(field).onchange = ({target: input}) => {
    let value = input.value;
    if (input.type === "checkbox") value = input.checked;
    if (field in styleSliders) value = Number(value);
    updateStyle({[field]: value});
  };
}
$("pack_id").disabled = true;
$("pack_id").onchange = event => updateStyle({render_mode: "pack", pack_id: event.target.value});
$("render_mode").onchange = event => updateStyle(event.target.value === "pack" ? {
  render_mode: "pack", pack_id: $("pack_id").value || availablePacks[0].pack_id
} : {render_mode: "eyes"});
$("refresh-style").onclick = () => updateStyle();
updateStyle();

async function loadPack(id, generation) {
  try {
    const response = await fetch("/api/packs/" + encodeURIComponent(id), {cache: "no-store"});
    if (!response.ok) throw new Error("Pack unavailable");
    const manifest = await response.json();
    if (generation === packGeneration) packManifest = {...manifest, images: new Map()};
  } catch {
    if (generation === packGeneration) {
      $("style-status").textContent = "Pack no disponible. Se muestran los ojos.";
    }
  }
}

function loadedSprite(url) {
  if (!url) return null;
  const images = packManifest.images;
  if (!images.has(url)) {
    const image = new Image();
    image.src = url;
    images.set(url, image);
  }
  const image = images.get(url);
  return image.complete && image.naturalWidth && image.naturalHeight ? image : null;
}

function drawPack(t) {
  if (!packManifest) return false;
  const {sprites, speaking_sprites: speakingSprites} = packManifest;
  const emotion = contract.emotion;
  const resting = loadedSprite(sprites[emotion]) || loadedSprite(sprites.neutral);
  const mouth = contract.speaking
    ? loadedSprite(speakingSprites[emotion])
    : null;
  const image = mouth && (!resting || (!reducedMotion.matches && Math.sin(t * 23) > 0))
    ? mouth : resting;
  if (!image) return false;
  const scale = Math.min(224 / image.naturalWidth, 224 / image.naturalHeight);
  const w = image.naturalWidth * scale, h = image.naturalHeight * scale;
  const bounce = !reducedMotion.matches && contract.speaking && !mouth
    ? Math.abs(Math.sin(t * 14)) * 4 : 0;
  ctx.drawImage(image, (240 - w) / 2, (240 - h) / 2 - bounce, w, h);
  return true;
}

function polygon(points) {
  ctx.moveTo(...points[0]);
  for (let i = 1; i < points.length; i++) ctx.lineTo(...points[i]);
  ctx.closePath();
}

function roundedEye(w, h, radius, top, bottom) {
  const r = Math.min(radius, h, w);
  const upper = Math.min(top, bottom + 2 * h - 2);
  ctx.moveTo(-w + r, -h);
  ctx.quadraticCurveTo(0, -h + upper, w - r, -h);
  ctx.quadraticCurveTo(w, -h, w, -h + r);
  ctx.lineTo(w, h - r);
  ctx.quadraticCurveTo(w, h, w - r, h);
  ctx.quadraticCurveTo(0, h + bottom, -w + r, h);
  ctx.quadraticCurveTo(-w, h, -w, h - r);
  ctx.lineTo(-w, -h + r);
  ctx.quadraticCurveTo(-w, -h, -w + r, -h);
  ctx.closePath();
}

const fullTurn = 2 * Math.PI;

function ellipse(x, y, rx, ry, color) {
  ctx.beginPath();
  ctx.ellipse(x, y, rx, ry, 0, 0, fullTurn);
  ctx.fillStyle = color;
  ctx.fill();
}

function star(x, y, radius, color, points = 4) {
  ctx.beginPath();
  for (let i = 0; i < points * 2; i++) {
    const angle = i * Math.PI / points - Math.PI / 2;
    const length = i % 2 ? radius * (points === 5 ? .46 : .35) : radius;
    const px = x + length * Math.cos(angle), py = y + length * Math.sin(angle);
    if (i === 0) ctx.moveTo(px, py);
    else ctx.lineTo(px, py);
  }
  ctx.closePath();
  ctx.fillStyle = color;
  ctx.fill();
}

function eyeMark(w, y, peak, color) {
  ctx.lineCap = "round";
  ctx.lineJoin = "round";
  stroke([[-w, y], [0, peak], [w, y]], color);
}

// Outer lift, inner lift and arch in eye-local coordinates.
const brows = {
  happy: [-3, -2, 12], excited: [-9, -1, 14], curious: [-5, -2, 13],
  thinking: [3, -4, 5], focused: [-5, 7, 2], surprised: [-10, -10, 18],
  concerned: [3, -10, 8], empathetic: [2, -5, 8], sad: [5, -11, 5],
  wink: [-3, 1, 8], confused: [-5, 0, 12], serious: [-4, 6, 1],
  sleepy: [3, 4, 3], alert: [-8, -4, 12]
};

function drawBrow(w, y, color, direction, width, open) {
  if (open < .35) return;
  let outer = 0, inner = 0, arch = 7;
  for (const [name, [o, i, a]] of Object.entries(brows)) {
    const weight = emotionWeight(name);
    outer += o * weight;
    inner += i * weight;
    arch += (a - 7) * weight;
  }
  const offset = direction * 5 * ["curious", "confused", "thinking", "wink"]
    .reduce((sum, name) => sum + emotionWeight(name), 0);
  ctx.beginPath();
  ctx.moveTo(-direction * w, y + outer + offset);
  ctx.quadraticCurveTo(-direction * w * .12, y - arch + offset,
    direction * w, y + inner + offset);
  ctx.lineWidth = width;
  ctx.lineCap = "round";
  ctx.strokeStyle = color;
  ctx.stroke();
}

function comicEye(w, h, top, bottom, color, direction, open, emotion, intensity) {
  const uneven = ["confused", "curious", "wink", "thinking"].includes(emotion);
  w *= 1 + (uneven ? direction * .12 * intensity : 0);
  ctx.lineCap = ctx.lineJoin = "round";
  ctx.lineWidth = 5;
  if (h < 3 || (emotion === "wink" && direction === -1 && intensity > .3 && open > .35)) {
    eyeMark(w * .83, 0, h < 3 ? 0 : -5, color);
  } else if (intensity > .2 && emotion === "happy") {
    eyeMark(w, h * .45, -h * .58, color);
  } else if (intensity > .2 && emotion === "excited") {
    stroke([[-direction * w, -h * .56], [direction * w * .64, 0],
      [-direction * w, h * .56]], color);
  } else {
    const tilt = ({serious: 12, concerned: -10, sad: -15})[emotion] || 0;
    const outer = -h - tilt * intensity * .5;
    const inner = -h + tilt * intensity * .5;
    ctx.moveTo(-direction * w, outer + 5);
    ctx.quadraticCurveTo(-direction * w * .3, (outer + inner) * .5 + top * .5, direction * w, inner);
    ctx.bezierCurveTo(direction * w, h, -direction * w, h + bottom * .5, -direction * w, outer + 5);
    ctx.strokeStyle = color;
    ctx.stroke();
  }
  drawBrow(w * .7, -h - 8, color, direction, 3.4, open);
}

function verticalGradient(top, bottom, stops) {
  const gradient = ctx.createLinearGradient(0, top, 0, bottom);
  for (const [offset, color] of stops) gradient.addColorStop(offset, color);
  return gradient;
}

function glossyIris(x, y, rx, ry, color, direction) {
  const iris = verticalGradient(y - ry, y + ry, [[0, "#141429"], [.53, "#29233D"], [1, color]]);
  ellipse(x, y, rx, ry, "#18172C");
  ellipse(x, y, rx * .91, ry * .94, iris);
  // The lower arc follows the iris rim and stays clear of the pupil.
  ctx.beginPath();
  ctx.ellipse(x, y, rx * .74, ry * .79, 0, .22 * Math.PI, .78 * Math.PI);
  ctx.strokeStyle = "#FFFFFFA8";
  ctx.lineWidth = Math.min(2.4, ry * .18);
  ctx.stroke();
  const pupil = pupilScale();
  ellipse(x, y - ry * .08, rx * .47 * pupil, ry * .58 * pupil, "#100E1E");
  ellipse(x - direction * rx * .31, y - ry * .32, rx * .28, ry * .24, "#FFFFFF");
  ellipse(x + direction * rx * .37, y + ry * .36, rx * .12, ry * .11, "#FFFFFF");
}

function chibiEye(w, h, color, side, time, gaze, open, emotion, intensity) {
  const direction = side === 0 ? 1 : -1;
  const expressive = intensity > .2;
  h *= 1.12;
  ctx.lineWidth = 5;
  if (h < 3) {
    eyeMark(w * .8, 0, 0, color);
    return;
  }
  if (expressive && (emotion === "happy" || (emotion === "wink" && side === 1))) {
    ctx.beginPath();
    ctx.moveTo(-w * .82, 4);
    ctx.bezierCurveTo(-w * .45, -13, w * .45, -13, w * .82, 4);
    ctx.lineCap = "round";
    ctx.strokeStyle = color;
    ctx.stroke();
    drawBrow(w * .5, -18, color, direction, 3.5, open);
    return;
  }
  ctx.beginPath();
  ctx.moveTo(-w, 0);
  ctx.bezierCurveTo(-w * .92, -h * 1.28, w * .92, -h * 1.28, w, 0);
  ctx.bezierCurveTo(w, h * 1.04, -w, h * 1.04, -w, 0);
  ctx.closePath();
  ctx.fillStyle = "#FFFAFF";
  ctx.fill();
  ctx.shadowBlur = 0;
  ctx.save();
  ctx.clip();
  const x = Math.max(-w * .18, Math.min(w * .18, gaze));
  const radius = Math.min(w * .75, h * .67);
  if (expressive && emotion === "surprised") {
    ellipse(x, 0, radius * .2, radius * .24, "#261A38");
    ctx.lineWidth = 1.8;
    for (const sign of [-1, 1]) {
      stroke([[sign * w * .55, -4], [sign * w * .77, -11]], "#815C9C");
      stroke([[sign * w * .58, 2], [sign * w * .82, 0]], "#815C9C");
    }
  } else if (expressive && emotion === "confused") {
    ctx.beginPath();
    for (let i = 0; i <= 32; i++) {
      const angle = i * Math.PI / 8 + time * direction * 2.5;
      const r = radius * i / 32;
      ctx.lineTo(x + r * Math.cos(angle), r * Math.sin(angle));
    }
    ctx.strokeStyle = "#543468";
    ctx.lineWidth = 2.6;
    ctx.lineCap = ctx.lineJoin = "round";
    ctx.stroke();
  } else if (expressive && emotion === "excited") {
    star(x, 0, radius, "#362347", 5);
    star(x, 0, radius * .77, "#FFD87C", 5);
    ellipse(x - 2, -radius * .22, 1.8, 1.8, "#FFFFFF");
  } else {
    glossyIris(x, 0, radius, radius * 1.08, color, 1);
    if (expressive && emotion === "sad") {
      ellipse(direction * w * -.34, h * .53, w * .42, h * .17, "#83DBFEDF");
      ellipse(direction * w * -.49, h * .53, 3, 1.3, "#FFFFFF");
    }
  }
  ctx.restore();
  ctx.beginPath();
  ctx.moveTo(-w, 0);
  ctx.bezierCurveTo(-w * .92, -h * 1.28, w * .92, -h * 1.28, w, 0);
  ctx.lineWidth = 4.8;
  ctx.lineCap = "round";
  ctx.strokeStyle = "#301D43";
  ctx.stroke();
  drawBrow(w * .51, -h * .96 - 5, color, direction, 3.5, open);
}

function mangaEye(w, h, color, direction, open, gaze) {
  ctx.scale(direction, 1);
  if (h < 2.6) {
    ctx.lineWidth = 4;
    eyeMark(w, 0, 0, color);
    return;
  }
  const charged = emotionWeight("excited") + emotionWeight("alert");
  const furrow = charged + emotionWeight("focused") + emotionWeight("serious");
  const outer = -h * (.66 + .15 * furrow);
  const inner = h * (-.45 + .43 * furrow);
  const ridge = -h * .75;
  polygon([[-w, outer], [-w * .38, ridge], [w, inner],
    [w * .7, h * .35], [-w * .37, h * .52]]);
  ctx.fillStyle = "#FCFDFF";
  ctx.fill();
  ctx.shadowBlur = 0;

  ctx.save();
  ctx.clip();
  const x = gaze * direction * .5 + w * .12;
  const radius = Math.min(w * .32, h * .57);
  ellipse(x, -.14 * h, radius, radius * 1.17, "#141B2E");
  ellipse(x, -.14 * h, radius * .82, radius, color);
  const pupil = pupilScale();
  ellipse(x, -.13 * h, radius * .35 * pupil, radius * .63 * pupil, "#0C1221");
  const glint = radius * mix(.18, .35, charged);
  ellipse(x - radius * .26, -.14 * h, glint, glint * .75, "#FFFFFF");
  ctx.restore();

  ctx.lineJoin = "round";
  ctx.lineWidth = 5.2;
  stroke([[-w - 1, outer - 1], [-w * .38, ridge], [w, inner]], "#14192B");
  ctx.lineWidth = 1.6;
  stroke([[-w * .44, h * .63], [w * .16, h * .58], [w * .61, h * .45]], "#A9B8CD");
  if (open > .35) {
    ctx.lineWidth = 5.5;
    ctx.lineCap = "round";
    ctx.shadowBlur = 9 * charged * style.glow;
    stroke([[-w * .91, outer - 7 - furrow * 4], [-w * .35, ridge - 7],
      [w * .83, inner - 6]], color);
  }
}

function animeEye(w, h, top, bottom, color, direction, open, gaze) {
  ctx.scale(direction, 1);
  if (h < 2.6) {
    ctx.lineWidth = 4;
    eyeMark(w, 0, 0, color);
    return;
  }
  h *= 1.17;
  const crown = -h * 1.16 + top * .31;
  const inner = -h * .14;
  const outer = -h * .37;
  ctx.moveTo(-w, outer);
  ctx.bezierCurveTo(-w * .73, crown, w * .6, crown, w, inner);
  ctx.bezierCurveTo(w * .67, h + bottom * .29, -w * .65, h + bottom * .29, -w, outer);
  ctx.closePath();
  ctx.fillStyle = "#F9F7FF";
  ctx.fill();
  ctx.shadowBlur = 0;
  ctx.strokeStyle = "#272036";
  ctx.lineWidth = 1.8;
  ctx.stroke();
  ctx.save();
  ctx.clip();
  const rx = Math.min(w * .69, h * .7);
  glossyIris(gaze * direction * .47, -h * .08, rx, Math.min(h * .78, rx * 1.27), color, direction);
  ctx.restore();

  ctx.beginPath();
  ctx.moveTo(-w - 5, outer - 4);
  ctx.quadraticCurveTo(-w - 2, outer - 2, -w, outer);
  ctx.bezierCurveTo(-w * .73, crown, w * .6, crown, w, inner);
  ctx.lineCap = "round";
  ctx.lineWidth = 4.8;
  ctx.stroke();
  ctx.scale(direction, 1);
  drawBrow(w * .77, Math.min(-h * .84, crown * .73) - 8, color, direction, 2.8, open);
}

// Crossfade special comic/chibi drawings instead of switching their shapes abruptly.
function blendEyeVariants(draw) {
  const alpha = ctx.globalAlpha;
  const entries = Object.entries(currentVariants).filter(([, weight]) => weight > .002);
  const total = entries.reduce((sum, [, weight]) => sum + weight, 0);
  for (const [emotion, weight] of entries) {
    ctx.save();
    ctx.globalAlpha = alpha * weight / total;
    ctx.beginPath();
    draw(emotion, Math.min(1, emotionWeight(emotion) / weight));
    ctx.restore();
  }
}

function eye(x, y, width, height, angle, radius, top, bottom, color, side, open, gaze, t) {
  ctx.save();
  ctx.translate(x, y);
  ctx.rotate(angle);
  const w = width / 2, h = height / 2;
  const direction = side === 0 ? 1 : -1;
  ctx.fillStyle = color;
  ctx.shadowColor = color;
  ctx.shadowBlur = 18 * style.glow * (1 + .24 * currentPad[1]);
  ctx.beginPath();
  switch (style.shape) {
    case "circle":
      ctx.ellipse(0, 0, w, h * .88, 0, 0, Math.PI * 2);
      break;
    case "pill":
      roundedEye(w, h, Math.min(w, h), 0, 0);
      break;
    case "visor":
      polygon([[-w, -.62 * h], [w * .65, -h], [w, -.32 * h],
        [w * .79, .66 * h], [-w * .66, h], [-w, .4 * h]].map(([px, py]) => [px * direction, py]));
      break;
    case "pixel":
      polygon([[-w, -.6 * h], [-.72 * w, -.6 * h], [-.72 * w, -h], [.72 * w, -h],
        [.72 * w, -.6 * h], [w, -.6 * h], [w, .6 * h], [.72 * w, .6 * h],
        [.72 * w, h], [-.72 * w, h], [-.72 * w, .6 * h], [-w, .6 * h]]);
      break;
    case "anime_shonen":
      animeEye(w, h, top, bottom, color, direction, open, gaze);
      ctx.restore();
      return;
    case "manga_hero":
      mangaEye(w, h, color, direction, open, gaze);
      ctx.restore();
      return;
    case "comic_eyes":
      blendEyeVariants((emotion, intensity) =>
        comicEye(w, h, top, bottom, color, direction, open, emotion, intensity));
      ctx.restore();
      return;
    case "chibi_meme":
      blendEyeVariants((emotion, intensity) =>
        chibiEye(w, h, color, side, t, gaze, open, emotion, intensity));
      ctx.restore();
      return;
    default:
      roundedEye(w, h, radius, top, bottom);
  }
  ctx.fill();
  ctx.restore();
}

function drawAura(t, inactive, emotion, intensity) {
  ctx.save();
  ctx.globalAlpha = (1 - inactive) * intensity;
  if (emotion === "excited" || emotion === "alert") {
    const color = emotion === "alert" ? style.alert_color : style.right_color;
    ctx.fillStyle = color;
    ctx.shadowColor = color;
    ctx.shadowBlur = 13 * style.glow;
    for (const [index, x] of [30, 202, 120].entries()) {
      const y = 58 + index * 10 + 4 * Math.sin(t * 5 + index);
      const size = 3 + 3 * Math.abs(Math.sin(t * 4 + index));
      star(x, y, size, color);
      const edge = index === 0 ? -1 : 1;
      ctx.lineWidth = 2;
      stroke([[x + edge * 8, y - 11], [x + edge * 14, y - 20]], color);
    }
  } else if (emotion === "sleepy") {
    ctx.fillStyle = style.right_color;
    ctx.font = "600 14px system-ui";
    for (let i = 0; i < 3; i++) {
      const rise = (t * .8 + i / 3) % 1;
      ctx.globalAlpha = (1 - inactive) * intensity * Math.sin(Math.PI * rise);
      ctx.fillText("Z", 166 + rise * 33, 79 - rise * 32);
    }
  } else if (emotion === "confused" && style.shape === "comic_eyes") {
    ctx.fillStyle = style.right_color;
    ctx.font = "bold 17px system-ui";
    ctx.fillText("?", 203, 71 + 2 * Math.sin(t * 4));
  } else if (emotion === "concerned") {
    const y = 76 + (1 - Math.cos(t * 4)) * 7;
    ctx.fillStyle = "#73D5FF";
    ctx.beginPath();
    ctx.moveTo(207, y - 10);
    ctx.bezierCurveTo(209, y - 5, 216, y + 1, 213, y + 6);
    ctx.bezierCurveTo(208, y + 14, 198, y + 7, 202, y - 1);
    ctx.closePath();
    ctx.fill();
    ellipse(205, y + 2, 1.4, 2.8, "#F3FDFF");
  }
  ctx.restore();
}

function stroke(points, color = style.left_color) {
  ctx.beginPath();
  ctx.moveTo(...points[0]);
  for (const point of points.slice(1)) ctx.lineTo(...point);
  ctx.strokeStyle = color;
  ctx.stroke();
}

// A damped spring returns to zero and briefly overshoots on a transition.
function rebound(age) {
  return age < 1 ? Math.exp(-6 * age) * Math.cos(20 * age) : 0;
}

function drawDetails(t, rhythm, spacing) {
  if (style.show_blush) {
    ctx.save();
    ctx.lineCap = "round";
    ctx.lineWidth = 1.9;
    for (const side of [-1, 1]) {
      const x = 120 + side * (spacing + 9);
      const y = 154;
      const halo = ctx.createRadialGradient(x, y, 1, x, y, 17);
      halo.addColorStop(0, "#FF70A942");
      halo.addColorStop(1, "#FF70A900");
      ellipse(x, y, 17, 8, halo);
      for (const offset of [-6, 0, 6]) {
        stroke([[x + offset - 2, y + 3], [x + offset + 2, y - 3]], "#FF87AF");
      }
    }
    ctx.restore();
  }
  if (!style.show_mouth) return;
  const color = style.right_color;
  ctx.lineWidth = 3.5;
  ctx.lineCap = "round";
  if (rhythm > .05) {
    const opening = 2 + rhythm * (2 + 6 * Math.abs(Math.sin(t * 14) * Math.cos(t * 4)));
    ellipse(120, 192, 11, opening, color);
    ellipse(120, 192, 8, opening * .57, "#221423");
  } else {
    const surprise = emotionWeight("surprised") + emotionWeight("alert");
    if (surprise > .002) {
      ctx.save();
      ctx.globalAlpha *= surprise;
      ctx.beginPath();
      ctx.ellipse(120, 192, 5, 4 + surprise * 4, 0, 0, fullTurn);
      ctx.strokeStyle = color;
      ctx.stroke();
      ctx.restore();
    }
    ctx.save();
    ctx.globalAlpha *= 1 - surprise;
    const curve = currentPad[0] * 16;
    ctx.beginPath();
    ctx.moveTo(109, 191);
    ctx.quadraticCurveTo(120, 191 + curve, 131, 191);
    ctx.strokeStyle = color;
    ctx.stroke();
    ctx.restore();
  }
}

function drawEyewear(now, t, spacing, bob, shine) {
  const kind = style.eyewear;
  if (kind === "none") return;
  const tinted = kind === "sunglasses";
  const lone = kind === "monocle";
  const round = lone || kind === "glasses_round";
  const rx = Math.min(round ? 31 : 34, spacing - 5);
  const ry = round ? rx * .91 : rx * .73;
  let y = 110 + bob;
  if (tinted) {
    const lowered = lowerShades(contract);
    const spring = reducedMotion.matches ? 0 : rebound((now - shadesSince) / 1000);
    y += 12 * (lowered ? 1 - spring : spring) - 10;
  }

  const color = style.accessory_color;
  const metal = verticalGradient(y - ry, y + ry, [[0, "#FFF0DF"], [.28, color],
    [.7, "#4D395C"], [1, color]]);
  ctx.save();
  ctx.lineJoin = ctx.lineCap = "round";
  if (lone) {
    const anchor = 120 + spacing + rx * .81;
    ctx.beginPath();
    ctx.moveTo(anchor, y + ry * .57);
    ctx.bezierCurveTo(anchor + 8, y + ry, anchor + 14, y + ry + 21, anchor + 19, y + ry + 27);
    ctx.lineWidth = 3;
    ctx.strokeStyle = "#392843";
    ctx.stroke();
    ctx.setLineDash([2, 2.4]);
    ctx.lineWidth = 1.5;
    ctx.strokeStyle = color;
    ctx.stroke();
    ctx.setLineDash([]);
  } else {
    const bridge = spacing - rx;
    ctx.beginPath();
    ctx.moveTo(120 - bridge - 1, y - 2);
    ctx.quadraticCurveTo(120, y - 13, 120 + bridge + 1, y - 2);
    ctx.lineWidth = 5;
    ctx.strokeStyle = "#21192C";
    ctx.stroke();
    ctx.lineWidth = 2.6;
    ctx.strokeStyle = metal;
    ctx.stroke();
    for (const side of [-1, 1]) {
      const temple = 120 + side * (spacing + rx);
      ctx.lineWidth = 4;
      stroke([[temple - side * 3, y - 6], [temple + side * 9, y - 11],
        [temple + side * 15, y - 7]], metal);
    }
  }

  const tint = verticalGradient(y - ry, y + ry, tinted
    ? [[0, "#202740F2"], [1, "#503653A8"]]
    : [[0, "#C4E7FF2C"], [1, "#A6DBFF04"]]);
  for (const x of lone ? [120 + spacing] : [120 - spacing, 120 + spacing]) {
    ctx.beginPath();
    if (round) ctx.ellipse(x, y, rx, ry, 0, 0, fullTurn);
    else ctx.roundRect(x - rx, y - ry, 2 * rx, 2 * ry, tinted ? 9 : 6);
    ctx.fillStyle = tint;
    ctx.fill();
    ctx.lineWidth = 5.4;
    ctx.strokeStyle = "#22192D";
    ctx.stroke();
    ctx.lineWidth = 2.9;
    ctx.strokeStyle = metal;
    ctx.stroke();

    ctx.save();
    ctx.clip();
    ctx.lineWidth = 2;
    stroke([[x - rx * .73, y + ry * .12], [x - rx * .22, y - ry * .69]], "#FFFFFF65");
    if (shine > .01) {
      const progress = (t % 2.2) / .83;
      if (progress < 1) {
        const streak = x + mix(-rx - 24, rx + 24, progress);
        ctx.globalAlpha *= shine * .75 * Math.sin(Math.PI * progress);
        ctx.lineWidth = 5;
        stroke([[streak - 18, y + ry], [streak + 18, y - ry]], "#FFFFFF");
        ctx.lineWidth = 1.5;
        stroke([[streak - 12, y + ry], [streak + 24, y - ry]], "#FFFFFF");
      }
    }
    ctx.restore();
    if (lone) {
      ctx.beginPath();
      ctx.ellipse(x, y, rx - 3.6, ry - 3.6, 0, 0, fullTurn);
      ctx.lineWidth = 1;
      ctx.strokeStyle = "#FFEED2A6";
      ctx.stroke();
    } else {
      const side = x < 120 ? -1 : 1;
      ellipse(x + side * (rx - 4.5), y - 6, 1.7, 1.25, "#FFF0DF");
    }
  }
  ctx.restore();
}

function drawHeadwear(now, t, bob, listening, rhythm) {
  const kind = style.headwear;
  if (kind === "none") return;
  const droop = emotionWeight("sad") + emotionWeight("sleepy");
  const age = (now - emotionSince) / 1000;
  const bounce = !reducedMotion.matches && age < 1 ? Math.exp(-5 * age) * Math.sin(19 * age) : 0;
  const color = style.accessory_color;
  const edge = "#21182E";
  ctx.save();
  ctx.translate(120, 41 + bob);
  ctx.lineJoin = ctx.lineCap = "round";
  ctx.lineWidth = 2.5;
  ctx.fillStyle = verticalGradient(-34, 28, [[0, "#FFF0F2"], [.31, color],
    [.72, color], [1, "#55405F"]]);
  ctx.strokeStyle = edge;
  ctx.beginPath();
  switch (kind) {
    case "headphones": {
      ctx.moveTo(-96, 62);
      ctx.bezierCurveTo(-107, 9, -65, -29, 0, -29);
      ctx.bezierCurveTo(65, -29, 107, 9, 96, 62);
      ctx.lineWidth = 15;
      ctx.stroke();
      ctx.lineWidth = 10;
      ctx.strokeStyle = color;
      ctx.stroke();
      ctx.lineWidth = 4;
      ctx.strokeStyle = "#FBEDFF83";
      ctx.stroke();
      const active = Math.max(listening, rhythm);
      const pulse = active * (.6 + .4 * Math.sin(t * 8));
      for (const x of [-100, 100]) {
        ellipse(x - Math.sign(x) * 5, 67, 11, 24, "#32273D");
        ellipse(x, 67, 13, 21, color);
        ellipse(x, 67, 9, 17, edge);
        ctx.save();
        ctx.shadowColor = color;
        ctx.shadowBlur = style.glow * 12 * pulse;
        ctx.beginPath();
        ctx.ellipse(x, 67, 6, 13.5, 0, 0, fullTurn);
        ctx.strokeStyle = pulse > .1 ? "#FFF0FF" : color;
        ctx.lineWidth = 1.4 + pulse * 1.5;
        ctx.stroke();
        ctx.restore();
      }
      break;
    }
    case "cap":
      ctx.moveTo(-58, 11);
      ctx.bezierCurveTo(-54, -27, -22, -38, 11, -34);
      ctx.bezierCurveTo(42, -35, 57, -17, 58, 11);
      ctx.quadraticCurveTo(4, 25, -58, 11);
      ctx.closePath();
      ctx.fill();
      ctx.stroke();
      ctx.beginPath();
      ctx.moveTo(-3, -34);
      ctx.quadraticCurveTo(-21, -14, -13, 10);
      ctx.strokeStyle = "#FCEBFF9E";
      ctx.lineWidth = 1.6;
      ctx.stroke();
      ctx.beginPath();
      ctx.moveTo(-44, 12);
      ctx.bezierCurveTo(3, 2, 60, -2, 82, 13);
      ctx.bezierCurveTo(75, 27, 5, 28, -44, 12);
      ctx.closePath();
      ctx.fillStyle = verticalGradient(3, 25, [[0, color], [1, "#493655"]]);
      ctx.fill();
      ctx.strokeStyle = edge;
      ctx.lineWidth = 2.5;
      ctx.stroke();
      break;
    case "bow":
      ctx.rotate(-.12 + .27 * droop + bounce * .1);
      for (const side of [-1, 1]) {
        ctx.save();
        ctx.scale(side, 1);
        ctx.beginPath();
        ctx.moveTo(3, 4);
        ctx.bezierCurveTo(25, 8, 20, 29, 35, 33 + bounce * 6);
        ctx.lineTo(23, 32 + bounce * 4);
        ctx.lineTo(19, 40 + bounce * 6);
        ctx.quadraticCurveTo(10, 28, 3, 4);
        ctx.closePath();
        ctx.fill();
        ctx.stroke();
        ctx.beginPath();
        ctx.moveTo(0, 3);
        ctx.bezierCurveTo(40, -34, 48, -16, 42, 5);
        ctx.bezierCurveTo(43, 27, 23, 23, 0, 9);
        ctx.closePath();
        ctx.fill();
        ctx.stroke();
        ctx.beginPath();
        ctx.moveTo(9, 5);
        ctx.quadraticCurveTo(23, -3, 31, -3);
        ctx.quadraticCurveTo(23, 4, 14, 7);
        ctx.fillStyle = "#4B2C5C75";
        ctx.fill();
        ctx.restore();
      }
      ellipse(0, 5, 10, 9, edge);
      ellipse(0, 4, 7, 6.5, color);
      ellipse(-2, 1, 3.5, 1.5, "#FFF0F1B0");
      break;
    case "cat_ears":
      for (const side of [-1, 1]) {
        ctx.save();
        ctx.translate(55 * side, 6);
        ctx.scale(side, 1);
        ctx.rotate(.43 * droop + (1 - droop) * bounce * .19);
        ctx.beginPath();
        ctx.moveTo(-24, 9);
        ctx.bezierCurveTo(-18, -1, -5, -31, 10, -34);
        ctx.bezierCurveTo(20, -33, 27, -3, 23, 9);
        ctx.quadraticCurveTo(4, 19, -24, 9);
        ctx.closePath();
        ctx.fill();
        ctx.stroke();
        ctx.beginPath();
        ctx.moveTo(-13, 7);
        ctx.bezierCurveTo(-7, -5, 3, -23, 10, -25);
        ctx.bezierCurveTo(15, -22, 20, -6, 17, 5);
        ctx.quadraticCurveTo(5, 10, -13, 7);
        ctx.fillStyle = verticalGradient(-25, 10, [[0, "#FFD1EA"], [1, "#A75594"]]);
        ctx.fill();
        ctx.beginPath();
        ctx.moveTo(-8, 8);
        ctx.quadraticCurveTo(-3, 5, -1, -1);
        ctx.quadraticCurveTo(3, 1, 3, 5);
        ctx.quadraticCurveTo(8, 3, 11, 1);
        ctx.quadraticCurveTo(10, 9, -8, 8);
        ctx.fillStyle = "#FFE0ED";
        ctx.fill();
        ctx.beginPath();
        ctx.moveTo(-16, 3);
        ctx.bezierCurveTo(-10, -11, 0, -27, 9, -30);
        ctx.lineWidth = 1.7;
        ctx.strokeStyle = "#FFF6FFD0";
        ctx.stroke();
        ctx.restore();
      }
      break;
    case "crown": {
      const peaks = [[-46, -17], [-25, -25], [0, -32], [25, -25], [46, -17]];
      polygon([[-37, 15], peaks[0], [-34, -5], peaks[1], [-13, -9],
        peaks[2], [13, -9], peaks[3], [34, -5], peaks[4], [37, 15]]);
      ctx.fill();
      ctx.stroke();
      ctx.beginPath();
      ctx.roundRect(-38, 9, 76, 11, 4);
      ctx.fillStyle = verticalGradient(9, 20, [[0, "#FFF3C3"], [.5, color], [1, "#65506A"]]);
      ctx.fill();
      ctx.stroke();
      for (const [x, y] of peaks) ellipse(x, y, 2.7, 2.7, "#FFF1B5");
      for (const x of [-23, 0, 23]) {
        star(x, 3, x === 0 ? 6 : 4, "#623F78");
        star(x - 1, 2, x === 0 ? 4 : 2.6, "#FFF1D0");
      }
      break;
    }
  }
  ctx.restore();
}

const cues = {
  listening: t => {
    const d = 3 + 3 * (1 + Math.sin(t * 5));
    stroke([[39,105],[39-d,111],[39,117]]);
    stroke([[201,105],[201+d,111],[201,117]]);
  },
  thinking: t => {
    for (let i = 0; i < 3; i++) {
      ctx.fillStyle = i === Math.floor(t * 4) % 3 ? style.right_color : "#21535b";
      ctx.beginPath();
      ctx.arc(104 + i * 16, 165, 2.5, 0, 2 * Math.PI);
      ctx.fill();
    }
  },
  generating: t => {
    stroke([[89,165],[151,165]], "#21535b");
    const x = 89 + 46 * ((t % 1.3) / 1.3);
    stroke([[x,165],[x + 16,165]]);
  },
  speaking: t => {
    for (let i = 0; i < 5; i++) {
      const h = 2 + 6 * Math.abs(Math.sin(t * 11 + i * .8));
      const x = 104 + i * 8;
      stroke([[x,165 - h],[x,165 + h]]);
    }
  },
  executing: t => {
    const x = 89 + 15 * (Math.floor(t * 6) % 5);
    stroke([[x - 3,159],[x + 3,165],[x - 3,171]], style.right_color);
  },
  completed: () => stroke([[111,164],[118,171],[130,157]], style.right_color),
  error: () => {
    stroke([[120,145],[120,157]], style.alert_color);
    stroke([[120,163],[120,164]], style.alert_color);
  }
};

function mixColor(base, accent, amount) {
  const rgb = color => [1, 3, 5].map(i => Number.parseInt(color.slice(i, i + 2), 16));
  const to = rgb(accent);
  return "#" + rgb(base).map((value, i) => Math.round(mix(value, to[i], amount))
    .toString(16).padStart(2, "0")).join("");
}

function reactiveColor(base) {
  const [pleasure, arousal] = currentPad;
  const warmth = Math.abs(pleasure) * .18;
  const tint = pleasure >= 0 ? "#FFDAA0" : "#A8B9FF";
  return mixColor(mixColor(base, tint, warmth), "#FFFFFF", Math.max(0, arousal) * .08);
}

// Cache a tiny repeating tile once; no per-frame dot loops or external assets.
let halftonePattern;
function drawPadBackground(inactive) {
  const [pleasure, arousal] = currentPad;
  const alpha = Math.min(.13, .035 + Math.abs(pleasure) * .05 + Math.max(0, arousal) * .045);
  if (!style.glow || inactive >= 1) return;
  ctx.save();
  const glow = ctx.createRadialGradient(120, 112, 8, 120, 112, 112);
  glow.addColorStop(0, reactiveColor(style.right_color));
  glow.addColorStop(1, style.background_color);
  ctx.globalAlpha = alpha * Math.min(1, style.glow) * (1 - inactive);
  ctx.fillStyle = glow;
  ctx.fillRect(0, 0, 240, 240);
  if (!reducedMotion.matches && $("pad-halftone").checked) {
    if (!halftonePattern) {
      const tile = document.createElement("canvas");
      tile.width = tile.height = 6;
      const dot = tile.getContext("2d");
      dot.fillStyle = "#FFFFFF";
      dot.fillRect(1, 1, 1, 1);
      halftonePattern = ctx.createPattern(tile, "repeat");
    }
    ctx.globalAlpha = alpha * .4 * (1 - inactive);
    ctx.fillStyle = halftonePattern;
    ctx.fillRect(0, 0, 240, 240);
  }
  ctx.restore();
}

function render(now) {
  requestAnimationFrame(render);
  if (now + .5 < nextFrame) return;
  const interval = reducedMotion.matches ? 1000 / 15 : frameInterval;
  nextFrame += interval;
  if (nextFrame <= now) nextFrame = now + interval;
__BEFORE_FACE__
  const {eyes, weights, rhythm, pad, emotions, variants} = sample(now);
  currentPad = pad;
  currentEmotions = Object.fromEntries(emotionNames.map((name, i) => [name, emotions[i]]));
  currentVariants = Object.fromEntries(emotionNames.map((name, i) => [name, variants[i]]));
  const state = Object.fromEntries(states.map((name, i) => [name, weights[i]]));
  const t = reducedMotion.matches ? 0 : now / 1000;
  if (now > blinkAt + 180) blinkAt = now + 2400 + Math.random() * 2700;
  const blink = reducedMotion.matches ? 0
    : ease((now - blinkAt) / 65) * (1 - ease((now - blinkAt - 65) / 115));
  const inactive = state.suspended + state.offline;
  const pulse = rhythm * (2 * Math.sin(t * 13) + Math.sin(t * 21));
  const lookPhase = t % 5.6;
  const saccade = 2.8 * (ease((lookPhase - 1.8) / .12) - 2 * ease((lookPhase - 3) / .12)
    + ease((lookPhase - 4.5) / .12));
  const gaze = 4 * state.listening * Math.sin(t * 3) + 5 * state.thinking * Math.sin(t * 2)
    + state.idle * saccade;
  const bob = 1.5 * state.idle * Math.sin(t * 2);
  const spacing = 39 * style.eye_spacing;
  const faceOpacity = (1 - state.offline) * (1 - .77 * state.suspended);
  ctx.globalAlpha = 1;
  ctx.fillStyle = style.background_color;
  ctx.fillRect(0, 0, 240, 240);
  if (style.render_mode === "pack" && drawPack(t)) return;
  drawPadBackground(inactive);
  const manga = style.shape === "manga_hero" || style.shape === "anime_shonen";
  if (manga || style.shape === "comic_eyes" || style.shape === "chibi_meme") {
    for (const emotion of ["excited", "alert", "sleepy", "confused", "concerned"]) {
      const intensity = emotion === "alert" ? Math.max(state.error, emotionWeight(emotion))
        : emotionWeight(emotion);
      if (intensity > .002) drawAura(t, inactive, emotion, intensity);
    }
  }
  // The two closed lids give way to a single low-power line when offline.
  ctx.globalAlpha = faceOpacity;
  for (let i = 0; i < 2; i++) {
    const [w, h, y, slant, r, top, bottom] = eyes.map(pair => pair[i]);
    const open = Math.max(0, (1 - inactive) * (1 - blink));
    const width = mix(38, w, 1 - inactive) * style.eye_scale;
    const height = Math.max(2, mix(2, h + pulse, open) * style.eye_scale);
    const x = 120 + (i === 0 ? -spacing : spacing) + gaze;
    const center = 110 + y * (1 - inactive) + bob;
    let color = i === 0 ? style.left_color : style.right_color;
    if (manga) color = mixColor(color, i === 0 ? style.right_color : style.left_color,
      emotionWeight("excited"));
    color = reactiveColor(mixColor(color, style.alert_color,
      Math.max(emotionWeight("alert"), state.error)));
    eye(x, center, width, height, slant * (1 - inactive),
      r * style.eye_scale * style.corner_radius / .6, top * open, bottom * open, color, i, open, gaze, t);
  }
  ctx.globalAlpha = faceOpacity * (1 - inactive);
  drawDetails(t, rhythm, spacing);
  const shine = Math.max(state.thinking,
    emotionWeight("thinking") + emotionWeight("focused"));
  drawEyewear(now, t, spacing, bob, shine);
  drawHeadwear(now, t, bob, state.listening, rhythm);
  ctx.lineWidth = 2;
  ctx.lineCap = "round";
  ctx.globalAlpha = .26 * state.offline;
  stroke([[105,110],[135,110]]);
  for (const [name, draw] of Object.entries(cues)) {
    const opacity = name === "speaking" ? rhythm * (1 - inactive) : state[name];
    if (opacity > 0) {
      ctx.globalAlpha = opacity;
      draw(t);
    }
  }
}

__EXTRA_SCRIPT__
apply(initial);
__START_POLL__
requestAnimationFrame(render);
</script>
</body>
</html>
"""
    .replace(
        "__CATALOGS__",
        json.dumps({"emotion": EMOTION_CATALOG, "operational_state": OPERATIONAL_STATES}),
    )
    .replace("__INITIAL__", json.dumps(_DEFAULT_EXPRESSION.to_dict()))
    .replace("__PAD_CATALOG__", json.dumps(dict(EMOTION_PAD)))
    .replace("__DEFAULT_STYLE__", json.dumps(FACE_STYLE_PRESETS["cyber_cyan"].to_dict()))
    .replace("__STYLE_RANGES__", json.dumps(dict(STYLE_RANGES)))
)


def render_face_page(
    *, css: str = "", avatar_start: str = "", avatar_end: str = "",
    script: str = "", start_poll: str = "poll();", title: str = "Digital eyes",
    canvas_controls: str = "", before_face: str = "",
) -> bytes:
    """Compose the shared canvas and its controls using trusted page fragments."""
    return (
        _FACE_TEMPLATE.replace("Digital eyes | IA Personal", f"{title} | IA Personal")
        .replace("<h1>Digital eyes</h1>", f"<h1>{title}</h1>")
        .replace("__EXTRA_CSS__", css)
        .replace("__AVATAR_START__", avatar_start)
        .replace("__AVATAR_END__", avatar_end)
        .replace("__CANVAS_CONTROLS__", canvas_controls)
        .replace("__BEFORE_FACE__", before_face)
        .replace("__EXTRA_SCRIPT__", script)
        .replace("__START_POLL__", start_poll)
        .encode("utf-8")
    )


_HTML = render_face_page()
