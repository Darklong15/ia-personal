"""Local loopback simulator for expressions, face styles and Character Packs."""

from __future__ import annotations

from dataclasses import dataclass, replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import socket
from socketserver import TCPServer
from threading import Lock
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
        packs = self.server.packs.list_packs()
        if style.render_mode == "pack" and all(pack.pack_id != style.pack_id for pack in packs):
            style = replace(style, render_mode="eyes", pack_id=None)
        self._json(200, {
            "style": style.to_dict(),
            "presets": list(FACE_STYLE_PRESETS),
            "shapes": EYE_SHAPES,
            "eyewear_styles": EYEWEAR_STYLES,
            "headwear_styles": HEADWEAR_STYLES,
            "packs": [pack.to_dict() for pack in packs],
        })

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

    def __init__(self, config: FaceSimulatorConfig) -> None:
        self.config = config
        self.expression = config.expression
        self.packs = CharacterPackRegistry(config.packs_dir)
        self.style = self.packs.effective_style(config.style)
        self.style_lock = Lock()
        if config.host == "::1":
            self.address_family = socket.AF_INET6
        try:
            super().__init__((config.host, config.port), _FaceRequestHandler)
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


_HTML = (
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
</style>
</head>
<body>
<main>
<h1>Digital eyes</h1>
<div class="layout">
<figure class="screen">
<div class="viewport"><canvas width="240" height="240" aria-label="Digital eyes"></canvas></div>
<figcaption><span>240 × 240 px</span><button id="zoom" aria-pressed="false">Zoom 1x / 2x</button></figcaption>
</figure>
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
<section><h2>Expression JSON v1.0</h2><pre id="contract"></pre></section>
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
</div>
</main>
<script>
"use strict";
const endpoint = "/api/expression";
const catalogs = __CATALOGS__;
const initial = __INITIAL__;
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
let emotionSince = -Infinity, shadesSince = -Infinity;
const lowerShades = data => data.emotion === "wink" || data.operational_state === "completed";
const frameInterval = 1000 / 60;
let nextFrame = 0;
let blinkAt = performance.now() + 2100;
let pending = 0, revision = 0, writes = Promise.resolve();

function visual(data) {
  const strength = data.emotion === "wink"
    ? 1 - (1 - data.intensity) ** 3 : data.intensity;
  const eyes = poses[data.emotion].map((pair, i) =>
    pair.map((value, side) => mix(poses.neutral[i][side], value, strength)));
  return {
    eyes,
    weights: states.map(state => Number(state === data.operational_state)),
    rhythm: Number(data.speaking || data.operational_state === "speaking")
  };
}

function sample(now) {
  const t = ease((now - started) / duration);
  return {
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
  duration = data.transition_ms;
  if (contract && data.emotion !== contract.emotion) emotionSince = now;
  if (contract && lowerShades(data) !== lowerShades(contract)) shadesSince = now;
  contract = data;
  $("contract").textContent = json;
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
  const image = mouth && (!resting || Math.sin(t * 23) > 0) ? mouth : resting;
  if (!image) return false;
  const scale = Math.min(224 / image.naturalWidth, 224 / image.naturalHeight);
  const w = image.naturalWidth * scale, h = image.naturalHeight * scale;
  const bounce = contract.speaking && !mouth ? Math.abs(Math.sin(t * 14)) * 4 : 0;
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

function star(x, y, radius, color) {
  ctx.beginPath();
  polygon(Array.from({length: 8}, (_, i) => {
    const angle = i * Math.PI / 4 - Math.PI / 2;
    const length = i % 2 ? radius * .35 : radius;
    return [x + length * Math.cos(angle), y + length * Math.sin(angle)];
  }));
  ctx.fillStyle = color;
  ctx.fill();
}

function eyeMark(w, y, peak, color) {
  ctx.lineCap = "round";
  ctx.lineJoin = "round";
  stroke([[-w, y], [0, peak], [w, y]], color);
}

function comicEye(w, h, top, bottom, color, direction) {
  const {emotion, intensity} = contract;
  w *= 1 + direction * .08;
  h *= 1 - direction * .12;
  ctx.lineWidth = 5;
  if (h < 3) {
    eyeMark(w, 0, 0, color);
  } else if (intensity > .2 && emotion === "happy") {
    eyeMark(w, h * .38, -h * .62, color);
  } else if (intensity > .2 && emotion === "excited") {
    ctx.lineCap = "round";
    ctx.lineJoin = "round";
    stroke([[-direction * w, -h * .56], [direction * w * .64, 0],
      [-direction * w, h * .56]], color);
  } else {
    const flat = emotion === "serious" || emotion === "sleepy";
    roundedEye(w, h, flat ? 4 : w * .45, flat ? 0 : top, bottom);
    ctx.fill();
    ctx.shadowBlur = 0;
    ctx.strokeStyle = "#111520";
    ctx.stroke();
  }
}

function chibiEye(w, h, color, side, time, gaze) {
  const {emotion, intensity} = contract;
  h *= 1.18;
  ctx.lineWidth = 5;
  if (h < 3 || (emotion === "wink" && side === 1 && intensity > .3)) {
    eyeMark(w * .8, 0, emotion === "wink" ? -6 : 0, color);
    return;
  }
  ellipse(0, 0, w, h, color);
  ctx.shadowBlur = 0;
  ctx.beginPath();
  ctx.ellipse(0, 0, w, h, 0, Math.PI, fullTurn);
  ctx.strokeStyle = "#171125";
  ctx.stroke();
  const x = Math.max(-w * .28, Math.min(w * .28, gaze));
  const radius = Math.min(w * .64, h * .69);
  if (emotion === "surprised" && intensity > .2) {
    ellipse(x, 0, radius * .19, radius * .19, "#191227");
  } else if (emotion === "confused" && intensity > .2) {
    ctx.beginPath();
    for (let i = 0; i <= 36; i++) {
      const angle = i * Math.PI / 9 + time * (side === 0 ? 4 : -4);
      const r = radius * i / 36;
      ctx.lineTo(x + r * Math.cos(angle), r * Math.sin(angle));
    }
    ctx.lineWidth = 2.5;
    ctx.stroke();
  } else {
    ellipse(x, 0, radius, radius * 1.14, "#241634");
    if (emotion === "excited" && intensity > .2) {
      star(x, 0, radius * .87, "#FFF1A5");
    } else {
      const bright = emotion === "happy" || emotion === "curious";
      const highlight = radius * (bright ? .48 : .29);
      ellipse(x - radius * .25, -radius * .37, highlight, highlight, "#FFFFFF");
      ellipse(x + radius * .36, radius * .43, radius * .13, radius * .13, "#FFFFFF");
    }
  }
}

function shonenEye(w, h, top, bottom, color, direction, open, gaze) {
  // Mirroring gives each eye a sharp outer corner and a softer inner lid.
  ctx.scale(direction, 1);
  if (h < 2.6) {
    ctx.lineWidth = 4;
    eyeMark(w, 0, 0, color);
    return;
  }
  const {emotion, intensity} = contract;
  ctx.beginPath();
  ctx.moveTo(-w, -.42 * h);
  ctx.quadraticCurveTo(-.15 * w, -.95 * h + top * .4, w, -.63 * h);
  ctx.quadraticCurveTo(.55 * w, h + bottom * .35, 0, .83 * h);
  ctx.quadraticCurveTo(-.55 * w, .72 * h, -w, -.42 * h);
  ctx.closePath();
  ctx.fillStyle = "#EBF5FF";
  ctx.fill();
  ctx.shadowBlur = 0;
  ctx.strokeStyle = "#141729";
  ctx.lineWidth = 2;
  ctx.stroke();
  if (h > 2) {
    ctx.save();
    ctx.clip();
    const tight = emotion === "surprised" || emotion === "alert";
    const iris = Math.min(w * .46, Math.max(4, h * .74)) * (tight ? 1 - .55 * intensity : 1);
    const x = gaze * direction * .55;
    const light = ctx.createRadialGradient(x, -h * .25, 1, x, 0, iris);
    light.addColorStop(0, "#FFFFFF");
    light.addColorStop(.38, color);
    light.addColorStop(1, "#18233A");
    ctx.beginPath();
    ctx.arc(x, 0, iris, 0, Math.PI * 2);
    ctx.fillStyle = light;
    ctx.fill();
    ctx.beginPath();
    ctx.ellipse(x, 0, iris * .36, iris * .64, 0, 0, Math.PI * 2);
    ctx.fillStyle = "#090C19";
    ctx.fill();
    ctx.fillStyle = "#FFFFFF";
    for (const [dx, dy, size] of [[-.27, -.35, .22], [.3, .23, .1]]) {
      ctx.beginPath();
      ctx.arc(x + iris * dx, iris * dy, iris * size, 0, Math.PI * 2);
      ctx.fill();
    }
    ctx.restore();
  }
  ctx.beginPath();
  ctx.moveTo(-w, -.42 * h);
  ctx.quadraticCurveTo(-.15 * w, -.95 * h + top * .4, w, -.63 * h);
  ctx.lineWidth = 4;
  ctx.strokeStyle = "#141729";
  ctx.stroke();
  if (open > .15) {
    const browY = -h - 7;
    const furrow = ["alert", "focused", "serious"].includes(emotion) ? intensity : 0;
    ctx.beginPath();
    ctx.moveTo(-w * .8, browY + top * .3 - 4 * furrow);
    ctx.quadraticCurveTo(-w * .16, browY - 10 + 12 * furrow,
      w * .77, browY + h * .18 + 8 * furrow);
    ctx.strokeStyle = color;
    ctx.lineCap = "round";
    ctx.stroke();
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
  ctx.shadowBlur = 18 * style.glow;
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
    case "manga_hero":
      shonenEye(w, h, top, bottom, color, direction, open, gaze);
      ctx.restore();
      return;
    case "comic_eyes":
      comicEye(w, h, top, bottom, color, direction);
      ctx.restore();
      return;
    case "chibi_meme":
      chibiEye(w, h, color, side, t, gaze);
      ctx.restore();
      return;
    default:
      roundedEye(w, h, radius, top, bottom);
  }
  ctx.fill();
  ctx.restore();
}

function drawAura(t, state, inactive) {
  const {emotion, intensity} = contract;
  ctx.save();
  ctx.globalAlpha = (1 - inactive) * intensity;
  if (emotion === "excited" || emotion === "alert" || state.error > .5) {
    const color = emotion === "alert" || state.error > .5 ? style.alert_color : style.right_color;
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
  } else if (emotion === "concerned") {
    const y = 76 + (1 - Math.cos(t * 4)) * 7;
    ctx.fillStyle = style.left_color;
    ctx.beginPath();
    ctx.moveTo(204, y - 9);
    ctx.quadraticCurveTo(217, y + 7, 206, y + 10);
    ctx.quadraticCurveTo(197, y + 9, 204, y - 9);
    ctx.fill();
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

function drawDetails(t, rhythm) {
  const {emotion, intensity} = contract;
  if (style.show_blush) {
    ctx.save();
    ctx.globalAlpha *= .32 + .12 * Math.sin(t * 4) * intensity;
    for (const x of [54, 186]) ellipse(x, 158, 13, 5, "#FF83A9");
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
  } else if (emotion === "surprised" || emotion === "alert") {
    ctx.beginPath();
    ctx.ellipse(120, 192, 5, 4 + intensity * 4, 0, 0, fullTurn);
    ctx.strokeStyle = color;
    ctx.stroke();
  } else {
    let curve = 0;
    if (["happy", "excited", "wink"].includes(emotion)) curve = 17 * intensity;
    if (emotion === "sad" || emotion === "concerned") curve = -10 * intensity;
    ctx.beginPath();
    ctx.moveTo(109, 191);
    ctx.quadraticCurveTo(120, 191 + curve, 131, 191);
    ctx.strokeStyle = color;
    ctx.stroke();
  }
}

function drawEyewear(now, t, spacing, bob, shine) {
  const kind = style.eyewear;
  if (kind === "none") return;
  const tinted = kind === "sunglasses";
  const lone = kind === "monocle";
  const round = lone || kind === "glasses_round";
  const rx = Math.min(35, spacing - 5);
  const ry = round ? rx * .89 : 23;
  let y = 110 + bob;
  if (tinted) {
    const lowered = lowerShades(contract);
    const spring = rebound((now - shadesSince) / 1000);
    y += 12 * (lowered ? 1 - spring : spring) - 10;
  }
  const color = style.accessory_color;
  ctx.save();
  ctx.lineJoin = "round";
  ctx.lineWidth = 3;
  if (!lone) {
    stroke([[120 - spacing + rx, y], [120, y - 5], [120 + spacing - rx, y]], color);
  } else {
    const chainX = 120 + spacing + rx * .77;
    stroke([[chainX, y + ry * .68], [chainX + 4, y + ry + 16],
      [chainX - 3, y + ry + 25]], color);
  }
  for (const x of lone ? [120 + spacing] : [120 - spacing, 120 + spacing]) {
    ctx.beginPath();
    if (round) ctx.ellipse(x, y, rx, ry, 0, 0, fullTurn);
    else ctx.roundRect(x - rx, y - ry, 2 * rx, 2 * ry, tinted ? 9 : 6);
    ctx.fillStyle = tinted ? "#14192DEB" : "#B7E4FF12";
    ctx.fill();
    ctx.strokeStyle = "#151322";
    ctx.lineWidth = 6;
    ctx.stroke();
    ctx.strokeStyle = color;
    ctx.lineWidth = 3;
    ctx.stroke();
    if (shine > .01) {
      ctx.save();
      ctx.clip();
      const progress = Math.min(1, (t % 2.2) / .64);
      const streak = x + mix(-rx - 22, rx + 22, progress);
      ctx.globalAlpha *= shine * .8;
      ctx.lineWidth = 6;
      stroke([[streak - 16, y + ry], [streak + 16, y - ry]], "#FFFFFF");
      ctx.restore();
    }
  }
  ctx.restore();
}

function drawHeadwear(now, t, bob, listening, rhythm) {
  const kind = style.headwear;
  if (kind === "none") return;
  const {emotion, intensity} = contract;
  const jaunty = emotion === "excited";
  const droop = emotion === "sad" || emotion === "sleepy";
  const age = (now - emotionSince) / 1000;
  const bounce = age < 1 ? Math.exp(-5 * age) * Math.sin(19 * age) * (jaunty ? 1.8 : 1) : 0;
  const pulse = Math.max(listening, rhythm) * (1 + Math.sin(t * 7));
  const color = style.accessory_color;
  ctx.save();
  ctx.translate(120, 41 + bob);
  ctx.scale(1 - bounce * .13, 1 + bounce * .23);
  ctx.lineJoin = "round";
  ctx.lineCap = "round";
  ctx.fillStyle = color;
  ctx.strokeStyle = "#1C1528";
  ctx.lineWidth = 3;
  ctx.beginPath();
  switch (kind) {
    case "headphones":
      ctx.moveTo(-91, 57);
      ctx.bezierCurveTo(-93, 22, -76, -22, 0, -22);
      ctx.bezierCurveTo(76, -22, 93, 22, 91, 57);
      ctx.lineWidth = 10;
      ctx.strokeStyle = color;
      ctx.stroke();
      for (const x of [-92, 92]) {
        ellipse(x, 62, 12 + pulse, 21 + pulse, "#211A33");
        ellipse(x, 62, 8 + pulse, 16 + pulse, color);
      }
      break;
    case "cap":
      ctx.moveTo(-55, 16);
      ctx.bezierCurveTo(-54, -27, 40, -38, 53, 9);
      ctx.quadraticCurveTo(94, 8, 87, 19);
      ctx.quadraticCurveTo(60, 30, -55, 16);
      ctx.closePath();
      ctx.fill();
      ctx.stroke();
      break;
    case "bow":
      ctx.rotate(droop ? .26 * intensity : -.12);
      for (const side of [-1, 1]) {
        ctx.beginPath();
        ctx.moveTo(0, 3);
        ctx.bezierCurveTo(side * 45, -28, side * 48, -17, side * 42, 8);
        ctx.bezierCurveTo(side * 45, 28, side * 20, 22, 0, 9);
        ctx.closePath();
        ctx.fill();
        ctx.stroke();
      }
      ellipse(0, 5, 10, 9, "#382449");
      ellipse(0, 5, 7, 6, color);
      break;
    case "cat_ears":
      for (const side of [-1, 1]) {
        ctx.save();
        ctx.translate(56 * side, 8);
        ctx.rotate(side * (droop ? .55 * intensity : bounce * .18));
        ctx.beginPath();
        polygon([[-21, 8], [side * 6, -33], [21, 8]]);
        ctx.fill();
        ctx.stroke();
        ctx.beginPath();
        polygon([[-12, 4], [side * 5, -21], [12, 4]]);
        ctx.fillStyle = "#C46C9D";
        ctx.fill();
        ctx.restore();
      }
      break;
    case "crown":
      polygon([[-37, 14], [-43, -17], [-21, -5], [0, -27], [21, -5],
        [43, -17], [37, 14]]);
      ctx.fill();
      ctx.stroke();
      star(0, 3, 7, "#FFF1B5");
      break;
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

function render(now) {
  requestAnimationFrame(render);
  if (now + .5 < nextFrame) return;
  nextFrame += frameInterval;
  if (nextFrame <= now) nextFrame = now + frameInterval;
  const {eyes, weights, rhythm} = sample(now);
  const state = Object.fromEntries(states.map((name, i) => [name, weights[i]]));
  const t = now / 1000;
  if (now > blinkAt + 180) blinkAt = now + 2400 + Math.random() * 2700;
  const blink = ease((now - blinkAt) / 65) * (1 - ease((now - blinkAt - 65) / 115));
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
  const manga = style.shape === "manga_hero" || style.shape === "anime_shonen";
  if (manga || style.shape === "comic_eyes" || style.shape === "chibi_meme") {
    drawAura(t, state, inactive);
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
    if (manga && contract.emotion === "excited") color = i === 0 ? style.right_color : style.left_color;
    if (contract.emotion === "alert" || state.error > .5) color = style.alert_color;
    eye(x, center, width, height, slant * (1 - inactive),
      r * style.eye_scale * style.corner_radius / .6, top * open, bottom * open, color, i, open, gaze, t);
  }
  ctx.globalAlpha = faceOpacity * (1 - inactive);
  drawDetails(t, rhythm);
  const shine = Math.max(state.thinking,
    ["thinking", "focused"].includes(contract.emotion) ? contract.intensity : 0);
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

apply(initial);
poll();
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
    .replace("__DEFAULT_STYLE__", json.dumps(FACE_STYLE_PRESETS["cyber_cyan"].to_dict()))
    .replace("__STYLE_RANGES__", json.dumps(dict(STYLE_RANGES)))
    .encode("utf-8")
)
