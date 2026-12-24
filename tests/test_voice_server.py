"""The voice server's checks and endpoints (NFR-2.1, NFR-2.2, FR-D1 to FR-D5; acceptance: remote access)."""

from __future__ import annotations

import http.client
import json
import re
import socket
import stat
import threading
import time
import unittest
from dataclasses import replace
from typing import Any
from urllib.parse import urlencode

from assistant.core.announce import Announcement, Announcer
from assistant.core.artifacts import Artifacts
from assistant.core.plugin import Reply
from assistant.core.remote import Devices
from assistant.voice.assistant import Sentence
from assistant.voice.server import CSP, VoiceServer, VoiceSettings, render_markdown
from tests.helpers import TempDirTestCase
from tests.voice_fakes import FakeConversation, FakeSpeaker, FakeTranscriber, FakeWake

TAILNET = "mac.tail1234.ts.net"
FORM = {"Content-Type": "application/x-www-form-urlencoded"}
JSON = {"Content-Type": "application/json"}

Response = tuple[int, dict[str, str], bytes]


class ServerTestCase(TempDirTestCase):
    settings = VoiceSettings(port=0, tailnet_host=TAILNET, hands_free=True)

    def setUp(self) -> None:
        super().setUp()
        self.conversation = FakeConversation()
        self.devices = Devices(self.tmp / "data" / "devices.json", self.tmp / "data" / "pairing.json")
        self.artifacts = Artifacts(self.tmp / "data" / "artifacts")
        self.transcriber, self.speaker, self.wake = FakeTranscriber(), FakeSpeaker(), FakeWake()
        self.server = self.start(self.settings)

    def start(self, settings: VoiceSettings, **engines: Any) -> VoiceServer:
        server = VoiceServer(
            self.conversation, settings=settings, devices=self.devices, artifacts=self.artifacts,
            state_path=self.tmp / "data" / "voice.json", transcriber=engines.get("transcriber", self.transcriber),
            speaker=engines.get("speaker", self.speaker), wake=engines.get("wake", self.wake),
        )
        server.start()
        self.addCleanup(server.stop)
        return server

    def call(self, method: str, path: str, *, host: str | None = None, headers: dict[str, str] | None = None,
             body: Any = None, server: VoiceServer | None = None) -> Response:
        target = server or self.server
        connection = http.client.HTTPConnection("127.0.0.1", target.port, timeout=10)
        payload = json.dumps(body).encode() if isinstance(body, dict) else body
        host_header = host if host is not None else f"127.0.0.1:{target.port}"
        connection.request(method, path, body=payload, headers={"Host": host_header, **(headers or {})})
        response = connection.getresponse()
        data = response.read()
        connection.close()
        return response.status, {key.lower(): value for key, value in response.getheaders()}, data

    def local(self, method: str, path: str, body: Any = None, *, server: VoiceServer | None = None,
              **headers: str) -> Response:
        target = server or self.server
        merged = {"X-Assistant-Token": target.token, "Origin": f"http://127.0.0.1:{target.port}", **headers}
        if body is not None:
            merged.setdefault("Content-Type", "application/json")
        return self.call(method, path, headers=merged, body=body, server=target)

    def remote(self, method: str, path: str, *, key: str | None = None, token: bool = True, origin: bool = True,
               login: str | None = None, body: Any = None, headers: dict[str, str] | None = None) -> Response:
        merged = {"X-Forwarded-For": "100.101.102.103", **(headers or {})}
        if token:
            merged["X-Assistant-Token"] = self.server.token
        if origin:
            merged.setdefault("Origin", f"https://{TAILNET}")
        if key:
            merged["Cookie"] = f"assistant_device={key}"
        if login:
            merged["Tailscale-User-Login"] = login
        return self.call(method, path, host=TAILNET, headers=merged, body=body)

    def pair(self, name: str = "iPhone", login: str | None = None) -> str:
        code = self.devices.start_pairing()
        status, headers, _ = self.remote("POST", "/pair", token=False, login=login, headers=FORM,
                                         body=urlencode({"code": code, "name": name}).encode())
        self.assertEqual(status, 303)
        found = re.match(r"assistant_device=([^;]+)", headers["set-cookie"])
        assert found is not None
        return found.group(1)


