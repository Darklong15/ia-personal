from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from io import BytesIO
import json
from pathlib import Path
import select
import socket
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import monotonic, perf_counter, sleep
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4
import wave

from ai_workspace.conversation_bridge import (
    ConversationBridgeError, FaceExpressionClient, LiveConversationBridge,
)
from ai_workspace.face_simulator import FaceSimulatorConfig, FaceSimulatorServer
from ai_workspace.lip_sync import (
    FRAME_MS, LIP_SYNC_DEMO_PATH, LIP_SYNC_PATH, LIP_SYNC_PLAYBACK_PATH, LIP_SYNC_WAV_PATH,
    MouthTrack, MouthTrackStore, wav_envelope,
)
from ai_workspace.web_chat_ui import WebChatServer, WebChatSession
from ai_workspace.workspace_manager import WorkspaceManager


def pcm_wav(levels, *, width=2, channels=1, repeats=1):
    rate = 8000
    output = BytesIO()
    with wave.open(output, "wb") as writer:
        writer.setparams((channels, width, rate, 0, "NONE", ""))
        scale = 1 << (width * 8 - 1)
        samples = b"".join(
            (int(value * scale) + (128 if width == 1 else 0)).to_bytes(
                width, "little", signed=width != 1,
            ) * (rate * FRAME_MS // 1000 * channels)
            for value in levels
        )
        writer.writeframes(samples * repeats)
    return output.getvalue()


class WavEnvelopeTests(unittest.TestCase):
    def test_pulses_and_gated_pauses_at_supported_pcm_widths(self):
        for width in (1, 2, 3, 4):
            with self.subTest(width=width):
                envelope = wav_envelope(pcm_wav([0, .25, .5, .005, 0, .5, 0], width=width, channels=2))
                self.assertEqual(envelope.duration_ms, 175)
                rest, low, peak, noise, pause, second_peak, end = envelope.amplitudes
                self.assertEqual((rest, noise, pause, end), (0, 0, 0, 0))
                self.assertTrue(0 < low < second_peak < peak <= 1)
                self.assertGreater(peak, .8)

    def test_rejects_corrupt_unsupported_oversized_or_long_wavs(self):
        valid = pcm_wav([.5, 0])
        split_frame = valid[:-1]
        split_frame = split_frame[:4] + (len(split_frame) - 8).to_bytes(4, "little") + split_frame[8:]
        for audio in (b"broken", valid[:-2], split_frame, valid[:20] + b"\x03\x00" + valid[22:],
                      pcm_wav([.5], repeats=4801)):
            with self.subTest(length=len(audio)):
                self.assertIsNone(wav_envelope(audio))
        with patch("ai_workspace.lip_sync.MAX_WAV_BYTES", len(valid) - 1):
            self.assertIsNone(wav_envelope(valid))

    def test_monotonic_expiry_and_cancel_without_player_completion(self):
        envelope = wav_envelope(pcm_wav([.5, 0]))
        store = MouthTrackStore()
        cancel = Event()
        track = MouthTrack(uuid4().hex, 5.0, envelope)
        store.publish(track, cancel)
        with patch("ai_workspace.lip_sync.perf_counter", return_value=5.025):
            self.assertEqual(store.snapshot()["track"]["elapsed_ms"], 25)
            self.assertNotIn("amplitudes", store.snapshot(track.playback_id)["track"])
            cancel.set()
            self.assertIsNone(store.snapshot()["track"])
        store.publish(MouthTrack(uuid4().hex, 5.001, envelope))
        with patch("ai_workspace.lip_sync.perf_counter", return_value=5.052):
            self.assertIsNone(store.snapshot()["track"])

    def test_late_relay_cannot_restart_a_retired_track(self):
        store = MouthTrackStore()
        envelope = wav_envelope(pcm_wav([.5], repeats=40))
        now = perf_counter()
        old = MouthTrack(uuid4().hex, now - .01, envelope)
        store.clear(old.playback_id, started_at=old.started_at)
        store.publish(old)
        self.assertIsNone(store.snapshot()["track"])
        current = MouthTrack(uuid4().hex, now, envelope)
        store.publish(current)
        store.clear(old.playback_id, started_at=old.started_at)
        self.assertEqual(store.snapshot()["track"]["playback_id"], current.playback_id)


class PlaybackIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.audio = pcm_wav([.25, 0, .5, 0], repeats=60)
        self.engine = Mock(**{"synthesize.return_value": self.audio})
        self.chat = Mock(**{"chat.return_value": '{"emotion":"happy","reply":"Hola"}'})
        self.bridge = LiveConversationBridge(
            self.chat, workspace_root=self.root, voice_mode="piper",
            tts_engine_factory=lambda _mode: self.engine,
        )
        self.config = FaceSimulatorConfig(port=0, packs_dir=self.root, state_dir=self.root)

    def start_server(self, server):
        self.addCleanup(server.server_close)
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": .01}, daemon=True)
        worker.start()
        self.addCleanup(worker.join, 2)
        self.addCleanup(server.shutdown)
        return server

    def request(self, server, path, *, method="GET", data=None, headers=None):
        connection = HTTPConnection("127.0.0.1", server.server_port, timeout=2)
        try:
            connection.request(method, path, None if data is None else json.dumps(data),
                               {"Content-Type": "application/json", **(headers or {})})
            response = connection.getresponse()
            return response.status, response.headers, response.read()
        finally:
            connection.close()

    def read_track(self, server, query=""):
        status, headers, body = self.request(server, LIP_SYNC_PATH + query)
        self.assertEqual(status, 200)
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(headers["Cross-Origin-Resource-Policy"], "same-origin")
        self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
        self.assertIsNone(headers["Access-Control-Allow-Origin"])
        self.assertNotIn(json.dumps(str(self.root))[1:-1].encode(), body)
        return json.loads(body)["track"]

    def web_server(self):
        session = WebChatSession(self.bridge, model="mock", expression=self.config.expression,
                                 workspace_manager=WorkspaceManager(self.root))
        return self.start_server(WebChatServer(self.config, session))

    def browser_turn(self, server):
        status, _, raw = self.request(server, "/api/chat", method="POST", data={"text": "Hola"})
        self.assertEqual(status, 200, raw)
        return json.loads(raw)

    def browser_control(self, server, playback_id, **data):
        return self.request(server, LIP_SYNC_PLAYBACK_PATH, method="POST",
                            data={"playback_id": playback_id, **data}, headers={"Origin": server.url})[0]

    def test_browser_wav_is_single_use_and_track_starts_only_on_audio_clock_ack(self):
        server = self.web_server()
        self.bridge.audio_player = Mock()
        files_before = set(self.root.rglob("*"))
        for mode in ("piper", "v14"):
            with self.subTest(mode=mode):
                self.bridge.set_voice_mode(mode)
                turn = self.browser_turn(server)
                playback = turn["playback"]
                playback_id = playback["playback_id"]
                wav_url = LIP_SYNC_WAV_PATH + "?playback_id=" + playback_id
                self.assertFalse(turn["voice_played"])
                self.assertIsNone(turn["voice_warning"])
                self.assertNotIn("started_at", playback)
                self.assertIsNone(self.read_track(server))
                self.assertEqual(self.browser_control(server, playback_id, elapsed_ms=0), 404)
                for headers, expected in (
                    ({"Origin": "http://elsewhere.invalid"}, 403),
                    ({"Sec-Fetch-Site": "same-site"}, 403),
                    ({"Host": "elsewhere.invalid"}, 400),
                ):
                    self.assertEqual(self.request(server, wav_url, headers=headers)[0], expected)
                self.assertEqual(self.request(server, LIP_SYNC_WAV_PATH + "?playback_id=../wav")[0], 400)
                with ThreadPoolExecutor() as workers:
                    responses = list(workers.map(lambda _: self.request(server, wav_url), range(2)))
                self.assertEqual(sorted(status for status, _, _ in responses), [200, 404])
                _, headers, audio = next(item for item in responses if item[0] == 200)
                self.assertEqual(audio, self.audio)
                self.assertEqual(headers["Content-Type"], "audio/wav")
                self.assertEqual(int(headers["Content-Length"]), len(audio))
                self.assertEqual(headers["Cache-Control"], "no-store")
                self.assertEqual(headers["Cross-Origin-Resource-Policy"], "same-origin")
                self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
                self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
                self.assertIsNone(headers["Access-Control-Allow-Origin"])
                self.assertIsNone(self.bridge._browser_voice.audio)
                self.assertIsNone(self.read_track(server))
                self.assertEqual(self.request(server, LIP_SYNC_PLAYBACK_PATH, method="POST",
                                              data={"playback_id": playback_id})[0], 403)
                self.assertEqual(self.browser_control(server, playback_id, elapsed_ms=-1), 400)
                before = perf_counter()
                self.assertEqual(self.browser_control(server, playback_id, elapsed_ms=125), 200)
                after = perf_counter()
                track = self.read_track(server)
                self.assertEqual(track["amplitudes"], playback["amplitudes"])
                self.assertLessEqual(before - .125, track["started_at"])
                self.assertLessEqual(track["started_at"], after - .125)
                self.assertEqual(server.expression.operational_state, "speaking")
                self.assertEqual(self.browser_control(server, playback_id, elapsed_ms=0), 404)
                self.assertEqual(self.browser_control(server, playback_id), 200)
                self.assertIsNone(self.read_track(server))
                self.assertEqual(server.expression.operational_state, "idle")
        self.bridge.audio_player.assert_not_called()
        self.assertEqual(set(self.root.rglob("*")), files_before)

    def test_browser_wav_is_retired_on_cancel_next_turn_and_expiry(self):
        server = self.web_server()
        obsolete = self.browser_turn(server)["playback"]["playback_id"]
        current = self.browser_turn(server)["playback"]["playback_id"]
        self.assertNotEqual(obsolete, current)
        self.assertEqual(self.request(server, LIP_SYNC_WAV_PATH + "?playback_id=" + obsolete)[0], 404)
        self.assertEqual(self.browser_control(server, obsolete), 200)
        self.assertEqual(self.bridge._browser_voice.audio, self.audio)
        self.assertEqual(self.browser_control(server, current), 200)
        self.assertEqual(self.request(server, LIP_SYNC_WAV_PATH + "?playback_id=" + current)[0], 404)

        expired = Event()
        finish = self.bridge._finish_browser_voice_locked

        def observe_expiry(*args):
            finish(*args)
            expired.set()

        with patch("ai_workspace.conversation_bridge.BROWSER_WAV_TTL", .15), \
                patch.object(self.bridge, "_finish_browser_voice_locked", side_effect=observe_expiry):
            old = self.browser_turn(server)["playback"]["playback_id"]
            self.assertTrue(expired.wait(2))  # No HTTP read is needed to release the bytes.
        self.assertIsNone(self.bridge._browser_voice)
        self.assertEqual(self.request(server, LIP_SYNC_WAV_PATH + "?playback_id=" + old)[0], 404)

    def test_oversized_browser_wav_is_never_staged_or_played_on_server(self):
        server = self.web_server()
        self.bridge.audio_player = Mock()
        with patch("ai_workspace.lip_sync.MAX_WAV_BYTES", len(self.audio) - 1):
            turn = self.browser_turn(server)
        self.assertNotIn("playback", turn)
        self.assertIn("Piper", turn["voice_warning"])
        self.assertIsNone(self.bridge._browser_voice)
        self.bridge.audio_player.assert_not_called()

    def test_rejected_posts_drain_split_bodies_on_both_servers(self):
        face = self.start_server(FaceSimulatorServer(self.config))
        chat = self.web_server()
        for server, path, origin, size, expected in (
            (face, "/api/expression", "null", 4096, 400),
            (face, "/api/expression", face.url, 2049, 400),
            (chat, "/api/chat/stream", "null", 4096, 400),
            (chat, "/api/chat", chat.url, 16 * 1024 + 1, 400),
            (chat, LIP_SYNC_PLAYBACK_PATH, "null", 4096, 403),
        ):
            with self.subTest(path=path, origin=origin, size=size):
                connection = HTTPConnection("127.0.0.1", server.server_port, timeout=2)
                self.addCleanup(connection.close)
                connection.putrequest("POST", path)
                connection.putheader("Origin", origin)
                connection.putheader("Content-Type", "application/json")
                connection.putheader("Content-Length", str(size))
                connection.endheaders(b"x")
                self.assertFalse(select.select([connection.sock], [], [], .05)[0])
                connection.send(b"x" * (size - 1))
                response = connection.getresponse()
                self.assertEqual(response.status, expected)
                self.assertEqual(json.loads(response.read()), {"error": "invalid request"})
        self.chat.chat.assert_not_called()

    def test_rejection_never_waits_for_oversized_or_ambiguous_framing(self):
        server = self.web_server()
        for framing in (
            b"Content-Length: 65537\r\n",
            b"Content-Length: 20\r\nContent-Length: 21\r\n",
            b"Content-Length: 20\r\nTransfer-Encoding: chunked\r\n",
        ):
            with self.subTest(framing=framing), socket.create_connection(
                ("127.0.0.1", server.server_port), timeout=.8,
            ) as connection:
                connection.sendall(b"POST /api/chat/stream HTTP/1.1\r\nHost: " + server.authority.encode()
                                   + b"\r\nOrigin: null\r\n" + framing + b"\r\n")
                with connection.makefile("rb") as response:
                    self.assertTrue(response.readline().startswith(b"HTTP/1.0 400 "))

    def test_web_chat_and_dock_share_playback_and_cancel_before_audio_returns(self):
        session = WebChatSession(self.bridge, model="mock", expression=self.config.expression,
                                 workspace_manager=WorkspaceManager(self.root))
        server = self.start_server(WebChatServer(self.config, session))
        self.assertIn(b"/assets/canvas.js", self.request(server, "/")[2])
        self.assertIn(b"/assets/companion.js", self.request(server, "/companion")[2])
        for script in ("canvas", "companion"):
            self.assertIn(b'"/api/lip-sync"', self.request(server, f"/assets/{script}.js")[2])
        started, release, cancel = Event(), Event(), Event()

        def play(audio):
            received.append(audio)
            started.set()
            release.wait(5)

        received = []
        self.bridge.audio_player = play
        with ThreadPoolExecutor() as workers:
            turn = workers.submit(self.bridge.process_turn, "Hola", cancel=cancel)
            try:
                self.assertTrue(started.wait(2))
                self.assertIs(received[0], self.audio)
                track = self.read_track(server)
                update = self.read_track(server, "?playback_id=" + track["playback_id"])
                self.assertNotIn("amplitudes", update)
                self.assertGreaterEqual(update["elapsed_ms"], track["elapsed_ms"])
                self.assertEqual(track["amplitudes"][1], 0)
                headers = {"Content-Type": "application/json", "Origin": server.url}
                self.assertEqual(self.request(server, LIP_SYNC_PATH, method="POST",
                                              headers=headers)[0], 404)
                cancel.set()
                self.assertIsNone(self.read_track(server))
                self.assertFalse(turn.done())
            finally:
                release.set()
            with self.assertRaisesRegex(ConversationBridgeError, "chat cancelled"):
                turn.result(2)
        self.assertEqual(session.expression.operational_state, "idle")

    def test_standalone_relay_demo_and_origin_checks(self):
        server = self.start_server(FaceSimulatorServer(self.config))
        self.assertIn(b'id="lip-sync-demo"', self.request(server, "/")[2])
        self.assertIn(b'"/api/lip-sync"', self.request(server, "/assets/companion.js")[2])
        for headers in ({}, {"Origin": "http://elsewhere.invalid"}):
            self.assertEqual(self.request(
                server, LIP_SYNC_DEMO_PATH, method="POST", data={},
                headers={"Content-Type": "application/json", **headers},
            )[0], 400)
        self.assertEqual(self.request(server, LIP_SYNC_PATH, headers={"Host": "elsewhere.invalid"})[0], 400)
        self.assertEqual(self.request(server, LIP_SYNC_PATH + "?playback_id=../private")[0], 400)
        self.assertEqual(self.request(
            server, LIP_SYNC_DEMO_PATH, method="POST", data={},
            headers={"Content-Type": "application/json", "Origin": server.url},
        )[0], 200)
        demo = self.read_track(server)
        self.assertIn(0, demo["amplitudes"])
        self.assertGreater(max(demo["amplitudes"]), 0)

        self.bridge.face_client = FaceExpressionClient(server.url)
        self.bridge.set_face_enabled(True)
        started, release, cancel = Event(), Event(), Event()

        def play(_audio):
            started.set()
            release.wait(5)

        self.bridge.audio_player = play
        with ThreadPoolExecutor() as workers:
            turn = workers.submit(self.bridge.process_turn, "Hola", cancel=cancel)
            try:
                self.assertTrue(started.wait(2))
                self.assertNotEqual(demo["playback_id"], self.read_track(server)["playback_id"])
                self.assertEqual(server.expression.operational_state, "speaking")
                cancel.set()
                deadline = monotonic() + 2
                while self.read_track(server) is not None and monotonic() < deadline:
                    sleep(.01)
                self.assertIsNone(self.read_track(server))
                self.assertFalse(turn.done())
            finally:
                release.set()
            with self.assertRaisesRegex(ConversationBridgeError, "chat cancelled"):
                turn.result(2)

    def test_consecutive_turns_and_player_failure_clear_only_their_track(self):
        old_started, old_release, new_started, new_release = (Event() for _ in range(4))
        newer_audio = pcm_wav([.5, .3, 0], repeats=80)
        self.engine.synthesize.side_effect = [self.audio, newer_audio]

        def play(audio):
            if audio is self.audio:
                old_started.set()
                old_release.wait(5)
            else:
                new_started.set()
                new_release.wait(5)
                raise RuntimeError("playback failed")

        self.bridge.audio_player = play
        with ThreadPoolExecutor() as workers:
            try:
                old = workers.submit(self.bridge.process_turn, "Primero")
                self.assertTrue(old_started.wait(2))
                earlier = self.bridge.mouth_tracks.snapshot()["track"]
                during_chat = []
                self.chat.chat.side_effect = lambda _text: (
                    during_chat.append(self.bridge.mouth_tracks.snapshot()["track"])
                    or self.chat.chat.return_value
                )
                new = workers.submit(self.bridge.process_turn, "Segundo")
                self.assertTrue(new_started.wait(2))
                self.assertEqual(during_chat, [None])
                later = self.bridge.mouth_tracks.snapshot()["track"]
                self.assertNotEqual(earlier["playback_id"], later["playback_id"])
                old_release.set()
                self.assertTrue(old.result(2).voice_played)
                self.assertEqual(later["playback_id"], self.bridge.mouth_tracks.snapshot()["track"]["playback_id"])
            finally:
                old_release.set()
                new_release.set()
            self.assertFalse(new.result(2).voice_played)
        self.assertIsNone(self.bridge.mouth_tracks.snapshot()["track"])

    def test_corrupt_audio_keeps_player_and_existing_expression_fallback(self):
        audio = b"RIFF truncated"
        self.engine.synthesize.return_value = audio
        observed = []
        self.bridge.face_client = Mock()
        self.bridge.set_face_enabled(True)
        self.bridge.audio_player = lambda data: observed.append((data, self.bridge.mouth_tracks.snapshot()))
        self.assertTrue(self.bridge.process_turn("Hola").voice_played)
        self.assertEqual(observed, [(audio, {"track": None})])
        states = [call.args[0].operational_state for call in self.bridge.face_client.send.call_args_list]
        self.assertEqual(states, ["thinking", "speaking", "idle"])
