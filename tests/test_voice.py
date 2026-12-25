"""Speech on the Neural Engine (against a fake speech-server), voice ID, Smart Turn, voice design, voice-checked
approvals, and the coder comparison."""

from __future__ import annotations

import json
import math
import struct
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from fakes import FakeClient, FakeServer, TempHome, call

from qwenbot.models import catalog
from qwenbot.noca.cli import Noca
from qwenbot.personas import Personas
from qwenbot.server.core import Core
from qwenbot.util.procs import Done
from qwenbot.voice.neural import NeuralKokoro, NeuralTranscriber, SpeakerEmbedder, SpeechServer
from qwenbot.voice.speech import pcm_wav
from qwenbot.voice.stream import FRAME_MS, TurnDetector
from qwenbot.voice.turn import SmartTurn
from qwenbot.voice.voiceid import VoiceID, VoiceIDError, cosine
from qwenbot.work import compare
from qwenbot.work.events import EventFeed
from qwenbot.work.runner import Runner
from qwenbot.work.store import Store


def tone(seconds: float, hz: float, loud: float = 0.3) -> bytes:
    count = int(16_000 * seconds)
    return b"".join(struct.pack("<h", int(loud * 32767 * math.sin(2 * math.pi * hz * n / 16_000)))
                    for n in range(count))


