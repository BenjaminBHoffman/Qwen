"""The voice window in real Chromium with fake media devices (NFR-9.2; acceptance: the voice window).

Under pytest these tests are marked ``browser`` (see conftest.py). The microphone is a WAV file fed through
Chromium's ``--use-file-for-fake-audio-capture``. Its "speech" is synthetic but speech-like: a voiced tone whose
loudness rises and falls about 4.5 times a second, with dips between syllables, because Chromium's default fake beep
is too short to count as talking. The page's Content-Security-Policy stays on, so waiting is done by polling
``page.evaluate`` from Python: Playwright's own in-page polling would need ``unsafe-eval``.
"""

from __future__ import annotations

import math
import threading
import time
import wave
from array import array
from collections.abc import Callable
from pathlib import Path
from typing import Any

from playwright.sync_api import Page, sync_playwright

from assistant.core.announce import Announcement, Announcer
from assistant.core.artifacts import Artifacts
from assistant.core.plugin import Reply
from assistant.core.remote import Devices
from assistant.voice.assistant import Sentence
from assistant.voice.server import LISTENING, VoiceServer, VoiceSettings
from tests.helpers import TempDirTestCase
from tests.voice_fakes import FakeConversation, FakeSpeaker, FakeTranscriber, FakeWake

RATE = 48_000
RECORD_STATES = """
window.__states = [];
document.addEventListener("DOMContentLoaded", () => {
  const record = () => window.__states.push([document.body.dataset.state, performance.now()]);
  record();
  new MutationObserver(record).observe(document.body, { attributes: true, attributeFilter: ["data-state"] });
});
"""
SPOKE_THEN_LISTENED = """() => {
  const states = window.__states.map((entry) => entry[0]);
  const spoke = states.indexOf("speaking");
  return spoke >= 0 && states.slice(spoke + 1).includes("listening");
}"""