class HostAndHeaderTests(ServerTestCase):
    def test_it_listens_only_on_loopback(self) -> None:
        with self.assertRaises(ValueError):
            VoiceServer(self.conversation, settings=self.settings, devices=self.devices, artifacts=self.artifacts,
                        host="0.0.0.0")

    def test_other_host_names_are_refused(self) -> None:
        for host in ("evil.example.com", f"evil.example.com:{self.server.port}", "127.0.0.1:1", "mac.other.ts.net", ""):
            with self.subTest(host=host):
                self.assertEqual(self.call("GET", "/", host=host)[0], 403)

    def test_the_local_window_carries_the_token_strict_headers_and_no_inline_code(self) -> None:
        status, headers, body = self.call("GET", "/")
        self.assertEqual(status, 200)
        self.assertEqual((headers["content-security-policy"], headers["x-content-type-options"],
                          headers["cache-control"]), (CSP, "nosniff", "no-store"))
        self.assertNotIn("unsafe-inline", CSP)
        page = body.decode()
        found = re.search(r'<script type="application/json" id="config">(.*?)</script>', page, re.S)
        assert found is not None
        self.assertEqual(json.loads(found.group(1))["token"], self.server.token)
        self.assertEqual(re.findall(r"<script(?![^>]*(?:src=|application/json))", page), [])
        self.assertNotIn("<style", page)

    def test_the_state_file_is_private_and_removed_on_stop(self) -> None:
        path = self.tmp / "data" / "voice.json"
        self.assertEqual(json.loads(path.read_text()), {"port": self.server.port, "token": self.server.token})
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.server.stop()
        self.assertFalse(path.exists())


