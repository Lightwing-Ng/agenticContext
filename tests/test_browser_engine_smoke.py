"""Offline browser-engine smoke checks with explicitly simulated device viewports.

Code version: v1.1.1-codex.0
"""

from __future__ import annotations

from collections.abc import Iterator
from io import BytesIO
import os
from pathlib import Path
import re
from types import SimpleNamespace
from urllib.parse import urlsplit
from unittest.mock import Mock, call

import pytest
from PIL import Image
from playwright.sync_api import Browser, Error as PlaywrightError, expect, sync_playwright

from tests import test_sidebar_e2e as fixtures


sidebar_server_url = fixtures.sidebar_server_url
annotated_resources_server_url = fixtures.annotated_resources_server_url


@pytest.fixture(scope="module")
def smoke_browser() -> Iterator[Browser]:
    """Keep Chromium as the default; CI separately requires the WebKit profile."""
    engine = os.environ.get("AGENTIC_CONTEXT_SMOKE_BROWSER", "chromium")
    with sync_playwright() as playwright:
        browser = fixtures._launch_disposable_browser(playwright, engine=engine)
        try:
            yield browser
        finally:
            browser.close()


def test_shell_only_chromium_uses_playwright_without_a_system_channel(tmp_path: Path) -> None:
    chromium = Mock(executable_path=str(tmp_path / "missing-headed-browser"))
    browser = fixtures._launch_disposable_browser(SimpleNamespace(chromium=chromium))
    assert browser is chromium.launch.return_value
    chromium.launch.assert_called_once_with(headless=True)


def test_chromium_channel_fallback_requires_a_missing_executable() -> None:
    chromium = Mock()
    chromium.launch.side_effect = PlaywrightError("Synthetic renderer error")
    with pytest.raises(PlaywrightError, match="Synthetic renderer error"):
        fixtures._launch_disposable_browser(SimpleNamespace(chromium=chromium))
    chromium.launch.assert_called_once_with(headless=True)

    browser = Mock()
    chromium.launch.reset_mock()
    chromium.launch.side_effect = [
        PlaywrightError("Executable doesn't exist at synthetic-path"),
        browser,
    ]
    assert fixtures._launch_disposable_browser(SimpleNamespace(chromium=chromium)) is browser
    assert chromium.launch.call_args_list == [
        call(headless=True),
        call(headless=True, channel="chrome"),
    ]


def test_webkit_launch_failure_never_falls_back_to_chromium() -> None:
    webkit = Mock()
    chromium = Mock()
    webkit.launch.side_effect = PlaywrightError("Synthetic missing WebKit installation")

    with pytest.raises(PlaywrightError, match="missing WebKit"):
        fixtures._launch_disposable_browser(
            SimpleNamespace(webkit=webkit, chromium=chromium), engine="webkit"
        )

    chromium.launch.assert_not_called()


def test_unknown_smoke_engine_is_rejected_before_launch() -> None:
    with pytest.raises(ValueError, match="Unsupported disposable browser engine"):
        fixtures._launch_disposable_browser(SimpleNamespace(), engine="unknown")


