"""The Mac key guide advances only after successful account-scoped checks.

Code version: v1.1.2-codex.0
"""

from __future__ import annotations

import json
import re
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest
from playwright.sync_api import expect

from tests import test_wechat_browser_e2e as fixtures


disposable_browser = fixtures.disposable_browser
wechat_server = fixtures.wechat_server
_DIALOG = "[data-wechat-key-guide]"
_TRIGGER = "[data-wechat-key-guide-open]"
_SOURCE_CHECK = "[data-wechat-key-guide-source-check]"
_SOURCE_STATUS = "[data-wechat-key-guide-source-status]"
_CHECK = "[data-wechat-key-guide-check]"
_STATUS = "[data-wechat-key-guide-status]"
_RETURN = "[data-wechat-key-guide-return]"
_SETUP_ENDPOINT = "**/api/browser/wechat/key-setup*"
_ACCOUNT = "wxid_account_a"
_SOURCE_READY = {"status": "source-ready", "account_id": _ACCOUNT, "directory": _ACCOUNT}


@pytest.fixture
def guide_state(monkeypatch):
    """Supply presentation states without touching any real key registry."""
    from app.web import wechat_key_guide

    state = {"status": "missing", "supported": True}

    def context(_service, account_ids=(), account_id=""):
        if not state["supported"]:
            return None
        return {"status": state["status"], "account_id": account_id}

    monkeypatch.setattr(wechat_key_guide, "key_guide_context", context)
    return state


def _url(server, account="wxid_account_a"):
    return server + "/browser?" + urlencode({
        "view": "text",
        "source": "wechat",
        "account": "account:" + account,
        "chat_kind": "group" if account == "wxid_account_a" else "direct",
    })


def _open(browser, server, *, width=1280, height=900, theme="light", initial_script=None):
    context = browser.new_context(
        viewport={"width": width, "height": height},
        color_scheme=theme,
        reduced_motion="reduce",
    )
    if initial_script:
        context.add_init_script(initial_script)
    page = context.new_page()
    mutations = []
    page.on("request", lambda request: mutations.append(request.url)
            if request.method == "POST" and "/wechat/" in request.url else None)
    page.goto(_url(server), wait_until="networkidle")
    return context, page, mutations


def _mock_setup_checks(page, *, source_reply=None, key_handler=None):
    """Keep native-source replies separate from subsequent registry checks."""
    def respond(route):
        query = parse_qs(urlsplit(route.request.url).query)
        assert query["account_id"] == [_ACCOUNT]
        if query.get("check") == ["source"]:
            route.fulfill(json=_SOURCE_READY if source_reply is None else source_reply)
        elif key_handler is not None:
            assert "check" not in query
            key_handler(route)
        else:
            route.fulfill(json={"status": "missing", "account_id": _ACCOUNT})

    page.route(_SETUP_ENDPOINT, respond)


def _verification_step(page):
    """Complete the source check before reaching the key check."""
    expect(page.locator(_CHECK)).to_be_hidden()
    page.locator(_SOURCE_CHECK).click()
    expect(page.locator(_CHECK)).to_be_visible()
    expect(page.locator(_RETURN)).to_be_hidden()


def test_delayed_close_keeps_the_readers_next_focus(disposable_browser, wechat_server, guide_state):
    context, page, _ = _open(disposable_browser, wechat_server)
    try:
        dialog = page.locator(_DIALOG)
        expect(dialog).to_be_visible()
        # Move before the queued close event, as a fast keyboard user can.
        dialog.evaluate("""dialog => new Promise(resolve => {
            dialog.addEventListener("close", () => resolve(), {once: true});
            dialog.querySelector("[data-wechat-key-guide-close]").click();
            document.getElementById("browser_search_input").focus();
        })""")
        expect(page.locator("#browser_search_input")).to_be_focused()
        expect(dialog).to_be_hidden()
    finally:
        context.close()


