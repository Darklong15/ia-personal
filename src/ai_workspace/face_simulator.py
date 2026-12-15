"""Local HTTP simulator for the versioned eye expression contract."""

from __future__ import annotations

from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import socket
from socketserver import TCPServer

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
_DEFAULT_EXPRESSION = create_expression_state(operational_state="idle")


class FaceSimulatorError(ValueError):
    """Invalid local simulator configuration."""


@dataclass(frozen=True, slots=True)
class FaceSimulatorConfig:
    host: str = DEFAULT_FACE_HOST
    port: int = DEFAULT_FACE_PORT
    expression: ExpressionStateContract = _DEFAULT_EXPRESSION

    def __post_init__(self) -> None:
        if type(self.host) is not str or self.host not in ("127.0.0.1", "::1"):
            raise FaceSimulatorError("host must be 127.0.0.1 or ::1")
        if type(self.port) is not int or not 0 <= self.port <= 65535:
            raise FaceSimulatorError("port is outside the allowed range")
        if type(self.expression) is not ExpressionStateContract:
            raise FaceSimulatorError("initial expression is invalid")

    @property
    def url_host(self) -> str:
        return "[::1]" if self.host == "::1" else self.host

    def to_dict(self) -> dict[str, object]:
        """Return the validated startup configuration without opening a socket."""
        return {
            "host": self.host,
            "port": self.port,
            "expression": self.expression.to_dict(),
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
        self.send_header(
            "Content-Security-Policy",
            "default-src 'none'; script-src 'unsafe-inline'; "
            "style-src 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'",
        )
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
        else:
            self.send_error(404)

    def do_POST(self) -> None:
        if not self._valid_authority():
            self.send_error(400)
            return
        if self.path != _EXPRESSION_PATH:
            self.send_error(404)
            return
        origins = self.headers.get_all("Origin")
        lengths = self.headers.get_all("Content-Length", [])
        if (
            (origins is not None and origins != [self.server.url])
            or self.headers.get_all("Transfer-Encoding") is not None
            or self.headers.get_content_type() != "application/json"
            or len(lengths) != 1
            or not lengths[0].isascii()
            or not lengths[0].isdecimal()
            or len(lengths[0]) > len(str(MAX_EXPRESSION_BYTES))
        ):
            self.send_error(400)
            return
        size = int(lengths[0])
        if not 0 < size <= MAX_EXPRESSION_BYTES:
            self.send_error(400)
            return
        try:
            body = self.rfile.read(size)
            if len(body) != size:
                raise ValueError("incomplete expression")
            expression = _parse_expression(body)
        except (ValueError, RecursionError, TimeoutError):
            self.send_error(400)
            return
        # Replacing a single immutable contract also gives GET a coherent snapshot.
        self.server.expression = expression
        self._json(200, expression.to_dict())


class FaceSimulatorServer(ThreadingHTTPServer):
    """Serve the face and its current expression on literal loopback only."""

    def __init__(self, config: FaceSimulatorConfig) -> None:
        self.config = config
        self.expression = config.expression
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
<aside aria-label="Expression controls">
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
const cyan = "#38F2FF", cold = "#E6FBFF", warning = "#FF7950";
const mix = (a, b, t) => a + (b - a) * t;
const ease = value => {
  const t = Math.max(0, Math.min(1, value));
  return t * t * (3 - 2 * t);
};
const states = catalogs.operational_state;
let contract, started, duration, from, target;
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

function eye(x, y, width, height, angle, radius, top, bottom, color) {
  ctx.save();
  ctx.translate(x, y);
  ctx.rotate(angle);
  const w = width / 2, h = height / 2;
  const r = Math.min(radius, h, w);
  const upper = Math.min(top, bottom + height - 2);
  ctx.beginPath();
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
  ctx.fillStyle = color;
  ctx.shadowColor = color;
  ctx.shadowBlur = 9;
  ctx.fill();
  ctx.restore();
}

function stroke(points, color = cyan) {
  ctx.beginPath();
  ctx.moveTo(...points[0]);
  for (const point of points.slice(1)) ctx.lineTo(...point);
  ctx.strokeStyle = color;
  ctx.stroke();
}

const cues = {
  listening: t => {
    const d = 3 + 3 * (1 + Math.sin(t * 5));
    stroke([[39,105],[39-d,111],[39,117]]);
    stroke([[201,105],[201+d,111],[201,117]]);
  },
  thinking: t => {
    for (let i = 0; i < 3; i++) {
      ctx.fillStyle = i === Math.floor(t * 4) % 3 ? cold : "#21535b";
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
    stroke([[x - 3,159],[x + 3,165],[x - 3,171]], cold);
  },
  completed: () => stroke([[111,164],[118,171],[130,157]], cold),
  error: () => {
    stroke([[120,145],[120,157]], warning);
    stroke([[120,163],[120,164]], warning);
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
  const gaze = 4 * state.listening * Math.sin(t * 3) + 5 * state.thinking * Math.sin(t * 2);
  ctx.globalAlpha = 1;
  ctx.fillStyle = "#000000";
  ctx.fillRect(0, 0, 240, 240);
  // The two closed lids give way to a single low-power line when offline.
  for (let i = 0; i < 2; i++) {
    const [w, h, y, slant, r, top, bottom] = eyes.map(pair => pair[i]);
    const open = Math.max(0, (1 - inactive) * (1 - blink));
    const width = mix(38, w, 1 - inactive);
    const height = Math.max(2, mix(2, h + pulse, open));
    const x = (i === 0 ? 81 : 159) + gaze;
    const center = 110 + y * (1 - inactive);
    const color = i === 0 ? cyan : cold;
    ctx.globalAlpha = (1 - state.offline) * (1 - .77 * state.suspended);
    eye(x, center, width, height, slant * (1 - inactive), r, top * open, bottom * open, color);
  }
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
    .encode("utf-8")
)
