"""`assistant init` names settings an existing file doesn't list, with the template's lines to copy in."""

from __future__ import annotations

import unittest

from assistant.cli import main
from assistant.core.settings import ASSISTANT_YAML
from assistant.core.yamledit import missing_settings
from tests.helpers import TempDirTestCase

NEW = ("  speech_rate:", "  wake_threshold:", "  confirm_actions:", "  persona:")


def without(text: str, starts: tuple[str, ...]) -> str:
    return "\n".join(line for line in text.splitlines() if not line.startswith(starts)) + "\n"


class MissingSettingsTests(unittest.TestCase):
    def test_a_file_from_before_an_update_gets_exactly_the_new_lines(self) -> None:
        old = without(ASSISTANT_YAML, NEW)
        missing = missing_settings(ASSISTANT_YAML, old)
        template = ASSISTANT_YAML.splitlines()
        self.assertEqual(missing.count, 4)
        self.assertEqual(missing.lines, ["voice:", *[line for line in template if line.startswith(NEW)]])
        self.assertEqual(missing_settings(ASSISTANT_YAML, ASSISTANT_YAML).count, 0)

    def test_a_whole_section_comes_with_its_header(self) -> None:
        old = ASSISTANT_YAML.split("\ngate:")[0] + "\n"
        missing = missing_settings(ASSISTANT_YAML, old)
        self.assertEqual(missing.count, 7)
        self.assertTrue(missing.lines[0].startswith("gate:"))
        self.assertTrue(all(line.startswith("  ") for line in missing.lines[1:]))

    def test_style_and_order_dont_matter_but_comments_do(self) -> None:
        template = "brain:\n  model: [local/qwen4]  # tried in order\nvoice:\n  persona: jarvis\n"
        self.assertEqual(missing_settings(template, "voice: {persona: ultron}\nbrain: {model: x}\n").count, 0)
        commented = missing_settings(template, "brain:\n  model: x\nvoice:\n  # persona: jarvis\n")
        self.assertEqual((commented.count, commented.lines), (1, ["voice:", "  persona: jarvis"]))
        for broken in ("brain: [unclosed", "- just\n- a list\n", ""):
            with self.subTest(broken=broken):
                self.assertEqual(missing_settings(template, broken).count, 0)

    def test_a_block_list_comes_whole(self) -> None:
        template = "search:\n  titles:\n    - data engineer\n    - analyst\n  max_age_days: 30\n"
        missing = missing_settings(template, "search:\n  max_age_days: 14\n")
        self.assertEqual((missing.count, missing.lines),
                         (1, ["search:", "  titles:", "    - data engineer", "    - analyst"]))


class InitReportTests(TempDirTestCase):
    def run_cli(self, *args: str) -> str:
        lines: list[str] = []
        main(["--home", str(self.tmp / "home"), *args], out=lines.append)
        return "\n".join(lines)

    def test_init_names_what_an_older_file_is_missing(self) -> None:
        self.assertNotIn("doesn't list", self.run_cli("init"), "a fresh install has everything")
        settings = self.tmp / "home" / "config" / "assistant.yaml"
        settings.write_text(without(settings.read_text(), NEW))
        text = self.run_cli("init")
        self.assertIn(f"assistant.yaml doesn't list 4 settings, so they use their defaults. To change one, copy its "
                      f"line into {settings}:", text)
        self.assertIn("\n    voice:\n      speech_rate: 1.0", text)
        self.assertIn("\n      persona: qwen ", text)
        settings.write_text(ASSISTANT_YAML)
        self.assertNotIn("doesn't list", self.run_cli("init"), "pasting the lines in quiets it")

    def test_jobs_init_does_the_same_for_its_settings(self) -> None:
        self.run_cli("init")
        self.assertNotIn("doesn't list", self.run_cli("jobs", "init"))
        settings = self.tmp / "home" / "config" / "jobs" / "settings.yaml"
        settings.write_text(without(settings.read_text(), ("  fix_rounds:",)))
        text = self.run_cli("jobs", "init")
        self.assertIn("settings.yaml doesn't list 1 setting, so it uses its default.", text)
        self.assertIn("    resume:", text)
        self.assertIn("      fix_rounds:", text)


if __name__ == "__main__":
    unittest.main()
