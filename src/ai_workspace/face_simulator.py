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
from time import perf_counter
from types import MappingProxyType
from urllib.parse import unquote

from .lip_sync import (
    LIP_SYNC_DEMO_PATH, LIP_SYNC_PATH, LIP_SYNC_PLAYBACK_PATH, LIP_SYNC_WAV_PATH, MAX_TRACK_BYTES,
    MouthTrack, MouthTrackStore, valid_playback_id,
)
from .face_style import (
    EYE_SHAPES,
    EYEWEAR_STYLES,
    FACE_STYLE_PRESETS,
    HEADWEAR_STYLES,
    PERFORMANCE_PROFILES,
    STYLE_RANGES,
    CharacterPackRegistry,
    AvatarStudioState, AvatarStudioStore, MAX_PROFILE_BYTES, neutral_pack_style, _layer_overrides,
    FaceStyleConfig,
    FaceStyleError,
    layer_render_policy,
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
_MAX_POST_DRAIN_BYTES = 64 * 1024
_POST_DRAIN_TIMEOUT = 1.0
_EXPRESSION_PATH = "/api/expression"
_STYLE_PATH = "/api/style"
_PROFILE_EXPORT = "/api/style/profile/export"
_PROFILE_IMPORT = "/api/style/profile/import"
_PROFILE_PREVIEW = "/api/style/profile/preview"
_NAMED_PATHS = {"/api/style/profile/" + action: action for action in ("save", "apply", "delete")}
_STYLE_POSTS = {_STYLE_PATH, _PROFILE_IMPORT, _PROFILE_PREVIEW, *_NAMED_PATHS}
_PACKS_PATH = "/api/packs/"
_MAX_STYLE_BYTES = 8192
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
    packs_dir: Path | str | None = None
    state_dir: Path | str | None = None

    def __post_init__(self) -> None:
        if type(self.host) is not str or self.host not in ("127.0.0.1", "::1"):
            raise FaceSimulatorError("host must be 127.0.0.1 or ::1")
        if type(self.port) is not int or not 0 <= self.port <= 65535:
            raise FaceSimulatorError("port is outside the allowed range")
        if type(self.expression) is not ExpressionStateContract:
            raise FaceSimulatorError("initial expression is invalid")
        if type(self.style) is not FaceStyleConfig:
            raise FaceSimulatorError("initial style is invalid")
        if self.state_dir is not None and not isinstance(self.state_dir, (str, Path)):
            raise FaceSimulatorError("state directory is invalid")
        if self.packs_dir is not None and not isinstance(self.packs_dir, (str, Path)):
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
    style = FaceStyleConfig.from_dict(
        baseline.to_dict() | {"performance_profile": current.performance_profile,
                              "show_fps": current.show_fps} | data
    )
    reference = FACE_STYLE_PRESETS.get(style.preset)
    if reference is not None and replace(
        style, render_mode="eyes", pack_id=None, performance_profile="desktop", show_fps=False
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
        if self.command == "POST" and status in {400, 403, 413}:
            self._drain_rejected_post()
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if self.path == _PROFILE_EXPORT and status == 200:
            self.send_header("Content-Disposition", 'attachment; filename="avatar-studio-profile.json"')
        self.send_header("X-Content-Type-Options", "nosniff")
        if content_type.startswith("image/") or self.path.partition("?")[0] in {
            LIP_SYNC_PATH, LIP_SYNC_DEMO_PATH, LIP_SYNC_PLAYBACK_PATH, LIP_SYNC_WAV_PATH,
        }:
            self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        if content_type == "image/svg+xml":
            policy = "default-src 'none'; style-src 'unsafe-inline'"
        else:
            policy = (
                "default-src 'none'; script-src 'unsafe-inline'; "
                "style-src 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'"
            )
            if content_type.startswith("text/html"):
                if self.external_page_assets or self.path == "/companion":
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

    def _read_post_body(self, size: int) -> bytes:
        self._post_body_read = True
        return self.rfile.read(size)

    def _drain_rejected_post(self) -> None:
        headers = getattr(self, "headers", None)
        if headers is None or getattr(self, "_post_body_read", False) or headers.get_all("Transfer-Encoding") is not None:
            return
        lengths = headers.get_all("Content-Length", [])
        if len(lengths) != 1 or not lengths[0].isascii() or not lengths[0].isdecimal():
            return
        max_drain_bytes = _MAX_POST_DRAIN_BYTES
        if (self.path in {_PROFILE_IMPORT, _PROFILE_PREVIEW}
                and headers.get_all("Origin") == [self.server.url]):
            # Drain through the first oversized profile so the client can read its rejection.
            max_drain_bytes = MAX_PROFILE_BYTES + 1
        digits = lengths[0].lstrip("0")
        if not digits or len(digits) > len(str(max_drain_bytes)):
            return
        pending = int(digits)
        if pending > max_drain_bytes:
            return
        # Read only well-framed bytes. A deadline also bounds slow uploads that
        # send a few bytes at a time under the normal per-read socket timeout.
        self._post_body_read = True
        self.close_connection = True
        previous_timeout = self.connection.gettimeout()
        deadline = perf_counter() + _POST_DRAIN_TIMEOUT
        try:
            while pending:
                remaining = deadline - perf_counter()
                if remaining <= 0:
                    break
                self.connection.settimeout(remaining)
                chunk = self.rfile.read1(min(pending, 8192))
                if not chunk:
                    break
                pending -= len(chunk)
        except OSError:
            pass
        finally:
            self.connection.settimeout(previous_timeout)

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
        elif self.path == "/companion":
            self._send(200, "text/html; charset=utf-8", _COMPANION_HTML)
        elif self.path == "/assets/companion.js":
            self._send(200, "text/javascript; charset=utf-8", _COMPANION_JS)
        elif self.path == "/assets/face.css":
            self._send(200, "text/css; charset=utf-8", _web_asset("face.css").encode("utf-8"))
        elif self.path == _EXPRESSION_PATH:
            self._json(200, self.server.expression.to_dict())
        elif self.path.partition("?")[0] == LIP_SYNC_PATH:
            _, separator, query = self.path.partition("?")
            known_id = query.removeprefix("playback_id=")
            origins = self.headers.get_all("Origin")
            if (origins is not None and origins != [self.server.url]) or (
                separator and (not query.startswith("playback_id=") or not valid_playback_id(known_id))
            ):
                self.send_error(400)
            else:
                self._json(200, self.server.mouth_tracks.snapshot(known_id if separator else None))
        elif self.path in (_STYLE_PATH, _PROFILE_EXPORT):
            with self.server.style_lock:
                self.server.refresh_studio()
                if self.path == _PROFILE_EXPORT:
                    self._json(200, self.server.studio.to_dict())
                else:
                    self._send_style(self.server.style)
        elif self.path.startswith(_PACKS_PATH):
            self._serve_pack(self.path.removeprefix(_PACKS_PATH))
        else:
            self.send_error(404)

    def do_POST(self) -> None:
        if not self._valid_authority():
            self.send_error(400)
            return
        lip_sync = self.path in {LIP_SYNC_PATH, LIP_SYNC_DEMO_PATH}
        if self.path not in {_EXPRESSION_PATH, *_STYLE_POSTS} and (not lip_sync or self.external_page_assets):
            self.send_error(404)
            return
        limit = (MAX_PROFILE_BYTES if self.path in (_PROFILE_IMPORT, _PROFILE_PREVIEW) else
                 MAX_TRACK_BYTES if lip_sync else
                 _MAX_STYLE_BYTES if self.path in _STYLE_POSTS else MAX_EXPRESSION_BYTES)
        origins = self.headers.get_all("Origin")
        lengths = self.headers.get_all("Content-Length", [])
        if (
            (not lip_sync and origins is not None and origins != [self.server.url])
            or (self.path in {_PROFILE_IMPORT, _PROFILE_PREVIEW, *_NAMED_PATHS} and origins != [self.server.url])
            or len(self.headers.get_all("Content-Type", [])) != 1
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
        if lip_sync and origins != [self.server.url]:
            self.send_error(400)
            return
        if not 0 < size <= limit:
            self.send_error(400)
            return
        try:
            body = self._read_post_body(size)
            if len(body) != size:
                raise ValueError("incomplete request")
            if lip_sync:
                data = json.loads(body.decode("utf-8"), object_pairs_hook=_unique_fields)
                if type(data) is not dict:
                    raise ValueError("invalid playback data")
                if self.path == LIP_SYNC_DEMO_PATH:
                    if data:
                        raise ValueError("invalid demo request")
                    track = self.server.mouth_tracks.demo()
                    if track is None:
                        self._json(409, {"error": "playback in progress"})
                    else:
                        self._json(200, {"track": track.to_dict() | {"elapsed_ms": 0}})
                    return
                elif data.keys() == {"playback_id", "started_at"}:
                    playback_id, started_at = data["playback_id"], data["started_at"]
                    if (not valid_playback_id(playback_id) or type(started_at) not in (int, float)
                        or not 0 <= started_at <= perf_counter()):
                        raise ValueError("invalid playback clear")
                    self.server.mouth_tracks.clear(playback_id, started_at=started_at)
                else:
                    self.server.mouth_tracks.publish(MouthTrack.from_dict(data))
                self._json(200, {"ok": True})
                return
            if self.path == _PROFILE_PREVIEW:
                preview = AvatarStudioState.parse(body)
                self._json(200, preview.preview(self.server.packs))
                return
            if self.path in _STYLE_POSTS:
                with self.server.style_lock:
                    self.server.refresh_studio()
                    if self.path == _PROFILE_IMPORT:
                        studio = AvatarStudioState.parse(body)
                        warnings = studio.reconcile(self.server.packs, validate_layers=True)
                        studio.remember()
                    elif self.path in _NAMED_PATHS:
                        data = json.loads(body.decode("utf-8"), object_pairs_hook=_unique_fields)
                        if type(data) is not dict or data.keys() != {"name", "pack_id"}:
                            raise FaceStyleError("invalid named profile request")
                        studio = AvatarStudioState.parse(json.dumps(self.server.studio.to_dict()).encode("ascii"))
                        studio.named_action(_NAMED_PATHS[self.path], data["name"], data["pack_id"],
                                            self.server.packs.load(studio.style.pack_id))
                        warnings = []
                    else:
                        studio = self.server.updated_studio(body)
                        warnings = []
                    self.server.store.save(studio)
                    self.server.studio = studio
                    self.server.style = studio.style
                    payload = self._style_payload(studio.style)
                    if self.path == _PROFILE_IMPORT:
                        payload["warnings"] = warnings
                        payload["profile"] = studio.to_dict()
                self._json(200, payload)
                return
            expression = _parse_expression(body)
        except (ValueError, RecursionError, OSError, RuntimeError):
            self.send_error(400)
            return
        # Replacing a single immutable contract also gives GET a coherent snapshot.
        self.server.expression = expression
        self._json(200, expression.to_dict())


    def _send_style(self, style: FaceStyleConfig) -> None:
        self._json(200, self._style_payload(style))

    def _style_payload(self, style: FaceStyleConfig) -> dict[str, object]:
        packs, diagnostics = self.server.packs.studio_snapshot()
        active_pack = next((pack for pack in packs if pack.pack_id == style.pack_id), None) if style.render_mode == "pack" else None
        if style.render_mode == "pack" and active_pack is None:
            style = replace(style, render_mode="eyes", pack_id=None)
        return {
            "style": style.to_dict(),
            "layer_overrides": self.server.studio.layer_overrides(active_pack),
            "presets": list(FACE_STYLE_PRESETS),
            "shapes": EYE_SHAPES,
            "eyewear_styles": EYEWEAR_STYLES,
            "headwear_styles": HEADWEAR_STYLES,
            "performance_profiles": PERFORMANCE_PROFILES,
            "packs": [pack.to_dict() for pack in packs],
            "packs_diagnostics": diagnostics,
            "named_profiles": sorted(self.server.studio.named_profiles.get(self.server.studio.active_profile_key, {})),
        }

    def _serve_pack(self, path: str) -> None:
        pack_id, *parts = path.split("/")
        if not parts:
            pack = self.server.packs.load(pack_id)
            if pack is None:
                self.send_error(404)
                return
            self._json(200, pack.manifest_payload())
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

    def __init__(self, config: FaceSimulatorConfig, *, mouth_tracks: MouthTrackStore | None = None) -> None:
        self.config = config
        self.expression = config.expression
        self.mouth_tracks = MouthTrackStore() if mouth_tracks is None else mouth_tracks
        self.packs = CharacterPackRegistry(config.packs_dir)
        self.store = AvatarStudioStore(self.packs, config.state_dir)
        self.style_lock = Lock()
        self.refresh_studio()
        if config.host == "::1":
            self.address_family = socket.AF_INET6
        try:
            super().__init__((config.host, config.port), self.request_handler)
        except OSError:
            raise FaceSimulatorError("could not bind the local simulator") from None

    def refresh_studio(self) -> None:
        self.studio = self.store.load(self.config.style)
        self.studio.reconcile(self.packs)
        self.style = self.studio.style

    def updated_studio(self, body: bytes) -> AvatarStudioState:
        data = json.loads(body.decode("utf-8"), object_pairs_hook=_unique_fields)
        if type(data) is not dict:
            raise FaceStyleError("invalid style fields")
        current = self.style
        studio = AvatarStudioState(current, dict(self.studio.overrides), self.studio.named_profiles)
        if data.keys() in ({"pack_id", "layer_edits"}, {"pack_id", "reset_layers"}):
            if current.render_mode != "pack" or data["pack_id"] != current.pack_id:
                raise FaceStyleError("active pack changed")
            pack = self.packs.load(current.pack_id)
            if pack is None or pack.render_mode != "layered":
                raise FaceStyleError("layer editing requires a v2 pack")
            if "layer_edits" in data:
                studio.set_layers(pack, data["layer_edits"], patch=True)
            elif data["reset_layers"] is True:
                studio.set_layers(pack, {})
            else:
                raise FaceStyleError("invalid layer reset")
        elif data == {"reset_pack_style": True} and type(data["reset_pack_style"]) is bool:
            studio.style = neutral_pack_style(current, current.pack_id if current.render_mode == "pack" else None)
        elif data.keys() - {"layer_overrides"} == FaceStyleConfig.__dataclass_fields__.keys():
            layers = _layer_overrides(data.pop("layer_overrides")) if "layer_overrides" in data else None
            studio.style = FaceStyleConfig.from_dict(data)
            if layers is not None:
                if studio.style.render_mode != "pack" and layers:
                    raise FaceStyleError("layer editing requires a v2 pack")
                pack = self.packs.load(studio.style.pack_id) if studio.style.render_mode == "pack" else None
                if pack is not None:
                    studio.set_layers(pack, layers)
        else:
            # Validate the original request before considering stored defaults.
            candidate = _parse_style(body, current)
            if candidate.render_mode == "pack" and candidate.pack_id != (
                current.pack_id if current.render_mode == "pack" else None
            ) and candidate.pack_id is not None:
                baseline = neutral_pack_style(current, candidate.pack_id)
                saved = dict(studio.overrides.get(candidate.pack_id, {}))
                saved.pop("layer_overrides", None)
                baseline = replace(baseline, **saved)
                candidate = _parse_style(body, baseline)
            studio.style = candidate
        studio.reconcile(self.packs)
        studio.remember()
        return studio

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
        .replace("__LAYER_RENDER_POLICY__", json.dumps(layer_render_policy()))
        .replace("__BEFORE_FACE__", before_face)
    )
    if not start:
        return canvas_script
    return canvas_script + f"\n{script}\napply(initial);\n{start_poll}\nstartLipSync();\nstartFaceRender();\n"


def render_face_screen() -> str:
    return _web_asset("face-screen.html").rstrip().replace(
        "</figcaption>", '</figcaption>\n<output id="fps-monitor" hidden></output>'
    )


def render_face_controls(*, lip_sync_demo: bool = False) -> str:
    button = ('\n<button type="button" id="lip-sync-demo">Probar sincronización de boca</button>'
              if lip_sync_demo else "")
    status = '<output id="lip-sync-demo-status" role="status"></output>' if lip_sync_demo else ""
    return (_web_asset("face-controls.html").rstrip()
            .replace("__LIP_SYNC_DEMO_BUTTON__", button)
            .replace("__LIP_SYNC_DEMO_STATUS__", status))


def render_face_page(
    *, css: str = "", avatar_start: str = "", avatar_end: str = "",
    script: str = "", start_poll: str = "poll();", title: str = "Digital eyes",
    before_face: str = "",
) -> bytes:
    """Compose the standalone canvas and controls using trusted fragments."""
    return (
        _FACE_TEMPLATE.replace("Digital eyes | IA Personal", f"{title} | IA Personal")
        .replace("<h1>Digital eyes</h1>", f"<h1>{title}</h1>")
        .replace("__FACE_CSS__", _web_asset("face.css").rstrip())
        .replace("__EXTRA_CSS__", css)
        .replace("__AVATAR_START__", avatar_start)
        .replace("__FACE_SCREEN__", render_face_screen())
        .replace("__FACE_CONTROLS__", render_face_controls(lip_sync_demo=True))
        .replace("__AVATAR_END__", avatar_end)
        .replace("__FACE_JS__", render_face_script(
            script=script, start_poll=start_poll, before_face=before_face,
        ).rstrip())
        .encode("utf-8")
    )


_HTML = render_face_page()


_COMPANION_HTML = b"""<!doctype html>
<html lang="es"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Companion Dock | IA Personal</title>
<link rel="stylesheet" href="/assets/face.css">
<script defer src="/assets/companion.js"></script></head>
<body class="companion-dock">
<main class="dock-frame">
<canvas width="240" height="240" aria-label="Avatar"></canvas>
<div class="dock-overlay">
<button type="button" id="dock-toggle" aria-pressed="false">Estado</button>
<div id="dock-details" hidden>
<output id="dock-state" role="status"></output>
<output id="fps-monitor" hidden></output>
</div>
</div>
</main>
</body></html>"""
_COMPANION_JS = render_face_script(start=False).encode("utf-8")