class ApiTests(ServerTestCase):
    def test_api_calls_need_the_token(self) -> None:
        self.assertEqual(self.call("GET", "/api/state")[0], 401)
        self.assertEqual(self.call("GET", "/api/state", headers={"X-Assistant-Token": "wrong"})[0], 401)
        self.assertEqual(self.local("GET", "/api/state")[0], 200)

    def test_the_origin_must_be_this_server_and_browser_posts_must_send_one(self) -> None:
        self.assertEqual(self.local("POST", "/api/say", {"text": "hi"}, Origin="http://evil.example.com")[0], 403)
        no_origin = self.call("POST", "/api/say", headers={"X-Assistant-Token": self.server.token, **JSON},
                              body={"text": "hi"})
        self.assertEqual(no_origin[0], 403)
        self.assertEqual(self.local("GET", "/api/state", Origin="http://evil.example.com")[0], 403)
        self.assertEqual(self.call("GET", "/api/state", headers={"X-Assistant-Token": self.server.token})[0], 200)

    def test_typed_requests_return_replies_and_record_the_source(self) -> None:
        status, _, body = self.local("POST", "/api/say", {"text": "find data jobs"})
        result = json.loads(body)
        self.assertEqual(status, 200)
        self.assertEqual(result["replies"], [{"say": "You said find data jobs.", "show": "**find data jobs**",
                                              "follow_up": False}])
        self.assertEqual(set(result["state"]), {"busy", "confirming", "answering", "speech", "tts", "wake", "speaking"})
        self.assertEqual(self.conversation.calls, [("find data jobs", False, "voice")])

    def test_recordings_are_transcribed_then_handled_as_spoken(self) -> None:
        status, _, body = self.local("POST", "/api/audio", b"fake-webm-bytes", **{"Content-Type": "audio/webm"})
        self.assertEqual((status, json.loads(body)["heard"]), (200, "find data jobs"))
        self.assertEqual(self.transcriber.calls, [(15, "audio/webm")])
        self.assertEqual(self.conversation.calls, [("find data jobs", True, "voice")])

    def test_uploads_over_25_mb_are_refused_before_they_are_read(self) -> None:
        headers = {"X-Assistant-Token": self.server.token, "Origin": f"http://127.0.0.1:{self.server.port}",
                   "Content-Type": "audio/webm", "Content-Length": str(26 * 1024 * 1024)}
        self.assertEqual(self.call("POST", "/api/audio", headers=headers, body=b"x" * 10)[0], 413)
        self.assertEqual(self.transcriber.calls, [])

    def test_the_natural_voice_returns_one_wav_per_sentence(self) -> None:
        status, headers, body = self.local("POST", "/api/tts", {"text": "Hello there."})
        self.assertEqual((status, headers["content-type"], body[:4]), (200, "audio/wav", b"RIFF"))
        self.assertEqual([text for text, _ in self.speaker.calls], ["Hello there."])

    def test_wake_word_chunks_are_scored_per_session(self) -> None:
        chunk = b"\x00\x00" * 8000
        first = json.loads(self.local("POST", "/api/wake", chunk, **{"X-Session": "abc-123",
                                                                     "Content-Type": "application/octet-stream"})[2])
        second = json.loads(self.local("POST", "/api/wake", chunk, **{"X-Session": "abc-123",
                                                                      "Content-Type": "application/octet-stream"})[2])
        self.assertEqual((first["wake"], second["wake"]), (False, True))
        self.assertEqual(self.wake.calls, [("abc-123", 16000), ("abc-123", 16000)])
        self.assertEqual(self.local("POST", "/api/wake", chunk, **{"X-Session": "bad session!"})[0], 400)

    def test_missing_engines_say_so(self) -> None:
        bare = self.start(replace(self.settings, hands_free=False), transcriber=None, speaker=None, wake=None)
        self.assertEqual(self.local("POST", "/api/audio", b"x", server=bare, **{"Content-Type": "audio/webm"})[0], 503)
        self.assertEqual(self.local("POST", "/api/tts", {"text": "Hi."}, server=bare)[0], 503)
        self.assertEqual(self.local("POST", "/api/wake", b"x", server=bare, **{"X-Session": "s1"})[0], 404)
        state = json.loads(self.local("GET", "/api/state", server=bare)[2])
        self.assertEqual((state["speech"], state["tts"], state["wake"]), (False, False, False))

    def test_events_are_picked_up_after_an_id(self) -> None:
        for say in ("One.", "Two.", "Three."):
            self.server.push(say)
        data = json.loads(self.local("GET", "/api/events?after=1")[2])
        self.assertEqual(([event["say"] for event in data["events"]], data["last"]), (["Two.", "Three."], 3))


