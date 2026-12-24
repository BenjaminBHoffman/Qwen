"""Editing the owner's YAML files in place (NFR-8.4)."""

from __future__ import annotations

import os
import unittest

import yaml

from assistant.core.yamledit import YamlEditError, set_scalar, set_scalar_text, set_value, set_value_text
from tests.helpers import TempDirTestCase

SAMPLE = """\
# The owner's core settings
name: Assistant   # what it calls itself
voice:
  port: 8765  # the window's port
  tts: auto
  # a comment inside the section
remote:
  enabled: false
plugins:
- jobs
- research
"""


class SetScalarTests(unittest.TestCase):
    def test_one_value_changes_and_every_other_byte_stays(self) -> None:
        out = set_scalar_text(SAMPLE, ["voice", "port"], 9000)
        self.assertEqual(out, SAMPLE.replace("  port: 8765  # the window's port", "  port: 9000  # the window's port"))

    def test_a_top_level_value_keeps_its_comment(self) -> None:
        out = set_scalar_text(SAMPLE, ["name"], "Jarvis")
        self.assertEqual(out, SAMPLE.replace("name: Assistant   #", "name: Jarvis   #"))

    def test_a_missing_key_goes_at_the_end_of_its_section(self) -> None:
        out = set_scalar_text(SAMPLE, ["voice", "speech_rate"], 1.2)
        self.assertEqual(out, SAMPLE.replace("  tts: auto\n", "  tts: auto\n  speech_rate: 1.2\n"))

    def test_a_missing_section_is_appended(self) -> None:
        out = set_scalar_text(SAMPLE, ["notify", "ntfy_topic"], "my-topic")
        self.assertEqual(out, SAMPLE + "notify:\n  ntfy_topic: my-topic\n")

    def test_an_empty_section_and_an_empty_file(self) -> None:
        self.assertEqual(set_scalar_text("notify:\nremote: 1\n", ["notify", "desktop"], True),
                         "notify:\n  desktop: true\nremote: 1\n")
        self.assertEqual(set_scalar_text("", ["a", "b"], "x"), "a:\n  b: x\n")

    def test_values_keep_their_type(self) -> None:
        for value in ("yes", "null", "08", "1.5", "true", "a: b", "# not a comment", "Zürich", "line one\nline two",
                      None, False, 3, 2.5):
            with self.subTest(value=value):
                out = set_scalar_text("answer: old  # note\n", ["answer"], value)
                self.assertEqual(yaml.safe_load(out)["answer"], value)
                self.assertTrue(out.rstrip("\n").endswith("# note"))

    def test_quoted_values_with_hashes(self) -> None:
        self.assertEqual(set_scalar_text('title: "A # B"  # note\n', ["title"], "C"), "title: C  # note\n")

    def test_a_block_scalar_is_replaced_whole(self) -> None:
        self.assertEqual(set_scalar_text("summary: |\n  one\n  two\nafter: x\n", ["summary"], "short"),
                         "summary: short\nafter: x\n")

    def test_quoted_and_unusual_keys(self) -> None:
        question = "Are you authorized to work here?"
        out = set_scalar_text(f'"{question}": "yes"\n', [question], "no")
        self.assertEqual(yaml.safe_load(out), {question: "no"})
        once = set_scalar_text(out, ["by_company", "Globex: why us?"], "x")
        twice = set_scalar_text(once, ["by_company", "Globex: why us?"], "y")
        self.assertEqual(twice.count("Globex"), 1)
        self.assertEqual(yaml.safe_load(twice)["by_company"], {"Globex: why us?": "y"})

    def test_what_cannot_be_edited_safely_is_refused(self) -> None:
        cases = [
            (SAMPLE, ["plugins"]),
            ("voice: {port: 1}\n", ["voice", "port"]),
            ("base: &b 1\n", ["base"]),
            (SAMPLE, ["name", "first"]),
            ("a: [1\n", ["a"]),
            ("- 1\n- 2\n", ["a"]),
            ("a: 1\na: 2\n", ["a"]),
        ]
        for text, keys in cases:
            with self.subTest(keys=keys, text=text[:20]), self.assertRaises(YamlEditError):
                set_scalar_text(text, keys, "x")

    def test_windows_line_endings_are_kept(self) -> None:
        self.assertEqual(set_scalar_text("a: 1\r\nb: 2\r\n", ["a"], 5), "a: 5\r\nb: 2\r\n")


class FileTests(TempDirTestCase):
    def test_writes_in_place_keeping_permissions_and_skips_no_op_writes(self) -> None:
        path = self.tmp / "profile.yaml"
        path.write_text(SAMPLE)
        os.chmod(path, 0o600)
        set_scalar(path, ["remote", "enabled"], True)
        self.assertIn("  enabled: true\n", path.read_text())
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        inode = path.stat().st_ino
        set_scalar(path, ["remote", "enabled"], True)
        self.assertEqual(path.stat().st_ino, inode)


class SetValueTests(TempDirTestCase):
    """Lists of single values, written on one line (the Mac app's settings and capabilities, Q7)."""

    TEXT = "plugins: [jobs, research]   # capabilities\ngate:\n  ask: []   # always ask\n  confidence: 0.7\n"

    def test_a_one_line_list_is_rewritten_in_place_with_its_comment(self) -> None:
        self.assertEqual(set_value_text(self.TEXT, ["plugins"], ["jobs", "weather"]),
                         self.TEXT.replace("[jobs, research]", "[jobs, weather]"))
        out = set_value_text(self.TEXT, ["gate", "ask"], ["message.send", "web.submit"])
        self.assertEqual(out, self.TEXT.replace("ask: []", "ask: [message.send, web.submit]"))
        self.assertEqual(yaml.safe_load(out)["gate"], {"ask": ["message.send", "web.submit"], "confidence": 0.7})

    def test_a_single_value_can_become_a_list_and_strings_keep_their_meaning(self) -> None:
        out = set_value_text("brain:\n  model: local/qwen4   # the brain\n", ["brain", "model"],
                             ["local/qwen4", "yes", "08"])
        self.assertEqual(yaml.safe_load(out)["brain"]["model"], ["local/qwen4", "yes", "08"])
        self.assertIn("# the brain", out)
        self.assertEqual(yaml.safe_load(set_value_text("a: 1\n", ["b"], []))["b"], [], "and a new key is appended")

    def test_a_list_of_dash_lines_is_refused_and_says_what_to_do(self) -> None:
        with self.assertRaises(YamlEditError) as caught:
            set_value_text(SAMPLE, ["plugins"], ["jobs"])
        self.assertIn("on one line", str(caught.exception))

    def test_only_single_values_go_in_a_list_and_set_scalar_still_refuses_lists(self) -> None:
        with self.assertRaises(TypeError):
            set_value_text(SAMPLE, ["name"], [{"nested": 1}])  # type: ignore[list-item]
        with self.assertRaises(TypeError):
            set_scalar_text(SAMPLE, ["name"], ["x"])  # type: ignore[arg-type]

    def test_the_file_is_written_atomically_keeping_its_permissions(self) -> None:
        path = self.tmp / "assistant.yaml"
        path.write_text(self.TEXT, encoding="utf-8")
        path.chmod(0o640)
        set_value(path, ["plugins"], ["weather"])
        self.assertEqual(yaml.safe_load(path.read_text(encoding="utf-8"))["plugins"], ["weather"])
        self.assertEqual(path.stat().st_mode & 0o777, 0o640)
