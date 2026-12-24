"""Images: local mflux (a stand-in CLI) first, OpenAI (a stand-in server) as the gated fallback, and the window."""

from __future__ import annotations

import base64
import http.client
import json
import os
from unittest import mock

from assistant.core.artifacts import Artifacts
from assistant.core.notify import Notifier
from assistant.core.remote import Devices
from assistant.core.services import start
from assistant.core.settings import Home, init_home
from assistant.plugins.images.plugin import ImagesPlugin
from assistant.voice.assistant import Assistant
from assistant.voice.server import VoiceServer, VoiceSettings
from tests.helpers import StandIn, TempDirTestCase, write_fake_cli
from tests.voice_fakes import FakeConversation

PNG_B64 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="


class ImageTests(TempDirTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.calls = self.tmp / "mflux.json"
        self.mflux = write_fake_cli(self.tmp, "mflux-generate", f"""
import base64, json, pathlib, sys
args = sys.argv[1:]
pathlib.Path({str(self.calls)!r}).write_text(json.dumps({{"args": args, "prompt": sys.stdin.read()}}))
pathlib.Path(args[args.index("--output") + 1]).write_bytes(base64.b64decode({PNG_B64!r}))
""")
        self.home = Home(self.tmp / "home")
        init_home(self.home)
        self.home.assistant_yaml.write_text("plugins: [images]\nnotify:\n  desktop: false\n"
                                            "gate:\n  daily: {image.cloud: 1}\n")
        self.services = start(self.home, backends={}, builtin={"images": ImagesPlugin},
                              notifier=Notifier(desktop=False))
        self.plugin = self.services.plugins[0]
        assert isinstance(self.plugin, ImagesPlugin)

    def configure(self, **values: str) -> None:
        path = self.home.config / "images.yaml"
        text = path.read_text()
        for key, value in values.items():
            text = "\n".join(f"{key}: {value}" if line.startswith(f"{key}:") else line for line in text.splitlines())
        path.write_text(text + "\n")

    def test_mflux_makes_it_locally_with_the_prompt_on_stdin(self) -> None:
        self.configure(engine="mflux", mflux_command=str(self.mflux))
        reply = Assistant(self.services).handle("make an image of a red fox in the snow")[0]
        self.assertEqual(reply.say, "I'm making it; I'll tell you when it's ready.")
        self.assertTrue(self.services.tasks.wait(10), "the background image finishes before the test ends")
        made = self.plugin.make("a red fox in the snow")
        self.assertEqual(made.say, "Your image is ready.")
        call = json.loads(self.calls.read_text())
        self.assertEqual(call["prompt"], "a red fox in the snow")
        self.assertNotIn("red fox", " ".join(call["args"]), "the prompt never appears in the arguments")
        self.assertEqual(call["args"][call["args"].index("--model") + 1], "schnell")
        png = made.show.split("](", 1)[1].split(")", 1)[0]
        name = png.rsplit("/", 1)[1]
        self.assertEqual(self.services.artifacts.image(name), base64.b64decode(PNG_B64))
        page = self.services.artifacts.load(name[:-4] + ".md")
        self.assertIn(f"![a red fox in the snow](/artifacts/{name})", page)

    def test_openai_is_the_gated_fallback(self) -> None:
        self.configure(engine="openai")
        answer = (200, {"Content-Type": "application/json"}, json.dumps({"data": [{"b64_json": PNG_B64}]}))
        with StandIn(answer) as openai, mock.patch.dict(os.environ, {"OPENAI_API_KEY": "sk-test",
                                                                      "OPENAI_BASE_URL": f"{openai.url}/v1"}):
            self.assertEqual(self.plugin.make("a lighthouse at dawn").say, "Your image is ready.")
            self.assertIn("today's limit of 1", self.plugin.make("another one").say)
        (request,) = openai.requests
        self.assertEqual(request.path, "/v1/images/generations")
        self.assertEqual(json.loads(request.body)["model"], "gpt-image-2.5-flare")
        self.assertEqual(request.headers["Authorization"], "Bearer sk-test")

    def test_without_an_engine_it_says_how_to_get_one(self) -> None:
        self.configure(mflux_command=str(self.tmp / "missing"))
        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": ""}):
            self.assertIn("install mflux", self.plugin.make("a cat").say)


class WindowTests(TempDirTestCase):
    def test_the_window_serves_saved_pictures_and_nothing_else(self) -> None:
        artifacts = Artifacts(self.tmp / "artifacts")
        saved = artifacts.save("Image: fox", "# fox\n\n![fox]({image})", image=base64.b64decode(PNG_B64))
        server = VoiceServer(FakeConversation(), settings=VoiceSettings(port=0), artifacts=artifacts,
                             devices=Devices(self.tmp / "devices.json", self.tmp / "pairing.json"))
        server.start()
        self.addCleanup(server.stop)

        def get(path: str) -> tuple[int, str, bytes]:
            connection = http.client.HTTPConnection("127.0.0.1", server.port, timeout=5)
            connection.request("GET", path, headers={"Host": f"127.0.0.1:{server.port}"})
            response = connection.getresponse()
            result = (response.status, response.getheader("Content-Type", ""), response.read())
            connection.close()
            return result

        status, kind, body = get(f"/artifacts/{saved.name[:-3]}.png")
        self.assertEqual((status, kind, body), (200, "image/png", base64.b64decode(PNG_B64)))
        status, _, page = get(f"/artifacts/{saved.name}")
        self.assertIn(f'<img src="/artifacts/{saved.name[:-3]}.png" alt="fox"', page.decode())
        for missing in ("/artifacts/nope.png", "/artifacts/..%2F..%2Fsecret.png"):
            with self.subTest(path=missing):
                self.assertEqual(get(missing)[0], 404)
        with self.assertRaises(ValueError):
            artifacts.save("Not a picture", "{image}", image=b"GIF89a")
