"""Qwen's orchestration end to end, as pytest tests (decision 60): one build of a small, exactly specified project,
then one test per check. Nothing runs unless asked: it takes 20 to 60 minutes and uses Qwen's real models.

    QWEN_E2E=1 ~/qwen-home/venv/bin/python -m pytest ~/qwen-home/app/tests/e2e -v

Or without pytest: `qwenbot e2e`. Either way the report is in ~/qwen-home/data/logs/e2e/latest.md; paste it into the
chat if anything fails. e2e_suite.py lists the settings (grade a folder, grade a finished project again, timeouts).
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import e2e_checks  # noqa: E402
import e2e_suite  # noqa: E402

pytestmark = pytest.mark.skipif(not os.environ.get("QWEN_E2E"),
                                reason="set QWEN_E2E=1 (or run `qwenbot e2e`): it gives Qwen a real project")


@pytest.fixture(scope="session")
def outcome() -> e2e_suite.Outcome:
    return e2e_suite.from_environment()


@pytest.mark.parametrize("check", e2e_checks.CHECKS, ids=[f"{c.id}-{c.category}" for c in e2e_checks.CHECKS])
def test_check(outcome: e2e_suite.Outcome, check: e2e_checks.Check) -> None:
    result = outcome.results[check.id]
    if result.status == "skip":
        pytest.skip(result.summary)
    if result.status == "fail":
        if check.severity == "should":
            pytest.xfail(result.explain())
        pytest.fail(result.explain(), pytrace=False)
