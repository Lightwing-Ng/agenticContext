from types import SimpleNamespace
from unittest.mock import Mock, sentinel

import pytest
from playwright.sync_api import Error as PlaywrightError
from tests.test_sidebar_e2e import _launch_disposable_browser


def test_edge_fallback_requires_opt_in(monkeypatch):
    monkeypatch.delenv("AGENTIC_TEST_EDGE", raising=False)
    browser_type = Mock()
    browser_type.launch.side_effect = PlaywrightError("Executable doesn't exist")
    with pytest.raises(AssertionError, match="AGENTIC_TEST_EDGE"):
        _launch_disposable_browser(SimpleNamespace(chromium=browser_type))
    assert [call.kwargs.get("channel") for call in browser_type.launch.call_args_list] == [None, "chrome"]

def test_edge_fallback_can_be_enabled(monkeypatch):
    monkeypatch.setenv("AGENTIC_TEST_EDGE", "1")
    browser_type = Mock()
    browser_type.launch.side_effect = [PlaywrightError("Executable doesn't exist"), PlaywrightError("no Chrome"), sentinel.edge]
    assert _launch_disposable_browser(SimpleNamespace(chromium=browser_type)) is sentinel.edge
    assert [call.kwargs.get("channel") for call in browser_type.launch.call_args_list] == [None, "chrome", "msedge"]