class RemoteTests(ServerTestCase):
    def test_an_unpaired_device_sees_the_pairing_page_without_the_token(self) -> None:
        status, _, body = self.remote("GET", "/", token=False)
        self.assertEqual(status, 200)
        self.assertIn("Pair this device", body.decode())
        self.assertNotIn(self.server.token, body.decode())

    def test_proxy_headers_make_a_request_remote_even_with_a_local_host(self) -> None:
        body = self.call("GET", "/", headers={"X-Forwarded-For": "100.101.102.103"})[2].decode()
        self.assertIn("Pair this device", body)
        self.assertNotIn(self.server.token, body)

    def test_pairing_sets_a_secure_cookie_that_opens_the_window(self) -> None:
        code = self.devices.start_pairing()
        status, headers, _ = self.remote("POST", "/pair", token=False, headers=FORM,
                                         body=urlencode({"code": code, "name": "iPhone"}).encode())
        self.assertEqual((status, headers["location"]), (303, "/"))
        for part in ("Secure", "HttpOnly", "SameSite=Strict", "Max-Age=31536000"):
            self.assertIn(part, headers["set-cookie"])
        key = headers["set-cookie"].split(";")[0].split("=", 1)[1]
        self.assertIn(self.server.token, self.remote("GET", "/", key=key, token=False)[2].decode())

    def test_wrong_codes_fail_without_a_cookie(self) -> None:
        self.devices.start_pairing()
        status, headers, body = self.remote("POST", "/pair", token=False, headers=FORM,
                                            body=urlencode({"code": "WRONG-CODE", "name": "iPhone"}).encode())
        self.assertEqual(status, 400)
        self.assertNotIn("set-cookie", headers)
        self.assertIn("4 tries left", body.decode())

    def test_pairing_needs_this_sites_origin_and_is_not_for_the_mac(self) -> None:
        code = self.devices.start_pairing()
        form = urlencode({"code": code, "name": "iPhone"}).encode()
        self.assertEqual(self.remote("POST", "/pair", token=False, body=form,
                                     headers={**FORM, "Origin": "https://evil.example.com"})[0], 403)
        self.assertEqual(self.call("POST", "/pair", headers=FORM, body=form)[0], 404)

    def test_api_calls_need_both_the_device_key_and_the_token(self) -> None:
        key = self.pair()
        self.assertEqual(self.remote("GET", "/api/state")[0], 401)
        self.assertEqual(self.remote("GET", "/api/state", key=key, token=False)[0], 401)
        self.assertEqual(self.remote("GET", "/api/state", key=key)[0], 200)

    def test_changes_from_a_device_are_logged_with_its_name(self) -> None:
        key = self.pair()
        self.remote("POST", "/api/say", key=key, body={"text": "pause jobs"}, headers=JSON)
        self.assertEqual(self.conversation.calls[-1], ("pause jobs", False, "device:iPhone"))

    def test_bearer_keys_work_for_siri_shortcuts(self) -> None:
        key = self.devices.add("Siri Shortcut")
        status, _, body = self.remote("POST", "/api/ask", token=False, origin=False, body={"text": "what's new"},
                                      headers={"Authorization": f"Bearer {key}", **JSON})
        self.assertEqual((status, json.loads(body)), (200, {"say": "You said what's new.", "show": "**what's new**"}))
        self.assertEqual(self.conversation.calls[-1][2], "device:Siri Shortcut")
        self.assertEqual(self.remote("POST", "/api/ask", token=False, origin=False, body={"text": "hi"},
                                     headers=JSON)[0], 401)

    def test_a_removed_key_fails_at_once(self) -> None:
        key = self.pair()
        self.devices.remove("iPhone")
        self.assertEqual(self.remote("GET", "/api/state", key=key)[0], 401)

    def test_push_works_only_on_the_mac(self) -> None:
        self.assertEqual(self.remote("POST", "/api/push", body={"say": "Hi."}, headers=JSON)[0], 403)
        self.assertEqual(self.call("POST", "/api/push", headers=JSON, body={"say": "Hi."})[0], 401)
        status = self.call("POST", "/api/push", headers={"X-Assistant-Token": self.server.token, **JSON},
                           body={"say": "Good morning."})[0]
        self.assertEqual(status, 200)
        self.assertEqual([event.say for event in self.server.events.after(0)], ["Good morning."])

    def test_the_app_shell_is_public_but_the_app_code_is_not(self) -> None:
        for path in ("/health", "/manifest.webmanifest", "/icon.svg", "/icon.png", "/page.css"):
            with self.subTest(path=path):
                self.assertEqual(self.remote("GET", path, token=False)[0], 200)
        self.assertEqual(self.remote("GET", "/icon.png", token=False)[2][:4], b"\x89PNG")
        self.assertEqual(json.loads(self.remote("GET", "/manifest.webmanifest")[2])["display"], "standalone")
        self.assertEqual(self.remote("GET", "/page.js", token=False)[0], 401)


class AllowListTests(ServerTestCase):
    settings = VoiceSettings(port=0, tailnet_host=TAILNET, allowed_logins=("owner@example.com",))

    def test_only_listed_tailscale_accounts_get_in(self) -> None:
        key = self.pair(login="owner@example.com")
        self.assertEqual(self.remote("GET", "/api/state", key=key, login="owner@example.com")[0], 200)
        for login in ("guest@example.com", None):
            with self.subTest(login=login):
                self.assertEqual(self.remote("GET", "/api/state", key=key, login=login)[0], 403)


