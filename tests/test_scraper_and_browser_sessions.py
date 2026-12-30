"""Tests for browser-independent X parsing and session helpers.

Code version: v1.14.7-codex.0
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from app.core.owner_only_files import owner_only_problem, owner_only_directory_problem
from app.core.browser_sessions import (
    CHROMIUM_WINDOW_MODE_TASK_STAGE,
    _CdpAttachCleanupNoiseFilter,
    _zhihu_status_payload,
    BrowserDescriptor,
    build_chromium_launch_args,
    clone_browser_profile,
    extract_json_string_field,
    extract_x_account_from_source,
    detect_safari_x_account_handle,
    fetch_safari_page_snapshot,
    goto_with_retry,
    _housekeep_stale_chromium_profiles,
    DebugBrowserHumanVerificationError,
    is_grok_security_verification_page,
    launch_chromium_context,
    http_target_shows_security_verification,
    page_shows_security_verification,
    page_url_indicates_human_verification,
    parse_grok_account_label,
    probe_browser_session,
    sync_playwright_or_error,
)
from app.core.config import CrawlConfig
from app.core.safari_automation import SafariBusyError
from app.core.scraper import (
    build_likes_request_template,
    build_x_likes_url,
    collect_liked_tweet_urls_via_safari,
    ensure_playwright_available,
    extract_account_handle_from_urlish,
    normalize_status_url,
    parse_likes_timeline_page,
    collect_liked_tweet_urls,
)
from app.core.state import TaskState


@pytest.mark.parametrize("windows,launcher", [
    (False, "./scripts/setup_python.sh"),
    (True, r".\scripts\setup_python.ps1"),
])
def test_sync_playwright_error_uses_open_ended_python_support_message(monkeypatch, windows, launcher):
    monkeypatch.setattr("app.core.browser_sessions.sync_playwright", None)
    monkeypatch.setattr("app.core.browser_sessions.is_windows_host", lambda: windows)
    monkeypatch.setattr("app.core.scraper.sync_playwright", None)
    for check in (sync_playwright_or_error, ensure_playwright_available):
        with pytest.raises(RuntimeError, match=r"Python 3\.14 or newer") as error:
            check()
        assert "AGENTIC_CONTEXT_PYTHON" in str(error.value)
        assert launcher in str(error.value)
        assert "python3 -m" not in str(error.value)


def test_zhihu_status_requires_a_verified_account_token() -> None:
    ready = _zhihu_status_payload(
        "Edge",
        {"id": "account-id", "url_token": "MayukoSF", "name": "Fixture Account"},
    )
    signed_out = _zhihu_status_payload("Edge", {"id": "account-id"})

    assert ready == {
        "logged_in": True,
        "can_download": True,
        "account_name": "Fixture Account",
        "account_handle": "MayukoSF",
        "message": "The Zhihu account @MayukoSF is ready in Edge.",
    }
    assert signed_out["logged_in"] is False
    assert signed_out["can_download"] is False
    assert signed_out["message"] == "Edge is not signed in to Zhihu."


@pytest.mark.parametrize("stop_stage", ("before_navigation", "after_error", "during_retry_wait"))
def test_goto_with_retry_does_not_navigate_again_after_stop(stop_stage: str) -> None:
    stop_requested = stop_stage == "before_navigation"
    goto_calls: list[str] = []
    waits: list[int] = []

    class Page:
        def goto(self, url: str, **_kwargs: object) -> None:
            nonlocal stop_requested
            goto_calls.append(url)
            if stop_stage == "after_error":
                stop_requested = True
            raise RuntimeError("net::ERR_NETWORK_CHANGED")

        def wait_for_timeout(self, milliseconds: int) -> None:
            nonlocal stop_requested
            waits.append(milliseconds)
            if stop_stage == "during_retry_wait":
                stop_requested = True

    goto_with_retry(
        Page(),
        "https://chatgpt.com/",
        attempts=2,
        timeout_ms=90_000,
        should_stop=lambda: stop_requested,
    )

    assert goto_calls == ([] if stop_stage == "before_navigation" else ["https://chatgpt.com/"])
    assert waits == ([1_500] if stop_stage == "during_retry_wait" else [])


def test_goto_with_retry_retries_an_exact_connection_timeout() -> None:
    goto_calls: list[str] = []
    waits: list[int] = []

    class Page:
        def goto(self, url: str, **_kwargs: object) -> None:
            goto_calls.append(url)
            if len(goto_calls) == 1:
                raise RuntimeError("Page.goto: net::ERR_CONNECTION_TIMED_OUT")

        def wait_for_timeout(self, milliseconds: int) -> None:
            waits.append(milliseconds)

    goto_with_retry(
        Page(),
        "https://gemini.google.com/app",
        attempts=2,
        timeout_ms=90_000,
    )

    assert goto_calls == [
        "https://gemini.google.com/app",
        "https://gemini.google.com/app",
    ]
    assert waits == [1_500]


def _tweet_entry(status_id: str, handle: str) -> dict[str, object]:
    return {
        "content": {
            "__typename": "TimelineTimelineItem",
            "itemContent": {
                "__typename": "TimelineTweet",
                "tweet_results": {
                    "result": {
                        "rest_id": status_id,
                        "legacy": {"id_str": status_id},
                        "core": {"user_results": {"result": {"legacy": {"screen_name": handle}}}},
                    }
                },
            },
        }
    }


def test_x_url_and_handle_parsing_rejects_reserved_and_foreign_values() -> None:
    assert build_x_likes_url("@demo") == "https://x.com/demo/likes"
    assert extract_account_handle_from_urlish("https://x.com/demo/likes") == "demo"
    assert extract_account_handle_from_urlish("/demo/media") == "demo"
    assert extract_account_handle_from_urlish("https://x.com/settings") == ""
    assert extract_account_handle_from_urlish("https://example.com/demo") == ""
    assert normalize_status_url("http://twitter.com/demo/status/123/?x=1") == "https://x.com/demo/status/123"
    assert normalize_status_url("https://x.com/i/web/status/456") == "https://x.com/i/status/456"
    with pytest.raises(RuntimeError, match="without a detected account handle"):
        build_x_likes_url("")


def test_likes_timeline_parser_extracts_tweets_and_bottom_cursor() -> None:
    payload = {
        "data": {
            "user": {
                "result": {
                    "timeline": {
                        "timeline": {
                            "instructions": [
                                {
                                    "entries": [
                                        _tweet_entry("101", "alice"),
                                        {"content": {"__typename": "TimelineTimelineCursor", "cursorType": "Bottom", "value": "cursor-2"}},
                                        _tweet_entry("102", "bob"),
                                    ]
                                }
                            ]
                        }
                    }
                }
            }
        }
    }

    urls, cursor = parse_likes_timeline_page(payload)

    assert urls == ["https://x.com/alice/status/101", "https://x.com/bob/status/102"]
    assert cursor == "cursor-2"


def test_authenticated_request_template_keeps_only_required_headers() -> None:
    response = SimpleNamespace(
        url="https://x.com/i/api/graphql/query/Likes?variables=%7B%22userId%22%3A%221%22%7D&features=%7B%22a%22%3Atrue%7D",
        request=SimpleNamespace(headers={"Authorization": "Bearer test", "X-Csrf-Token": "csrf", "Cookie": "private"}),
    )

    template = build_likes_request_template(response, "https://x.com/demo/likes")

    assert template.api_url_base == "https://x.com/i/api/graphql/query/Likes"
    assert template.variables == {"userId": "1"}
    assert template.headers == {"Authorization": "Bearer test", "X-Csrf-Token": "csrf", "referer": "https://x.com/demo/likes"}


def test_browser_session_parsers_do_not_require_live_browser_access() -> None:
    assert extract_json_string_field('{"givenName":"Demo User"}', "givenName") == "Demo User"
    assert extract_x_account_from_source('{"screen_name":"demo_user"}') == "demo_user"
    assert parse_grok_account_label('{"givenName":"Demo","xUsername":"demo_x"}') == "Demo (@demo_x)"
    assert is_grok_security_verification_page(
        "Just a moment...",
        (
            "Performing security verification\n"
            "This website uses a security service to protect against malicious bots.\n"
            "Performance and Security by Cloudflare"
        ),
    )
    assert not is_grok_security_verification_page(
        "Grok",
        "Ready. Found existing Grok cache: 475 assets, 429 images, 46 videos.",
    )
    with pytest.raises(ValueError, match="Unsupported platform"):
        probe_browser_session("unknown", "chrome", CrawlConfig())
    with pytest.raises(ValueError, match="Unsupported browser"):
        probe_browser_session("x", "firefox", CrawlConfig())


def test_browser_probe_preserves_playwright_exception_class_in_status_message(macos_host) -> None:
    class TargetClosedError(RuntimeError):
        pass

    with patch(
        "app.core.browser_sessions._probe_chromium_x_session",
        side_effect=TargetClosedError("Target page, context or browser has been closed"),
    ):
        result = probe_browser_session("x", "edge", CrawlConfig())

    assert result["logged_in"] is None
    assert result["can_download"] is False
    assert result["message"] == (
        "Could not verify the account: TargetClosedError: "
        "Target page, context or browser has been closed"
    )


def test_safari_housekeeping_failure_does_not_report_x_as_signed_out(macos_host) -> None:
    with patch(
        "app.core.browser_sessions._probe_safari_x_session",
        side_effect=RuntimeError("Safari housekeeping failed for 1 window(s)."),
    ):
        result = probe_browser_session("x", "safari", CrawlConfig())

    assert result["logged_in"] is None
    assert result["can_download"] is False
    assert result["account_name"] == ""
    assert result["message"] == (
        "Could not verify the account: RuntimeError: "
        "Safari housekeeping failed for 1 window(s)."
    )
    assert "busy" not in result
    assert "retry_after_seconds" not in result


def test_safari_probe_lock_contention_requests_retry_without_signout(macos_host) -> None:
    with patch(
        "app.core.browser_sessions._probe_safari_x_session",
        side_effect=SafariBusyError("Safari is busy with another active browser task."),
    ):
        result = probe_browser_session("x", "safari", CrawlConfig())

    assert result["logged_in"] is None
    assert result["can_download"] is False
    assert result["account_name"] == ""
    assert result["busy"] is True
    assert result["retry_after_seconds"] == 2
    assert result["message"] == (
        "Safari is finishing another browser check. "
        "This account check will retry automatically."
    )


def test_cdp_attach_cleanup_filter_keeps_unrelated_asyncio_errors() -> None:
    noise_filter = _CdpAttachCleanupNoiseFilter()
    cdp_record = logging.LogRecord(
        "asyncio",
        logging.ERROR,
        __file__,
        1,
        "Task was destroyed but it is pending: Connection.run.<locals>.init()",
        (),
        None,
    )
    unrelated_record = logging.LogRecord(
        "asyncio",
        logging.ERROR,
        __file__,
        1,
        "Task was destroyed but it is pending: application.worker()",
        (),
        None,
    )
    target_closed_record = logging.LogRecord(
        "asyncio",
        logging.ERROR,
        __file__,
        1,
        "Future exception was never retrieved: TargetClosedError",
        (),
        None,
    )

    assert noise_filter.filter(cdp_record) is False
    assert noise_filter.filter(target_closed_record) is False
    assert noise_filter.filter(unrelated_record) is True


def test_sync_playwright_probe_lifecycle_is_serialized(monkeypatch: pytest.MonkeyPatch) -> None:
    import app.core.browser_sessions as browser_sessions

    active = 0
    maximum_active = 0
    state_lock = threading.Lock()
    first_entered = threading.Event()
    second_attempted = threading.Event()
    second_entered = threading.Event()
    release_first = threading.Event()

    class FakePlaywrightLifecycle:
        def __enter__(self):
            nonlocal active, maximum_active
            with state_lock:
                active += 1
                maximum_active = max(maximum_active, active)
            return object()

        def __exit__(self, _exc_type, _exc_value, _traceback):
            nonlocal active
            with state_lock:
                active -= 1
            return False

    monkeypatch.setattr(
        browser_sessions,
        "sync_playwright_or_error",
        lambda: FakePlaywrightLifecycle(),
    )

    def first_probe() -> None:
        with browser_sessions._serialized_sync_playwright():
            first_entered.set()
            release_first.wait(timeout=2)

    def second_probe() -> None:
        second_attempted.set()
        with browser_sessions._serialized_sync_playwright():
            second_entered.set()

    first_thread = threading.Thread(target=first_probe)
    second_thread = threading.Thread(target=second_probe)
    first_thread.start()
    assert first_entered.wait(timeout=1)
    second_thread.start()
    assert second_attempted.wait(timeout=1)
    assert not second_entered.wait(timeout=0.05)
    release_first.set()
    first_thread.join(timeout=1)
    second_thread.join(timeout=1)

    assert not first_thread.is_alive()
    assert not second_thread.is_alive()
    assert maximum_active == 1


def test_background_chromium_launch_args_keep_the_window_offscreen() -> None:
    descriptor = BrowserDescriptor(
        browser_id="edge",
        label="Edge",
        icon_filename="images/browser.edge.png",
        engine="chromium",
        user_data_dir=Path("/tmp/edge"),
        profile_directory="Default",
        channel="msedge",
    )

    assert build_chromium_launch_args(descriptor, background_window=False) == ["--profile-directory=Default"]
    assert build_chromium_launch_args(descriptor) == [
        "--profile-directory=Default",
        "--window-position=-32000,-32000",
        "--window-size=1280,900",
        "--start-minimized",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-session-crashed-bubble",
        "--noerrdialogs",
        "--disable-notifications",
        "--disable-prompt-on-repost",
        "--disable-background-timer-throttling",
        "--disable-backgrounding-occluded-windows",
        "--disable-renderer-backgrounding",
    ]
    assert build_chromium_launch_args(
        descriptor,
        window_mode=CHROMIUM_WINDOW_MODE_TASK_STAGE,
    ) == [
        "--profile-directory=Default",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-session-crashed-bubble",
        "--noerrdialogs",
        "--disable-notifications",
        "--disable-prompt-on-repost",
        "--disable-background-timer-throttling",
        "--disable-backgrounding-occluded-windows",
        "--disable-renderer-backgrounding",
    ]


def test_gemini_browser_probe_routes_through_the_shared_browser_registry(macos_host) -> None:
    with patch(
        "app.core.browser_sessions._probe_gemini_session",
        return_value={
            "logged_in": True,
            "can_download": True,
            "account_name": "Google account",
            "message": "Safari verified Gemini.",
        },
    ) as probe:
        result = probe_browser_session("gemini", "safari", CrawlConfig())

    assert result["logged_in"] is True
    assert result["can_download"] is True
    assert result["browser"] == "safari"
    probe.assert_called_once()


def test_gemini_browser_probe_fails_closed_when_the_current_region_is_unsupported(
    macos_host,
) -> None:
    with patch(
        "app.core.browser_sessions._probe_gemini_session",
        side_effect=RuntimeError(
            "Gemini Web is not available in the selected browser's current region."
        ),
    ) as probe:
        result = probe_browser_session("gemini", "edge", CrawlConfig())

    assert result["logged_in"] is None
    assert result["can_download"] is False
    assert result["account_name"] == ""
    assert result["message"] == (
        "Could not verify the account: RuntimeError: "
        "Gemini Web is not available in the selected browser's current region."
    )
    probe.assert_called_once()


def test_claude_browser_probe_routes_through_the_shared_browser_registry() -> None:
    with patch(
        "app.core.browser_sessions._probe_claude_session",
        return_value={
            "logged_in": False,
            "can_download": False,
            "account_name": "Claude account restricted",
            "message": "Edge reported that the Claude account is restricted or unavailable.",
        },
    ) as probe:
        result = probe_browser_session("claude", "edge", CrawlConfig())

    assert result["logged_in"] is False
    assert result["can_download"] is False
    assert result["account_name"] == "Claude account restricted"
    probe.assert_called_once()


@pytest.mark.parametrize("hydrated_count", (1, 2))
def test_claude_probe_waits_for_hydration_before_requiring_unique_composer(hydrated_count):
    """A delayed composer must be awaited, while ambiguous composers stay blocked."""
    from app.core.browser_sessions import _probe_claude_session

    page = MagicMock()
    page.url = "https://claude.ai/new"
    page.is_closed.return_value = False
    page.title.return_value = "Claude"
    page.content.return_value = "<main>Welcome back</main>"
    page.locator.return_value = SimpleNamespace(
        inner_text=lambda **_kwargs: "Welcome back"
    )
    context = MagicMock()
    context.pages = [page]
    descriptor = SimpleNamespace(engine="chromium", label="Edge")
    with (
        patch("app.core.browser_sessions._serialized_sync_playwright"),
        patch("app.core.browser_sessions.launch_chromium_context") as launch,
        patch("app.core.browser_sessions.goto_with_retry"),
        patch(
            "app.core.browser_sessions.claude_composer_snapshot",
            side_effect=({"count": 0}, {"count": hydrated_count}),
        ) as composer_snapshot,
    ):
        launch.return_value.__enter__.return_value = context
        result = _probe_claude_session(descriptor)

    assert result["can_download"] is (hydrated_count == 1)
    assert composer_snapshot.call_count == 2
    assert launch.call_args.kwargs["headless"] is False
    assert launch.call_args.kwargs["background_window"] is True


def test_claude_probe_uses_one_nonblocking_safari_context() -> None:
    from app.core.browser_sessions import _probe_claude_session

    page = MagicMock()
    page.locator.return_value = SimpleNamespace(
        inner_text=lambda **_kwargs: "Welcome back"
    )
    context = MagicMock()
    context.primary_page = page
    descriptor = SimpleNamespace(engine="safari", label="Safari")
    with patch("app.core.browser_sessions.SafariContext") as safari_context, patch(
        "app.core.browser_sessions.goto_with_retry"
    ) as goto, patch(
        "app.core.browser_sessions.claude_composer_snapshot",
        return_value={"count": 1},
    ):
        safari_context.return_value.__enter__.return_value = context
        result = _probe_claude_session(descriptor)

    assert result["can_download"] is True
    safari_context.assert_called_once_with(
        "https://claude.ai/new",
        lock_blocking=False,
    )
    goto.assert_called_once_with(
        page,
        "https://claude.ai/new",
        attempts=2,
        timeout_ms=60_000,
    )


@pytest.mark.parametrize("host_platform", ("darwin", "win32", "linux"))
def test_chromium_context_defaults_to_an_isolated_background_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host_platform: str,
) -> None:
    monkeypatch.setattr("app.core.browser_sessions.is_macos_host", lambda: host_platform == "darwin")
    source_user_data_dir = tmp_path / "Edge"
    source_profile_dir = source_user_data_dir / "Default"
    source_profile_dir.mkdir(parents=True)
    (source_profile_dir / "Preferences").write_text("{}", encoding="utf-8")
    descriptor = BrowserDescriptor(
        browser_id="edge",
        label="Edge",
        icon_filename="images/browser.edge.png",
        engine="chromium",
        user_data_dir=source_user_data_dir,
        profile_directory="Default",
        channel="msedge",
    )
    context = SimpleNamespace(close=lambda: None)

    class Chromium:
        def __init__(self) -> None:
            self.calls: list[dict[str, object]] = []

        def launch_persistent_context(self, **kwargs):
            self.calls.append(kwargs)
            return context

    chromium = Chromium()
    playwright = SimpleNamespace(chromium=chromium)

    with launch_chromium_context(playwright, descriptor, headless=False) as launched_context:
        assert launched_context is context
        temporary_profile_root = Path(str(chromium.calls[0]["user_data_dir"])).parent
        assert temporary_profile_root.is_dir()

    assert len(chromium.calls) == 1
    launch_kwargs = chromium.calls[0]
    assert Path(str(launch_kwargs["user_data_dir"])) != source_user_data_dir
    assert launch_kwargs["headless"] is False
    assert launch_kwargs["args"] == build_chromium_launch_args(descriptor)
    assert "--window-position=-32000,-32000" in launch_kwargs["args"]
    assert "--start-minimized" in launch_kwargs["args"]
    assert not temporary_profile_root.exists()


@pytest.mark.parametrize("macos_host", (True, False))
def test_silent_edge_chromium_context_is_backgrounded_without_stealing_focus(
    tmp_path: Path,
    macos_host: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.core import browser_host

    monkeypatch.setattr("app.core.browser_sessions.is_macos_host", lambda: macos_host)
    monkeypatch.setattr(browser_host, "_capture_macos_frontmost_application", lambda: "Editor")
    restored = []
    monkeypatch.setattr(
        browser_host,
        "_restore_macos_frontmost_application_after_task_stage",
        lambda *args: restored.append(args),
    )
    source_user_data_dir = tmp_path / "Edge"
    source_profile_dir = source_user_data_dir / "Default"
    source_profile_dir.mkdir(parents=True)
    (source_profile_dir / "Preferences").write_text("{}", encoding="utf-8")
    descriptor = BrowserDescriptor(
        browser_id="edge",
        label="Edge",
        icon_filename="images/browser.edge.png",
        engine="chromium",
        user_data_dir=source_user_data_dir,
        profile_directory="Default",
        channel="msedge",
    )
    context = SimpleNamespace(close=lambda: None)

    class Chromium:
        def __init__(self) -> None:
            self.calls: list[dict[str, object]] = []

        def launch_persistent_context(self, **kwargs):
            self.calls.append(kwargs)
            return context

    chromium = Chromium()
    playwright = SimpleNamespace(chromium=chromium)

    with launch_chromium_context(
        playwright,
        descriptor,
        headless=False,
        silent=True,
    ) as launched_context:
        assert launched_context is context

    launch_kwargs = chromium.calls[0]
    assert launch_kwargs["headless"] is False
    assert "--profile-directory=Default" in launch_kwargs["args"]
    assert ("--window-position=-32000,-32000" in launch_kwargs["args"]) is (not macos_host)
    assert ("--start-minimized" in launch_kwargs["args"]) is (not macos_host)
    assert restored == ([("Editor", "Microsoft Edge")] if macos_host else [])


@pytest.mark.parametrize(
    ("browser_id", "channel", "dir_name"),
    (
        ("edge", "msedge", "Edge"),
        ("chrome", "chrome", "Chrome"),
    ),
)
@pytest.mark.parametrize("macos_host", (True, False))
@pytest.mark.parametrize("silent", (True, False))
def test_task_stage_chromium_context_is_not_forced_back_offscreen_by_silent_mode(
    tmp_path: Path,
    macos_host: bool,
    silent: bool,
    browser_id: str,
    channel: str,
    dir_name: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("app.core.browser_sessions.is_macos_host", lambda: macos_host)
    monkeypatch.setattr("app.core.browser_host._capture_macos_frontmost_application", lambda: "")
    monkeypatch.setattr(
        "app.core.browser_host._restore_macos_frontmost_application_after_task_stage",
        lambda *_: None,
    )
    source_user_data_dir = tmp_path / dir_name
    source_profile_dir = source_user_data_dir / "Default"
    source_profile_dir.mkdir(parents=True)
    (source_profile_dir / "Preferences").write_text("{}", encoding="utf-8")
    descriptor = BrowserDescriptor(
        browser_id=browser_id,
        label=browser_id.title(),
        icon_filename=f"images/browser.{browser_id}.png",
        engine="chromium",
        user_data_dir=source_user_data_dir,
        profile_directory="Default",
        channel=channel,
    )
    context = SimpleNamespace(close=lambda: None)

    class Chromium:
        def __init__(self) -> None:
            self.calls: list[dict[str, object]] = []

        def launch_persistent_context(self, **kwargs):
            self.calls.append(kwargs)
            return context

    chromium = Chromium()
    playwright = SimpleNamespace(chromium=chromium)

    with launch_chromium_context(
        playwright,
        descriptor,
        headless=False,
        silent=silent,
        window_mode=CHROMIUM_WINDOW_MODE_TASK_STAGE,
    ):
        pass

    assert len(chromium.calls) == 1
    assert chromium.calls[0]["headless"] is False
    clone_path = Path(chromium.calls[0]["user_data_dir"])
    assert clone_path != source_user_data_dir
    assert not clone_path.exists()
    assert (source_profile_dir / "Preferences").read_text(encoding="utf-8") == "{}"
    launch_args = chromium.calls[0]["args"]
    assert "--window-position=-32000,-32000" not in launch_args
    assert "--window-size=1280,900" not in launch_args
    assert "--start-minimized" not in launch_args
    assert "--no-first-run" in launch_args


@pytest.mark.parametrize(
    "close_error_message",
    (
        "BrowserContext.close: Connection closed while reading from the driver",
        "BrowserContext.close: Target page, context or browser has been closed",
        "BrowserContext.close: Driver was disconnected",
    ),
)
def test_managed_chromium_context_ignores_idempotent_close_disconnects(
    tmp_path: Path,
    close_error_message: str,
) -> None:
    source_user_data_dir = tmp_path / "Edge"
    source_profile_dir = source_user_data_dir / "Default"
    source_profile_dir.mkdir(parents=True)
    (source_profile_dir / "Preferences").write_text("{}", encoding="utf-8")
    descriptor = BrowserDescriptor(
        browser_id="edge",
        label="Edge",
        icon_filename="images/browser.edge.png",
        engine="chromium",
        user_data_dir=source_user_data_dir,
        profile_directory="Default",
        channel="msedge",
    )
    context = MagicMock()
    context.close.side_effect = Exception(close_error_message)
    launch = MagicMock(return_value=context)
    playwright = SimpleNamespace(
        chromium=SimpleNamespace(launch_persistent_context=launch)
    )

    managed_context = launch_chromium_context(playwright, descriptor, headless=False)
    temporary_profile_root = Path(str(launch.call_args.kwargs["user_data_dir"])).parent
    with managed_context as launched_context:
        assert launched_context is context

    context.close.assert_called_once_with()
    assert not temporary_profile_root.exists()


def test_managed_chromium_context_propagates_unexpected_close_errors(
    tmp_path: Path,
) -> None:
    source_user_data_dir = tmp_path / "Edge"
    source_profile_dir = source_user_data_dir / "Default"
    source_profile_dir.mkdir(parents=True)
    (source_profile_dir / "Preferences").write_text("{}", encoding="utf-8")
    descriptor = BrowserDescriptor(
        browser_id="edge",
        label="Edge",
        icon_filename="images/browser.edge.png",
        engine="chromium",
        user_data_dir=source_user_data_dir,
        profile_directory="Default",
        channel="msedge",
    )
    close_error = RuntimeError("BrowserContext.close: Failed to save browser state")
    context = MagicMock()
    context.close.side_effect = close_error
    launch = MagicMock(return_value=context)
    playwright = SimpleNamespace(
        chromium=SimpleNamespace(launch_persistent_context=launch)
    )

    managed_context = launch_chromium_context(playwright, descriptor, headless=False)
    temporary_profile_root = Path(str(launch.call_args.kwargs["user_data_dir"])).parent
    with pytest.raises(RuntimeError) as exc_info:
        with managed_context:
            pass

    assert exc_info.value is close_error
    context.close.assert_called_once_with()
    assert not temporary_profile_root.exists()


@pytest.mark.parametrize("failure_stage", ("success", "task", "launch", "close"))
def test_chromium_cleanup_failure_retains_profile_and_preserves_primary_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure_stage: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import app.core.browser_sessions as browser_sessions

    source = tmp_path / "Edge"
    source.mkdir()
    temp_root = tmp_path / "cachelikes-edge-owned"
    temp_root.mkdir()
    profile = SimpleNamespace(
        name=str(temp_root),
        cleanup=MagicMock(side_effect=PermissionError("Profile is still open")),
    )
    monkeypatch.setattr(browser_sessions, "_ACTIVE_CHROMIUM_PROFILE_ROOTS", {temp_root})
    monkeypatch.setattr(browser_sessions, "clone_browser_profile", lambda _descriptor: (temp_root, profile))
    monkeypatch.setattr(browser_sessions.tempfile, "gettempdir", lambda: str(tmp_path))
    descriptor = BrowserDescriptor(
        browser_id="edge", label="Edge", icon_filename="", engine="chromium",
        user_data_dir=source, profile_directory="Default", channel="msedge",
    )
    primary_error = ValueError(f"Original {failure_stage} failure")
    context = MagicMock()
    if failure_stage == "close":
        context.close.side_effect = primary_error
    elif failure_stage == "task":
        context.close.side_effect = RuntimeError("Secondary close failure")
    launch = MagicMock(return_value=context)
    if failure_stage == "launch":
        launch.side_effect = primary_error
    playwright = SimpleNamespace(chromium=SimpleNamespace(launch_persistent_context=launch))

    with pytest.raises((RuntimeError, ValueError)) as caught:
        with launch_chromium_context(playwright, descriptor, headless=False):
            if failure_stage == "task":
                raise primary_error

    if failure_stage == "success":
        assert "Could not remove" in str(caught.value)
        assert str(temp_root) in str(caught.value)
    else:
        assert caught.value is primary_error
        assert any(str(temp_root) in note for note in primary_error.__notes__)
    assert "Could not remove" in caplog.text
    assert temp_root in browser_sessions._ACTIVE_CHROMIUM_PROFILE_ROOTS
    assert context.close.call_count == (0 if failure_stage == "launch" else 1)
    old_time = time.time() - 2 * 24 * 60 * 60
    os.utime(temp_root, (old_time, old_time))
    assert _housekeep_stale_chromium_profiles(descriptor) == 0
    assert temp_root.exists()

    profile.cleanup.side_effect = None
    browser_sessions._cleanup_cloned_browser_profile(profile)
    assert temp_root not in browser_sessions._ACTIVE_CHROMIUM_PROFILE_ROOTS


def test_clone_copy_failure_is_not_replaced_by_cleanup_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.core.browser_sessions as browser_sessions

    source = tmp_path / "Edge"
    (source / "Default").mkdir(parents=True)
    temp_root = tmp_path / "cachelikes-edge-copy"
    temp_root.mkdir()
    profile = SimpleNamespace(
        name=str(temp_root), cleanup=MagicMock(side_effect=PermissionError("File in use")),
    )
    monkeypatch.setattr(browser_sessions, "_ACTIVE_CHROMIUM_PROFILE_ROOTS", set())
    monkeypatch.setattr(browser_sessions, "_housekeep_stale_chromium_profiles", lambda _descriptor: 0)
    monkeypatch.setattr(browser_sessions.tempfile, "TemporaryDirectory", lambda **_kwargs: profile)
    copy_error = OSError("Source profile changed during copy")
    monkeypatch.setattr(browser_sessions.shutil, "copytree", MagicMock(side_effect=copy_error))
    descriptor = BrowserDescriptor(
        browser_id="edge", label="Edge", icon_filename="", engine="chromium",
        user_data_dir=source, profile_directory="Default", channel="msedge",
    )
    with pytest.raises(OSError) as caught:
        clone_browser_profile(descriptor)
    assert caught.value is copy_error
    assert any(str(temp_root) in note for note in copy_error.__notes__)
    assert (source / "Default").is_dir()


def test_stale_chromium_profiles_are_removed_without_touching_other_temp_paths(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    descriptor = BrowserDescriptor(
        browser_id="edge",
        label="Edge",
        icon_filename="images/browser.edge.png",
        engine="chromium",
        user_data_dir=tmp_path / "Edge",
        profile_directory="Default",
        channel="msedge",
    )
    stale_profile = tmp_path / "cachelikes-edge-stale"
    fresh_profile = tmp_path / "cachelikes-edge-fresh"
    unrelated_path = tmp_path / "other-application-data"
    stale_profile.mkdir()
    fresh_profile.mkdir()
    unrelated_path.mkdir()
    stale_time = time.time() - 2 * 24 * 60 * 60
    os.utime(stale_profile, (stale_time, stale_time))
    monkeypatch.setattr("app.core.browser_sessions.tempfile.gettempdir", lambda: str(tmp_path))

    assert _housekeep_stale_chromium_profiles(descriptor) == 1
    assert not stale_profile.exists()
    assert fresh_profile.exists()
    assert unrelated_path.exists()


@pytest.mark.skipif(
    not sys.platform.startswith("darwin"),
    reason="Local State read-failure tolerance is a macOS-only behavior.",
)
def test_clone_browser_profile_continues_when_macos_blocks_local_state(tmp_path: Path) -> None:
    source_user_data_dir = tmp_path / "Edge"
    source_profile_dir = source_user_data_dir / "Default"
    source_profile_dir.mkdir(parents=True)
    (source_profile_dir / "Preferences").write_text("{}", encoding="utf-8")
    local_state = source_user_data_dir / "Local State"
    local_state.write_text("{}", encoding="utf-8")
    descriptor = BrowserDescriptor(
        browser_id="edge",
        label="Edge",
        icon_filename="images/browser.edge.png",
        engine="chromium",
        user_data_dir=source_user_data_dir,
        profile_directory="Default",
        channel="msedge",
    )

    original_read_bytes = Path.read_bytes

    def read_bytes_with_permission_error(path: Path) -> bytes:
        if path == local_state:
            raise PermissionError(1, "Operation not permitted", str(path))
        return original_read_bytes(path)

    with patch.object(Path, "read_bytes", read_bytes_with_permission_error):
        target_user_data_dir, temp_dir = clone_browser_profile(descriptor)

    try:
        assert (target_user_data_dir / "Default" / "Preferences").read_text(encoding="utf-8") == "{}"
        assert not (target_user_data_dir / "Local State").exists()
    finally:
        temp_dir.cleanup()


def test_clone_browser_profile_reports_macos_profile_permission_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source_user_data_dir = tmp_path / "Edge"
    source_profile_dir = source_user_data_dir / "Default"
    source_profile_dir.mkdir(parents=True)
    descriptor = BrowserDescriptor(
        browser_id="edge",
        label="Edge",
        icon_filename="images/browser.edge.png",
        engine="chromium",
        user_data_dir=source_user_data_dir,
        profile_directory="Default",
        channel="msedge",
    )

    monkeypatch.setattr("app.core.browser_sessions.is_macos_host", lambda: True)
    with patch("shutil.copytree", side_effect=PermissionError(1, "Operation not permitted", source_profile_dir)):
        with pytest.raises(RuntimeError, match=r"Full Disk Access.*Python 3\.14 or newer"):
            clone_browser_profile(descriptor)


def test_clone_browser_profile_reports_windows_profile_permission_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source_user_data_dir = tmp_path / "Edge"
    source_profile_dir = source_user_data_dir / "Default"
    source_profile_dir.mkdir(parents=True)
    descriptor = BrowserDescriptor(
        browser_id="edge",
        label="Edge",
        icon_filename="images/browser.edge.png",
        engine="chromium",
        user_data_dir=source_user_data_dir,
        profile_directory="Default",
        channel="msedge",
    )

    monkeypatch.setattr("app.core.browser_sessions.is_macos_host", lambda: False)
    monkeypatch.setattr("app.core.browser_sessions.is_windows_host", lambda: True)
    with patch(
        "app.core.browser_sessions.shutil.copytree",
        side_effect=PermissionError(1, "Access is denied", str(source_profile_dir)),
    ):
        with pytest.raises(RuntimeError, match="Close any running Edge or Chrome windows"):
            clone_browser_profile(descriptor)


def test_clone_browser_profile_reports_windows_running_browser_shutil_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A running-browser Cookie lock surfaces as a clear message, not a shutil.Error stack.

    ``shutil.copytree`` aggregates per-file failures into a ``shutil.Error`` (an
    ``OSError`` subclass that is not a ``PermissionError``), so the Windows branch
    that guards the friendlier message must recognize that shape explicitly.
    """
    import shutil

    source_user_data_dir = tmp_path / "Edge"
    source_profile_dir = source_user_data_dir / "Default"
    source_profile_dir.mkdir(parents=True)
    locked_cookies = source_profile_dir / "Network" / "Cookies"
    locked_cookies.parent.mkdir(parents=True, exist_ok=True)
    locked_cookies.write_bytes(b"")
    descriptor = BrowserDescriptor(
        browser_id="edge",
        label="Edge",
        icon_filename="images/browser.edge.png",
        engine="chromium",
        user_data_dir=source_user_data_dir,
        profile_directory="Default",
        channel="msedge",
    )

    copy_error = shutil.Error([
        (
            str(locked_cookies),
            str(tmp_path / "clone" / "Cookies"),
            "[WinError 32] The process cannot access the file because it is being used by another process",
        ),
    ])

    monkeypatch.setattr("app.core.browser_sessions.is_macos_host", lambda: False)
    monkeypatch.setattr("app.core.browser_sessions.is_windows_host", lambda: True)
    with patch("app.core.browser_sessions.shutil.copytree", side_effect=copy_error):
        with pytest.raises(RuntimeError, match="keeps its sign-in cookies locked"):
            clone_browser_profile(descriptor)