@pytest.mark.parametrize("width,height", [(1280, 900), (390, 844), (844, 390)])
@pytest.mark.parametrize("theme", ["light", "dark"])
def test_first_use_guide_is_centered_legible_and_keyboard_contained(
    disposable_browser, wechat_server, guide_state, tmp_path, width, height, theme,
):
    context, page, mutations = _open(
        disposable_browser, wechat_server, width=width, height=height, theme=theme,
    )
    try:
        dialog = page.locator(_DIALOG)
        expect(dialog).to_be_visible()
        geometry = dialog.evaluate("""async dialog => {
            await document.fonts.ready;
            await new Promise(resolve => requestAnimationFrame(resolve));
            const rect = dialog.getBoundingClientRect();
            const style = getComputedStyle(dialog);
            return {
                centerX: rect.left + rect.width / 2,
                centerY: rect.top + rect.height / 2,
                top: rect.top, left: rect.left, right: rect.right, bottom: rect.bottom,
                width: innerWidth, height: innerHeight,
                overflow: document.documentElement.scrollWidth - innerWidth,
                innerOverflow: dialog.scrollWidth - dialog.clientWidth,
                blur: style.backdropFilter,
                font: style.fontFamily,
                modal: dialog.matches(':modal'),
            };
        }""")
        assert geometry["modal"]
        assert abs(geometry["centerX"] - width / 2) <= 1
        assert abs(geometry["centerY"] - height / 2) <= 1
        assert geometry["left"] >= 8 and geometry["right"] <= width - 8
        assert geometry["top"] >= 8 and geometry["bottom"] <= height - 8
        assert geometry["overflow"] <= 1 and geometry["innerOverflow"] <= 1
        assert "blur(" in geometry["blur"]
        assert "Univers Next for HSBC" in geometry["font"]
        expect(dialog.get_by_role("button", name="Close key setup", exact=True)).to_be_visible()
        page.screenshot(path=tmp_path / f"wechat-key-guide-{width}-{theme}.png")
        for _ in range(12):
            page.keyboard.press("Tab")
            focus = dialog.evaluate("""dialog => ({
                contained: dialog.contains(document.activeElement),
                element: document.activeElement.outerHTML.slice(0, 200),
            })""")
            assert focus["contained"], focus
        assert mutations == []
    finally:
        context.close()


@pytest.mark.parametrize("width,height", [(844, 390), (627, 1040)])
def test_guide_keeps_footer_actions_visible_and_their_shadows_unclipped(
    disposable_browser, wechat_server, guide_state, tmp_path, width, height,
):
    context, page, mutations = _open(
        disposable_browser, wechat_server, width=width, height=height,
    )
    try:
        _mock_setup_checks(page)
        _verification_step(page)
        dialog = page.locator(_DIALOG)
        dialog.get_by_text("I already have a database key", exact=True).click()
        command = dialog.locator("pre")
        expect(command).to_be_visible()
        assert command.evaluate("node => getComputedStyle(node).cornerShape") in {"squircle", "superellipse(2)"}
        copy = dialog.get_by_role("button", name="Copy import command", exact=True)
        expect(copy).to_be_in_viewport()
        assert copy.evaluate("""button => {
            const ancestors = [button.closest('.wechat-key-guide-actions'), button.closest('dialog')];
            return !button.closest('.wechat-key-guide-body')
                && getComputedStyle(button).boxShadow !== 'none'
                && ancestors.every(node => getComputedStyle(node).overflow === 'visible');
        }""")
        page.locator(_CHECK).scroll_into_view_if_needed()
        page.screenshot(path=tmp_path / "wechat-key-guide-final-short.png")
        geometry = dialog.evaluate("""dialog => {
            const box = node => {
                const rect = node.getBoundingClientRect();
                const style = getComputedStyle(node);
                return {top: rect.top, bottom: rect.bottom, height: rect.height,
                    scrollTop: node.scrollTop, scrollHeight: node.scrollHeight,
                    maxHeight: style.maxHeight, rows: style.gridTemplateRows,
                    position: style.position, opacity: style.opacity};
            };
            return {dialog: box(dialog), body: box(dialog.querySelector('.wechat-key-guide-body')),
                close: box(dialog.querySelector('[data-wechat-key-guide-close]')),
                actions: box(dialog.querySelector('.wechat-key-guide-actions'))};
        }""")
        (tmp_path / "wechat-key-guide-final-short.json").write_text(json.dumps(geometry))
        expect(page.locator(_CHECK)).to_be_in_viewport()
        assert geometry["close"]["top"] >= 0, geometry
        assert geometry["close"]["bottom"] <= height, geometry
        expect(dialog.get_by_role("button", name="Close key setup", exact=True)).to_be_in_viewport()
        expect(dialog.get_by_role("button", name="Not now", exact=True)).to_be_in_viewport()
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        dialog.get_by_role("button", name="Not now", exact=True).click()
        expect(dialog).to_be_hidden()
        assert mutations == []
    finally:
        context.close()