class ReportTests(ServerTestCase):
    def test_reports_are_escaped_and_link_only_to_safe_places(self) -> None:
        report = ("# Rust async\n\n<script>alert(1)</script>\n"
                  "- [docs](https://tokio.rs) and [bad](javascript:alert(1))\n- **fast**")
        saved = self.artifacts.save("Rust async", report)
        status, _, body = self.call("GET", f"/artifacts/{saved.name}")
        page = body.decode()
        self.assertEqual(status, 200)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", page)
        self.assertNotIn("<script>alert", page)
        self.assertIn('<a href="https://tokio.rs"', page)
        self.assertNotIn('href="javascript:', page)
        self.assertIn("<strong>fast</strong>", page)

    def test_report_paths_cannot_leave_the_folder_and_remote_reading_needs_a_key(self) -> None:
        for path in ("/artifacts/../voice.json", "/artifacts/%2e%2e%2fvoice.json", "/artifacts/missing.md"):
            with self.subTest(path=path):
                self.assertEqual(self.call("GET", path)[0], 404)
        saved = self.artifacts.save("Notes", "Private.")
        self.assertEqual(self.remote("GET", f"/artifacts/{saved.name}", token=False)[0], 401)


class RenderTests(unittest.TestCase):
    def test_the_markdown_subset(self) -> None:
        page = render_markdown("# Title\n\nPlain **bold** and `code`.\n\n- one\n- [report](/artifacts/a.md)\n\n"
                               "```\n<b>raw</b>\n```")
        for piece in ("<h1>Title</h1>", "<strong>bold</strong>", "<code>code</code>",
                      '<ul><li>one</li><li><a href="/artifacts/a.md">report</a></li></ul>', "&lt;b&gt;raw&lt;/b&gt;"):
            with self.subTest(piece=piece):
                self.assertIn(piece, page)

    def test_unsafe_links_stay_plain_text(self) -> None:
        page = render_markdown("[x](javascript:alert(1)) [y](http://example.com) [z](/etc/passwd)")
        self.assertNotIn("<a", page)
        self.assertIn("[x](javascript:alert(1))", page)


class TranscriptionFailureTests(ServerTestCase):
    """A failed transcription says why, so the window (and the owner) can tell what went wrong."""

    def test_the_reason_reaches_the_window(self) -> None:
        from assistant.voice.speech import SpeechError

        for error, expected in ((RuntimeError("There is no Stream(gpu, 0) in current thread."),
                                 "(RuntimeError: There is no Stream(gpu, 0) in current thread.)"),
                                (SpeechError("ffmpeg couldn't read the recording: moov atom not found"),
                                 "(ffmpeg couldn't read the recording: moov atom not found)")):
            with self.subTest(error=type(error).__name__):
                def failing(audio: bytes, content_type: str, error: Exception = error) -> str:
                    raise error

                self.transcriber.transcribe = failing  # type: ignore[method-assign]
                with self.assertLogs("assistant.voice.server", level="ERROR"):
                    status, _, body = self.local("POST", "/api/audio", b"fake-webm-bytes",
                                                 **{"Content-Type": "audio/webm"})
                self.assertEqual(status, 502)
                message = json.loads(body)["error"]
                self.assertIn(expected, message)
                self.assertTrue(message.startswith("Speech recognition failed on that recording"))


