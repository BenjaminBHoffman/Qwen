"""The acceptance pass for the Qwen pivot (Q9): every requirement in the spec is mapped to tests in
docs/BUILD_PLAN.md ("Q- requirements, item by item"), and every test named there exists."""

from __future__ import annotations

import importlib
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SPEC = ROOT / "docs" / "spec" / "qwen-spec.md"
PLAN = ROOT / "docs" / "BUILD_PLAN.md"
SWIFT_TESTS = ROOT / "macos" / "Qwen" / "Tests" / "QwenKitTests"


def table() -> dict[str, list[str]]:
    text = PLAN.read_text(encoding="utf-8")
    section = text.split("## Q- requirements, item by item", 1)[1].split("\n## ", 1)[0]
    rows = {}
    for line in section.splitlines():
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) == 3 and cells[0].startswith("Q-"):
            rows[cells[0]] = re.findall(r"`([A-Za-z_][\w.]*)`", cells[1])
    return rows


class AcceptanceTests(unittest.TestCase):
    def test_every_requirement_in_the_spec_is_mapped_to_tests(self) -> None:
        wanted = set(re.findall(r"- \*\*(Q-[A-Z]+\d+[a-z]?)\*\*", SPEC.read_text(encoding="utf-8")))
        self.assertGreater(len(wanted), 50)
        rows = table()
        self.assertEqual(sorted(wanted - set(rows)), [], "requirements with no row")
        self.assertEqual(sorted(set(rows) - wanted), [], "rows for requirements the spec doesn't have")
        self.assertEqual([key for key, tests in rows.items() if not tests], [], "rows naming no test")

    def test_every_test_named_exists(self) -> None:
        swift = "\n".join(path.read_text(encoding="utf-8") for path in SWIFT_TESTS.glob("*.swift"))
        for key, tests in table().items():
            for name in tests:
                with self.subTest(requirement=key, test=name):
                    if name.startswith("QwenKitTests."):
                        self.assertIn(f"final class {name.split('.', 1)[1]}: XCTestCase", swift)
                        continue
                    module, *path = name.split(".")
                    found: object = importlib.import_module(f"tests.{module}")
                    for part in path:
                        found = getattr(found, part)
                    self.assertTrue((isinstance(found, type) and issubclass(found, unittest.TestCase))
                                    or callable(found), name)
