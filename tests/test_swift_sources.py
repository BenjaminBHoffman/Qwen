"""The Mac app's Swift sources, checked without a Mac: two things that stop `swift build` with only Apple's command line
tools, both seen live on the owner's Mac (December 2026, Command Line Tools with the macOS 27 SDK).

- No SwiftUI macro whose plugin ships only with Xcode. In the macOS 27 SDK `@State` is such a macro, so every `@State`
  failed with "plugin for module 'SwiftUIMacros' not found"; `@Entry`, `@Previewable`, and `#Preview` need Xcode's
  plugins too. `@StateObject`, `@ObservedObject`, and `@Environment` are still plain property wrappers: a view keeps
  its own state in a small ObservableObject instead (PersonaForm in PersonasView.swift says more).
- Every app file that names a QwenKit type imports QwenKit: imports are per file in Swift, and Processes.swift used
  RestartPolicy without one ("cannot find 'RestartPolicy' in scope").
"""

from __future__ import annotations

import re
import tempfile
import unittest
from pathlib import Path

SOURCES = Path(__file__).resolve().parents[1] / "macos" / "Qwen" / "Sources"
XCODE_ONLY_MACROS = re.compile(r"@(?:State|Entry|Previewable)\b|#Preview\b")
PUBLIC_TYPE = re.compile(r"\bpublic\s+(?:final\s+)?(?:struct|enum|class|protocol|actor|typealias)\s+([A-Z]\w*)")


def code_of(text: str) -> str:
    """The Swift without comments and string literals, so prose and messages don't count."""
    text = re.sub(r"/\*.*?\*/", " ", text, flags=re.DOTALL)
    text = re.sub(r'"""(?:.|\n)*?"""', '""', text)
    text = re.sub(r'"(?:\\.|[^"\\\n])*"', '""', text)
    return re.sub(r"//[^\n]*", "", text)


def macro_uses(sources: Path) -> list[str]:
    found = []
    for path in sorted(sources.rglob("*.swift")):
        for number, line in enumerate(code_of(path.read_text(encoding="utf-8")).splitlines(), 1):
            if XCODE_ONLY_MACROS.search(line):
                found.append(f"{path.relative_to(sources)}:{number}: {line.strip()}")
    return found


def missing_imports(sources: Path) -> list[str]:
    kit = {name for path in (sources / "QwenKit").glob("*.swift")
           for name in PUBLIC_TYPE.findall(path.read_text(encoding="utf-8"))}
    found = []
    for path in sorted((sources / "Qwen").glob("*.swift")):
        text = path.read_text(encoding="utf-8")
        if re.search(r"(?m)^\s*import\s+QwenKit\b", text):
            continue
        used = sorted(name for name in kit if re.search(rf"\b{name}\b", code_of(text)))
        if used:
            found.append(f"{path.name} uses {', '.join(used)} without `import QwenKit`")
    return found


class SwiftSourceTests(unittest.TestCase):
    def test_the_sources_are_there(self):
        self.assertTrue((SOURCES / "Qwen" / "QwenApp.swift").exists())
        self.assertTrue((SOURCES / "QwenKit" / "RestartPolicy.swift").exists())

    def test_no_swiftui_macro_that_needs_xcode(self):
        self.assertEqual(macro_uses(SOURCES), [], "Use an ObservableObject held by @StateObject instead; see "
                                                  "PersonaForm in PersonasView.swift.")

    def test_every_file_using_qwenkit_imports_it(self):
        self.assertEqual(missing_imports(SOURCES), [])

    def test_the_checks_catch_what_broke_the_build(self):
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            (root / "Qwen").mkdir()
            (root / "QwenKit").mkdir()
            (root / "QwenKit" / "RestartPolicy.swift").write_text("public struct RestartPolicy {}\n")
            (root / "Qwen" / "Processes.swift").write_text(
                "import Foundation\n// RestartPolicy in a comment doesn't count\nlet p = RestartPolicy()\n")
            (root / "Qwen" / "View.swift").write_text(
                'import SwiftUI\nstruct V: View {\n    @State private var typed = ""  // the @State macro\n'
                '    @StateObject private var form = F()\n    let note = "@State in a string is fine"\n}\n')
            self.assertEqual(missing_imports(root), ["Processes.swift uses RestartPolicy without `import QwenKit`"])
            self.assertEqual(macro_uses(root), ['Qwen/View.swift:3: @State private var typed = ""'])


if __name__ == "__main__":
    unittest.main()