class AnnouncementApiTests(ServerTestCase):
    """The window's side of announcements (Q-NOTE1 to Q-NOTE3)."""

    def attach(self) -> tuple[Announcer, list[str]]:
        sent: list[str] = []

        def notify(title: str, message: str, **_options: Any) -> list[str]:
            sent.append(message)
            return []

        announcer = Announcer(push=lambda say, show, **more: self.server.push(say, show, **more).id, notify=notify,
                              listen_seconds=20)
        self.server.announcer = announcer
        return announcer, sent

    def test_a_window_reports_what_it_did_with_an_announcement(self) -> None:
        announcer, _sent = self.attach()
        announcer.announce(Announcement("I need your approval: text Sam.", kind="approval", target="3"))
        [event] = json.loads(self.local("GET", "/api/events?after=0")[2])["events"]
        self.assertEqual({key: event[key] for key in ("kind", "speak", "target", "listen")},
                         {"kind": "approval", "speak": True, "target": "3", "listen": 20})
        status, _headers, body = self.local("POST", "/api/heard", {"id": event["id"], "state": "spoken",
                                                                   "seconds": 1.5})
        self.assertEqual((status, json.loads(body)), (200, {"known": True}))
        self.assertEqual(self.local("POST", "/api/heard", {"id": event["id"], "state": "sung"})[0], 400)
        self.assertEqual(self.local("POST", "/api/heard", {"id": "x", "state": "ack"})[0], 400)
        self.assertEqual(json.loads(self.local("POST", "/api/heard", {"id": 99, "state": "ack"})[2]), {"known": False})
        origin = {"Origin": f"http://127.0.0.1:{self.server.port}", **JSON}
        self.assertEqual(self.call("POST", "/api/heard", headers=origin, body={"id": 1, "state": "ack"})[0], 401)
        self.assertEqual(self.remote("POST", "/api/heard", body={"id": 1, "state": "ack"}, headers=JSON)[0], 401)
        key = self.pair()
        self.assertEqual(self.remote("POST", "/api/heard", key=key, body={"id": event["id"], "state": "ack"},
                                     headers=JSON)[0], 200, "the phone's window reports too")
        self.assertEqual(announcer.waiting(), 0)

    def test_a_request_answers_what_was_just_said(self) -> None:
        announcer, sent = self.attach()
        announcer.announce(Announcement("Rain at 4.", kind="done"))
        announcer.heard(1, "spoken", 1.0)
        self.local("POST", "/api/say", {"text": "thanks"})
        announcer.tick()
        self.assertEqual((announcer.waiting(), sent), (0, []))

    def test_the_approval_card_lists_and_decides_apart_from_the_conversation(self) -> None:
        self.conversation.waiting = [{"target": "3", "summary": "text Sam", "why": "Sam isn't in your contacts"}]
        status, _headers, body = self.local("GET", "/api/approvals")
        self.assertEqual((status, json.loads(body)["approvals"]), (200, self.conversation.waiting))
        body = json.loads(self.local("POST", "/api/decide", {"target": "3", "answer": "approve"})[2])
        self.assertEqual(body["replies"][0]["say"], "Approved: 3.")
        self.assertEqual(self.conversation.decided, [("3", True, "voice")])
        self.assertEqual(self.conversation.calls, [], "never through the conversation's routing")
        for bad in ({"target": "3; drop", "answer": "approve"}, {"target": "3", "answer": "yes"},
                    {"target": "", "answer": "approve"}, {"target": "task", "answer": "decline"}):
            with self.subTest(bad=bad):
                self.assertEqual(self.local("POST", "/api/decide", bad)[0], 400)
        self.assertEqual(self.remote("GET", "/api/approvals")[0], 401)
        self.assertEqual(self.remote("POST", "/api/decide", body={"target": "3", "answer": "approve"},
                                     headers=JSON)[0], 401)
        key = self.pair()
        self.remote("POST", "/api/decide", key=key, body={"target": "Task 5", "answer": "decline"}, headers=JSON)
        self.assertEqual(self.conversation.decided[-1], ("task 5", False, "device:iPhone"))

    def test_another_programs_push_is_an_announcement(self) -> None:
        announcer, _sent = self.attach()
        status = self.call("POST", "/api/push", headers={"X-Assistant-Token": self.server.token, **JSON},
                           body={"say": "Good morning.", "kind": "bogus"})[0]
        self.assertEqual(status, 200)
        [event] = self.server.events.after(0)
        self.assertEqual((event.say, event.kind, event.speak, announcer.waiting()), ("Good morning.", "info", True, 1))


def events(body: bytes) -> list[dict[str, Any]]:
    """The server-sent events in a streamed answer, in order."""
    return [json.loads(block[5:]) for block in body.decode().split("\n\n") if block.startswith("data:")]