def write_mic(path: Path, pattern: list[tuple[str, float]]) -> Path:
    """A 48 kHz WAV for the fake microphone, from ("silence" | "speech" | "clicks", seconds) parts."""
    samples = array("h")
    click_every = int(1.6 * RATE)
    for kind, seconds in pattern:
        for index in range(int(seconds * RATE)):
            t = index / RATE
            if kind == "speech":
                envelope = 0.05 + 0.95 * abs(math.sin(math.pi * 4.5 * t)) ** 1.5
                value = 0.22 * envelope * sum(math.sin(2 * math.pi * 140 * h * t) / h for h in range(1, 7))
            elif kind == "clicks":
                value = 0.6 * math.sin(2 * math.pi * 1000 * t) if index % click_every < int(0.03 * RATE) else 0.0
            else:
                value = 0.0
            samples.append(int(max(-1.0, min(1.0, value)) * 32767))
    with wave.open(str(path), "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(RATE)
        out.writeframes(samples.tobytes())
    return path


def states(page: Page) -> list[str]:
    """The window's states in order, with repeats collapsed."""
    seen: list[str] = []
    for state, _ in page.evaluate("window.__states"):
        if not seen or seen[-1] != state:
            seen.append(state)
    return seen


class WindowTestCase(TempDirTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.conversation = FakeConversation()
        self.transcriber, self.speaker, self.wake = FakeTranscriber(), FakeSpeaker(0.3), FakeWake()
        self.server = VoiceServer(
            self.conversation, settings=VoiceSettings(port=0, hands_free=True, follow_up_seconds=3),
            devices=Devices(self.tmp / "devices.json", self.tmp / "pairing.json"),
            artifacts=Artifacts(self.tmp / "artifacts"), transcriber=self.transcriber, speaker=self.speaker,
            wake=self.wake,
        )
        self.server.start()
        self.addCleanup(self.server.stop)

    def open(self, mic: Path | None = None, path: str = "/") -> Page:
        args = ["--use-fake-ui-for-media-stream", "--use-fake-device-for-media-stream",
                "--autoplay-policy=no-user-gesture-required"]
        if mic is not None:
            args.append(f"--use-file-for-fake-audio-capture={mic}")
        playwright = self.enterContext(sync_playwright())
        browser = playwright.chromium.launch(args=args)
        self.addCleanup(browser.close)
        page = browser.new_page()
        page.add_init_script(RECORD_STATES)
        page.goto(f"http://127.0.0.1:{self.server.port}{path}")
        self.wait(page, "document.body.dataset.state === 'idle'")
        return page

    def type(self, page: Page, text: str) -> None:
        page.fill("#typed", text)
        page.press("#typed", "Enter")

    def wait(self, page: Page, expression: str, seconds: float = 15) -> None:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if page.evaluate(expression):
                return
            page.wait_for_timeout(50)
        self.fail(f"Waited {seconds:g} s for {expression!r}; the window went through {states(page)}")

    def until(self, check: Callable[[], bool], seconds: float = 15) -> None:
        """Wait for something on the Mac's side (the announcer, the stand-ins), polling from Python."""
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if check():
                return
            time.sleep(0.05)
        self.fail(f"Waited {seconds:g} s for the Mac's side")


class RenderingTests(WindowTestCase):
    def test_screen_text_renders_lists_bold_and_safe_links_but_never_markup(self) -> None:
        self.conversation.script["show me"] = [Reply("Here it is.", (
            "Plain <script>window.hacked = 1</script> and **bold**\n- [report](/artifacts/2026-12-13-notes.md)\n"
            "- [bad](javascript:window.hacked=2)\n- https://example.com/page."
        ))]
        page = self.open()
        self.type(page, "show me")
        page.wait_for_selector(".transcript .assistant .show")
        found = page.evaluate("""() => {
          const show = document.querySelector(".transcript .assistant .show");
          return { scripts: show.querySelectorAll("script").length, hacked: window.hacked === undefined,
                   bold: show.querySelector("strong").textContent, items: show.querySelectorAll("li").length,
                   links: [...show.querySelectorAll("a")].map((a) => a.getAttribute("href")), text: show.textContent };
        }""")
        self.assertEqual((found["scripts"], found["hacked"], found["bold"], found["items"]), (0, True, "bold", 3))
        self.assertEqual(found["links"], ["/artifacts/2026-12-13-notes.md", "https://example.com/page"])
        self.assertIn("<script>window.hacked = 1</script>", found["text"])
        self.assertIn("[bad](javascript:window.hacked=2)", found["text"])


class SpeakingTests(WindowTestCase):
    def test_the_natural_voice_is_asked_for_one_sentence_at_a_time_with_the_next_fetched_early(self) -> None:
        self.conversation.script["read"] = [Reply("First sentence. Second one! Third, and last?")]
        self.speaker.seconds = 0.6
        page = self.open()
        self.type(page, "read")
        self.wait(page, "window.__states.some((entry) => entry[0] === 'speaking')")
        self.wait(page, "document.body.dataset.state === 'idle'")
        asked = [text for text, _ in self.speaker.calls]
        self.assertEqual(asked, ["First sentence.", "Second one!", "Third, and last?"])
        self.assertLess(self.speaker.calls[1][1] - self.speaker.calls[0][1], 0.5)

    def test_after_a_spoken_question_it_listens_again_but_not_after_a_typed_one(self) -> None:
        self.conversation.script["typed question"] = [Reply("Should I?", follow_up=True)]
        self.conversation.script["submit them"] = [Reply("Submit 3 applications. Should I go ahead?", follow_up=True)]
        self.transcriber.text = "submit them"
        page = self.open(write_mic(self.tmp / "mic.wav", [("silence", 0.8), ("speech", 1.5), ("silence", 3.0)]))
        self.type(page, "typed question")
        self.wait(page, "window.__states.some((entry) => entry[0] === 'speaking')")
        self.wait(page, "document.body.dataset.state === 'idle'")
        self.assertNotIn("listening", states(page))
        page.evaluate("window.__states.length = 0")
        page.click("#dial")
        self.wait(page, "window.__states.filter((entry) => entry[0] === 'listening').length >= 2", seconds=20)
        self.assertEqual(states(page)[:4], ["listening", "thinking", "speaking", "listening"])
        self.assertTrue(self.transcriber.calls[0][1].startswith("audio/"))


class BargeInTests(WindowTestCase):
    def test_talking_over_a_reply_stops_it_and_listens(self) -> None:
        self.conversation.script["tell me a story"] = [Reply("Once upon a time. There was a long reply. It went on.")]
        self.transcriber.text = "tell me a story"
        self.speaker.seconds = 4.0
        page = self.open(write_mic(self.tmp / "mic.wav", [("silence", 1.0), ("speech", 2.0), ("silence", 2.0)]))
        page.click("#dial")
        self.wait(page, SPOKE_THEN_LISTENED, seconds=25)
        timeline = page.evaluate("window.__states")
        spoke = next(at for state, at in timeline if state == "speaking")
        listened = next(at for state, at in timeline if state == "listening" and at > spoke)
        self.assertLess(listened - spoke, 9000, "the whole reply would take 12 s; it should be cut short")
        self.assertTrue(page.evaluate("document.getElementById('voice').paused"))

    def test_clicks_and_short_sounds_do_not_interrupt(self) -> None:
        self.conversation.script["hello"] = [Reply("Hello. This reply should finish. Nothing stops it.")]
        self.transcriber.text = "hello"
        self.speaker.seconds = 1.5
        page = self.open(write_mic(self.tmp / "clicks.wav", [("clicks", 9.6)]))
        page.click("#dial")
        self.wait(page, "window.__states.some((entry) => entry[0] === 'speaking')", seconds=20)
        self.wait(page, "document.body.dataset.state === 'idle'", seconds=20)
        sequence = states(page)
        self.assertEqual(sequence[sequence.index("speaking") + 1], "idle")
        self.assertEqual(len(self.speaker.calls), 3)


class HandsFreeTests(WindowTestCase):
    def test_the_wake_word_starts_listening(self) -> None:
        page = self.open(write_mic(self.tmp / "quiet.wav", [("silence", 3.0)]))
        page.check("#handsfree")
        self.wait(page, "window.__states.some((entry) => entry[0] === 'listening')")
        self.assertGreaterEqual(len(self.wake.calls), 2)
        self.assertEqual(len({session for session, _ in self.wake.calls}), 1)
        self.assertTrue(all(size == 16_000 for _, size in self.wake.calls))
        self.assertEqual(page.evaluate("document.body.dataset.mic"), "on")


class FailureMessageTests(WindowTestCase):
    def test_a_failed_recording_shows_the_macs_reason_not_a_connection_problem(self) -> None:
        def failing(audio: bytes, content_type: str) -> str:
            raise RuntimeError("There is no Stream(gpu, 0) in current thread.")

        self.transcriber.transcribe = failing  # type: ignore[method-assign]
        page = self.open(write_mic(self.tmp / "mic.wav", [("silence", 0.8), ("speech", 1.5), ("silence", 3.0)]))
        with self.assertLogs("assistant.voice.server", level="ERROR"):
            page.click("#dial")
            self.wait(page, "document.body.innerText.includes('Speech recognition failed')", seconds=20)
        text = page.inner_text("body")
        self.assertIn("(RuntimeError: There is no Stream(gpu, 0) in current thread.)", text)
        self.assertNotIn("reach the Mac", text)


class WakeListeningTests(WindowTestCase):
    def test_im_listening_listens_even_after_a_typed_request(self) -> None:
        """Found writing Q5: the window listened after "I'm listening." only if its last request was spoken, so the
        wake phrase heard on the Mac (decision 135) left a window that was last typed into silent."""
        page = self.open(write_mic(self.tmp / "quiet.wav", [("silence", 12.0)]))
        self.type(page, "hello")
        self.wait(page, "window.__states.some((entry) => entry[0] === 'speaking')")
        self.wait(page, "document.body.dataset.state === 'idle'")
        page.evaluate("window.__states.length = 0")
        self.server.push(LISTENING, follow_up=True, where="mac")
        self.wait(page, "window.__states.some((entry) => entry[0] === 'listening')", seconds=15)
        self.assertEqual(states(page)[:2], ["speaking", "listening"])


class AnnouncementWindowTests(WindowTestCase):
    """Announcements in the window (Q-NOTE1 to Q-NOTE4), with a real announcer and short waits."""

    def setUp(self) -> None:
        super().setUp()
        self.sent: list[str] = []
        self.quiet = False
        self.reports: list[str] = []

        def notify(title: str, message: str, **_options: Any) -> list[str]:
            self.sent.append(message)
            return []

        self.announcer = Announcer(push=lambda say, show, **more: self.server.push(say, show, **more).id,
                                   notify=notify, listen_seconds=2.0, focus=lambda: self.quiet)
        heard = self.announcer.heard

        def spy(event: int, state: str, seconds: float = 0.0) -> bool:
            self.reports.append(state)
            return heard(event, state, seconds)

        self.announcer.heard = spy  # type: ignore[method-assign]
        self.server.announcer = self.announcer
        stop = threading.Event()
        threading.Thread(target=self.announcer.run, args=(stop, 0.1), daemon=True).start()
        self.addCleanup(stop.set)

    def buttons(self, page: Page) -> list[list[str]]:
        return page.evaluate("[...document.querySelectorAll('#quick button')].map((b) => [b.textContent, "
                             "b.className])")

    def test_an_announcement_is_said_reported_and_answered_with_got_it(self) -> None:
        page = self.open()
        self.announcer.announce(Announcement("I finished the research.", kind="done"))
        self.wait(page, "[...document.querySelectorAll('#quick button')].some((b) => b.textContent === 'Got it')")
        self.until(lambda: "spoken" in self.reports)
        self.assertIn("I finished the research.", [text for text, _ in self.speaker.calls])
        self.assertNotIn("listening", states(page), "typed only: no microphone prompt for an answer")
        page.click("#quick button")
        self.until(lambda: self.announcer.waiting() == 0)
        time.sleep(2.5)
        self.assertEqual(self.sent, [], "answered, so no notification")
        began = time.monotonic()
        self.announcer.announce(Announcement("Rain at 4.", kind="done"))
        self.until(lambda: self.sent == ["Rain at 4."])
        self.assertLess(time.monotonic() - began, 8, "said, then two quiet seconds: sooner than nobody hearing it")

    def test_on_the_mac_the_app_says_it_and_the_window_only_shows_it(self) -> None:
        page = self.open()
        self.server.app_stream(+1)
        self.announcer.announce(Announcement("Your report is ready.", kind="done"))
        self.wait(page, "document.body.innerText.includes('Your report is ready.')")
        page.wait_for_timeout(1000)
        self.assertEqual((self.speaker.calls, self.reports), ([], []), "the app says it; the window doesn't again")
        self.server.app_stream(-1)
        self.announcer.announce(Announcement("Rain at 4.", kind="done"))
        self.until(lambda: any(text == "Rain at 4." for text, _ in self.speaker.calls))

    def test_a_busy_window_says_it_when_its_free(self) -> None:
        self.conversation.script["read"] = [Reply("First sentence. Second sentence. Third sentence.")]
        self.speaker.seconds = 1.0
        page = self.open()
        self.type(page, "read")
        self.wait(page, "document.body.dataset.state === 'speaking'")
        self.announcer.announce(Announcement("Rain at 4.", kind="done"))
        self.until(lambda: any(text == "Rain at 4." for text, _ in self.speaker.calls), seconds=20)
        self.assertEqual([text for text, _ in self.speaker.calls],
                         ["First sentence.", "Second sentence.", "Third sentence.", "Rain at 4."],
                         "after the reply, never over it")
        self.until(lambda: "spoken" in self.reports)
        self.assertEqual(self.reports[:2], ["pending", "spoken"])

    def test_a_quiet_announcement_is_shown_not_said_and_notified_at_once(self) -> None:
        page = self.open()
        self.quiet = True
        self.announcer.announce(Announcement("Reminder: call Mom.", kind="reminder"))
        self.assertEqual(self.sent, ["Reminder: call Mom."])
        self.wait(page, "document.body.innerText.includes('Reminder: call Mom.')")
        page.wait_for_timeout(1000)
        self.assertNotIn("speaking", states(page))
        self.assertEqual(self.speaker.calls, [])

    def test_a_notification_link_opens_the_approval_and_a_tap_decides(self) -> None:
        self.conversation.waiting = [{"target": "task 5", "summary": "telling Sam", "why": "Send it to Sam?"}]
        page = self.open(path="/?approval=task+5&answer=decline")
        self.wait(page, "document.body.innerText.includes('Waiting for your approval: telling Sam.')")
        self.assertEqual(page.evaluate("location.search"), "", "a reload won't show it again")
        self.assertEqual(self.buttons(page), [["Approve", ""], ["Decline", "suggested"]])
        self.assertEqual(self.conversation.decided, [], "opening the link decided nothing")
        page.click("#quick button:has-text('Decline')")
        self.wait(page, "document.body.innerText.includes('Declined: task 5.')")
        self.assertEqual(self.conversation.decided, [("task 5", False, "voice")])
        page.goto(f"http://127.0.0.1:{self.server.port}/?approval=3")
        self.wait(page, "document.body.innerText.includes(\"That isn't waiting for your approval any more.\")")

    def test_two_at_once_are_said_in_turn_and_the_second_says_it_must_wait(self) -> None:
        """Found reviewing Q5: the second of two announcements in one poll didn't say it was waiting, so behind a
        long first one it could become a notification before its turn."""
        self.speaker.seconds = 0.5
        page = self.open()
        self.announcer.announce(Announcement("First update.", kind="done"))
        self.announcer.announce(Announcement("Second update.", kind="done"))
        self.until(lambda: self.reports.count("spoken") == 2, seconds=20)
        self.assertEqual([text for text, _ in self.speaker.calls], ["First update.", "Second update."])
        self.assertEqual(self.reports, ["pending", "spoken", "spoken"])
        self.assertEqual(states(page).count("speaking"), 2)


class StreamingWindowTests(WindowTestCase):
    """The streamed conversation in the window (Q-CONV1, Q-CONV6), end to end with stand-in recognition, model, and
    speech."""

    def test_speech_starts_on_the_first_sentence_while_the_rest_is_written(self) -> None:
        self.conversation.streamed["tell me"] = [Sentence("First."), 1.5, Sentence("Second.")]
        page = self.open()
        asked = time.monotonic()
        self.type(page, "tell me")
        self.until(lambda: len(self.speaker.calls) == 2, seconds=15)
        [(first, first_at), (second, _second_at)] = self.speaker.calls
        self.assertEqual((first, second), ("First.", "Second."))
        self.assertLess(first_at - asked, 1.2, "the first sentence's voice was asked for before the second existed")
        self.wait(page, "document.body.dataset.state === 'idle'")
        self.assertEqual(page.evaluate("[...document.querySelectorAll('li.assistant .say')].map((p) => "
                                       "p.textContent)"), ["First. Second."], "one line, filled in as it came")

    def test_talking_over_a_streamed_answer_stops_the_speech_and_the_turn(self) -> None:
        self.conversation.streamed["tell me a story"] = [Sentence("Once upon a time."),
                                                         *([0.4, Sentence("It went on.")] * 25)]
        self.transcriber.text = "tell me a story"
        self.speaker.seconds = 2.0
        page = self.open(write_mic(self.tmp / "mic.wav", [("silence", 1.0), ("speech", 2.0), ("silence", 2.0)]))
        page.click("#dial")
        self.wait(page, SPOKE_THEN_LISTENED, seconds=25)
        self.until(lambda: any(text == "tell me a story" for text, _ in self.conversation.ended), seconds=5)
        said = [text for text, _ in self.speaker.calls]
        self.assertLess(said.count("It went on."), 10, "the turn on the Mac stopped too, not after 25 sentences")

    def test_the_end_of_a_short_turn_comes_sooner_than_before(self) -> None:
        self.transcriber.text = "yes"
        page = self.open(write_mic(self.tmp / "short.wav", [("silence", 0.8), ("speech", 0.5), ("silence", 4.0)]))
        page.click("#dial")
        self.wait(page, "window.__states.some((entry) => entry[0] === 'thinking')", seconds=15)
        timeline = page.evaluate("window.__states")
        listened = next(at for state, at in timeline if state == "listening")
        thought = next(at for state, at in timeline if state == "thinking")
        quiet = (thought - listened) / 1000 - 1.3
        self.assertLess(quiet, 1.0, "the old fixed wait was 1.2 seconds of quiet")
        self.assertGreater(quiet, 0.3, "but not so short that a pause ends the turn")

    def test_latency_from_the_end_of_a_turn_to_speech_is_within_the_target(self) -> None:
        self.conversation.streamed["what's the weather"] = [Sentence("It's 41 degrees and raining."),
                                                            Sentence("Bring an umbrella.")]
        self.transcriber.text = "what's the weather"
        page = self.open(write_mic(self.tmp / "ask.wav", [("silence", 0.8), ("speech", 1.0), ("silence", 4.0)]))
        page.evaluate("window.__played = []; document.getElementById('voice').addEventListener('playing', "
                      "() => window.__played.push(performance.now()))")
        page.click("#dial")
        self.wait(page, "window.__played.length > 0", seconds=20)
        timeline = page.evaluate("window.__states")
        thought = next(at for state, at in timeline if state == "thinking")
        latency = (page.evaluate("window.__played[0]") - thought) / 1000
        print(f"\n  end of turn to speech, with stand-ins: {latency * 1000:.0f} ms", end=" ")
        self.assertLess(latency, 1.0, "Q-CONV1's target; on the Mac the real engines add their own time")
