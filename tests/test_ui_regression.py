"""Exercise the profile boundary and runner with synthetic pytest projects.

Code version: v1.0.0-codex.0
"""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest


@pytest.mark.parametrize("outcome", ["pass", "skip", "deselect"])
def test_ui_gate_isolates_profiles_and_requires_each_case(tmp_path: Path, outcome: str) -> None:
    source = Path(__file__).resolve().parent
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "__init__.py").touch()
    for name in ("conftest.py", "ui_regression.py"):
        shutil.copyfile(source / name, tests / name)
    shutil.copyfile(source.parent / "pytest.ini", tmp_path / "pytest.ini")
    (tests / "test_sample_e2e.py").write_text(
        """
import os
from pathlib import Path
import pytest


def test_profile():
    home = Path.home()
    assert home != Path(os.environ["SENTINEL"])
    assert home == Path(os.environ["USERPROFILE"])
    for key in ("APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME"):
        assert Path(os.environ[key]).is_relative_to(home)
    for key in ("CODEX_HOME", "GROK_HOME", "OPENAI_API_KEY", "CACHELIKES_SETTINGS_PATH"):
        assert key not in os.environ
    assert os.environ["AGENTIC_CONTEXT_RUNTIME_ROOT"] != os.environ["SENTINEL"]
    assert os.environ["PLAYWRIGHT_BROWSERS_PATH"] == "synthetic-browser-cache"


@pytest.mark.parametrize("index", [1, 2])
def test_render(index):
    if index == 2 and os.environ["OUTCOME"] == "skip":
        pytest.skip("synthetic")
""",
        encoding="utf-8",
    )
    sentinel = str(tmp_path / "unowned")
    env = {**os.environ, "AGENTIC_CONTEXT_REQUIRE_UI": "1", "OUTCOME": outcome}
    env.pop("PYTEST_ADDOPTS", None)
    env["PLAYWRIGHT_BROWSERS_PATH"] = "synthetic-browser-cache"
    for key in (
        "HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME", "XDG_DATA_HOME",
        "XDG_CACHE_HOME", "AGENTIC_CONTEXT_RUNTIME_ROOT", "CODEX_HOME", "GROK_HOME",
        "OPENAI_API_KEY", "CACHELIKES_SETTINGS_PATH", "SENTINEL",
    ):
        env[key] = sentinel
    selection = ["-k", "profile"] if outcome == "deselect" else []
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", *selection],
        env=env, cwd=tmp_path, capture_output=True, text=True, timeout=60,
    )
    logs = result.stdout + result.stderr
    assert result.returncode == (0 if outcome == "pass" else 1), logs
    assert "UI regressions passed:" in logs
    if outcome != "pass":
        assert "Expected exactly one passing UI result for tests/test_sample_e2e.py::test_render[2]" in logs
