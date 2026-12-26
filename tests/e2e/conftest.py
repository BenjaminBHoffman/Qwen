"""pytest for the end-to-end test: where the report is, at the end of the run."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))


def pytest_terminal_summary(terminalreporter) -> None:
    import e2e_suite

    if e2e_suite.LAST_REPORT:
        terminalreporter.write_sep("=", "Qwen end-to-end report")
        terminalreporter.write_line(f"{e2e_suite.LAST_REPORT} (paste it into the chat if anything failed)")


collect_ignore = ["fixtures"]  # the reference project's own tests run only through the checks