@pytest.mark.parametrize("dismiss", ["close", "later", "escape"])
def test_dismissal_remembers_account_and_manual_reopen_restores_focus(
    disposable_browser, wechat_server, guide_state, dismiss,
):
    context, page, mutations = _open(disposable_browser, wechat_server)
    try:
        dialog = page.locator(_DIALOG)
        expect(dialog).to_be_visible()
        if dismiss == "escape":
            page.keyboard.press("Escape")
        else:
            label = "Close key setup" if dismiss == "close" else "Not now"
            dialog.get_by_role("button", name=label, exact=True).click()
        expect(dialog).to_be_hidden()
        expect(page.locator(_TRIGGER)).to_be_focused()
        page.reload(wait_until="networkidle")
        expect(dialog).to_be_hidden()
        page.locator(_TRIGGER).click()
        expect(dialog).to_be_visible()
        page.keyboard.press("Escape")
        expect(page.locator(_TRIGGER)).to_be_focused()
        assert mutations == []
    finally:
        context.close()


def test_first_use_is_separate_for_each_account(
    disposable_browser, wechat_server, guide_state,
):
    context, page, mutations = _open(disposable_browser, wechat_server)
    try:
        dialog = page.locator(_DIALOG)
        expect(dialog).to_be_visible()
        page.keyboard.press("Escape")
        page.goto(_url(wechat_server, "wxid_account_b"), wait_until="networkidle")
        expect(dialog).to_be_visible()
        page.keyboard.press("Escape")
        page.goto(_url(wechat_server), wait_until="networkidle")
        expect(dialog).to_be_hidden()
        assert mutations == []
    finally:
        context.close()


@pytest.mark.parametrize("width", [390, 1280])
def test_overview_requires_an_account_and_opens_the_picker(
    disposable_browser, wechat_server, guide_state, width,
):
    context, page, mutations = _open(disposable_browser, wechat_server, width=width)
    try:
        page.goto(f"{wechat_server}/browser?view=text&source=wechat", wait_until="networkidle")
        dialog = page.locator(_DIALOG)
        expect(dialog).to_be_visible()
        expect(page.locator(_SOURCE_CHECK)).to_be_hidden()
        expect(page.locator(_CHECK)).to_be_hidden()
        dialog.get_by_role("button", name="Choose account", exact=True).click()
        expect(dialog).to_be_hidden()
        picker = page.locator("label[for='browser_wechat_account'] [data-browser-filter-select-trigger]")
        expect(picker).to_be_visible()
        expect(picker).to_be_focused()
        assert mutations == []
    finally:
        context.close()


@pytest.mark.parametrize("status", ["configured", "unavailable"])
def test_configured_or_unreadable_setup_does_not_claim_first_use(
    disposable_browser, wechat_server, guide_state, status,
):
    guide_state["status"] = status
    context, page, mutations = _open(disposable_browser, wechat_server)
    try:
        expect(page.locator(_DIALOG)).to_be_hidden()
        expect(page.locator(_TRIGGER)).to_be_visible()
        page.locator(_TRIGGER).click()
        expect(page.locator(_DIALOG)).to_be_visible()
        assert mutations == []
    finally:
        context.close()


def test_unsupported_host_does_not_offer_mac_setup(
    disposable_browser, wechat_server, guide_state,
):
    guide_state["supported"] = False
    context, page, mutations = _open(disposable_browser, wechat_server)
    try:
        expect(page.locator(_TRIGGER)).to_have_count(0)
        expect(page.locator(_DIALOG)).to_have_count(0)
        assert mutations == []
    finally:
        context.close()


def test_recheck_recovers_from_error_without_starting_capture_or_refresh(
    disposable_browser, wechat_server, guide_state,
):
    context, page, mutations = _open(disposable_browser, wechat_server)
    attempts = []

    def respond(route):
        attempts.append(route.request.url)
        if len(attempts) == 1:
            route.fulfill(status=503, json={"error": "Setup is temporarily unavailable."})
        else:
            route.fulfill(json={"status": "configured", "account_id": "wxid_account_a"})

    try:
        _mock_setup_checks(page, key_handler=respond)
        _verification_step(page)
        page.locator(_CHECK).click()
        expect(page.locator(_STATUS)).to_contain_text(
            re.compile("unavailable|could not|try again", re.IGNORECASE)
        )
        expect(page.locator(_CHECK)).to_be_enabled()
        expect(page.locator(_RETURN)).to_be_hidden()
        page.locator(_CHECK).click()
        expect(page.locator(_RETURN)).to_be_visible()
        expect(page.locator(_CHECK)).to_be_hidden()
        assert len(attempts) == 2
        assert all("account_id=wxid_account_a" in url for url in attempts)
        assert mutations == []
        page.keyboard.press("Escape")
        expect(page.locator(_DIALOG)).to_be_hidden()
    finally:
        context.close()


