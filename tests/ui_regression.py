"""Fail CI if a portable browser regression is filtered, skipped or never executed.

Code version: v1.0.0-codex.0
"""

from __future__ import annotations

from collections import Counter

import pytest


BROWSER_MODULES = {
    "test_agent_browser_acceptance",
    "test_agent_optimization_browser",
    "test_browser_engine_smoke",
    "test_browser_launch",
    "test_demo_flight_agentic_crud",
}


class UIRegressionGate:
    def __init__(self) -> None:
        self.required: set[str] = set()
        self.passed: Counter[str] = Counter()

    def pytest_itemcollected(self, item: pytest.Item) -> None:
        # Record IDs before marker or keyword deselection, including every parameter.
        if (
            "_e2e" in item.path.stem
            or item.path.stem in BROWSER_MODULES
            or "disposable_browser" in item.fixturenames
            or item.get_closest_marker("ui")
        ):
            self.required.add(item.nodeid)

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        if report.when == "call" and report.passed and not hasattr(report, "wasxfail"):
            self.passed[report.nodeid] += 1

    def pytest_sessionfinish(self, session: pytest.Session, exitstatus: int) -> None:
        incomplete = sorted(key for key in self.required if self.passed[key] != 1)
        if incomplete and exitstatus == pytest.ExitCode.OK:
            session.exitstatus = pytest.ExitCode.TESTS_FAILED
        terminal = session.config.pluginmanager.get_plugin("terminalreporter")
        if terminal:
            terminal.write_line(f"UI regressions passed: {len(self.required) - len(incomplete)}/{len(self.required)}")
            for key in incomplete:
                terminal.write_line(f"Expected exactly one passing UI result for {key}", red=True)
