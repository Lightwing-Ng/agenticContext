"""Shared pytest fixtures for isolated agenticContext tests.

Code version: v1.3.2-codex.0
"""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

if sys.version_info[:2] != (3, 14):
    raise pytest.UsageError("The agenticContext test suite requires Python 3.14.")

from flask import Flask  # noqa: E402
from flask.testing import FlaskClient  # noqa: E402


_TEST_HOME = TemporaryDirectory(prefix="cachelikes-pytest-home-")
_TEST_RUNTIME_ROOT = TemporaryDirectory(prefix="cachelikes-pytest-runtime-")
# Keep attachment/editor duplicate copies out of test collection without deleting user files.
collect_ignore_glob = ["* 2.py"]
# Resolve the binary cache before redirecting platform-specific profile discovery.
if sys.platform == "darwin":
    _cache = Path.home() / "Library/Caches"
elif sys.platform == "win32":
    _cache = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData/Local"))
else:
    _cache = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache"))
os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(_cache / "ms-playwright"))
for key in (
    "CODEX_HOME", "GROK_HOME", "OPENAI_API_KEY", "OPENAI_ADMIN_KEY", "ANTHROPIC_API_KEY",
    "CACHELIKES_RUNTIME_ROOT", "CACHELIKES_SETTINGS_PATH", "CACHELIKES_AGENT_PASSWORD",
    "CACHELIKES_SESSION_SECRET", "AGENTIC_CONTEXT_AGENT_PASSWORD", "AGENTIC_CONTEXT_SESSION_SECRET",
    "AGENTIC_CONTEXT_COMPUTE_JOB_RUNTIME", "AGENTIC_CONTEXT_YOUTUBE_RUNTIME",
    "AGENTIC_CONTEXT_TUNNEL_CLIENT_BIN", "AGENTIC_CONTEXT_BETA_ENABLED",
):
    os.environ.pop(key, None)
_home = Path(_TEST_HOME.name)
os.environ.update({
    "HOME": str(_home),
    "USERPROFILE": str(_home),
    "APPDATA": str(_home / "AppData/Roaming"),
    "LOCALAPPDATA": str(_home / "AppData/Local"),
    "XDG_CONFIG_HOME": str(_home / ".config"),
    "XDG_CACHE_HOME": str(_home / ".cache"),
    "XDG_DATA_HOME": str(_home / ".local/share"),
})
# Never inherit a workstation's alternate decoder or probe another Python version.
os.environ["AGENTIC_CONTEXT_WECHAT_PYTHON"] = sys.executable
os.environ["AGENTIC_CONTEXT_RUNTIME_ROOT"] = _TEST_RUNTIME_ROOT.name
os.environ["AGENTIC_CONTEXT_SETTINGS_PATH"] = str(
    Path(_TEST_RUNTIME_ROOT.name) / "settings" / "settings.json"
)


def pytest_configure(config: pytest.Config) -> None:
    # Consume the switch once so nested launcher tests retain their ordinary CLI behavior.
    if os.environ.pop("AGENTIC_CONTEXT_REQUIRE_UI", "") == "1":
        from tests.ui_regression import UIRegressionGate

        config.pluginmanager.register(UIRegressionGate())


def pytest_sessionfinish() -> None:
    """Remove the process-wide home-directory fixture after pytest exits."""
    # Windows cannot unlink the runtime log while its file handler is open.
    logging.shutdown()
    _TEST_RUNTIME_ROOT.cleanup()
    _TEST_HOME.cleanup()


@pytest.fixture
def app() -> Flask:
    """Create a Flask application instance for route-level tests."""
    from app.core.config import LOCAL_STORE_ROOT
    from app.web.app import create_app

    application = create_app(LOCAL_STORE_ROOT)
    application.config.update(TESTING=True)
    return application


@pytest.fixture
def client(app: Flask) -> FlaskClient:
    """Return the configured Flask test client."""
    return app.test_client()


@pytest.fixture
def macos_host(monkeypatch: pytest.MonkeyPatch) -> None:
    """Expose macOS-only browser descriptors to portable tests."""
    from app.core import browser_sessions, computer_use_agent, config
    from app.web import agent_routes

    monkeypatch.setattr(config, "is_macos_host", lambda: True)
    monkeypatch.setattr(config, "is_windows_host", lambda: False)
    monkeypatch.setattr(Path, "home", lambda: Path(_TEST_HOME.name))
    monkeypatch.setattr(browser_sessions, "is_macos_host", lambda: True)
    monkeypatch.setattr(browser_sessions, "is_windows_host", lambda: False)
    monkeypatch.setattr(computer_use_agent, "detect_host_operating_system", lambda: "macos")
    monkeypatch.setattr(agent_routes, "is_macos_host", lambda: True)
    monkeypatch.setattr(agent_routes, "is_windows_host", lambda: False)


@pytest.fixture
def wechat_archive_without_key_setup(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep synthetic archive interactions independent of macOS first-use setup."""
    from app.web import wechat_key_guide

    monkeypatch.setattr(
        wechat_key_guide,
        "key_guide_context",
        lambda service, account_ids=(), account_id="": None,
    )