@pytest.mark.parametrize("source_reply", [
    {"status": "source-missing", "account_id": _ACCOUNT},
    {"status": "source-ambiguous", "account_id": _ACCOUNT},
    {"status": "unavailable", "account_id": _ACCOUNT},
    {"status": "source-ready", "account_id": "wxid_account_b", "directory": "wxid_account_b"},
])
def test_unsuccessful_source_checks_keep_the_key_step_locked(
    disposable_browser, wechat_server, guide_state, source_reply,
):
    context, page, mutations = _open(disposable_browser, wechat_server)
    try:
        _mock_setup_checks(page, source_reply=source_reply)
        source_check = page.locator(_SOURCE_CHECK)
        expect(page.locator(_CHECK)).to_be_hidden()
        with page.expect_response(_SETUP_ENDPOINT):
            source_check.click()
        expect(source_check).to_be_enabled()
        expect(page.locator(_SOURCE_STATUS)).to_have_text(re.compile(r"\S"))
        expect(page.locator(_CHECK)).to_be_hidden()
        expect(page.locator(_RETURN)).to_be_hidden()
        assert mutations == []
    finally:
        context.close()


@pytest.mark.parametrize("key_reply", [
    {"status": "missing", "account_id": _ACCOUNT},
    {"status": "configured", "account_id": "wxid_account_b"},
])
def test_unsuccessful_key_checks_keep_the_return_step_locked(
    disposable_browser, wechat_server, guide_state, key_reply,
):
    context, page, mutations = _open(disposable_browser, wechat_server)
    try:
        _mock_setup_checks(page, key_handler=lambda route: route.fulfill(json=key_reply))
        _verification_step(page)
        key_check = page.locator(_CHECK)
        with page.expect_response(_SETUP_ENDPOINT):
            key_check.click()
        expect(key_check).to_be_enabled()
        expect(page.locator(_RETURN)).to_be_hidden()
        assert mutations == []
    finally:
        context.close()


def test_session_storage_preserves_dismissal_when_local_storage_is_denied(
    disposable_browser, wechat_server, guide_state,
):
    context, page, mutations = _open(
        disposable_browser, wechat_server,
        initial_script="""(() => {
            const local = window.localStorage;
            for (const method of ['getItem', 'setItem']) {
                const original = Storage.prototype[method];
                Storage.prototype[method] = function (...args) {
                    if (this === local) throw new DOMException('Storage denied', 'SecurityError');
                    return original.apply(this, args);
                };
            }
        })();""",
    )
    try:
        expect(page.locator(_DIALOG)).to_be_visible()
        page.keyboard.press("Escape")
        page.reload(wait_until="networkidle")
        expect(page.locator(_DIALOG)).to_be_hidden()
        page.locator(_TRIGGER).click()
        expect(page.locator(_DIALOG)).to_be_visible()
        assert mutations == []
    finally:
        context.close()


def test_close_aborts_source_check_and_reopened_guide_still_requires_it(
    disposable_browser, wechat_server, guide_state,
):
    context, page, mutations = _open(disposable_browser, wechat_server)
    held_routes = []
    try:
        page.route(_SETUP_ENDPOINT, lambda route: held_routes.append(route))
        source_check = page.locator(_SOURCE_CHECK)
        with page.expect_request(_SETUP_ENDPOINT):
            source_check.click()
        expect(source_check).to_be_disabled()
        page.keyboard.press("Escape")
        expect(page.locator(_DIALOG)).to_be_hidden()
        page.locator(_TRIGGER).click()
        held_routes[0].fulfill(json=_SOURCE_READY)
        expect(source_check).to_be_enabled()
        expect(page.locator(_CHECK)).to_be_hidden()
        expect(page.locator(_RETURN)).to_be_hidden()
        assert mutations == []
    finally:
        context.close()


def test_close_aborts_recheck_and_late_response_does_not_change_reopened_guide(
    disposable_browser, wechat_server, guide_state,
):
    context, page, mutations = _open(disposable_browser, wechat_server)
    held_routes = []
    try:
        _mock_setup_checks(page, key_handler=held_routes.append)
        _verification_step(page)
        with page.expect_request(_SETUP_ENDPOINT):
            page.locator(_CHECK).click()
        expect(page.locator(_CHECK)).to_be_disabled()
        page.keyboard.press("Escape")
        expect(page.locator(_DIALOG)).to_be_hidden()
        page.locator(_TRIGGER).click()
        _verification_step(page)
        held_routes[0].fulfill(json={"status": "configured", "account_id": "wxid_account_a"})
        expect(page.locator(_CHECK)).to_be_enabled()
        expect(page.locator(_RETURN)).to_be_hidden()
        assert mutations == []
    finally:
        context.close()