@pytest.mark.integration
@pytest.mark.slow
@pytest.mark.parametrize(
    ("viewport_label", "width", "height", "touch"),
    [
        ("desktop", 1_280, 900, False),
        ("simulated-tablet", 820, 1_180, True),
        ("simulated-phone", 390, 844, True),
    ],
    ids=["desktop", "simulated-tablet", "simulated-phone"],
)
def test_local_resources_render_and_interact_in_selected_engine(
    smoke_browser: Browser,
    sidebar_server_url: str,
    record_property,
    viewport_label: str,
    width: int,
    height: int,
    touch: bool,
) -> None:
    """Verify actual local navigation, keyboard selection, theme, and drawer hit testing."""
    context = smoke_browser.new_context(
        viewport={"width": width, "height": height},
        has_touch=touch,
        is_mobile=touch,
        reduced_motion="reduce",
        color_scheme="light",
    )
    unexpected_requests: list[str] = []
    page_errors: list[str] = []
    expected_origin = urlsplit(sidebar_server_url)

    def local_requests_only(route) -> None:
        target = urlsplit(route.request.url)
        if target.scheme in {"data", "blob"} or (
            target.scheme == expected_origin.scheme
            and target.netloc == expected_origin.netloc
        ):
            route.continue_()
        else:
            unexpected_requests.append(route.request.url)
            route.abort()

    context.route("**/*", local_requests_only)
    page = context.new_page()
    page.on("pageerror", lambda error: page_errors.append(str(error)))
    record_property("browser_engine", smoke_browser.browser_type.name)
    record_property("viewport_profile", viewport_label)
    record_property("device_evidence", "simulated viewport; no physical device")
    try:
        response = page.goto(
            sidebar_server_url + "/browser?view=text&source=claude&session_view=1",
            wait_until="domcontentloaded",
        )
        assert response is not None and response.ok
        if not touch:
            assert page.evaluate("""getComputedStyle(document.documentElement)
                .getPropertyValue('--frosted-glass-surface-opacity').trim()""") == "62%"
        theme = page.locator("#global_theme_toggle")
        expect(theme).to_have_attribute("data-effective-theme", "light")
        theme.click()
        expect(theme).to_have_attribute("data-effective-theme", "dark")
        expect(theme).to_have_attribute("aria-pressed", "true")

        toggle = page.locator("#sidebar_toggle")
        if touch:
            expect(toggle).to_have_attribute("aria-expanded", "false")
            fixtures._assert_toggle_hit_target(page)
            toggle.tap()
        expect(toggle).to_have_attribute("aria-expanded", "true")
        expect(page.get_by_role("heading", name="Local resources", exact=True)).to_be_visible()
        trigger = page.locator("[data-browser-source-filter-trigger]")
        menu = page.locator("[data-browser-source-filter-menu]")
        expect(trigger).to_be_visible()
        trigger.focus()
        trigger.press("ArrowDown")
        expect(menu).to_be_visible()
        selected = menu.locator('[data-browser-source-filter-option="claude"]')
        expect(selected).to_be_focused()
        expect(selected).to_have_attribute("aria-selected", "true")
        selected.press("Escape")
        expect(menu).to_be_hidden()
        expect(trigger).to_be_focused()

        trigger.press("ArrowDown")
        target = menu.locator('[data-browser-source-filter-option="chatgpt"]')
        target.focus()
        target.press("Enter")
        expect(page).to_have_url(re.compile(r"[?&]source=chatgpt(?:&|$)"))
        expect(page.locator('[data-browser-source-filter-input]')).to_have_value("chatgpt")
        expect(page.locator("#global_theme_toggle")).to_have_attribute(
            "data-effective-theme", "dark"
        )

        if touch:
            if toggle.get_attribute("aria-expanded") == "true":
                toggle.tap()
            expect(toggle).to_have_attribute("aria-expanded", "false")
            fixtures._assert_toggle_hit_target(page)
            toggle.tap()
            expect(page.locator("#sidebar_backdrop")).to_be_visible()
            assert page.evaluate(
                "({x, y}) => document.elementFromPoint(x, y)?.id",
                {"x": width - 2, "y": height / 2},
            ) == "sidebar_backdrop"
            page.touchscreen.tap(width - 2, height / 2)
            expect(toggle).to_have_attribute("aria-expanded", "false")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
        assert page_errors == []
        assert unexpected_requests == []
    finally:
        context.close()


@pytest.mark.integration
@pytest.mark.parametrize("width,height", [(768, 1_024), (820, 1_180), (834, 1_194), (1_024, 768), (1_194, 834)])
def test_tablet_overlay_owns_hits_without_covering_a_modal(
    smoke_browser, annotated_resources_server_url, width, height,
):
    context = smoke_browser.new_context(
        viewport={"width": width, "height": height}, has_touch=True, is_mobile=True, reduced_motion="reduce",
    )
    page = context.new_page()
    try:
        page.goto(annotated_resources_server_url + "/browser?view=text&source=all&session_view=1&q=crosspage%20needle")
        toggle = page.locator("#sidebar_toggle")
        dock = page.locator(".sidebar-dock")
        workspace = page.locator(".workspace")
        if width > 900:
            toggle.tap()
        expect(toggle).to_have_attribute("aria-expanded", "false")
        expect(dock).to_have_attribute("aria-hidden", "true")
        expect(dock).to_have_js_property("inert", True)
        assert toggle.bounding_box()["x"] == pytest.approx(20, abs=1)
        page.add_style_tag(content=":root { --layout-page-inset-top: 24px; }")
        assert toggle.bounding_box()["x"] == pytest.approx(20, abs=1)
        assert toggle.bounding_box()["y"] == pytest.approx(34, abs=1)

        trigger = page.locator("[data-browser-header-filter] [data-browser-source-filter-trigger]")
        trigger.tap()
        menu = page.locator("body > #browser_header_source_filter_options")
        expect(menu).to_be_visible()
        page.evaluate("window.setSidebarOpen(true)")
        expect(dock).to_have_js_property("inert", False)
        expect(workspace).to_have_js_property("inert", width <= 900)
        panel = page.locator(".sidebar").bounding_box()
        button = toggle.bounding_box()
        assert panel["x"] + panel["width"] - button["x"] - button["width"] == pytest.approx(10, abs=1)
        assert button["y"] - panel["y"] == pytest.approx(10, abs=1)
        assert page.locator("#global_theme_toggle").bounding_box()["y"] == pytest.approx(button["y"], abs=1)
        if width <= 900:
            expect(menu).to_have_count(0)
            trigger.evaluate("el => el.focus()")
            expect(trigger).not_to_be_focused()
            assert page.evaluate("document.elementFromPoint(innerWidth - 80, 200).id") == "sidebar_backdrop"
        else:
            expect(menu).to_be_visible()

        notice = page.locator("[data-chatgpt-session-refresh-banner]")
        notice.evaluate("el => { el.hidden = false; el.setAttribute('aria-hidden', 'false'); }")
        page.evaluate("window.CacheWaitModal.show({title:'Waiting', copy:'Working locally'})")
        wait = page.locator("#cache_wait_modal")
        expect(wait).to_be_visible()
        for target in (toggle, notice, page.locator("#global_theme_toggle"), dock):
            assert target.evaluate("""el => {
                const r = el.getBoundingClientRect();
                const hit = document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2);
                return !!hit.closest('#cache_wait_modal');
            }""")
        position = toggle.bounding_box()
        page.touchscreen.tap(position["x"] + 16, position["y"] + 16)
        expect(toggle).to_have_attribute("aria-expanded", "true")
        wait.locator("[data-wait-modal-close]").tap()
        expect(wait).to_be_hidden()
        if width <= 900:
            page.touchscreen.tap(width - 80, height / 2)
            expect(workspace).to_have_js_property("inert", False)
            expect(toggle).to_have_attribute("aria-expanded", "false")
    finally:
        context.close()


