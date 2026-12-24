"""Verify that nested controls blur the live page outside their parent.

Code version: v1.0.2-codex.0
"""

from io import BytesIO

import pytest
from PIL import Image, ImageChops
from playwright.sync_api import expect

from tests import test_sidebar_e2e as sidebar
from tests import test_wechat_pagination_loading_e2e as pagination
from tests.frosted_glass import STRIPED_BACKGROUND, assert_frosted_glass


disposable_browser = sidebar.disposable_browser
sidebar_server_url = sidebar.sidebar_server_url
seeded_chatgpt_browser_server_url = sidebar.seeded_chatgpt_browser_server_url
wechat_pagination_server = pagination.wechat_pagination_server


def _covered_text_edges(page, clip, covered, *, blur):
    """Count sharp edges contributed by the underlying text alone."""
    style = "" if blur else """
        [role=listbox] { backdrop-filter: none !important; -webkit-backdrop-filter: none !important; }
    """
    # Each override starts a new transition even under the 1 ms reduced-motion rule.
    visible = page.screenshot(clip=clip, style=style, animations="disabled")
    style += f":is({covered}) {{ -webkit-text-fill-color: transparent !important; }}"
    hidden = page.screenshot(clip=clip, style=style, animations="disabled")
    text = ImageChops.difference(
        Image.open(BytesIO(visible)).convert("RGB"), Image.open(BytesIO(hidden)).convert("RGB")
    ).convert("L")
    edges = ImageChops.difference(
        text.crop((0, 0, text.width - 1, text.height)), text.crop((1, 0, text.width, text.height))
    )
    return sum(edges.histogram()[8:])


@pytest.mark.parametrize("property_name", ["backdrop-filter", "-webkit-text-fill-color"])
def test_glass_probe_samples_completed_transitions(disposable_browser, property_name):
    """Make the temporary screenshot styles transition for longer than a frame."""
    page = disposable_browser.new_page()
    try:
        page.set_content(f"""
            <style>
                section {{ position: absolute; inset: 0 auto auto 0; width: 240px; height: 80px; }}
                section, span {{ transition: {property_name} 10s linear; }}
                [role=listbox] {{ backdrop-filter: blur(12px); }}
            </style>
            <section id="covered"><span>Account details for the selected browser.</span></section>
            <section role="listbox"></section>
        """)
        clip = page.get_by_role("listbox").bounding_box()
        blurred = _covered_text_edges(page, clip, "#covered", blur=True)
        sharp = _covered_text_edges(page, clip, "#covered", blur=False)
        assert sharp > 100, (blurred, sharp)
        assert blurred < sharp / 4, (blurred, sharp)
    finally:
        page.close()


@pytest.mark.parametrize("scheme", ["light", "dark"])
@pytest.mark.parametrize(("path", "trigger", "covered"), [
    ("/settings#settings-general", '[aria-controls="settings_full_date_format_options"]',
     "#settings-general .field-help, #settings-general form + form label, #settings-general form + form button"),
    ("/settings/style-tokens", "[data-style-token-table-filter-trigger]",
     ".style-token-table-demo-surface tbody td"),
    ("/agent/edge/chatgpt", ".agent-browser-combobox button[aria-haspopup]", ".browser-session-status-card"),
    ("/agent/edge/chatgpt", ".agent-model-trigger", ".agent-prompt-input"),
    ("/jury/edge", "[data-jury-browser-trigger]", ".browser-session-status-card"),
    ("/cache/chatgpt/text/edge", '[data-role="browser-picker-trigger"]', ".browser-session-status-card"),
])
def test_select_blurs_the_form_text_it_covers(
    disposable_browser, sidebar_server_url, path, trigger, covered, scheme,
):
    context = disposable_browser.new_context(
        viewport={"width": 1280, "height": 970}, color_scheme=scheme, reduced_motion="reduce",
    )
    try:
        page = context.new_page()
        page.goto(sidebar_server_url + path)
        if covered == ".browser-session-status-card":
            expect(page.locator(f'{covered}:visible:not([aria-busy="true"])')).to_be_visible()
        page.evaluate("document.fonts.ready")
        if covered == ".agent-prompt-input":
            page.locator(covered).fill("Account details for the selected browser. " * 15)
        button = page.locator(trigger)
        button.evaluate("node => node.scrollIntoView({block: 'center', behavior: 'instant'})")
        button.click()
        menu = page.locator('[role="listbox"]:visible')
        expect(menu).to_have_css("backdrop-filter", "blur(12px)")
        menu.evaluate("node => Promise.allSettled(node.getAnimations().map(a => a.finished))")
        clip = menu.bounding_box()
        blurred = _covered_text_edges(page, clip, covered, blur=True)
        sharp = _covered_text_edges(page, clip, covered, blur=False)
        assert sharp > 100, (blurred, sharp)
        assert blurred < sharp / 4, (blurred, sharp)
        page.keyboard.press("Escape")
        expect(menu).to_have_count(0)
    finally:
        context.close()