class FakeSpeechServer:
    """speech-server: /health, both transcription routes, /speak, /embed-speaker."""

    def __init__(self, *, know_parakeet: bool = False) -> None:
        self.paths: list[str] = []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def log_message(self, *args):
                pass

            def _send(self, status, body, kind="application/json"):
                self.send_response(status)
                self.send_header("Content-Type", kind)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                fake.paths.append(self.path)
                self._send(200, b'{"status": "ok"}')

            def do_POST(self):
                fake.paths.append(self.path)
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                if self.path == "/v1/audio/transcriptions":
                    if not know_parakeet:
                        self._send(400, b'{"error": "unknown model parakeet"}')
                    else:
                        self._send(200, b'{"text": "hello from the neural engine"}')
                elif self.path == "/transcribe":
                    self._send(200, b'{"text": "hello from transcribe", "language": "en"}')
                elif self.path == "/speak":
                    request = json.loads(body)
                    fake.spoken = request
                    self._send(200, pcm_wav(b"\x00\x00" * 1600, rate=24_000), "audio/wav")
                elif self.path == "/embed-speaker":
                    # A "voice" is the dominant pitch of the clip: two tones give two clearly different prints.
                    samples = struct.unpack(f"<{(len(body) - 44) // 2}h", body[44:44 + ((len(body) - 44) // 2) * 2])
                    crossings = sum(1 for a, b in zip(samples, samples[1:], strict=False) if (a < 0) != (b < 0))
                    pitch = crossings / max(1, len(samples))
                    vector = [math.cos(pitch * 400 * (k + 1)) for k in range(32)]
                    self._send(200, json.dumps(vector).encode())
                else:
                    self._send(404, b"{}")

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.http.daemon_threads = True
        self.port = self.http.server_address[1]
        threading.Thread(target=self.http.serve_forever, daemon=True).start()

    def close(self):
        self.http.shutdown()
        self.http.server_close()


class NeuralEngineTests(TempHome):
    def setUp(self):
        super().setUp()
        self.fake = FakeSpeechServer()
        self.server = SpeechServer(self.fake.port, self.home.log("speech"), binary="speech-server")

    def tearDown(self):
        self.fake.close()
        super().tearDown()

    def test_recognition_falls_back_to_transcribe_when_the_alias_is_unknown(self):
        transcriber = NeuralTranscriber(self.server)
        turn = transcriber.listen()
        turn.add(b"\x01\x00" * 16000)
        self.assertEqual(turn.finish(), "hello from transcribe")
        turn = transcriber.listen()
        turn.add(b"\x01\x00" * 8000)
        turn.finish()
        self.assertEqual(self.fake.paths.count("/v1/audio/transcriptions"), 1, "the alias is tried once")

    def test_kokoro_speaks_through_the_server_with_the_personas_voice(self):
        kokoro = NeuralKokoro(self.server, voice="bm_george")
        audio = kokoro.wav("Good evening.")
        self.assertEqual(audio[:4], b"RIFF")
        self.assertEqual(self.fake.spoken, {"text": "Good evening.", "engine": "kokoro", "language": "en",
                                            "voice": "bm_george"})

    def test_a_dead_server_falls_back_to_the_gpu_voice(self):
        class GpuVoice:
            voice, available, loading, problem = "af_heart", True, False, ""

            def start(self):
                pass

            def wav(self, text):
                return b"gpu:" + text.encode()

        dead = SpeechServer(1, self.home.log("dead"), binary=None)
        kokoro = NeuralKokoro(dead, fallback=GpuVoice)
        kokoro.start()
        self.assertEqual((kokoro.engine, kokoro.wav("Hi.")), ("gpu", b"gpu:Hi."))


class VoiceIDTests(TempHome):
    def setUp(self):
        super().setUp()
        self.fake = FakeSpeechServer()
        server = SpeechServer(self.fake.port, self.home.log("speech"), binary="speech-server")
        self.voiceid = VoiceID(self.home.data / "voiceprint.json", SpeakerEmbedder(server), threshold=0.8)

    def tearDown(self):
        self.fake.close()
        super().tearDown()

    def test_enrol_then_only_your_voice_passes(self):
        status = self.voiceid.enroll(tone(12, 180))
        self.assertTrue(status["enrolled"])
        self.assertEqual((self.home.data / "voiceprint.json").stat().st_mode & 0o777, 0o600)
        self.assertTrue(self.voiceid.check(tone(2, 180))[0])
        ok, score, reason = self.voiceid.check(tone(2, 620))
        self.assertFalse(ok)
        self.assertIn("didn't sound like", reason)
        self.assertFalse(self.voiceid.check(tone(0.3, 180))[0], "too short to tell")

    def test_silence_or_short_recordings_are_refused(self):
        with self.assertRaisesRegex(VoiceIDError, "too short or too quiet"):
            self.voiceid.enroll(b"\x00\x00" * 16_000 * 12)

    def test_cosine(self):
        self.assertAlmostEqual(cosine([1, 0], [2, 0]), 1.0)
        self.assertAlmostEqual(cosine([1, 0], [0, 1]), 0.0)


class SmartTurnTests(unittest.TestCase):
    def test_the_detector_asks_at_a_pause_and_waits_longer_after_a_veto(self):
        detector = TurnDetector(smart=True, calibrate_ms=0)
        speech = [detector.frame(0.2) for _ in range(40)]  # 800 ms said: asked 260 + 80 = 340 ms into the pause
        events = speech + [detector.frame(0.0) for _ in range(17)]
        self.assertEqual([e for e in events if e], ["start", "pause"])
        self.assertEqual(events.index("pause") - 40 + 1, 17)
        detector.veto()
        more = [detector.frame(0.0) for _ in range(200)]
        self.assertEqual((more.index("end") + 17 + 1) * FRAME_MS, 3000)  # "not finished": up to three seconds

    def test_a_short_blip_is_not_asked_about(self):
        detector = TurnDetector(smart=True, calibrate_ms=0)
        events = [detector.frame(0.2) for _ in range(10)] + [detector.frame(0.0) for _ in range(40)]
        self.assertNotIn("pause", events)

    def test_the_model_windows_the_last_eight_seconds(self):
        seen = []

        class Session:
            def run(self, _, feeds):
                seen.append(feeds["audio"].shape)
                return [[[0.91]]]

        from pathlib import Path
        import tempfile

        with tempfile.NamedTemporaryFile(suffix=".onnx") as model:
            smart = SmartTurn(Path(model.name), session_factory=lambda path: Session())
            self.assertTrue(smart.finished(tone(10, 200)))
        self.assertEqual(seen, [(1, 128_000)])
        self.assertIsNone(SmartTurn(None).probability(tone(1, 200)))


class DesignAndApprovalTests(TempHome):
    def make_core(self, script):
        core = Core(self.home, client=FakeClient(script), servers={r: FakeServer(r) for r in catalog.ROLES},
                    noca=Noca("noca", runner=lambda *a, **k: Done(1, "", "")), transcriber=None, speaker=None)
        core.scheduler.release(core.scheduler.acquire("brain"))
        return core

    def test_a_designed_voice_becomes_the_personas_clip(self):
        class Designer:
            def design(self, description, text):
                self.asked = (description, text)
                return pcm_wav(b"\x00\x00" * 8000, rate=24_000)

        personas = Personas(self.home)
        personas.seed()
        designer = Designer()
        persona = personas.design_voice("qwen", "A warm, low, unhurried voice with a slight smile", designer)
        self.assertEqual(persona.voice.clip, "qwen-voice.wav")
        self.assertIn("synthetic voice", persona.voice.rights)
        self.assertEqual(persona.voice.transcript, designer.asked[1])

    def test_a_spoken_yes_needs_your_voice_but_typing_doesnt(self):
        core = self.make_core({"brain": [lambda m, t: call("approve", id=core.gate.pending()[0].id), "Okay.",
                                         lambda m, t: call("approve", id=core.gate.pending()[0].id), "Done."]})
        core.voice_check = lambda audio: (False, "That didn't sound like your enrolled voice.")
        core.brain.voice_check = core.voice_check
        project = core.store.create_project("P", "p")
        approval = core.store.request_approval(project.id, "deliver", "copy P", "copy")
        list(core.brain.converse_stream("yes, copy it", spoken=True, audio=b"\x00" * 64000))
        self.assertEqual(core.store.approval(approval.id).status, "pending")
        self.assertIn("didn't sound like", core.client.calls[1][1][-1]["content"])
        list(core.brain.converse_stream("yes, copy it", spoken=False))
        self.assertEqual(core.store.approval(approval.id).status, "approved")


class CompareTests(TempHome):
    def test_one_project_per_coder_then_a_report(self):
        store = Store(self.home.db)
        runner = Runner(store, EventFeed(), orchestrator=None, workspace_for=lambda p: None)
        brief = "A command-line tool that converts temperatures between Celsius and Fahrenheit, with tests."
        group = compare.start(runner, "Converter", brief, ["glimmer", "qwen4"], separate_available=False)
        runs = store.group(group)
        self.assertEqual([p.coder for p in runs], ["orchestrator", "brain"])
        store.update(runs[0].id, status="done", started=100.0, finished=400.0)
        store.add_tokens(runs[0].id, 12_345)
        report = compare.report(store, group)
        self.assertFalse(report["finished"])
        self.assertIn("| Glimmer 1.5 | done |", report["markdown"])
        self.assertIn("12,345", report["markdown"])
        with self.assertRaisesRegex(compare.CompareError, "No separate coder"):
            compare.start(runner, "C", brief, ["glimmer", "separate"], separate_available=False)
        with self.assertRaises(compare.CompareError):
            compare.start(runner, "C", brief, ["glimmer"], separate_available=False)


if __name__ == "__main__":
    unittest.main()