@pytest.mark.integration
@pytest.mark.parametrize("width,height", [(834, 1_194), (1_194, 834)])
@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_tablet_glass_suppresses_underlying_stripes_in_both_orientations(
    smoke_browser, sidebar_server_url, width, height, scheme,
):
    context = smoke_browser.new_context(
        viewport={"width": width, "height": height}, color_scheme=scheme,
        has_touch=True, is_mobile=True, reduced_motion="reduce",
    )
    page = context.new_page()
    try:
        page.goto(sidebar_server_url + "/settings/style-tokens")
        page.evaluate("document.fonts.ready")
        if smoke_browser.browser_type.name == "webkit":
            # Compare painted rows clear of the floating header shadow and pagination.
            rows = page.locator("#style_token_table_body tr")
            rows.nth(2).scroll_into_view_if_needed()
            shades = []
            for index in (1, 2):
                screenshot = rows.nth(index).screenshot(scale="css")
                histogram = Image.open(BytesIO(screenshot)).convert("L").histogram()
                shades.append(histogram.index(max(histogram)))
            even, odd = shades
            assert (odd - even if scheme == "light" else even - odd) >= 6, shades
        if width <= 900:
            page.locator("#sidebar_toggle").tap()
        bar = page.locator(".sidebar")
        expect(bar).to_be_visible()
        expected = "97%" if smoke_browser.browser_type.name == "webkit" else "62%"
        assert page.evaluate("""() => {
            const root = getComputedStyle(document.documentElement);
            return ['--frosted-glass-surface-opacity', '--shared-select-dropdown-surface-opacity']
                .map(token => root.getPropertyValue(token).trim());
        }""") == [expected, expected]
        assert page.evaluate("""() => {
            const list = document.querySelector('.style-token-list');
            list.scrollTop = 480;
            if (list.scrollTop < 400) return false;
            return ['html', 'body', '.page', '.app-shell', '.workspace'].every(selector => {
                const owner = document.querySelector(selector);
                owner.scrollTop = 100;
                return owner.scrollTop === 0 && owner.scrollWidth <= owner.clientWidth + 1;
            });
        }""")
        # Paint real four-pixel stripes behind the panel without hiding its foreground.
        page.evaluate("""() => {
            const stripe = document.createElement('div');
            stripe.style.cssText = 'position:absolute;inset:0;pointer-events:none;background:' +
                'repeating-linear-gradient(90deg,black 0 4px,white 4px 8px)';
            document.querySelector('.sidebar').before(stripe);
        }""")
        region = {"x": 80, "y": height - 175, "width": 120, "height": 12}
        background = Image.open(BytesIO(page.screenshot(clip=region, scale="css"))).convert("L")
        low, high = background.getextrema()
        max_bleed = 9 if expected == "97%" else 18
        assert high - low <= max_bleed, (low, high)
        # Verify the sample really covers both black and white behind this layer.
        no_panel = page.add_style_tag(content=".sidebar { opacity: 0 !important; transition: none !important; }")
        expect(bar).to_have_css("opacity", "0")
        control = Image.open(BytesIO(page.screenshot(clip=region, scale="css"))).convert("L")
        no_panel.evaluate("el => el.remove()")
        low, high = control.getextrema()
        assert high - low >= 240, (low, high)
        title = Image.open(BytesIO(bar.locator("h1").screenshot(scale="css"))).convert("L")
        low, high = title.getextrema()
        assert high - low >= (170 if expected == "97%" else 120), (low, high)
        assert "blur(18px)" in bar.evaluate("el => getComputedStyle(el).backdropFilter")
        page.evaluate("window.CacheWaitModal.show({title:'Waiting', copy:'Working locally'})")
        dialog = page.locator("#cache_wait_modal .workspace-modal-dialog")
        expect(dialog).to_be_visible()
        assert dialog.evaluate("el => getComputedStyle(el).backgroundColor") == bar.evaluate(
            "el => getComputedStyle(el).backgroundColor"
        )
    finally:
        context.close()