def test_clone_browser_profile_maps_macos_cookie_lock_to_debug_browser(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A locked Cookies file on macOS falls back to the project debug browser."""
    import shutil

    source_user_data_dir = tmp_path / "Edge"
    source_profile_dir = source_user_data_dir / "Default"
    source_profile_dir.mkdir(parents=True)
    locked_cookies = source_profile_dir / "Network" / "Cookies"
    locked_cookies.parent.mkdir(parents=True, exist_ok=True)
    locked_cookies.write_bytes(b"")
    descriptor = BrowserDescriptor(
        browser_id="edge",
        label="Edge",
        icon_filename="images/browser.edge.png",
        engine="chromium",
        user_data_dir=source_user_data_dir,
        profile_directory="Default",
        channel="msedge",
    )
    copy_error = shutil.Error([
        (
            str(locked_cookies),
            str(tmp_path / "clone" / "Cookies"),
            "[Errno 13] Permission denied",
        ),
    ])

    monkeypatch.setattr("app.core.browser_sessions.is_macos_host", lambda: True)
    monkeypatch.setattr("app.core.browser_sessions.is_windows_host", lambda: False)
    with patch("app.core.browser_sessions.shutil.copytree", side_effect=copy_error):
        with pytest.raises(RuntimeError, match="project debug browser will be used instead"):
            clone_browser_profile(descriptor)


def test_clone_browser_profile_reraises_non_lock_shutil_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A shutil.Error that is not a running-browser Cookie lock still surfaces directly."""
    import shutil

    source_user_data_dir = tmp_path / "Edge"
    source_profile_dir = source_user_data_dir / "Default"
    source_profile_dir.mkdir(parents=True)
    descriptor = BrowserDescriptor(
        browser_id="edge",
        label="Edge",
        icon_filename="images/browser.edge.png",
        engine="chromium",
        user_data_dir=source_user_data_dir,
        profile_directory="Default",
        channel="msedge",
    )

    copy_error = shutil.Error([
        (
            str(source_profile_dir / "Preferences"),
            str(tmp_path / "clone" / "Preferences"),
            "[Errno 5] Input/output error",
        ),
    ])

    monkeypatch.setattr("app.core.browser_sessions.is_macos_host", lambda: False)
    monkeypatch.setattr("app.core.browser_sessions.is_windows_host", lambda: True)
    with patch("app.core.browser_sessions.shutil.copytree", side_effect=copy_error):
        with pytest.raises(shutil.Error):
            clone_browser_profile(descriptor)


def test_launch_chromium_context_falls_back_to_cdp_attach_when_cookies_locked(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A running-browser Cookie lock triggers the project debug browser over CDP."""
    import shutil

    import app.core.browser_sessions as browser_sessions
    from app.core.agent_debug_browser import DebugBrowserHandle

    monkeypatch.setattr(
        browser_sessions,
        "debug_browser_http_verification_status",
        lambda *_args: None,
    )
    source_user_data_dir = tmp_path / "Edge"
    source_profile_dir = source_user_data_dir / "Default"
    source_profile_dir.mkdir(parents=True)
    locked_cookies = source_profile_dir / "Network" / "Cookies"
    locked_cookies.parent.mkdir(parents=True, exist_ok=True)
    locked_cookies.write_bytes(b"")
    descriptor = BrowserDescriptor(
        browser_id="edge",
        label="Edge",
        icon_filename="images/browser.edge.png",
        engine="chromium",
        user_data_dir=source_user_data_dir,
        profile_directory="Default",
        channel="msedge",
    )

    clone_error = shutil.Error([
        (
            str(locked_cookies),
            str(tmp_path / "clone" / "Cookies"),
            "[WinError 32] The process cannot access the file because it is being used by another process",
        ),
    ])
    clone_runtime_error = RuntimeError("Edge keeps its sign-in cookies locked.")
    clone_runtime_error.__cause__ = clone_error

    monkeypatch.setattr("app.core.browser_sessions.is_macos_host", lambda: False)
    monkeypatch.setattr("app.core.browser_sessions.is_windows_host", lambda: True)
    monkeypatch.setattr(
        browser_sessions,
        "clone_browser_profile",
        MagicMock(side_effect=clone_runtime_error),
    )

    attached_page = SimpleNamespace(url="https://chatgpt.com/")
    attached_context = SimpleNamespace(pages=[attached_page], new_page=MagicMock())
    browser_close = MagicMock()
    attached_browser = SimpleNamespace(
        contexts=[attached_context],
        new_context=MagicMock(),
        close=browser_close,
    )

    connect_calls: list[tuple[str, bool]] = []

    class Chromium:
        def connect_over_cdp(self, endpoint: str, *, no_defaults: bool) -> object:
            connect_calls.append((endpoint, no_defaults))
            return attached_browser

    playwright = SimpleNamespace(chromium=Chromium())

    ensure_calls: list[str] = []

    def fake_ensure_debug_browser(browser_id: str) -> DebugBrowserHandle:
        ensure_calls.append(browser_id)
        return DebugBrowserHandle(
            browser_id=browser_id,
            cdp_endpoint="http://127.0.0.1:9999",
            user_data_dir=tmp_path / "debug-profile",
        )

    monkeypatch.setattr(
        "app.core.agent_debug_browser.ensure_debug_browser",
        fake_ensure_debug_browser,
    )

    with launch_chromium_context(
        playwright,
        descriptor,
        headless=False,
        clone_profile_first=True,
        allow_cdp_attach=True,
    ) as context:
        assert ensure_calls == ["edge"]
        assert connect_calls == [("http://127.0.0.1:9999", True)]
        assert context.pages == [attached_page]

    browser_close.assert_called_once()


def test_cdp_attach_lock_covers_the_complete_caller_context(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Concurrent Windows callers never drive one debug browser context together."""
    import app.core.browser_sessions as browser_sessions
    from app.core.agent_debug_browser import DebugBrowserHandle

    monkeypatch.setattr(
        browser_sessions,
        "debug_browser_http_verification_status",
        lambda *_args: None,
    )
    descriptor = BrowserDescriptor(
        browser_id="edge",
        label="Edge",
        icon_filename="images/browser.edge.png",
        engine="chromium",
        user_data_dir=tmp_path / "missing-profile",
        profile_directory="Default",
        channel="msedge",
    )
    monkeypatch.setattr("app.core.browser_sessions.is_windows_host", lambda: True)
    monkeypatch.setattr("app.core.browser_sessions.is_macos_host", lambda: False)
    monkeypatch.setattr("app.core.agent_debug_browser.is_windows_host", lambda: True)
    monkeypatch.setattr("app.core.agent_debug_browser.is_macos_host", lambda: False)
    monkeypatch.setattr(
        "app.core.agent_debug_browser.debug_browser_profile_initialized",
        lambda browser_id: browser_id == "edge",
    )
    monkeypatch.setattr(
        "app.core.agent_debug_browser.ensure_debug_browser",
        lambda browser_id: DebugBrowserHandle(
            browser_id=browser_id,
            cdp_endpoint="http://127.0.0.1:42421",
            user_data_dir=tmp_path / "debug-profile",
        ),
    )
    monkeypatch.setattr(browser_sessions, "clone_browser_profile", MagicMock())

    class Chromium:
        def connect_over_cdp(self, _endpoint: str, *, no_defaults: bool) -> object:
            assert no_defaults is True
            context = SimpleNamespace(pages=[], new_page=MagicMock())
            return SimpleNamespace(
                contexts=[context],
                new_context=MagicMock(),
                close=MagicMock(),
            )

    playwright = SimpleNamespace(chromium=Chromium())
    caller_count = 0
    overlaps: list[bool] = []
    failures: list[BaseException] = []
    count_lock = threading.Lock()
    start_barrier = threading.Barrier(3)

    def attach_once() -> None:
        nonlocal caller_count
        try:
            start_barrier.wait(timeout=5)
            with launch_chromium_context(
                playwright,
                descriptor,
                headless=False,
                clone_profile_first=True,
                prefer_initialized_debug_profile=True,
            ):
                with count_lock:
                    caller_count += 1
                    overlaps.append(caller_count > 1)
                time.sleep(0.05)
                with count_lock:
                    caller_count -= 1
        except BaseException as exc:
            failures.append(exc)

    threads = [threading.Thread(target=attach_once) for _ in range(3)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)

    assert not failures
    assert all(not thread.is_alive() for thread in threads)
    assert overlaps == [False, False, False]


def test_cdp_attach_failure_releases_the_debug_browser_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed CDP connection does not leave the browser permanently busy."""
    import app.core.browser_sessions as browser_sessions
    from app.core.agent_debug_browser import DebugBrowserHandle

    monkeypatch.setattr(
        browser_sessions,
        "debug_browser_http_verification_status",
        lambda *_args: None,
    )
    descriptor = BrowserDescriptor(
        browser_id="edge",
        label="Edge",
        icon_filename="images/browser.edge.png",
        engine="chromium",
        user_data_dir=tmp_path / "missing-profile",
        profile_directory="Default",
        channel="msedge",
    )
    monkeypatch.setattr("app.core.browser_sessions.is_windows_host", lambda: True)
    monkeypatch.setattr("app.core.browser_sessions.is_macos_host", lambda: False)
    monkeypatch.setattr("app.core.agent_debug_browser.is_windows_host", lambda: True)
    monkeypatch.setattr("app.core.agent_debug_browser.is_macos_host", lambda: False)
    monkeypatch.setattr(
        "app.core.agent_debug_browser.debug_browser_profile_initialized",
        lambda browser_id: browser_id == "edge",
    )
    monkeypatch.setattr(
        "app.core.agent_debug_browser.ensure_debug_browser",
        lambda browser_id: DebugBrowserHandle(
            browser_id=browser_id,
            cdp_endpoint="http://127.0.0.1:42421",
            user_data_dir=tmp_path / "debug-profile",
        ),
    )
    attached_context = SimpleNamespace(pages=[], new_page=MagicMock())
    attached_browser = SimpleNamespace(
        contexts=[attached_context],
        new_context=MagicMock(),
        close=MagicMock(),
    )
    connect = MagicMock(
        side_effect=[RuntimeError("CDP unavailable"), attached_browser]
    )
    playwright = SimpleNamespace(
        chromium=SimpleNamespace(connect_over_cdp=connect)
    )

    with pytest.raises(RuntimeError, match="CDP unavailable"):
        launch_chromium_context(
            playwright,
            descriptor,
            headless=False,
            clone_profile_first=True,
            prefer_initialized_debug_profile=True,
        )

    with launch_chromium_context(
        playwright,
        descriptor,
        headless=False,
        clone_profile_first=True,
        prefer_initialized_debug_profile=True,
    ) as context:
        assert context.pages == []

    assert connect.call_count == 2


def test_macos_jury_project_profile_fails_closed_before_daily_profile_access(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.core.agent_debug_browser as agent_debug_browser
    import app.core.browser_sessions as browser_sessions

    descriptor = BrowserDescriptor(
        browser_id="edge",
        label="Edge",
        icon_filename="images/browser.edge.png",
        engine="chromium",
        user_data_dir=tmp_path / "daily-edge-must-not-be-read",
        profile_directory="Default",
        channel="msedge",
    )
    monkeypatch.setattr(browser_sessions, "is_macos_host", lambda: True)
    monkeypatch.setattr(
        agent_debug_browser,
        "debug_browser_profile_initialized",
        lambda browser_id, *, profile_root: False,
    )
    monkeypatch.setattr(
        browser_sessions,
        "clone_browser_profile",
        MagicMock(side_effect=AssertionError("The daily profile must not be cloned")),
    )
    monkeypatch.setattr(
        agent_debug_browser,
        "ensure_debug_browser",
        MagicMock(side_effect=AssertionError("An uninitialized profile must not attach")),
    )
    playwright = SimpleNamespace(
        chromium=SimpleNamespace(connect_over_cdp=MagicMock())
    )

    with pytest.raises(RuntimeError, match="project-owned Edge Jury profile is not initialized"):
        launch_chromium_context(
            playwright,
            descriptor,
            headless=False,
            clone_profile_first=False,
            allow_cdp_attach=True,
            use_project_debug_profile=True,
            project_profile_root=tmp_path / "project-profile",
        )

    browser_sessions.clone_browser_profile.assert_not_called()
    agent_debug_browser.ensure_debug_browser.assert_not_called()


def test_macos_jury_project_profile_reuses_process_with_isolated_page_leases(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.core.agent_debug_browser as agent_debug_browser
    import app.core.browser_sessions as browser_sessions
    from app.core.agent_debug_browser import DebugBrowserHandle

    monkeypatch.setattr(
        browser_sessions,
        "debug_browser_http_verification_status",
        lambda *_args: None,
    )
    descriptor = BrowserDescriptor(
        browser_id="edge",
        label="Edge",
        icon_filename="images/browser.edge.png",
        engine="chromium",
        user_data_dir=tmp_path / "daily-edge-must-not-be-read",
        profile_directory="Default",
        channel="msedge",
    )
    profile_root = tmp_path / "project-profile"
    monkeypatch.setattr(browser_sessions, "is_macos_host", lambda: True)
    monkeypatch.setattr(
        agent_debug_browser,
        "debug_browser_profile_initialized",
        lambda browser_id, *, profile_root: True,
    )
    ensure = MagicMock(
        return_value=DebugBrowserHandle(
            browser_id="edge",
            cdp_endpoint="http://127.0.0.1:42421",
            user_data_dir=profile_root / "edge",
        )
    )
    monkeypatch.setattr(agent_debug_browser, "ensure_debug_browser", ensure)
    clone = MagicMock(side_effect=AssertionError("The daily profile must not be cloned"))
    monkeypatch.setattr(browser_sessions, "clone_browser_profile", clone)

    class Page:
        def __init__(self, name: str) -> None:
            self.name = name
            self.closed = False

        def close(self) -> None:
            self.closed = True

        def is_closed(self) -> bool:
            return self.closed

    pages: list[Page] = []

    class Context:
        def __init__(self) -> None:
            self.pages = []

        def new_page(self) -> Page:
            page = Page(f"juror-{len(pages) + 1}")
            pages.append(page)
            self.pages.append(page)
            return page

    shared_context = Context()
    browsers = []

    def connect(endpoint: str, *, no_defaults: bool) -> object:
        assert endpoint == "http://127.0.0.1:42421"
        assert no_defaults is True
        browser = SimpleNamespace(
            contexts=[shared_context],
            close=MagicMock(),
        )
        browsers.append(browser)
        return browser

    playwright = SimpleNamespace(
        chromium=SimpleNamespace(connect_over_cdp=connect)
    )

    first = launch_chromium_context(
        playwright,
        descriptor,
        headless=False,
        clone_profile_first=False,
        allow_cdp_attach=True,
        use_project_debug_profile=True,
        project_profile_root=profile_root,
    )
    second = launch_chromium_context(
        playwright,
        descriptor,
        headless=False,
        clone_profile_first=False,
        allow_cdp_attach=True,
        use_project_debug_profile=True,
        project_profile_root=profile_root,
    )

    with first as first_context:
        first_page = first_context.new_page()
        assert browser_sessions._shared_project_attachment_count("edge") == 2
        with second as second_context:
            second_page = second_context.new_page()
            assert first_page is not second_page
            assert not first_page.closed
            assert not second_page.closed
        assert second_page.closed
        assert not first_page.closed
        assert browser_sessions._shared_project_attachment_count("edge") == 1
    assert first_page.closed
    assert browser_sessions._shared_project_attachment_count("edge") == 0
    assert ensure.call_count == 2
    assert all(
        call.kwargs == {"profile_root": profile_root}
        for call in ensure.call_args_list
    )
    assert len(browsers) == 2
    assert all(browser.close.call_count == 1 for browser in browsers)
    clone.assert_not_called()


def test_cache_launch_does_not_adopt_initialized_debug_browser(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Normal Cache launches never adopt the persistent Agent profile."""
    import app.core.agent_debug_browser as agent_debug_browser

    descriptor = BrowserDescriptor(
        browser_id="edge",
        label="Edge",
        icon_filename="images/browser.edge.png",
        engine="chromium",
        user_data_dir=tmp_path / "missing-daily-profile",
        profile_directory="Default",
        channel="msedge",
    )
    initialized = MagicMock(return_value=True)
    ensure = MagicMock(
        side_effect=AssertionError("The persistent Agent profile must not be attached")
    )
    monkeypatch.setattr("app.core.browser_sessions.is_windows_host", lambda: True)
    monkeypatch.setattr("app.core.agent_debug_browser.is_windows_host", lambda: True)
    monkeypatch.setattr("app.core.agent_debug_browser.is_macos_host", lambda: False)
    monkeypatch.setattr(
        agent_debug_browser,
        "debug_browser_profile_initialized",
        initialized,
    )
    monkeypatch.setattr(agent_debug_browser, "ensure_debug_browser", ensure)
    playwright = SimpleNamespace(
        chromium=SimpleNamespace(connect_over_cdp=MagicMock())
    )

    with pytest.raises(RuntimeError, match="user data directory was not found"):
        launch_chromium_context(
            playwright,
            descriptor,
            headless=False,
            clone_profile_first=True,
            prefer_initialized_debug_profile=False,
        )

    initialized.assert_not_called()
    ensure.assert_not_called()


def test_macos_chrome_does_not_adopt_initialized_debug_browser(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """macOS Chrome Agent launches stay clone-first."""
    import app.core.agent_debug_browser as agent_debug_browser

    descriptor = BrowserDescriptor(
        browser_id="chrome",
        label="Chrome",
        icon_filename="images/browser.chrome.png",
        engine="chromium",
        user_data_dir=tmp_path / "missing-daily-profile",
        profile_directory="Default",
        channel="chrome",
    )
    initialized = MagicMock(return_value=True)
    ensure = MagicMock(
        side_effect=AssertionError("The persistent Agent profile must not be attached")
    )
    monkeypatch.setattr("app.core.browser_sessions.is_windows_host", lambda: False)
    monkeypatch.setattr("app.core.browser_sessions.is_macos_host", lambda: True)
    monkeypatch.setattr("app.core.agent_debug_browser.is_windows_host", lambda: False)
    monkeypatch.setattr("app.core.agent_debug_browser.is_macos_host", lambda: True)
    monkeypatch.setattr(
        agent_debug_browser,
        "debug_browser_profile_initialized",
        initialized,
    )
    monkeypatch.setattr(agent_debug_browser, "ensure_debug_browser", ensure)
    playwright = SimpleNamespace(
        chromium=SimpleNamespace(connect_over_cdp=MagicMock())
    )

    with pytest.raises(RuntimeError, match="user data directory was not found"):
        launch_chromium_context(
            playwright,
            descriptor,
            headless=False,
            clone_profile_first=True,
            prefer_initialized_debug_profile=True,
        )

    initialized.assert_not_called()
    ensure.assert_not_called()


def test_launch_chromium_context_restarts_initialized_debug_browser_before_clone(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A login handoff's initialized profile remains authoritative after its window closes."""
    import app.core.browser_sessions as browser_sessions
    from app.core.agent_debug_browser import DebugBrowserHandle

    monkeypatch.setattr(
        browser_sessions,
        "debug_browser_http_verification_status",
        lambda *_args: None,
    )
    descriptor = BrowserDescriptor(
        browser_id="edge",
        label="Edge",
        icon_filename="images/browser.edge.png",
        engine="chromium",
        user_data_dir=tmp_path / "missing-daily-profile",
        profile_directory="Default",
        channel="msedge",
    )
    attached_page = SimpleNamespace(url="https://chatgpt.com/")
    attached_context = SimpleNamespace(pages=[attached_page], new_page=MagicMock())
    browser_close = MagicMock()
    attached_browser = SimpleNamespace(
        contexts=[attached_context],
        new_context=MagicMock(),
        close=browser_close,
    )
    connect = MagicMock(return_value=attached_browser)
    playwright = SimpleNamespace(chromium=SimpleNamespace(connect_over_cdp=connect))

    monkeypatch.setattr("app.core.browser_sessions.is_windows_host", lambda: True)
    monkeypatch.setattr("app.core.browser_sessions.is_macos_host", lambda: False)
    monkeypatch.setattr("app.core.agent_debug_browser.is_windows_host", lambda: True)
    monkeypatch.setattr("app.core.agent_debug_browser.is_macos_host", lambda: False)
    monkeypatch.setattr(
        "app.core.agent_debug_browser.debug_browser_profile_initialized",
        lambda browser_id: browser_id == "edge",
    )
    ensure = MagicMock(
        return_value=DebugBrowserHandle(
            browser_id="edge",
            cdp_endpoint="http://127.0.0.1:42421",
            user_data_dir=tmp_path / "debug-profile",
        )
    )
    monkeypatch.setattr("app.core.agent_debug_browser.ensure_debug_browser", ensure)
    clone = MagicMock(side_effect=AssertionError("A running debug profile must be reused"))
    monkeypatch.setattr(browser_sessions, "clone_browser_profile", clone)

    with launch_chromium_context(
        playwright,
        descriptor,
        headless=False,
        clone_profile_first=True,
        prefer_initialized_debug_profile=True,
    ) as context:
        assert context.pages == [attached_page]

    clone.assert_not_called()
    ensure.assert_called_once_with("edge")
    connect.assert_called_once_with("http://127.0.0.1:42421", no_defaults=True)
    browser_close.assert_called_once_with()


def test_macos_edge_agent_attaches_project_debug_edge_without_cloning(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """macOS Edge Agent uses the project debug profile like Windows, even on first use.

    A daily-profile clone launched as native Edge is challenged by Cloudflare
    before CDP attaches; the signed-in project profile clears it.
    """
    import app.core.browser_sessions as browser_sessions

    source = tmp_path / "daily-edge"
    source.mkdir()
    (source / "Default").mkdir()
    descriptor = BrowserDescriptor(
        browser_id="edge",
        label="Edge",
        icon_filename="images/browser.edge.png",
        engine="chromium",
        user_data_dir=source,
        profile_directory="Default",
        channel="msedge",
    )
    persistent = MagicMock(side_effect=AssertionError("Agent must not Playwright-launch Edge"))
    playwright = SimpleNamespace(
        chromium=SimpleNamespace(launch_persistent_context=persistent)
    )
    monkeypatch.setattr("app.core.browser_sessions.is_windows_host", lambda: False)
    monkeypatch.setattr("app.core.browser_sessions.is_macos_host", lambda: True)
    monkeypatch.setattr("app.core.agent_debug_browser.is_windows_host", lambda: False)
    monkeypatch.setattr("app.core.agent_debug_browser.is_macos_host", lambda: True)
    monkeypatch.setattr(
        "app.core.agent_debug_browser.debug_browser_profile_initialized",
        lambda browser_id: False,
    )
    monkeypatch.setattr(
        browser_sessions,
        "clone_browser_profile",
        lambda _descriptor: (_ for _ in ()).throw(
            AssertionError("macOS Edge Agent must not clone the daily profile")
        ),
    )
    ensure_calls: list[str] = []

    def fake_ensure(browser_id, **_kwargs):
        ensure_calls.append(browser_id)
        raise RuntimeError("debug edge reached")

    monkeypatch.setattr("app.core.agent_debug_browser.ensure_debug_browser", fake_ensure)
    monkeypatch.setattr(
        "app.core.agent_debug_browser._acquire_debug_browser_lock",
        lambda _browser_id: SimpleNamespace(release=lambda: None),
    )

    with pytest.raises(RuntimeError, match="debug edge reached"):
        launch_chromium_context(
            playwright,
            descriptor,
            headless=False,
            clone_profile_first=True,
            window_mode=CHROMIUM_WINDOW_MODE_TASK_STAGE,
            prefer_initialized_debug_profile=True,
        )

    assert ensure_calls == ["edge"]
    persistent.assert_not_called()


def test_macos_edge_app_bundle_launch_opens_a_new_instance(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.core.agent_debug_browser as adb

    bundle = tmp_path / "Microsoft Edge.app"
    executable = bundle / "Contents" / "MacOS" / "Microsoft Edge"
    executable.parent.mkdir(parents=True)
    executable.write_bytes(b"")
    profile_root = tmp_path / "project-profile"
    monkeypatch.setattr(adb, "is_windows_host", lambda: False)
    monkeypatch.setattr(adb, "is_macos_host", lambda: True)
    captured: dict[str, object] = {}

    def popen(command, **kwargs):
        captured["command"] = command
        captured["kwargs"] = kwargs
        return SimpleNamespace()

    monkeypatch.setattr(adb.subprocess, "Popen", popen)
    adb._launch_debug_browser("edge", str(executable), 0, profile_root)

    command = captured["command"]
    assert command[:5] == ["/usr/bin/open", "-n", "-a", str(bundle), "--args"]
    assert f"--user-data-dir={profile_root / 'edge'}" in command
    assert "--remote-debugging-port=0" in command
    assert "--remote-allow-origins=*" in command
    assert "--disable-background-timer-throttling" in command
    assert "--disable-backgrounding-occluded-windows" in command
    assert "--disable-renderer-backgrounding" in command
    assert "--disable-extensions" not in command


def test_http_target_cloudflare_authorize_page_is_human_verification() -> None:
    assert http_target_shows_security_verification(
        {
            "id": "auth-1",
            "type": "page",
            "title": "Just a moment...",
            "url": "https://auth.openai.com/api/accounts/authorize?prompt=login",
        }
    )
    assert not http_target_shows_security_verification(
        {
            "id": "worker-1",
            "type": "worker",
            "title": "Just a moment...",
            "url": "https://auth.openai.com/api/accounts/authorize?prompt=login",
        }
    )


def test_debug_attach_skips_playwright_when_http_list_shows_cloudflare(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.core.browser_sessions as browser_sessions
    from app.core.agent_debug_browser import DebugBrowserHandle

    descriptor = BrowserDescriptor(
        browser_id="edge",
        label="Edge",
        icon_filename="images/browser.edge.png",
        engine="chromium",
        user_data_dir=tmp_path / "daily-edge",
        profile_directory="Default",
        channel="msedge",
    )
    monkeypatch.setattr("app.core.browser_sessions.is_windows_host", lambda: True)
    monkeypatch.setattr("app.core.browser_sessions.is_macos_host", lambda: False)
    monkeypatch.setattr("app.core.agent_debug_browser.is_windows_host", lambda: True)
    monkeypatch.setattr("app.core.agent_debug_browser.is_macos_host", lambda: False)
    monkeypatch.setattr(
        "app.core.agent_debug_browser.debug_browser_supported",
        lambda browser_id: browser_id == "edge",
    )
    monkeypatch.setattr(
        "app.core.agent_debug_browser.debug_browser_profile_initialized",
        lambda browser_id: True,
    )
    monkeypatch.setattr(
        "app.core.agent_debug_browser.ensure_debug_browser",
        lambda browser_id: DebugBrowserHandle(
            browser_id=browser_id,
            cdp_endpoint="http://127.0.0.1:51228",
            user_data_dir=tmp_path / "debug-profile",
        ),
    )
    monkeypatch.setattr(
        "app.core.agent_debug_browser.list_debug_browser_page_targets",
        lambda *_args, **_kwargs: [
            {
                "id": "auth-1",
                "type": "page",
                "title": "Just a moment...",
                "url": "https://auth.openai.com/api/accounts/authorize?prompt=login",
            }
        ],
    )
    connect = MagicMock(side_effect=AssertionError("Playwright must not attach"))
    playwright = SimpleNamespace(chromium=SimpleNamespace(connect_over_cdp=connect))

    with pytest.raises(DebugBrowserHumanVerificationError) as exc:
        launch_chromium_context(
            playwright,
            descriptor,
            headless=False,
            clone_profile_first=True,
            prefer_initialized_debug_profile=True,
        )

    assert exc.value.payload["human_verification"] is True
    connect.assert_not_called()
    del browser_sessions


def test_auth_openai_url_is_human_verification_without_dom_access() -> None:
    page = SimpleNamespace(
        url="https://auth.openai.com/api/accounts/authorize?client_id=app_X&prompt=login",
        title=lambda: (_ for _ in ()).throw(AssertionError("Do not read the authorize DOM")),
        content=lambda: (_ for _ in ()).throw(AssertionError("Do not read the authorize DOM")),
        locator=lambda selector: (_ for _ in ()).throw(
            AssertionError("Do not read the authorize DOM")
        ),
    )

    assert page_url_indicates_human_verification(page) is True
    assert page_shows_security_verification(page) is True


def test_chatgpt_probe_reports_human_verification_without_retrying(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.core.browser_sessions as browser_sessions

    descriptor = BrowserDescriptor(
        browser_id="edge",
        label="Edge",
        icon_filename="images/browser.edge.png",
        engine="chromium",
        user_data_dir=tmp_path / "edge-profile",
        profile_directory="Default",
        channel="msedge",
    )
    page = SimpleNamespace(
        title=lambda: "Just a moment...",
        content=lambda: "<html>performance and security by cloudflare</html>",
        locator=lambda selector: SimpleNamespace(
            inner_text=lambda timeout=1_000: "Checking your browser before accessing"
        ),
        evaluate=lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("A Cloudflare page must not be fetched or clicked")
        ),
        goto=lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("A Cloudflare page must not be navigated")
        ),
    )
    context = SimpleNamespace(pages=[page], new_page=MagicMock())
    navigated: list[str] = []
    monkeypatch.setattr(
        browser_sessions,
        "launch_chromium_context",
        lambda *_args, **_kwargs: contextlib.nullcontext(context),
    )
    monkeypatch.setattr(browser_sessions, "_serialized_sync_playwright", contextlib.nullcontext)
    monkeypatch.setattr(
        browser_sessions,
        "goto_with_retry",
        lambda *_args, **_kwargs: navigated.append("chatgpt.com"),
    )

    result = browser_sessions._probe_chatgpt_session(descriptor, CrawlConfig())

    assert result["human_verification"] is True
    assert result["logged_in"] is False
    assert result["account_name"] == "Human verification required"
    assert "Complete that check in the open browser window now" in result["message"]
    assert navigated == []


def test_chatgpt_probe_does_not_navigate_an_openai_authorize_popup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.core.browser_sessions as browser_sessions

    descriptor = BrowserDescriptor(
        browser_id="edge",
        label="Edge",
        icon_filename="images/browser.edge.png",
        engine="chromium",
        user_data_dir=tmp_path / "edge-profile",
        profile_directory="Default",
        channel="msedge",
    )

    def fail(message: str):
        raise AssertionError(message)

    home = SimpleNamespace(
        url="https://chatgpt.com/",
        title=lambda: "ChatGPT",
        content=lambda: "<html>ChatGPT</html>",
        locator=lambda selector: SimpleNamespace(
            inner_text=lambda timeout=1_000: "ChatGPT"
        ),
        evaluate=lambda *_args, **_kwargs: fail("The authorize popup must not trigger a fetch"),
        goto=lambda *_args, **_kwargs: fail("chatgpt.com must not be reopened"),
    )
    auth = SimpleNamespace(
        url=(
            "https://auth.openai.com/api/accounts/authorize"
            "?client_id=app_X8zY6vW2pQ9tR3dE7nK1jL5gH&prompt=login"
        ),
        title=lambda: fail("The authorize popup must not be read"),
        content=lambda: fail("The authorize popup must not be read"),
        locator=lambda selector: fail("The authorize popup must not be read"),
        evaluate=lambda *_args, **_kwargs: fail("The authorize popup must not be evaluated"),
        goto=lambda *_args, **_kwargs: fail("The authorize popup must not be navigated"),
    )
    context = SimpleNamespace(pages=[home, auth], new_page=lambda: fail("No new page"))
    navigated: list[str] = []
    monkeypatch.setattr(
        browser_sessions,
        "launch_chromium_context",
        lambda *_args, **_kwargs: contextlib.nullcontext(context),
    )
    monkeypatch.setattr(browser_sessions, "_serialized_sync_playwright", contextlib.nullcontext)
    monkeypatch.setattr(
        browser_sessions,
        "goto_with_retry",
        lambda *_args, **_kwargs: navigated.append("chatgpt.com"),
    )

    result = browser_sessions._probe_chatgpt_session(descriptor, CrawlConfig())

    assert result["human_verification"] is True
    assert "Complete that check in the open browser window now" in result["message"]
    assert navigated == []


def test_launch_chromium_context_reraises_non_lock_clone_error_without_cdp(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A non-lock clone failure does not trigger the CDP attach fallback."""
    import app.core.browser_sessions as browser_sessions

    source_user_data_dir = tmp_path / "Edge"
    source_profile_dir = source_user_data_dir / "Default"
    source_profile_dir.mkdir(parents=True)
    descriptor = BrowserDescriptor(
        browser_id="edge",
        label="Edge",
        icon_filename="images/browser.edge.png",
        engine="chromium",
        user_data_dir=source_user_data_dir,
        profile_directory="Default",
        channel="msedge",
    )

    unrelated_error = RuntimeError("profile directory was not found")
    monkeypatch.setattr("app.core.browser_sessions.is_macos_host", lambda: False)
    monkeypatch.setattr("app.core.browser_sessions.is_windows_host", lambda: True)
    monkeypatch.setattr(
        browser_sessions,
        "clone_browser_profile",
        MagicMock(side_effect=unrelated_error),
    )
    monkeypatch.setattr(
        "app.core.agent_debug_browser.ensure_debug_browser",
        MagicMock(side_effect=AssertionError("CDP attach must not run for a non-lock failure")),
    )

    playwright = SimpleNamespace(chromium=SimpleNamespace(connect_over_cdp=MagicMock()))
    with pytest.raises(RuntimeError, match="profile directory was not found"):
        launch_chromium_context(
            playwright,
            descriptor,
            headless=False,
            clone_profile_first=True,
            allow_cdp_attach=True,
        )


def test_launch_chromium_context_skips_cdp_attach_when_disabled(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A locked daily profile fails clearly without switching to project CDP."""
    import shutil

    import app.core.browser_sessions as browser_sessions

    source_user_data_dir = tmp_path / "Edge"
    source_profile_dir = source_user_data_dir / "Default"
    source_profile_dir.mkdir(parents=True)
    locked_cookies = source_profile_dir / "Network" / "Cookies"
    locked_cookies.parent.mkdir(parents=True, exist_ok=True)
    locked_cookies.write_bytes(b"")
    descriptor = BrowserDescriptor(
        browser_id="edge",
        label="Edge",
        icon_filename="images/browser.edge.png",
        engine="chromium",
        user_data_dir=source_user_data_dir,
        profile_directory="Default",
        channel="msedge",
    )

    clone_error = shutil.Error([
        (
            str(locked_cookies),
            str(tmp_path / "clone" / "Cookies"),
            "[WinError 32] The process cannot access the file because it is being used by another process",
        ),
    ])
    clone_runtime_error = RuntimeError("Edge keeps its sign-in cookies locked.")
    clone_runtime_error.__cause__ = clone_error

    monkeypatch.setattr("app.core.browser_sessions.is_macos_host", lambda: False)
    monkeypatch.setattr("app.core.browser_sessions.is_windows_host", lambda: True)
    monkeypatch.setattr(
        browser_sessions,
        "clone_browser_profile",
        MagicMock(side_effect=clone_runtime_error),
    )
    monkeypatch.setattr(
        "app.core.agent_debug_browser.ensure_debug_browser",
        MagicMock(side_effect=AssertionError("CDP attach must not run when disabled")),
    )

    playwright = SimpleNamespace(chromium=SimpleNamespace(connect_over_cdp=MagicMock()))
    with pytest.raises(RuntimeError, match="Could not reuse the signed-in Edge profile"):
        launch_chromium_context(
            playwright,
            descriptor,
            headless=False,
            clone_profile_first=True,
            allow_cdp_attach=False,
        )


def test_ensure_debug_browser_reuses_recorded_port_when_alive(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A recorded endpoint is reused only when its Edge instance still matches."""
    import app.core.agent_debug_browser as adb

    profile_root = tmp_path / "agent_browser_profile" / "edge"
    profile_root.mkdir(parents=True)
    (profile_root / "debug_port").write_text(
        json.dumps(
            {
                "port": 42421,
                "instance": "edge-guid-aaa",
                "browser": "Edg/119.0",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(adb, "DEBUG_BROWSER_ROOT", tmp_path / "agent_browser_profile")
    monkeypatch.setattr("app.core.agent_debug_browser.is_windows_host", lambda: True)
    identity = adb.CdpIdentity(
        port=42421,
        browser_brand="Edg/119.0",
        instance_guid="edge-guid-aaa",
    )

    def wait_for_identity(
        port: int,
        timeout: float,
        *,
        expected_guid: str | None = None,
    ) -> adb.CdpIdentity | None:
        assert port == 42421
        assert timeout == adb.CDP_PROBE_TIMEOUT_SECONDS
        assert expected_guid == "edge-guid-aaa"
        return identity

    monkeypatch.setattr(adb, "_wait_for_cdp_ready", wait_for_identity)
    monkeypatch.setattr(
        adb,
        "_resolve_browser_executable",
        lambda _browser_id: (_ for _ in ()).throw(AssertionError("must not relaunch")),
    )

    handle = adb.ensure_debug_browser("edge")
    assert handle.browser_id == "edge"
    assert handle.cdp_endpoint == "http://127.0.0.1:42421"
    assert handle.user_data_dir == profile_root


def test_ensure_debug_browser_reattaches_after_a_brief_cdp_gap(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.core.agent_debug_browser as adb

    profile_root = tmp_path / "agent_browser_profile" / "edge"
    profile_root.mkdir(parents=True)
    (profile_root / "debug_port").write_text(
        json.dumps(
            {
                "port": 42421,
                "instance": "edge-guid-aaa",
                "browser": "Edg/119.0",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(adb, "DEBUG_BROWSER_ROOT", tmp_path / "agent_browser_profile")
    monkeypatch.setattr("app.core.agent_debug_browser.is_windows_host", lambda: True)
    identity = adb.CdpIdentity(
        port=42421,
        browser_brand="Edg/119.0",
        instance_guid="edge-guid-aaa",
    )
    timeouts: list[float] = []

    def wait_for_identity(
        port: int,
        timeout: float,
        *,
        expected_guid: str | None = None,
    ) -> adb.CdpIdentity | None:
        assert port == 42421
        assert expected_guid == "edge-guid-aaa"
        timeouts.append(timeout)
        if timeout == adb.CDP_REATTACH_TIMEOUT_SECONDS:
            return identity
        return None

    monkeypatch.setattr(adb, "_wait_for_cdp_ready", wait_for_identity)
    monkeypatch.setattr(
        adb,
        "_resolve_browser_executable",
        lambda _browser_id: (_ for _ in ()).throw(AssertionError("must not relaunch")),
    )

    handle = adb.ensure_debug_browser("edge")
    assert handle.cdp_endpoint == "http://127.0.0.1:42421"
    assert timeouts == [
        adb.CDP_PROBE_TIMEOUT_SECONDS,
        adb.CDP_REATTACH_TIMEOUT_SECONDS,
    ]


def test_probe_cdp_identity_uses_edge_product_token_and_browser_guid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The CDP probe parses Microsoft's documented Edg product token."""
    import app.core.agent_debug_browser as adb

    response = MagicMock()
    response.__enter__.return_value.read.return_value = json.dumps(
        {
            "Browser": "Edg/119.0.2151.72",
            "webSocketDebuggerUrl": (
                "ws://127.0.0.1:42421/devtools/browser/edge-guid-aaa"
            ),
        }
    ).encode("utf-8")
    monkeypatch.setattr(adb.urllib.request, "urlopen", lambda *_args, **_kwargs: response)

    assert adb._probe_cdp_identity(42421) == adb.CdpIdentity(
        port=42421,
        browser_brand="Edg/119.0.2151.72",
        instance_guid="edge-guid-aaa",
    )


def test_devtools_active_target_binds_launch_port_to_profile_instance(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Chromium's profile marker provides both the selected port and instance."""
    import app.core.agent_debug_browser as adb

    profile_root = tmp_path / "agent_browser_profile" / "edge"
    profile_root.mkdir(parents=True)
    (profile_root / "DevToolsActivePort").write_text(
        "50123\n/devtools/browser/edge-guid-ccc\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(adb, "DEBUG_BROWSER_ROOT", tmp_path / "agent_browser_profile")

    assert adb._read_devtools_active_target("edge") == adb.RecordedTarget(
        port=50123,
        instance="edge-guid-ccc",
    )


def test_ensure_debug_browser_relaunches_when_recorded_port_has_wrong_instance(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A port takeover cannot be mistaken for the recorded browser process."""
    import app.core.agent_debug_browser as adb

    profile_root = tmp_path / "agent_browser_profile" / "edge"
    profile_root.mkdir(parents=True)
    (profile_root / "debug_port").write_text(
        json.dumps(
            {
                "port": 42421,
                "instance": "edge-guid-aaa",
                "browser": "Edg/119.0",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(adb, "DEBUG_BROWSER_ROOT", tmp_path / "agent_browser_profile")
    monkeypatch.setattr("app.core.agent_debug_browser.is_windows_host", lambda: True)
    monkeypatch.setattr(
        adb,
        "_resolve_browser_executable",
        lambda _browser_id: str(tmp_path / "msedge.exe"),
    )
    monkeypatch.setattr(adb, "_wait_for_cdp_ready", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(adb, "_clear_devtools_active_port", lambda _browser_id: None)

    fresh = adb.CdpIdentity(
        port=50123,
        browser_brand="Edg/119.0",
        instance_guid="edge-guid-ccc",
    )
    monkeypatch.setattr(adb, "_wait_for_launched_cdp", lambda _browser_id, _timeout: fresh)

    launched: dict[str, object] = {}

    class FakeProcess:
        def __init__(self) -> None:
            launched["called"] = True

        def terminate(self) -> None:
            launched["terminated"] = True

    def launch(_browser_id: str, _executable: str, port: int) -> FakeProcess:
        launched["port"] = port
        return FakeProcess()

    monkeypatch.setattr(adb, "_launch_debug_browser", launch)
    recorded: list[adb.CdpIdentity] = []
    monkeypatch.setattr(
        adb,
        "_record_debug_target",
        lambda _browser_id, item: recorded.append(item),
    )

    handle = adb.ensure_debug_browser("edge")
    assert launched.get("called") is True
    assert launched.get("terminated") is None
    assert launched.get("port") == 0
    assert handle.cdp_endpoint == "http://127.0.0.1:50123"
    assert recorded == [fresh]


def test_ensure_debug_browser_adopts_live_devtools_port_instead_of_relaunching(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A still-running project Edge is reattached even if the recorded GUID drifted."""
    import app.core.agent_debug_browser as adb

    profile_root = tmp_path / "agent_browser_profile" / "edge"
    profile_root.mkdir(parents=True)
    (profile_root / "debug_port").write_text(
        json.dumps(
            {
                "port": 42421,
                "instance": "edge-guid-aaa",
                "browser": "Edg/119.0",
            }
        ),
        encoding="utf-8",
    )
    (profile_root / "DevToolsActivePort").write_text(
        "50123\n/devtools/browser/edge-guid-ccc\n",
        encoding="utf-8",
    )
    (profile_root / "SingletonLock").symlink_to("host-4242")
    monkeypatch.setattr(adb, "DEBUG_BROWSER_ROOT", tmp_path / "agent_browser_profile")
    monkeypatch.setattr("app.core.agent_debug_browser.is_windows_host", lambda: False)
    monkeypatch.setattr("app.core.agent_debug_browser.is_macos_host", lambda: True)
    live = adb.CdpIdentity(
        port=50123,
        browser_brand="Edg/119.0",
        instance_guid="edge-guid-ccc",
    )

    def wait_for_identity(
        port: int,
        timeout: float,
        *,
        expected_guid: str | None = None,
    ) -> adb.CdpIdentity | None:
        if port == 50123 and expected_guid in {None, "edge-guid-ccc"}:
            return live
        return None

    monkeypatch.setattr(adb, "_wait_for_cdp_ready", wait_for_identity)
    monkeypatch.setattr(
        adb,
        "_launch_debug_browser",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("An occupied project Edge must not be relaunched")
        ),
    )
    recorded: list[adb.CdpIdentity] = []
    monkeypatch.setattr(
        adb,
        "_record_debug_target",
        lambda _browser_id, item: recorded.append(item),
    )

    handle = adb.ensure_debug_browser("edge")
    assert handle.cdp_endpoint == "http://127.0.0.1:50123"
    assert recorded == [live]


def test_ensure_debug_browser_does_not_relaunch_an_occupied_profile(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """macOS must not open -n a second Edge while Cloudflare is still in that window."""
    import app.core.agent_debug_browser as adb

    profile_root = tmp_path / "agent_browser_profile" / "edge"
    profile_root.mkdir(parents=True)
    (profile_root / "debug_port").write_text(
        json.dumps(
            {
                "port": 42421,
                "instance": "edge-guid-aaa",
                "browser": "Edg/119.0",
            }
        ),
        encoding="utf-8",
    )
    (profile_root / "SingletonLock").symlink_to("host-4242")
    monkeypatch.setattr(adb, "DEBUG_BROWSER_ROOT", tmp_path / "agent_browser_profile")
    monkeypatch.setattr("app.core.agent_debug_browser.is_windows_host", lambda: False)
    monkeypatch.setattr("app.core.agent_debug_browser.is_macos_host", lambda: True)
    monkeypatch.setattr(adb, "_wait_for_cdp_ready", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        adb,
        "_launch_debug_browser",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("An occupied project Edge must not be relaunched")
        ),
    )

    with pytest.raises(RuntimeError, match="still running"):
        adb.ensure_debug_browser("edge")


def test_ensure_debug_browser_fails_closed_when_launch_reports_wrong_brand(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Chrome endpoint is never returned for a requested Edge profile."""
    import app.core.agent_debug_browser as adb

    monkeypatch.setattr(adb, "DEBUG_BROWSER_ROOT", tmp_path / "agent_browser_profile")
    monkeypatch.setattr("app.core.agent_debug_browser.is_windows_host", lambda: True)
    monkeypatch.setattr(adb, "_read_recorded_target", lambda _browser_id: None)
    monkeypatch.setattr(
        adb,
        "_resolve_browser_executable",
        lambda _browser_id: str(tmp_path / "msedge.exe"),
    )
    monkeypatch.setattr(adb, "_clear_devtools_active_port", lambda _browser_id: None)

    terminated = {"called": False}

    class FakeProcess:
        def terminate(self) -> None:
            terminated["called"] = True

    monkeypatch.setattr(adb, "_launch_debug_browser", lambda *_args: FakeProcess())
    monkeypatch.setattr(
        adb,
        "_wait_for_launched_cdp",
        lambda _browser_id, _timeout: adb.CdpIdentity(
            port=50123,
            browser_brand="Chrome/119.0",
            instance_guid="chrome-guid",
        ),
    )

    with pytest.raises(RuntimeError, match="does not match the requested"):
        adb.ensure_debug_browser("edge")
    assert terminated["called"] is True


def test_recorded_target_backward_compat_upgrades_bare_port(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A legacy bare-port record is accepted once and upgraded with identity."""
    import app.core.agent_debug_browser as adb

    profile_root = tmp_path / "agent_browser_profile" / "edge"
    profile_root.mkdir(parents=True)
    (profile_root / "debug_port").write_text("42421", encoding="utf-8")
    monkeypatch.setattr(adb, "DEBUG_BROWSER_ROOT", tmp_path / "agent_browser_profile")
    monkeypatch.setattr("app.core.agent_debug_browser.is_windows_host", lambda: True)
    identity = adb.CdpIdentity(
        port=42421,
        browser_brand="Edg/119.0",
        instance_guid="edge-guid-aaa",
    )
    monkeypatch.setattr(adb, "_wait_for_cdp_ready", lambda *_args, **_kwargs: identity)
    upgraded: list[adb.CdpIdentity] = []
    monkeypatch.setattr(
        adb,
        "_record_debug_target",
        lambda _browser_id, item: upgraded.append(item),
    )

    handle = adb.ensure_debug_browser("edge")
    assert handle.cdp_endpoint == "http://127.0.0.1:42421"
    assert upgraded == [identity]


def test_debug_browser_launch_records_instance_identity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A fresh launch persists the port, product, and browser-process identity."""
    import app.core.agent_debug_browser as adb

    monkeypatch.setattr(adb, "DEBUG_BROWSER_ROOT", tmp_path / "agent_browser_profile")
    monkeypatch.setattr("app.core.agent_debug_browser.is_windows_host", lambda: True)
    monkeypatch.setattr(adb, "_read_recorded_target", lambda _browser_id: None)
    monkeypatch.setattr(
        adb,
        "_resolve_browser_executable",
        lambda _browser_id: str(tmp_path / "msedge.exe"),
    )
    monkeypatch.setattr(adb, "_clear_devtools_active_port", lambda _browser_id: None)
    monkeypatch.setattr(
        adb,
        "_launch_debug_browser",
        lambda *_args: SimpleNamespace(terminate=lambda: None),
    )
    identity = adb.CdpIdentity(
        port=50123,
        browser_brand="Edg/119.0",
        instance_guid="edge-guid-aaa",
    )
    monkeypatch.setattr(adb, "_wait_for_launched_cdp", lambda _browser_id, _timeout: identity)

    adb.ensure_debug_browser("edge")

    record = json.loads(
        (tmp_path / "agent_browser_profile" / "edge" / "debug_port").read_text(
            encoding="utf-8"
        )
    )
    assert record == {
        "port": 50123,
        "instance": "edge-guid-aaa",
        "browser": "Edg/119.0",
    }


def test_debug_browser_identity_launch_rejects_unsupported_hosts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unsupported hosts never probe, launch, or expose a project browser."""
    import app.core.agent_debug_browser as adb

    monkeypatch.setattr(adb, "is_windows_host", lambda: False)
    monkeypatch.setattr(adb, "is_macos_host", lambda: False)
    monkeypatch.setattr(
        adb,
        "_read_recorded_target",
        lambda _browser_id: (_ for _ in ()).throw(AssertionError("must not read")),
    )

    with pytest.raises(RuntimeError, match="supports Edge on macOS"):
        adb.ensure_debug_browser("edge")
    assert adb.debug_browser_login_url("edge") is None
    assert adb.debug_browser_profile_initialized("edge") is False


def test_macos_edge_debug_browser_uses_only_the_private_project_profile(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.core.agent_debug_browser as adb

    profile_root = tmp_path / "jury-browser-profile"
    executable = tmp_path / "Microsoft Edge"
    executable.write_bytes(b"")
    monkeypatch.setattr(adb, "is_windows_host", lambda: False)
    monkeypatch.setattr(adb, "is_macos_host", lambda: True)
    # A fake macOS launch must not inherit Windows subprocess creation flags.
    monkeypatch.setattr(adb.subprocess, "CREATE_NEW_PROCESS_GROUP", 0, raising=False)
    monkeypatch.setattr(adb.subprocess, "DETACHED_PROCESS", 0, raising=False)
    captured = {}

    def popen(command, **kwargs):
        captured["command"] = command
        captured["kwargs"] = kwargs
        return SimpleNamespace()

    monkeypatch.setattr(adb.subprocess, "Popen", popen)
    adb._launch_debug_browser("edge", str(executable), 0, profile_root)

    command = captured["command"]
    assert f"--user-data-dir={profile_root / 'edge'}" in command
    assert "--remote-debugging-port=0" in command
    assert "--remote-allow-origins=*" in command
    assert "--disable-extensions" not in command
    assert "--use-mock-keychain" not in command
    assert "--password-store=basic" not in command
    assert not any("Library/Application Support/Microsoft Edge" in item for item in command)
    assert captured["kwargs"]["start_new_session"] is True
    assert owner_only_directory_problem(profile_root) == ""
    assert owner_only_directory_problem(profile_root / "edge") == ""
    if os.name == "posix":
        assert (profile_root.stat().st_mode & 0o777) == 0o700
        assert ((profile_root / "edge").stat().st_mode & 0o777) == 0o700


def test_ensure_debug_browser_supports_macos_edge_with_an_injected_profile_root(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.core.agent_debug_browser as adb

    profile_root = tmp_path / "jury-browser-profile"
    identity = adb.CdpIdentity(
        port=50123,
        browser_brand="Edg/140.0",
        instance_guid="edge-guid-macos",
    )
    monkeypatch.setattr(adb, "is_windows_host", lambda: False)
    monkeypatch.setattr(adb, "is_macos_host", lambda: True)
    monkeypatch.setattr(adb, "_resolve_browser_executable", lambda _browser_id: "/Edge")
    monkeypatch.setattr(adb, "_read_recorded_target", lambda _browser_id, _root: None)
    monkeypatch.setattr(adb, "_clear_devtools_active_port", lambda _browser_id, _root: None)
    launched = []
    monkeypatch.setattr(
        adb,
        "_launch_debug_browser",
        lambda browser_id, executable, port, root: (
            launched.append((browser_id, executable, port, root))
            or SimpleNamespace(terminate=lambda: None)
        ),
    )
    monkeypatch.setattr(
        adb,
        "_wait_for_launched_cdp",
        lambda _browser_id, _timeout, _root: identity,
    )
    recorded = []
    monkeypatch.setattr(
        adb,
        "_record_debug_target",
        lambda browser_id, current, root: recorded.append((browser_id, current, root)),
    )

    handle = adb.ensure_debug_browser("edge", profile_root=profile_root)

    assert handle.cdp_endpoint == "http://127.0.0.1:50123"
    assert handle.user_data_dir == profile_root / "edge"
    assert launched == [("edge", "/Edge", 0, profile_root)]
    assert recorded == [("edge", identity, profile_root)]
    assert (profile_root / "edge" / ".launch.lock").exists()
    assert owner_only_problem(profile_root / "edge" / ".launch.lock") == ""
    if os.name == "posix":
        assert ((profile_root / "edge" / ".launch.lock").stat().st_mode & 0o777) == 0o600


def test_concurrent_macos_edge_ensure_calls_launch_one_project_process(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.core.agent_debug_browser as adb

    profile_root = tmp_path / "jury-browser-profile"
    identity = adb.CdpIdentity(
        port=50123,
        browser_brand="Edg/140.0",
        instance_guid="edge-guid-shared",
    )
    state: dict[str, adb.RecordedTarget | None] = {"target": None}
    launch_calls = []
    monkeypatch.setattr(adb, "is_windows_host", lambda: False)
    monkeypatch.setattr(adb, "is_macos_host", lambda: True)
    monkeypatch.setattr(adb, "_resolve_browser_executable", lambda _browser_id: "/Edge")
    monkeypatch.setattr(
        adb,
        "_read_recorded_target",
        lambda _browser_id, _root: state["target"],
    )
    monkeypatch.setattr(adb, "_clear_devtools_active_port", lambda _browser_id, _root: None)
    monkeypatch.setattr(
        adb,
        "_launch_debug_browser",
        lambda browser_id, executable, port, root: (
            launch_calls.append((browser_id, executable, port, root))
            or SimpleNamespace(terminate=lambda: None)
        ),
    )
    monkeypatch.setattr(
        adb,
        "_wait_for_launched_cdp",
        lambda _browser_id, _timeout, _root: identity,
    )
    monkeypatch.setattr(
        adb,
        "_wait_for_cdp_ready",
        lambda port, _timeout, *, expected_guid=None: (
            identity
            if port == identity.port and expected_guid == identity.instance_guid
            else None
        ),
    )

    def record(_browser_id, current, _root):
        state["target"] = adb.RecordedTarget(
            port=current.port,
            instance=current.instance_guid,
            browser=current.browser_brand,
        )

    monkeypatch.setattr(adb, "_record_debug_target", record)
    barrier = threading.Barrier(4)
    handles = []
    failures = []

    def ensure_once() -> None:
        try:
            barrier.wait(timeout=5)
            handles.append(
                adb.ensure_debug_browser("edge", profile_root=profile_root)
            )
        except BaseException as exc:
            failures.append(exc)

    threads = [threading.Thread(target=ensure_once) for _index in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)

    assert not failures
    assert all(not thread.is_alive() for thread in threads)
    assert len(launch_calls) == 1
    assert len(handles) == 4
    assert {handle.cdp_endpoint for handle in handles} == {
        "http://127.0.0.1:50123"
    }


def test_macos_edge_ignores_legacy_marker_without_instance_identity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.core.agent_debug_browser as adb

    profile_root = tmp_path / "jury-browser-profile"
    legacy = adb.RecordedTarget(port=42421)
    identity = adb.CdpIdentity(
        port=50123,
        browser_brand="Edg/140.0",
        instance_guid="edge-guid-current",
    )
    monkeypatch.setattr(adb, "is_windows_host", lambda: False)
    monkeypatch.setattr(adb, "is_macos_host", lambda: True)
    monkeypatch.setattr(
        adb,
        "_read_recorded_target",
        lambda _browser_id, _root: legacy,
    )
    monkeypatch.setattr(
        adb,
        "_wait_for_cdp_ready",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("A bare port must not be trusted on macOS.")
        ),
    )
    monkeypatch.setattr(adb, "_resolve_browser_executable", lambda _browser_id: "/Edge")
    monkeypatch.setattr(adb, "_clear_devtools_active_port", lambda *_args: None)
    launched = []
    monkeypatch.setattr(
        adb,
        "_launch_debug_browser",
        lambda *args: launched.append(args) or SimpleNamespace(terminate=lambda: None),
    )
    monkeypatch.setattr(adb, "_wait_for_launched_cdp", lambda *_args: identity)
    recorded = []
    monkeypatch.setattr(
        adb,
        "_record_debug_target",
        lambda *args: recorded.append(args),
    )

    assert adb.debug_browser_profile_initialized(
        "edge",
        profile_root=profile_root,
    ) is False
    assert adb.debug_browser_login_url("edge", profile_root=profile_root) is None

    handle = adb.ensure_debug_browser("edge", profile_root=profile_root)

    assert handle.cdp_endpoint == "http://127.0.0.1:50123"
    assert len(launched) == 1
    assert recorded == [("edge", identity, profile_root)]


def test_project_cdp_cleanup_error_is_reported_with_a_primary_error() -> None:
    import app.core.browser_sessions as browser_sessions

    primary_error = RuntimeError("provider failed")
    page = SimpleNamespace(
        is_closed=lambda: False,
        close=lambda: (_ for _ in ()).throw(RuntimeError("Page close failed")),
    )
    browser = SimpleNamespace(close=MagicMock())
    context = SimpleNamespace(pages=[], new_page=MagicMock(return_value=page))
    manager = browser_sessions._CdpAttachContext(
        browser,
        context,
        browser_id="edge",
        close_created_pages=True,
        shared_attachment=False,
    )
    manager.new_page()

    with pytest.raises(RuntimeError, match="Page lease did not close cleanly"):
        manager.__exit__(RuntimeError, primary_error, primary_error.__traceback__)

    assert any("Page-lease cleanup also failed" in note for note in primary_error.__notes__)
    browser.close.assert_called_once_with()
    assert browser_sessions._shared_project_attachment_count("edge") == 0


def test_exclusive_windows_cdp_cleanup_keeps_the_warning_only_contract() -> None:
    import app.core.browser_sessions as browser_sessions

    browser = SimpleNamespace(
        close=MagicMock(side_effect=RuntimeError("Windows CDP disconnect failed"))
    )
    manager = browser_sessions._CdpAttachContext(
        browser,
        SimpleNamespace(pages=[]),
        close_created_pages=False,
    )

    assert manager.__exit__(None, None, None) is False
    browser.close.assert_called_once_with()


def test_macos_edge_marker_write_failure_terminates_the_new_project_process(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.core.agent_debug_browser as adb

    profile_root = tmp_path / "jury-browser-profile"
    identity = adb.CdpIdentity(
        port=50123,
        browser_brand="Edg/140.0",
        instance_guid="edge-guid-current",
    )
    terminated = threading.Event()
    monkeypatch.setattr(adb, "is_windows_host", lambda: False)
    monkeypatch.setattr(adb, "is_macos_host", lambda: True)
    monkeypatch.setattr(adb, "_read_recorded_target", lambda *_args: None)
    monkeypatch.setattr(adb, "_resolve_browser_executable", lambda _browser_id: "/Edge")
    monkeypatch.setattr(adb, "_clear_devtools_active_port", lambda *_args: None)
    monkeypatch.setattr(
        adb,
        "_launch_debug_browser",
        lambda *_args: SimpleNamespace(terminate=terminated.set),
    )
    monkeypatch.setattr(adb, "_wait_for_launched_cdp", lambda *_args: identity)
    monkeypatch.setattr(
        adb,
        "_record_debug_target",
        lambda *_args: (_ for _ in ()).throw(
            RuntimeError("The project Edge marker could not be saved.")
        ),
    )

    with pytest.raises(RuntimeError, match="marker could not be saved"):
        adb.ensure_debug_browser("edge", profile_root=profile_root)

    assert terminated.is_set()


def test_macos_edge_marker_write_is_fail_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.core.agent_debug_browser as adb

    profile_root = tmp_path / "jury-browser-profile"
    profile_dir = profile_root / "edge"
    profile_dir.mkdir(parents=True)
    (profile_dir / adb.DEBUG_PORT_FILENAME).mkdir()
    monkeypatch.setattr(adb, "is_macos_host", lambda: True)

    with pytest.raises(RuntimeError, match="could not be recorded safely"):
        adb._record_debug_target(
            "edge",
            adb.CdpIdentity(
                port=50123,
                browser_brand="Edg/140.0",
                instance_guid="edge-guid-current",
            ),
            profile_root,
        )


def test_debug_browser_profile_initialized_requires_a_recorded_successful_port(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.core.agent_debug_browser as adb

    monkeypatch.setattr(adb, "DEBUG_BROWSER_ROOT", tmp_path / "agent_browser_profile")
    monkeypatch.setattr(adb, "is_windows_host", lambda: True)
    monkeypatch.setattr(adb, "is_macos_host", lambda: False)
    profile_root = tmp_path / "agent_browser_profile" / "edge"
    profile_root.mkdir(parents=True)

    assert adb.debug_browser_profile_initialized("edge") is False
    (profile_root / "debug_port").write_text("42421", encoding="utf-8")
    assert adb.debug_browser_profile_initialized("edge") is True
    assert adb.debug_browser_profile_initialized("chrome") is False


def test_debug_browser_lock_fails_in_bounded_time_when_another_caller_owns_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.core.agent_debug_browser as adb

    acquired = threading.Event()
    release = threading.Event()

    def hold_lock() -> None:
        with adb.debug_browser_lock("timeout-test"):
            acquired.set()
            release.wait(timeout=5)

    holder = threading.Thread(target=hold_lock)
    holder.start()
    assert acquired.wait(timeout=5)
    monkeypatch.setattr(adb, "CDP_CALLER_LOCK_TIMEOUT_SECONDS", 0.01)
    try:
        with pytest.raises(RuntimeError, match="busy with another operation"):
            with adb.debug_browser_lock("timeout-test"):
                pass
    finally:
        release.set()
        holder.join(timeout=5)

    assert not holder.is_alive()


def test_safari_profile_link_detection_uses_the_rendered_navigation() -> None:
    page = MagicMock()
    page.evaluate.return_value = "demo_user"
    context = MagicMock()
    context.primary_page = page
    context.__enter__.return_value = context

    with patch("app.core.browser_sessions.SafariContext", return_value=context) as safari_context:
        assert detect_safari_x_account_handle(wait_seconds=1) == "demo_user"

    safari_context.assert_called_once_with(
        "https://x.com/home",
        lock_blocking=False,
    )
    page.wait_for_timeout.assert_called_once_with(1_000)
    page.evaluate.assert_called_once()
    context.__exit__.assert_called_once()


def test_safari_page_snapshot_uses_a_rendered_background_window() -> None:
    page = MagicMock()
    page.url = "https://grok.com/files"
    page.content.return_value = "<html>Grok</html>"
    context = MagicMock()
    context.primary_page = page
    context.__enter__.return_value = context

    with patch("app.core.browser_sessions.SafariContext", return_value=context) as safari_context:
        snapshot = fetch_safari_page_snapshot("https://grok.com/files", wait_seconds=1)

    assert snapshot == {"url": "https://grok.com/files", "source": "<html>Grok</html>"}
    safari_context.assert_called_once_with(
        "https://grok.com/files",
        lock_blocking=False,
    )
    page.wait_for_timeout.assert_called_once_with(1_000)
    page.content.assert_called_once_with(limit=500_000)
    context.__exit__.assert_called_once()


def test_safari_likes_collection_uses_window_id_targeting() -> None:
    page = MagicMock()
    page.evaluate.side_effect = [
        '["https://twitter.com/demo_user/status/123?ref=copy"]',
        "1",
        '["https://twitter.com/demo_user/status/123?ref=copy","https://x.com/demo_user/status/456"]',
    ]
    page.url = "https://x.com/demo_user/likes"
    context = MagicMock()
    context.primary_page = page
    context.__enter__.return_value = context
    config = CrawlConfig(x_browser="safari", max_scroll_rounds=2, scroll_pause_seconds=0.2)
    state = TaskState("test")

    with patch("app.core.scraper.SafariContext", return_value=context) as safari_context:
        urls = collect_liked_tweet_urls_via_safari(
            "demo_user",
            "https://x.com/demo_user/likes",
            config,
            state,
        )

    safari_context.assert_called_once_with(
        "https://x.com/demo_user/likes",
        lock_blocking=False,
    )
    assert page.wait_for_timeout.call_args_list[0].args == (8_000,)
    assert page.evaluate.call_count == 3
    context.__exit__.assert_called_once()
    assert urls == [
        "https://x.com/demo_user/status/123",
        "https://x.com/demo_user/status/456",
    ]
    assert state.snapshot()["discovered_tweets"] == 2


def test_safari_likes_collects_text_only_posts_and_stops_after_stale_round() -> None:
    page = MagicMock()
    page.evaluate.side_effect = [
        json.dumps(["https://x.com/poster/status/123"]),
        json.dumps([{
            "url": "https://x.com/poster/status/123",
            "content_text": "Text only",
            "author_handle": "poster",
            "created_at": "2026-09-25T10:00:00Z",
        }]),
        "scrolled",
        json.dumps(["https://x.com/poster/status/123"]),
        json.dumps([{
            "url": "https://x.com/poster/status/123",
            "content_text": "Text only",
            "author_handle": "poster",
            "created_at": "2026-09-25T10:00:00Z",
        }]),
    ]
    page.url = "https://x.com/liker/likes"
    context = MagicMock()
    context.primary_page = page
    context.__enter__.return_value = context
    captured = []
    state = TaskState("test")
    config = CrawlConfig(x_browser="safari", max_scroll_rounds=2_000, stale_round_limit=1)

    with patch("app.core.scraper.SafariContext", return_value=context):
        urls = collect_liked_tweet_urls_via_safari(
            "liker",
            "https://x.com/liker/likes",
            config,
            state,
            on_text_posts=captured.extend,
        )

    assert urls == ["https://x.com/poster/status/123"]
    assert len(captured) == 1
    assert captured[0].content_text == "Text only"
    assert captured[0].author_handle == "poster"
    assert page.evaluate.call_count == 5
    assert state.snapshot()["discovered_tweets"] == 1


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is needed to execute the Safari selectors")
def test_safari_likes_selectors_only_capture_primary_timeline_and_full_text() -> None:
    page = MagicMock()
    page.evaluate.side_effect = ["[]", "[]"]
    page.url = "https://x.com/liker/likes"
    context = MagicMock()
    context.primary_page = page
    context.__enter__.return_value = context

    with patch("app.core.scraper.SafariContext", return_value=context):
        collect_liked_tweet_urls_via_safari(
            "liker",
            "https://x.com/liker/likes",
            CrawlConfig(x_browser="safari", max_scroll_rounds=1),
            TaskState("test"),
            on_text_posts=lambda _posts: None,
        )

    selectors = [call.args[0] for call in page.evaluate.call_args_list]
    assert len(selectors) == 2
    script = """
const fs = require('node:fs');
const [linksSource, postsSource] = JSON.parse(fs.readFileSync(0, 'utf8'));
const text = 'x'.repeat(20001);
const time = {
    closest: () => ({href: 'https://x.com/poster/status/123'}),
    getAttribute: () => '2026-09-25T10:00:00Z',
};
const article = {
    querySelector: (selector) => {
        if (selector === 'time') return time;
        if (selector === '[data-testid="tweetText"]') return {innerText: text};
        if (selector === '[data-testid="User-Name"] a[href]') {
            return {getAttribute: () => '/poster'};
        }
        return null;
    },
};
const nestedArticle = {
    parentElement: {closest: () => article},
    querySelector: () => { throw Error('quoted post was incorrectly collected'); },
};
const primaryColumn = {
    querySelectorAll: (selector) => {
        if (selector !== 'article[data-testid="tweet"]') throw Error('wrong article selector');
        return [article, nestedArticle];
    },
};
const document = {
    querySelector: (selector) => selector === 'main [data-testid="primaryColumn"]'
        ? primaryColumn : null,
    querySelectorAll: () => { throw Error('document-wide article scan'); },
};
const run = (source) => JSON.parse(new Function('document', `return (${source})();`)(document));
console.log(JSON.stringify({links: run(linksSource), posts: run(postsSource)}));
"""
    result = subprocess.run(
        [shutil.which("node"), "-e", script],
        input=json.dumps(selectors),
        text=True,
        capture_output=True,
        check=True,
    )
    extracted = json.loads(result.stdout)
    assert extracted["links"] == ["https://x.com/poster/status/123"]
    assert len(extracted["posts"]) == 1
    assert extracted["posts"][0]["content_text"] == "x" * 20_001


def test_safari_likes_stop_flushes_text_without_more_scrolling() -> None:
    page = MagicMock()
    page.evaluate.side_effect = [
        json.dumps(["https://x.com/poster/status/123"]),
        json.dumps([{
            "url": "https://x.com/poster/status/123",
            "content_text": "Keep this partial run",
        }]),
    ]
    page.url = "https://x.com/liker/likes"
    context = MagicMock()
    context.primary_page = page
    context.__enter__.return_value = context
    captured = []
    calls = 0

    def stop_after_first_round() -> bool:
        nonlocal calls
        calls += 1
        return calls >= 3

    with patch("app.core.scraper.SafariContext", return_value=context):
        urls = collect_liked_tweet_urls_via_safari(
            "liker",
            "https://x.com/liker/likes",
            CrawlConfig(x_browser="safari", max_scroll_rounds=2_000),
            TaskState("test"),
            on_text_posts=captured.extend,
            should_stop=stop_after_first_round,
        )

    assert urls == ["https://x.com/poster/status/123"]
    assert len(captured) == 1
    assert captured[0].content_text == "Keep this partial run"
    assert page.evaluate.call_count == 2


def test_safari_collection_prefers_navigation_handle_before_page_source(macos_host) -> None:
    config = CrawlConfig(x_browser="safari")
    state = TaskState("test")
    collected_urls = ["https://x.com/demo_user/status/123"]

    with patch("app.core.scraper.detect_safari_x_account_handle", return_value="demo_user"), patch(
        "app.core.scraper.fetch_safari_page_snapshot"
    ) as snapshot, patch(
        "app.core.scraper.collect_liked_tweet_urls_via_safari",
        return_value=collected_urls,
    ):
        handle, urls = collect_liked_tweet_urls(config, state)

    assert handle == "demo_user"
    assert urls == collected_urls
    snapshot.assert_not_called()


def test_safari_grok_probe_marks_verified_session_ready_to_download(macos_host) -> None:
    source = '{"givenName":"Demo","xUsername":"demo_x"}'

    with patch(
        "app.core.browser_sessions.fetch_safari_page_snapshot",
        return_value={"url": "https://grok.com/files", "source": source},
    ):
        result = probe_browser_session("grok", "safari", CrawlConfig())

    assert result["logged_in"] is True
    assert result["can_download"] is True
    assert result["account_name"] == "Demo (@demo_x)"
    assert result["message"] == "Safari is ready to sync Grok."
    assert result["account_name"] not in result["message"]



def test_debug_profile_acl_failure_blocks_browser_launch_before_private_content(tmp_path, monkeypatch):
    import app.core.agent_debug_browser as adb

    profile = tmp_path / "private-profile"
    def denied(path):
        assert list(path.iterdir()) == []
        raise OSError("Injected native profile ACL failure")

    monkeypatch.setattr(adb, "ensure_owner_only_directory", denied)
    monkeypatch.setattr(adb.subprocess, "Popen", lambda *args, **kwargs: pytest.fail("Browser launched before private boundary"))
    with pytest.raises(OSError, match="native profile ACL failure"):
        adb._launch_debug_browser("edge", "unused-browser", 0, profile)
    assert list(profile.rglob("*")) == []