class StreamingTests(ServerTestCase):
    """Answers as they're ready (Q-CONV1), and turns that stop (Q-CONV6)."""

    def test_an_answer_streams_as_events_when_asked_and_as_json_otherwise(self) -> None:
        self.conversation.streamed["tell me"] = [Sentence("First."), Sentence("Second."), Reply("", "the detail")]
        status, headers, body = self.local("POST", "/api/say", {"text": "tell me"}, Accept="text/event-stream")
        self.assertEqual((status, headers["content-type"]), (200, "text/event-stream; charset=utf-8"))
        found = events(body)
        self.assertEqual(found[:3], [{"type": "say", "text": "First."}, {"type": "say", "text": "Second."},
                                     {"type": "reply", "say": "", "show": "the detail", "follow_up": False}])
        self.assertEqual((found[3]["type"], set(found[3]["timing"]), found[3]["state"]["speech"]),
                         ("done", {"first_ms", "total_ms"}, True))
        status, headers, body = self.local("POST", "/api/say", {"text": "hello"})
        self.assertEqual((headers["content-type"], json.loads(body)["replies"][0]["say"]),
                         ("application/json", "You said hello."))

    def test_a_recording_streams_with_what_was_heard_first(self) -> None:
        self.transcriber.text = "what's the weather"
        self.conversation.streamed["what's the weather"] = [Sentence("It's 41 degrees.")]
        status, _headers, body = self.local("POST", "/api/audio", b"RIFF....",
                                            **{"Content-Type": "audio/wav", "Accept": "text/event-stream"})
        found = events(body)
        self.assertEqual((status, found[0], found[1]), (200, {"type": "heard", "text": "what's the weather"},
                                                        {"type": "say", "text": "It's 41 degrees."}))
        self.assertIn("recognized_ms", found[-1]["timing"])

    def test_a_new_request_from_the_same_device_stops_its_turn_still_in_flight(self) -> None:
        self.conversation.streamed["count slowly"] = [Sentence("One."), 5.0, Sentence("Never said.")]
        answered: list[bytes] = []
        first = threading.Thread(target=lambda: answered.append(self.local(
            "POST", "/api/say", {"text": "count slowly"}, Accept="text/event-stream")[2]))
        first.start()
        deadline = time.monotonic() + 5
        while not self.conversation.cancels and time.monotonic() < deadline:
            time.sleep(0.02)
        self.local("POST", "/api/say", {"text": "stop that"}, Accept="text/event-stream")
        first.join(5)
        self.assertEqual(self.conversation.stopped, ["count slowly"])
        self.assertEqual([event.get("text") for event in events(answered[0]) if event["type"] == "say"], ["One."])

    def test_a_window_that_hangs_up_stops_the_turn(self) -> None:
        self.conversation.streamed["read it all"] = [Sentence("One."), *([0.2, Sentence("More.")] * 20)]
        body = json.dumps({"text": "read it all"}).encode()
        with socket.create_connection(("127.0.0.1", self.server.port), timeout=5) as connection:
            connection.sendall(
                f"POST /api/say HTTP/1.1\r\nHost: 127.0.0.1:{self.server.port}\r\nOrigin: http://127.0.0.1:"
                f"{self.server.port}\r\nX-Assistant-Token: {self.server.token}\r\nContent-Type: application/json\r\n"
                f"Accept: text/event-stream\r\nContent-Length: {len(body)}\r\n\r\n".encode() + body)
            received = b""
            while b"One." not in received and len(received) < 65536:
                received += connection.recv(4096)
            self.assertIn(b"One.", received)
        hung_up = time.monotonic()
        deadline = hung_up + 3
        while not self.conversation.ended and time.monotonic() < deadline:
            time.sleep(0.02)
        [(text, ended)] = self.conversation.ended
        self.assertEqual(text, "read it all")
        self.assertLess(ended - hung_up, 1.5, "the turn stopped at its next piece, not after twenty")
