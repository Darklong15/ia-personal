"""Local loopback simulator for expressions, face styles and Character Packs."""

from __future__ import annotations

from importlib.resources import files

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
    external_page_assets = False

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
                if self.external_page_assets:
                    policy = (
                        "default-src 'none'; script-src 'self'; style-src 'self'; "
                        "connect-src 'self'; img-src 'self'; frame-ancestors 'none'; "
                        "base-uri 'none'; form-action 'self'"
                    )
                else:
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


_WEB_ASSETS = files("ai_workspace").joinpath("web_assets")


def _web_asset(name: str) -> str:
    """Read a trusted, package-owned asset (never a request path)."""
    return _WEB_ASSETS.joinpath(name).read_text(encoding="utf-8")


_FACE_TEMPLATE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Digital eyes | IA Personal</title>
<style>
__FACE_CSS__
__EXTRA_CSS__
</style>
</head>
<body>
<main>
<h1>Digital eyes</h1>
<div class="layout">
__AVATAR_START__
__FACE_SCREEN__
__CANVAS_CONTROLS__
__FACE_CONTROLS__
__AVATAR_END__
</div>
</main>
<script>
__FACE_JS__
</script>
</body>
</html>
"""


def render_face_script(
    *, script: str = "", start_poll: str = "poll();", before_face: str = "",
    start: bool = True,
) -> str:
    """Render the shared canvas from trusted Python catalogs and hooks."""
    canvas_script = (
        _web_asset("canvas.js")
        .replace("__CATALOGS__", json.dumps({"emotion": EMOTION_CATALOG, "operational_state": OPERATIONAL_STATES}))
        .replace("__INITIAL__", json.dumps(_DEFAULT_EXPRESSION.to_dict()))
        .replace("__PAD_CATALOG__", json.dumps(dict(EMOTION_PAD)))
        .replace("__DEFAULT_STYLE__", json.dumps(FACE_STYLE_PRESETS["cyber_cyan"].to_dict()))
        .replace("__STYLE_RANGES__", json.dumps(dict(STYLE_RANGES)))
        .replace("__BEFORE_FACE__", before_face)
    )
    if not start:
        return canvas_script
    return canvas_script + f"\n{script}\napply(initial);\n{start_poll}\nrequestAnimationFrame(render);\n"


def render_face_page(
    *, css: str = "", avatar_start: str = "", avatar_end: str = "",
    script: str = "", start_poll: str = "poll();", title: str = "Digital eyes",
    canvas_controls: str = "", before_face: str = "",
) -> bytes:
    """Compose the standalone canvas and controls using trusted fragments."""
    return (
        _FACE_TEMPLATE.replace("Digital eyes | IA Personal", f"{title} | IA Personal")
        .replace("<h1>Digital eyes</h1>", f"<h1>{title}</h1>")
        .replace("__FACE_CSS__", _web_asset("face.css").rstrip())
        .replace("__EXTRA_CSS__", css)
        .replace("__AVATAR_START__", avatar_start)
        .replace("__FACE_SCREEN__", _web_asset("face-screen.html").rstrip())
        .replace("__CANVAS_CONTROLS__", canvas_controls)
        .replace("__FACE_CONTROLS__", _web_asset("face-controls.html").rstrip())
        .replace("__AVATAR_END__", avatar_end)
        .replace("__FACE_JS__", render_face_script(
            script=script, start_poll=start_poll, before_face=before_face,
        ).rstrip())
        .encode("utf-8")
    )


_HTML = render_face_page()