def _assert_menu(page, menu, host):
    expect(menu).to_be_visible()
    expect(host).to_have_css("backdrop-filter", "none")
    expect(menu).to_have_css("backdrop-filter", "blur(12px)")
    # A sibling of the control must be visible through the menu, even beyond the control's box.
    menu.evaluate("""async (menu, background) => {
        await document.fonts.ready;
        await Promise.all(menu.getAnimations().map(animation => animation.finished));
        const host = menu.closest('.browser-pagination, .browser-search-control');
        const pattern = document.createElement('div');
        host.before(pattern);
        Object.assign(pattern.style, {
            position: 'absolute', inset: '0 auto auto 0', pointerEvents: 'none',
            background, zIndex: '0',
        });
        const origin = pattern.getBoundingClientRect();
        const box = menu.getBoundingClientRect();
        Object.assign(pattern.style, {
            left: (box.x - origin.x) + 'px', top: (box.y - origin.y) + 'px',
            width: box.width + 'px', height: box.height + 'px',
        });
    }""", STRIPED_BACKGROUND)
    assert_frosted_glass(page, menu)


@pytest.mark.parametrize(("width", "scheme"), [(1280, "light"), (390, "dark")])
def test_pagination_range_samples_outside_the_pill(
    disposable_browser, wechat_pagination_server, width, scheme
):
    context, page = pagination._open_pagination(disposable_browser, wechat_pagination_server, width=width)
    try:
        page.emulate_media(color_scheme=scheme)
        bar = page.get_by_role("navigation", name="Message pages")
        bar.get_by_role("button", name="Show earlier messages").click()
        _assert_menu(page, bar.get_by_role("menu"), bar)
        page.keyboard.press("Escape")
        expect(bar.get_by_role("menu")).to_be_hidden()
        expect(bar).to_have_css("backdrop-filter", "blur(12px)")
    finally:
        context.close()


@pytest.mark.parametrize(("width", "scheme"), [(1280, "light"), (390, "dark")])
def test_resource_search_and_dock_do_not_isolate_their_popovers(
    disposable_browser, seeded_chatgpt_browser_server_url, width, scheme
):
    context = disposable_browser.new_context(
        viewport={"width": width, "height": 844}, color_scheme=scheme, reduced_motion="reduce",
    )
    try:
        page = context.new_page()
        page.goto(
            f"{seeded_chatgpt_browser_server_url}/browser?view=text&source=chatgpt&session_view=1",
            wait_until="networkidle",
        )
        dock = page.locator(".sidebar-dock")
        expect(dock).to_have_css("backdrop-filter", "none")
        assert dock.evaluate("el => getComputedStyle(el, '::after').backdropFilter") == "blur(12px)"
        toggle = page.locator("#sidebar_toggle")
        if width == 390 and toggle.get_attribute("aria-expanded") == "true":
            toggle.click()
        page.locator("#browser_search_input").click()
        _assert_menu(page, page.locator("#browser_search_suggestions"), page.locator(".browser-search-control"))
    finally:
        context.close()
