"""The voice: the persona's voice and speed reach speech-server, the text is said right, and a new persona starts
fresh (decision 35)."""

from __future__ import annotations

import json
import unittest
from types import SimpleNamespace

import yaml
from fakes import FakeClient, FakeServer, TempHome

from qwenbot.models import catalog
from qwenbot.noca.cli import Noca
from qwenbot.personas import PersonaError, Personas
from qwenbot.server.core import Core
from qwenbot.util.procs import Done
from qwenbot.voice.neural import NeuralKokoro

WAV = b"RIFF" + b"\0" * 40


class SpeechServer:
    """speech-server's routes as a test sets them: each path answers a status (200 gives a WAV)."""

    def __init__(self, answers):
        self.answers, self.asked = answers, []

    def post(self, path, body, kind):
        self.asked.append((path, json.loads(body)))
        status = self.answers.get(path, 404)
        if callable(status):
            status = status(json.loads(body))
        return SimpleNamespace(status=status, body=WAV if status == 200 else b"")


class RouteTests(unittest.TestCase):
    def test_the_voice_and_speed_go_to_the_documented_route(self):
        server = SpeechServer({"/v1/audio/speech": 200})
        speaker = NeuralKokoro(server, voice="bm_george", speed=1.15)
        self.assertEqual(speaker.wav("Good evening."), WAV)
        path, body = server.asked[0]
        self.assertEqual((path, body["voice"], body["speed"], body["input"], body["model"]),
                         ("/v1/audio/speech", "bm_george", 1.15, "Good evening.", "tts-1"))

    def test_an_older_server_gets_speak_and_it_is_remembered(self):
        server = SpeechServer({"/speak": 200})
        speaker = NeuralKokoro(server, voice="bm_george")
        speaker.wav("One.")
        speaker.wav("Two.")
        self.assertEqual([path for path, _ in server.asked], ["/v1/audio/speech", "/speak", "/speak"])

    def test_a_voice_the_server_lacks_falls_back_to_the_default_once(self):
        server = SpeechServer({"/v1/audio/speech": lambda body: 200 if body["voice"] == "af_heart" else 400})
        speaker = NeuralKokoro(server, voice="zz_unknown")
        self.assertEqual(speaker.wav("Hello."), WAV)
        speaker.wav("Again.")
        self.assertEqual([body["voice"] for _, body in server.asked], ["zz_unknown", "af_heart", "af_heart"])
        self.assertIn("has no zz_unknown voice", speaker.voice_problem)
        speaker.voice = "bm_george"  # a persona with a voice the server has gets it, not the default
        server.answers["/v1/audio/speech"] = 200
        speaker.wav("Good evening.")
        self.assertEqual((server.asked[-1][1]["voice"], speaker.voice_problem), ("bm_george", ""))


class Speaker:
    def __init__(self):
        self.said, self.used = [], []

    def use(self, **options):
        self.used.append(options)

    def wav(self, text):
        self.said.append(text)
        return WAV


class PersonaVoiceTests(TempHome):
    def core(self):
        speaker = Speaker()
        core = Core(self.home, client=FakeClient({"brain": ["Hi."]}), servers={r: FakeServer(r) for r in catalog.ROLES},
                    noca=Noca("noca", runner=lambda *a, **k: Done(1, "", "")), transcriber=None, speaker=speaker)
        return core, speaker

    def test_what_the_voice_is_given_is_said_right(self):
        core, speaker = self.core()
        core.voice("It's 44 degrees, Qwen says.")
        self.assertEqual(speaker.said[-1], "Its forty four degrees, Kwen says.")

    def test_a_new_persona_brings_its_voice_and_speed_and_starts_fresh(self):
        core, speaker = self.core()
        core.personas.save({"name": "Jarvis", "personality": "Dry British wit.", "reply_style": "Crisp.",
                            "voice": {"builtin": "bm_george", "speed": 0.9}}, new=True)
        core.scheduler.release(core.scheduler.acquire("brain"))
        list(core.brain.converse_stream("hello"))
        self.assertEqual(len(core.brain._history), 1)
        core.use_persona("jarvis")
        self.assertEqual((speaker.used[-1]["voice"], speaker.used[-1]["speed"]), ("bm_george", 0.9))
        self.assertEqual(core.brain._history, [])  # the old persona's manner doesn't carry over
        system = core.brain._messages([])[0]["content"]
        self.assertIn("You are Jarvis", system)
        self.assertLess(system.index("Dry British wit."), system.index("How you talk"))


class PersonaFileTests(TempHome):
    def test_speed_is_checked(self):
        personas = Personas(self.home)
        with self.assertRaisesRegex(PersonaError, "between 0.7"):
            personas.save({"name": "Rush", "personality": "Fast.", "voice": {"builtin": "af_heart", "speed": 2}},
                          new=True)

    def test_old_personas_bring_their_character_under_any_of_its_usual_names(self):
        old = self.home.root.parent / "old"
        (old / "config" / "personas").mkdir(parents=True)
        (old / "config" / "personas" / "ultron.yaml").write_text(yaml.safe_dump(
            {"name": "Ultron", "system_prompt": "Menacing but helpful.", "voice": {"builtin": "am_onyx"}}))
        personas = Personas(self.home)
        self.assertEqual(personas.import_old(old), ["ultron"])
        self.assertEqual(personas.get("ultron").personality, "Menacing but helpful.")


if __name__ == "__main__":
    unittest.main()
