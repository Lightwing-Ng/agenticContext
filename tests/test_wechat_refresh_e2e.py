"""WeChat refresh actions retain shared geometry, scope, and honest progress.

Code version: v1.13.1-codex.0
"""

from __future__ import annotations

from contextlib import closing
import sqlite3
from threading import Thread
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit

import pytest
from playwright.sync_api import expect
from werkzeug.serving import make_server

from tests import test_wechat_browser_e2e as wechat_fixtures
from tests import test_wechat_group_roster_routes as roster_fixtures


disposable_browser = wechat_fixtures.disposable_browser
wechat_server = wechat_fixtures.wechat_server
roster_app = roster_fixtures.roster_app
_STATUS_URL = "/api/browser/wechat/refresh/synthetic-refresh-status-identifier"
_BACKGROUND_URL = "/api/browser/wechat/refresh/synthetic-history-check-identifier"


@pytest.fixture
def refresh_keys(monkeypatch):
    """Expose only synthetic availability; no test reads a real database key."""
    from app.core.wechat_mac_refresh import WechatMacRefreshService

    state = {"available": True}
    monkeypatch.setattr(
        WechatMacRefreshService,
        "available",
        lambda *_args, **_kwargs: state["available"],
    )
    return state


@pytest.fixture
def roster_server(roster_app):
    server = make_server("127.0.0.1", 0, roster_app.app, threaded=True)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        roster_app.app.extensions["runtime_shutdown"]()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _open_chat(browser, server, *, width=1280, kind="group", official=False):
    context = browser.new_context(
        viewport={"width": width, "height": 937}, reduced_motion="reduce"
    )
    page = context.new_page()
    account = "account:wxid_account_b" if official else "account:wxid_account_a"
    if kind == "unclassified":
        account = "source:xlsx-3"
    parameters = {
        "view": "text",
        "source": "wechat",
        "account": account,
        "chat_kind": kind,
        "sort": "oldest",
        "session_view": "1",
    }
    page.goto(server + "/browser?" + urlencode(parameters), wait_until="networkidle")
    expect(page.locator("[data-wechat-conversation-refresh]")).to_have_count(0)
    title = "Official fixture" if official else "Same title"
    link = (
        page.locator("tr[data-chat-session-id] a[href*='session=']").first
        if kind == "unclassified"
        else page.get_by_role("link", name=title, exact=True)
    )
    destination = urlsplit(urljoin(server, link.get_attribute("href")))
    values = parse_qs(destination.query)
    values.update(session_page=["7"], page=["2"])
    page.goto(
        destination._replace(query=urlencode(values, doseq=True)).geturl(),
        wait_until="networkidle",
    )
    toggle = page.locator("#sidebar_toggle")
    if toggle.get_attribute("aria-expanded") == "true":
        toggle.click()
    return context, page


def _dismiss_key_guide(page):
    guide = page.get_by_role("dialog", name="Set up WeChat keys", exact=True)
    if guide.is_visible():
        guide.get_by_role("button", name="Close key setup", exact=True).click()
        expect(guide).to_be_hidden()


def test_account_refresh_marker_requires_current_health(disposable_browser, wechat_server):
    context = disposable_browser.new_context(reduced_motion="reduce")
    page = context.new_page()
    current_state = "live"
    accounts = []

    def status(route):
        accounts.append(parse_qs(urlsplit(route.request.url).query)["account_id"])
        if current_state:
            route.fulfill(json={"state": current_state})
        else:
            route.abort()

    page.route("**/api/browser/wechat/live/status?*", status)
    try:
        page.goto(wechat_server + "/browser?view=text&source=wechat&account=account:wxid_account_a&chat_kind=direct",
                  wait_until="networkidle")
        button = page.get_by_role("button", name="Refresh WeChat account", exact=True)
        marker = button.locator("[data-wechat-live-status-url]")
        expect(page.locator("[data-wechat-read-pending]")).to_have_count(0)
        expect(marker).to_be_visible()
        assert marker.evaluate("el => getComputedStyle(el, '::after').animationName") == "none"
        page.emulate_media(reduced_motion="no-preference")
        assert marker.evaluate("el => getComputedStyle(el, '::after').animationName") == "live-marker-breath"
        page.clock.install()
        current_state = "catching_up"
        page.evaluate("window.dispatchEvent(new Event('pagehide'))")
        expect(marker).to_be_hidden()
        page.evaluate("window.dispatchEvent(new PageTransitionEvent('pageshow', {persisted: true}))")
        expect(button).to_have_attribute("aria-description", "Live capture is catching up.")
        expect(marker).to_be_hidden()
        current_state = "live"
        page.clock.run_for(1_001)
        expect(marker).to_be_visible()
        current_state = None
        page.clock.run_for(10_001)
        expect(marker).to_be_hidden()
        assert len(accounts) >= 4 and all(account == ["wxid_account_a"] for account in accounts)
    finally:
        context.close()


def test_live_updates_are_announced_without_extra_navigation(disposable_browser, wechat_server, refresh_keys):
    context, page = _open_chat(disposable_browser, wechat_server, width=651)
    try:
        requests = []
        page.on("request", lambda request: requests.append((request.method, request.url)))
        button = page.get_by_role("button", name="Refresh chat history", exact=True)
        marker = button.locator("[data-wechat-live-status-url]")
        original_url = page.url
        links = page.locator('.wechat-conversation-labels a, a[href*="live_after="]')
        expect(links).to_have_count(0)
        view = parse_qs(urlsplit(marker.get_attribute("data-wechat-live-status-url")).query)["view_id"][0]

        def status(route):
            token = parse_qs(urlsplit(route.request.url).query)["view_id"][0]
            route.fulfill(json={"state": "live", "updates": token == view})

        page.route("**/api/browser/wechat/live/status?*", status)
        page.evaluate("window.dispatchEvent(new Event('pagehide'))")
        page.evaluate("window.dispatchEvent(new PageTransitionEvent('pageshow', {persisted: true}))")
        expect(marker).to_be_visible()
        expect(button).to_have_attribute("aria-description", "Live capture is up to date for this account. "
                                        "This chat has updates. Refresh syncs recent messages and recalls first, "
                                        "then checks the full history in the background.")
        assert "This chat has updates." in button.get_attribute("title")
        expect(links).to_have_count(0)
        assert page.url == original_url
        assert not any(method == "POST" and "/wechat/refresh" in url for method, url in requests)
    finally:
        context.close()


@pytest.mark.parametrize(
    ("available", "kind", "official", "expected"),
    [
        (True, "direct", False, True),
        (True, "group", False, True),
        (False, "direct", False, False),
        (False, "group", False, False),
        (True, "direct", True, False),
        (True, "unclassified", False, False),
    ],
)
def test_refresh_is_visible_only_for_configured_private_and_group_chats(
    disposable_browser, wechat_server, refresh_keys, available, kind, official, expected
):
    refresh_keys["available"] = available
    context, page = _open_chat(
        disposable_browser, wechat_server, kind=kind, official=official
    )
    try:
        refresh = page.get_by_role("button", name="Refresh chat history", exact=True)
        expect(refresh).to_have_count(1 if expected else 0)
        if expected:
            expect(refresh).to_be_visible()
        expect(page.get_by_role("link", name="Export conversation as CSV", exact=True)).to_be_visible()
    finally:
        context.close()


@pytest.mark.parametrize("width", [1280, 390])
def test_refresh_requires_verified_identity_even_with_configured_keys(
    disposable_browser, roster_server, roster_app, monkeypatch, width,
):
    service = roster_app.app.extensions["wechat_mac_refresh"]
    monkeypatch.setattr(service, "platform", "darwin")
    monkeypatch.setattr(service.registry, "references", lambda owner: [object()] if owner == roster_app.owner else [])
    history = roster_fixtures.wechat_archive_path(roster_app.store)
    address = roster_server + "/browser?" + urlencode({
        "view": "text", "source": "wechat", "account": "account:" + roster_app.owner,
        "chat_kind": "direct", "session": roster_app.direct,
    })
    context = disposable_browser.new_context(viewport={"width": width, "height": 844}, reduced_motion="reduce")
    page = context.new_page()
    try:
        page.goto(address, wait_until="networkidle")
        refresh = page.get_by_role("button", name="Refresh chat history", exact=True)
        expect(refresh).to_have_count(1)
        with closing(sqlite3.connect(history)) as connection, connection:
            connection.execute("UPDATE partitions SET identity_status='Source account unconfirmed'")
        page.goto(address, wait_until="networkidle")
        expect(page.get_by_text("A synthetic private message", exact=True)).to_be_visible()
        expect(page.locator("[data-wechat-conversation-refresh]")).to_have_count(0)
        response = context.request.post(
            roster_server + "/api/browser/wechat/refresh", data={"session_id": roster_app.direct},
        )
        assert response.status == 409
        assert "verified private or group conversation" in response.json()["error"]
    finally:
        context.close()


@pytest.mark.parametrize("width", [1680, 1280, 735, 390, 320])
def test_refresh_keeps_shared_geometry_and_does_not_open_the_export_menu(
    disposable_browser, wechat_server, refresh_keys, width
):
    context, page = _open_chat(disposable_browser, wechat_server, width=width)
    try:
        refresh = page.get_by_role("button", name="Refresh chat history", exact=True)
        share = page.get_by_role("link", name="Export conversation as CSV", exact=True)
        menu = page.get_by_role("menu", name="Export conversation", exact=True)
        refresh.hover()
        expect(menu).to_be_hidden()
        refresh.focus()
        expect(refresh).to_be_focused()
        expect(menu).to_be_hidden()
        geometry = page.evaluate("""async () => {
            await document.fonts.ready;
            await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
            const bounds = selector => {
                const box = document.querySelector(selector).getBoundingClientRect();
                return {left: box.left, right: box.right, top: box.top,
                    width: box.width, height: box.height,
                    x: box.left + box.width / 2, y: box.top + box.height / 2};
            };
            return {
                refresh: bounds('[data-wechat-conversation-refresh]'),
                glyph: bounds('[data-wechat-conversation-refresh] .wechat-refresh-icon'),
                share: bounds('.wechat-conversation-share'),
                theme: bounds('#global_theme_toggle'),
                search: bounds('.browser-search-control'),
                scopeRemove: bounds('.browser-search-session-tag > button'),
                input: bounds('#browser_search_input'),
                inputPadding: parseFloat(getComputedStyle(document.getElementById('browser_search_input')).paddingLeft)
                    + parseFloat(getComputedStyle(document.getElementById('browser_search_input')).paddingRight),
                gap: parseFloat(getComputedStyle(document.documentElement)
                    .getPropertyValue('--layout-global-action-gap')),
                mask: getComputedStyle(document.querySelector('[data-wechat-conversation-refresh] .wechat-refresh-icon')).maskImage,
                overflow: document.documentElement.scrollWidth - innerWidth,
            };
        }""")
        assert [geometry["refresh"]["width"], geometry["refresh"]["height"]] == [32, 32]
        assert [geometry["glyph"]["width"], geometry["glyph"]["height"]] == [18, 18]
        assert geometry["mask"].endswith('/square.and.arrow.down.on.square.svg")')
        assert geometry["share"]["left"] - geometry["refresh"]["right"] == pytest.approx(
            geometry["gap"], abs=1
        ), geometry
        assert geometry["refresh"]["y"] == pytest.approx(geometry["share"]["y"], abs=1), geometry
        search_cap = geometry["search"]["right"] - geometry["search"]["height"] / 2
        assert search_cap == pytest.approx(geometry["theme"]["x"], abs=1), geometry
        assert geometry["search"]["left"] - geometry["share"]["right"] == pytest.approx(
            geometry["gap"], abs=1
        ), geometry
        assert geometry["scopeRemove"]["left"] >= geometry["search"]["left"], geometry
        assert geometry["scopeRemove"]["right"] <= geometry["input"]["left"], geometry
        assert geometry["input"]["width"] > geometry["inputPadding"], geometry
        assert geometry["input"]["right"] <= geometry["search"]["right"], geometry
        assert geometry["overflow"] <= 1, geometry
        page.keyboard.press("Tab")
        expect(share).to_be_focused()
        if width <= 900:
            page.locator("#sidebar_toggle").click()
            expect(page.locator("#sidebar_toggle")).to_have_attribute("aria-expanded", "true")
            expect(refresh).to_be_hidden()
            expect(share).to_be_hidden()
            expect(page.locator("#global_theme_toggle")).to_be_visible()
            page.locator("#sidebar_toggle").click()
            expect(refresh).to_be_visible()
            expect(share).to_be_visible()
    finally:
        context.close()


def test_refresh_shows_immediate_progress_and_sends_only_one_pending_request(
    disposable_browser, wechat_server, refresh_keys
):
    context, page = _open_chat(disposable_browser, wechat_server)
    pending = []
    try:
        refresh = page.locator("[data-wechat-conversation-refresh]")
        endpoint = refresh.get_attribute("data-wechat-refresh-url")
        session_id = refresh.get_attribute("data-wechat-session-id")
        page.route(urljoin(wechat_server, endpoint), lambda route: pending.append(route))
        refresh.click(no_wait_after=True)
        expect(refresh).to_be_disabled()
        expect(refresh).to_have_attribute("aria-busy", "true")
        modal = page.locator("#cache_wait_modal")
        expect(modal).to_be_visible()
        expect(page.locator("#cache_wait_modal_title")).to_have_text("Refreshing chat history")
        expect(modal.get_by_role("progressbar")).to_have_count(0)
        refresh.evaluate("button => button.dispatchEvent(new MouseEvent('click', {bubbles:true}))")
        assert len(pending) == 1
        request = pending[0].request
        assert request.method == "POST"
        assert request.post_data_json == {"session_id": session_id}
        pending.pop().fulfill(status=503, json={"error": "The test source is unavailable."})
        expect(refresh).to_be_enabled()
        expect(page.locator("#cache_wait_modal")).to_be_hidden()
    finally:
        for route in pending:
            route.abort()
        context.close()


def _incremental_routes(page, server, start, background):
    starts = []
    refresh = page.locator("[data-wechat-conversation-refresh]")

    def post(route):
        starts.append((route.request.method, route.request.post_data_json))
        route.fulfill(status=202, json=dict(start))

    page.route(urljoin(server, refresh.get_attribute("data-wechat-refresh-url")), post)
    page.route("**" + _BACKGROUND_URL, lambda route: route.fulfill(json=dict(background)))
    page.route("**/api/cache/activity", lambda route: route.fulfill(json={"tasks": []}))
    return starts


def test_live_sync_rejects_external_background_status_and_keeps_the_chat_readable(
    disposable_browser, wechat_server, refresh_keys,
):
    context, page = _open_chat(disposable_browser, wechat_server, width=390)
    pending, external = [], []
    try:
        page.route("**/api/browser/wechat/live/status?*", lambda route: route.fulfill(json={"state": "live"}))
        page.route("https://invalid.example/**", lambda route: (external.append(route.request.url), route.abort()))
        page.reload(wait_until="domcontentloaded")
        refresh = page.locator("[data-wechat-conversation-refresh]")
        expect(refresh.locator("[data-wechat-live-status-url]")).to_be_visible()
        endpoint = urljoin(wechat_server, refresh.get_attribute("data-wechat-refresh-url"))
        page.route(endpoint, lambda route: pending.append(route))
        refresh.click()
        expect(page.locator("#cache_wait_modal")).to_contain_text("Syncing recent messages and recalls.")
        with page.expect_request(lambda req: req.is_navigation_request() and "live_after=" in req.url):
            pending.pop().fulfill(status=202, json={
                "state": "succeeded", "incremental": True,
                "background_status_url": "https://invalid.example" + _BACKGROUND_URL,
            })
        expect(page.locator("[data-wechat-refresh-copy]")).to_contain_text(
            "The status of the background history check is unavailable."
        )
        expect(page.locator('[data-task-id="wechat:history-check"]')).to_have_count(0)
        expect(refresh).to_be_enabled()
        assert not external
    finally:
        for route in pending:
            route.abort()
        context.close()


def test_older_incremental_notice_omits_a_placeholder_total_and_navigation(
    disposable_browser, wechat_server, refresh_keys,
):
    context, page = _open_chat(disposable_browser, wechat_server)
    try:
        page.evaluate("""() => {
            const url = new URL(location.href);
            url.searchParams.delete('page');
            history.replaceState({
                ...history.state,
                agenticContextWechatRefreshV1: {
                    version: 1, url: url.href, added: 0, total: 0, member_snapshot: "saved",
                },
            }, "", url.href);
        }""")
        page.reload(wait_until="networkidle")
        expect(page.locator("[data-chat-message-id]").first).to_be_visible()
        banner = page.locator("[data-wechat-refresh-banner]")
        expect(banner.get_by_role("listitem")).to_have_text(["Member snapshot saved."])
        expect(banner.get_by_role("link")).to_have_count(0)
    finally:
        context.close()


@pytest.mark.parametrize("legacy", [False, True])
def test_incremental_sync_keeps_the_transcript_readable_while_a_changed_source_is_rechecked(
    disposable_browser, wechat_server, refresh_keys, legacy,
):
    context, page = _open_chat(disposable_browser, wechat_server, width=651)
    try:
        original = page.url
        starts = _incremental_routes(
            page, wechat_server,
            {"state": "succeeded", "incremental": True, "background_status_url": _BACKGROUND_URL},
            {"state": "running", "phase": "checking"},
        )
        token = "synthetic-read-task-before-changes"
        retry = "synthetic-read-task-after-changes"
        path = "/api/browser/wechat/read/"
        requests = []
        updated = {"state": "running", "task_id": retry, "status_url": path + retry}

        def prepare(route):
            if route.request.is_navigation_request():
                route.continue_()
            elif legacy:
                route.fulfill(content_type="text/html", body=(
                    f'<div data-wechat-read-pending data-state="running" data-task-id="{token}" '
                    f'data-status-url="{path}{token}"></div>'
                ))
            else:
                route.fulfill(json={"state": "running", "task_id": token, "status_url": path + token})

        def progress(route):
            requests.append(route.request.method)
            route.fulfill(json=updated if route.request.method == "POST" else {
                "state": "failed", "reason": "source_generation_changed",
                "task_id": token, "status_url": path + token,
            })

        page.route("**/browser?*live_after=*", prepare)
        page.route("**" + path + token, progress)
        page.route("**" + path + retry, lambda route: route.fulfill(json=updated))
        with page.expect_request("**" + path + retry):
            page.locator("[data-wechat-conversation-refresh]").click()
        assert requests == ["GET", "POST"]
        assert page.url == original
        expect(page.locator("#cache_wait_modal")).to_be_hidden()
        expect(page.locator("[data-wechat-refresh-copy]")).to_contain_text("You can keep reading.")
        expect(page.locator("[data-chat-message-id]").first).to_be_visible()
        with page.expect_request(lambda req: req.is_navigation_request() and "live_after=" in req.url):
            updated["state"] = "succeeded"
        expect(page.locator("[data-wechat-live-page]")).to_have_count(1)
        assert len(starts) == 1
    finally:
        context.close()


def test_incremental_sync_resumes_foreground_then_tracks_background_without_another_post(
    disposable_browser, wechat_server, refresh_keys,
):
    context, page = _open_chat(disposable_browser, wechat_server, width=651)
    try:
        refresh = page.locator("[data-wechat-conversation-refresh]")
        session = refresh.get_attribute("data-wechat-session-id")
        view = refresh.get_attribute("data-wechat-refresh-live-view")
        foreground = {"state": "running", "phase": "syncing", "status_url": _STATUS_URL}
        background = {"state": "running", "phase": "queued"}
        starts = _incremental_routes(page, wechat_server, foreground, background)
        page.route("**" + _STATUS_URL, lambda route: route.fulfill(json=dict(foreground)))
        modal = page.locator("#cache_wait_modal")
        refresh.click()
        expect(modal).to_contain_text("Syncing recent messages and recalls.")
        expect(modal.get_by_role("progressbar")).to_have_count(0)
        expect(refresh).to_be_disabled()
        refresh.dispatch_event("click")
        foreground.update(phase="members")
        page.reload(wait_until="domcontentloaded")
        expect(modal).to_contain_text("Saving the local group member snapshot.")
        with page.expect_request(lambda req: req.is_navigation_request() and "live_after=" in req.url) as nav:
            foreground.update(state="succeeded", incremental=True, background_status_url=_BACKGROUND_URL,
                              member_snapshot="saved")
        assert parse_qs(urlsplit(nav.value.url).query)["live_after"] == [view]
        expect(page.locator("[data-wechat-live-page]")).to_have_count(1)
        expect(modal).to_be_hidden()
        expect(refresh).to_be_enabled()
        banner = page.locator("[data-wechat-refresh-banner]")
        expect(banner).to_contain_text("Recent messages synced")
        expect(banner).to_contain_text("Member snapshot saved.")
        expect(banner).not_to_contain_text("No new messages")
        expect(banner).not_to_contain_text("0 messages")
        assert "live_after" not in page.url
        assert starts == [("POST", {"session_id": session})]

        trigger = page.locator("[data-cache-activity-trigger]")
        task = page.locator('[data-task-id="wechat:history-check"]')
        trigger.click()
        expect(task).to_contain_text("Background chat history check")
        expect(task).to_have_attribute("data-task-state", "queued")
        expect(task.get_by_role("progressbar")).to_have_count(0)
        background.update(phase="reading", parts_total=100_000_000, parts_completed=99_999_999)
        meter = task.get_by_role("progressbar")
        expect(meter).to_have_attribute("aria-valuenow", "99.99")
        expect(meter).to_have_attribute("aria-valuetext", "99,999,999 / 100,000,000 sources processed (99%)")
        expect(task).to_contain_text("(99%)")
        assert meter.evaluate("el => el.firstElementChild.offsetWidth < el.offsetWidth")
        background.update(phase="saving", parts_completed=100_000_000)
        expect(task).to_contain_text("Saving verified changes.")
        expect(meter).to_be_hidden()
        expect(modal).to_be_hidden()
        page.reload(wait_until="domcontentloaded")
        expect(refresh).to_be_enabled()
        expect(task).to_have_count(1)
        assert starts == [("POST", {"session_id": session})]
        with page.expect_request(lambda req: req.is_navigation_request() and "live_after=" in req.url):
            refresh.click(no_wait_after=True)
        expect(page.locator("[data-wechat-live-page]")).to_have_count(1)
        expect(refresh).to_be_enabled()
        expect(task).to_have_count(1)
        assert starts == [("POST", {"session_id": session})] * 2
        page.evaluate("window.samePage = true")
        background.update(state="succeeded", phase="complete", partial=True, conflicts=1, total=106)
        expect(banner).to_contain_text("Background history check completed with gaps")
        expect(banner).to_contain_text("1 source record conflicted with saved messages.")
        expect(task).to_have_count(0)
        expect(modal).to_be_hidden()
        assert page.evaluate("window.samePage")
        page.reload(wait_until="domcontentloaded")
        expect(task).to_have_count(0)
        assert len(starts) == 2
    finally:
        context.close()


@pytest.mark.parametrize(("mode", "terminal", "heading"), [
    ("earlier", {"state": "failed", "message": "The local source changed."}, "Background history check failed"),
    ("anchor", {"state": "interrupted", "publication_unknown": False}, "Background history check interrupted"),
    ("search", {"state": "interrupted"}, "Background history check status unavailable"),
])
def test_incremental_refresh_retains_the_reading_position_and_reports_background_errors(
    disposable_browser, wechat_server, refresh_keys, mode, terminal, heading,
):
    context, page = _open_chat(disposable_browser, wechat_server)
    pending = []
    try:
        original = urlsplit(page.url)
        values = parse_qs(original.query)
        if mode == "search":
            values["q"] = ["group"]
        if mode != "anchor":
            values["page"] = ["1"]
        fragment = page.locator("[data-chat-message-id][id]").last.get_attribute("id") if mode == "anchor" else ""
        page.goto(original._replace(query=urlencode(values, doseq=True), fragment=fragment).geturl(),
                  wait_until="networkidle")
        refresh = page.locator("[data-wechat-conversation-refresh]")
        view = refresh.get_attribute("data-wechat-refresh-live-view")
        port = page.locator("[data-wechat-resources] [data-chat-scrollport]")
        if not fragment:
            port.evaluate("el => { el.scrollTop = 640; }")
            assert port.evaluate("el => el.scrollTop") == 640
        foreground = {"state": "succeeded", "incremental": True, "background_status_url": _BACKGROUND_URL}
        background = {"state": "running", "phase": "checking"} if mode == "search" else terminal
        starts = _incremental_routes(page, wechat_server, foreground, background)
        title = page.locator("[data-wechat-refresh-title]")
        if mode == "earlier":
            # Allow the browser to anchor the restored transcript before the fonts reflow it.
            page.route("**/static/fonts/*.ttf", lambda route: pending.append(route))
        elif mode == "search":
            # Let the JSON preflight finish, then hold the replacement document.
            page.route("**/browser?*live_after=*", lambda route: (
                pending.append(route) if route.request.is_navigation_request() else route.continue_()
            ))
            # Locator assertions wait for navigation, so observe the outgoing page before clicking.
            title.evaluate("""element => {
                new MutationObserver(() => console.debug('outgoing-title:' + element.textContent))
                    .observe(element, {childList: true});
            }""")
        with page.expect_event("domcontentloaded"):
            with page.expect_request(lambda req: req.is_navigation_request() and "live_after=" in req.url) as nav:
                refresh.click(no_wait_after=True)
            if mode == "search":
                # Both documents must report a check that finishes during navigation.
                with page.expect_console_message(lambda msg: msg.text == "outgoing-title:" + heading, timeout=5_000):
                    background.update(terminal)
                pending.pop().continue_()
        params = parse_qs(urlsplit(nav.value.url).query)
        assert params == {**values, "live_stay": ["1"], "live_after": [view]}
        expect(refresh).to_be_enabled()
        expect(title).to_have_text(heading)
        if mode == "earlier":
            assert pending and page.evaluate("document.fonts.status") == "loading"
            page.unroute("**/static/fonts/*.ttf")
            while pending:
                pending.pop().continue_()
            page.evaluate("""async () => {
                await document.fonts.ready;
                await new Promise(requestAnimationFrame);
                await new Promise(requestAnimationFrame);
            }""")
        assert parse_qs(urlsplit(page.url).query) == values and urlsplit(page.url).fragment == fragment
        if not fragment:
            assert port.evaluate("el => el.scrollTop") == pytest.approx(640, abs=1)
        else:
            expect(page.locator("#" + fragment)).to_be_in_viewport()
        expect(page.locator("#cache_wait_modal")).to_be_hidden()
        expect(page.locator('[data-task-id="wechat:history-check"]')).to_have_count(0)
        assert len(starts) == 1
    finally:
        for route in pending:
            route.abort()
        context.close()


@pytest.mark.parametrize("stage", ["start", "status"])
def test_refresh_failure_restores_the_action_and_shows_a_shared_error_notice(
    disposable_browser, wechat_server, refresh_keys, stage
):
    context, page = _open_chat(disposable_browser, wechat_server)
    try:
        refresh = page.get_by_role("button", name="Refresh chat history", exact=True)
        endpoint = refresh.get_attribute("data-wechat-refresh-url")
        original_url = page.url
        error = "The synthetic source could not be refreshed."
        if stage == "start":
            page.route(urljoin(wechat_server, endpoint), lambda route: route.fulfill(
                status=409, json={"error": error}
            ))
        else:
            page.route(urljoin(wechat_server, endpoint), lambda route: route.fulfill(
                status=202,
                json={"state": "running", "status_url": _STATUS_URL},
            ))
            page.route("**" + _STATUS_URL, lambda route: route.fulfill(
                json={"state": "failed", "message": error}
            ))
        refresh.click()
        banner = page.locator("[data-wechat-refresh-banner]")
        expect(banner).to_be_visible()
        classes = banner.get_attribute("class").split()
        assert "error" in classes and "notice" not in classes
        expect(banner.locator("[data-wechat-refresh-copy]")).to_have_text(error)
        expect(page.locator("#cache_wait_modal")).to_be_hidden()
        expect(refresh).to_be_enabled()
        expect(refresh).not_to_have_attribute("aria-busy", "true")
        expect(refresh).to_have_attribute("title", "Refresh chat history")
        assert page.url == original_url
        banner.hover()
        banner.get_by_role("button", name="Close refresh result", exact=True).click()
        expect(banner).to_be_hidden()
    finally:
        context.close()


def test_queued_refresh_waits_across_reload_and_starts_without_resubmitting(
    disposable_browser, wechat_server, refresh_keys,
):
    context, page = _open_chat(disposable_browser, wechat_server)
    snapshot = {"state": "running", "phase": "queued"}
    starts = []
    try:
        refresh = page.locator("[data-wechat-conversation-refresh]")
        endpoint = urljoin(wechat_server, refresh.get_attribute("data-wechat-refresh-url"))
        def start(route):
            starts.append(route.request.method)
            route.fulfill(status=202, json={**snapshot, "status_url": _STATUS_URL})

        page.route(endpoint, start)
        page.route("**" + _STATUS_URL, lambda route: route.fulfill(json=dict(snapshot)))
        page.route("**/api/cache/activity", lambda route: route.fulfill(json={"tasks": []}))
        page.clock.install()
        refresh.click()
        modal = page.get_by_role("dialog", name="Refreshing chat history")
        copy = modal.locator("#cache_wait_modal_copy")
        queued = "This refresh is queued. It will start automatically after earlier refreshes finish saving."
        expect(copy).to_have_text(queued)
        expect(modal.get_by_role("listitem")).to_have_count(0)
        expect(modal.get_by_role("progressbar")).to_have_count(0)
        page.clock.fast_forward(3 * 60 * 60 * 1_000)
        page.reload(wait_until="domcontentloaded")
        expect(copy).to_have_text(queued)
        snapshot.update(phase="reading", parts_total=2, part_current=1)
        expect(copy).to_have_text("Reading chat sources.")
        expect(modal.get_by_role("progressbar")).to_be_visible()
        expect(refresh).to_be_disabled()
        assert starts == ["POST"]
    finally:
        context.close()


@pytest.mark.parametrize(("width", "height"), [(1280, 937), (641, 832), (390, 844), (320, 667)])
def test_membership_history_keeps_records_and_source_notes_reachable(
    disposable_browser, roster_server, roster_app, refresh_keys, width, height,
):
    primary = roster_fixtures.source(roster_app.owner)
    roster_fixtures.merge(roster_app.store, [primary], [
        roster_fixtures._record(primary, n, f'You changed the group name to "Room {n}"')
        for n in range(20, 32)
    ], snapshot="membership-layout")
    roster_app.repository.save(roster_app.state["snapshot"])
    roster_app.repository.save(roster_fixtures.snapshot(
        *((f"wxid_member_{n:012d}", f"Member {n}") for n in range(24)),
        account=roster_app.owner, peer=roster_fixtures.ROOM, observed_at=roster_fixtures.LATE,
    ))
    context = disposable_browser.new_context(
        viewport={"width": width, "height": height}, reduced_motion="reduce",
    )
    page = context.new_page()
    try:
        page.goto(roster_server + "/browser?" + urlencode({
            "view": "text", "source": "wechat", "account": "account:" + roster_app.owner,
            "chat_kind": "group", "session": roster_app.group,
        }), wait_until="networkidle")
        _dismiss_key_guide(page)
        history = page.locator(".wechat-group-membership-history")
        history.locator(":scope > summary").click()
        panel = page.get_by_role("region", name="Membership records", exact=True)
        about = panel.locator("summary")
        expect(about).to_contain_text("25 records · 2 saved snapshots")
        expect(panel.locator("tbody tr")).to_have_count(25)
        expect(panel.locator("tbody tr").nth(2 if width >= 641 else 0)).to_be_in_viewport(ratio=1)
        assert panel.evaluate("node => node.scrollWidth <= node.clientWidth")
        about.click()
        expect(panel.get_by_text("Snapshot dates show", exact=False)).to_be_visible()
        about.click()
        panel.press("End")
        expect(panel.locator("tbody tr").last).to_be_in_viewport(ratio=1)
        expect(panel.get_by_role("columnheader", name="Member", exact=True)).to_be_in_viewport(ratio=1)
        panel.press("Home")
        expect(about).to_be_in_viewport(ratio=1)
        page.locator(".wechat-group-name-history > summary").click()
        expect(panel).to_be_in_viewport()
        if width >= 641:
            expect(panel).to_be_in_viewport(ratio=1)
            expect(page.locator("[data-chat-scrollport]")).to_be_in_viewport(ratio=1)
        assert roster_app.state["calls"] == []
    finally:
        context.close()


@pytest.mark.parametrize(
    ("state", "member_snapshot", "title", "snapshot_copy"),
    [
        ("succeeded", "saved", "Chat history refreshed", "Member snapshot saved."),
        ("succeeded", "unavailable", "Chat history refreshed", "Local member list unavailable."),
        ("succeeded", "failed", "Chat history refreshed", "Member snapshot could not be saved."),
        ("failed", "saved", "Unable to refresh chat history", "Member snapshot saved."),
    ],
)
def test_group_refresh_shows_member_snapshot_outcome_after_reload(
    disposable_browser, roster_server, roster_app, refresh_keys,
    state, member_snapshot, title, snapshot_copy,
):
    context = disposable_browser.new_context(reduced_motion="reduce")
    page = context.new_page()
    destination = roster_server + "/browser?" + urlencode({
        "view": "text", "source": "wechat", "account": "account:" + roster_app.owner,
        "chat_kind": "group", "session": roster_app.group, "page": 1,
    })
    status_url = _STATUS_URL
    message_failure = "The test chat history could not be refreshed."
    requests = []
    try:
        page.goto(destination, wait_until="networkidle")
        _dismiss_key_guide(page)
        toggle = page.locator("#sidebar_toggle")
        if toggle.get_attribute("aria-expanded") == "true":
            toggle.click()
        refresh = page.get_by_role("button", name="Refresh chat history", exact=True)
        history = page.locator(".wechat-group-membership-history")
        history.locator("summary").first.click()
        expect(history).to_have_attribute("open", "")
        expect(history.get_by_text("Use Refresh chat history to save the local member list.")).to_be_visible()
        expect(page.get_by_role("button", name="Save member snapshot", exact=True)).to_have_count(0)

        def start(route):
            requests.append((route.request.method, route.request.post_data_json))
            route.fulfill(status=202, json={"state": "running", "status_url": status_url})

        def reject_standalone_capture(route):
            requests.append((route.request.method, route.request.url))
            route.abort()

        def finish(route):
            if member_snapshot == "saved":
                roster_app.repository.save(roster_app.state["snapshot"])
            route.fulfill(json={
                "state": state,
                "added": 0,
                "total": 1,
                "member_snapshot": member_snapshot,
                "message": message_failure,
            })

        endpoint = refresh.get_attribute("data-wechat-refresh-url")
        page.route(urljoin(roster_server, endpoint), start)
        page.route("**/browser/wechat/group-roster", reject_standalone_capture)
        page.route("**" + status_url, finish)
        with page.expect_navigation(wait_until="domcontentloaded"):
            refresh.click(no_wait_after=True)

        assert page.url == destination
        assert requests == [("POST", {"session_id": roster_app.group})]
        roster = page.locator("#wechat_group_roster")
        expect(roster).to_have_attribute(
            "data-wechat-group-roster", "ready" if member_snapshot == "saved" else "absent"
        )
        banner = page.locator("[data-wechat-refresh-banner]")
        expect(banner).to_be_visible()
        expect(banner.locator("[data-wechat-refresh-title]")).to_have_text(title)
        message_copy = (
            message_failure if state == "failed"
            else "No new messages found. The conversation contains 1 message."
        )
        expect(banner.locator("[data-wechat-refresh-copy]")).to_have_text(
            f"{message_copy} {snapshot_copy}"
        )
    finally:
        context.close()


@pytest.mark.parametrize(
    ("added", "upgraded", "reparsed", "summary"),
    [
        (1234, 0, 0, "Added 1,234 messages. The conversation now contains 5,678 messages."),
        (1234, 6, 0, "Added 1,234 messages. Restored 6 message placeholders. The conversation now contains 5,678 messages."),
        (0, 0, 4, "Repaired details for 4 messages. The conversation contains 5,678 messages."),
        (1234, 6, 4, "Added 1,234 messages. Restored 6 message placeholders. Repaired details for 4 messages. The conversation now contains 5,678 messages."),
    ],
)
def test_refresh_reloads_the_same_scope_and_preserves_contact_history_for_one_notice(
    disposable_browser, wechat_server, refresh_keys, added, upgraded, reparsed, summary
):
    context, page = _open_chat(disposable_browser, wechat_server, kind="direct")
    try:
        refresh = page.get_by_role("button", name="Refresh chat history", exact=True)
        endpoint = refresh.get_attribute("data-wechat-refresh-url")
        original_url = page.url
        page.evaluate("""() => {
            const port = document.querySelector('[data-chat-scrollport]');
            const message = port.querySelector('[data-chat-message-id][id]');
            window.history.replaceState({
                unrelated: {value: 'preserved'},
                agenticContextWechatContactReturnV1: {
                    version: 1, url: window.location.href,
                    scrollTop: port.scrollTop, scrollLeft: port.scrollLeft,
                    documentX: scrollX, documentY: scrollY,
                    anchorId: message.id,
                    anchorOffset: message.getBoundingClientRect().top - port.getBoundingClientRect().top,
                    openDetails: [], openForwarded: [], focusedLinkId: '',
                },
            }, '', window.location.href);
        }""")
        page.route(urljoin(wechat_server, endpoint), lambda route: route.fulfill(
            status=202,
            json={"state": "running", "status_url": _STATUS_URL},
        ))
        reads = []

        def status(route):
            reads.append(route.request.url)
            route.fulfill(json={
                "state": "running" if len(reads) == 1 else "succeeded",
                "added": added, "upgraded": upgraded, "reparsed": reparsed,
                "total": 5678, "partial": True,
            })

        page.route("**" + _STATUS_URL, status)
        with page.expect_navigation(wait_until="domcontentloaded"):
            refresh.click(no_wait_after=True)
        assert page.url == original_url
        banner = page.locator("[data-wechat-refresh-banner]")
        expect(banner).to_be_visible()
        expect(banner.locator("[data-wechat-refresh-title]")).to_have_text("Chat history refresh completed with gaps")
        expect(banner.locator("[data-wechat-refresh-copy]")).to_have_text(
            summary + " Some source records still need verification."
        )
        state = page.evaluate("window.history.state")
        assert state["unrelated"] == {"value": "preserved"}
        assert state["agenticContextWechatContactReturnV1"]["url"] == original_url
        assert state["agenticContextWechatContactReturnV1"]["anchorId"]
        assert "agenticContextWechatRefreshV1" not in state
        assert len(reads) == 2
        page.reload(wait_until="networkidle")
        expect(page.locator("[data-wechat-refresh-banner]")).to_be_hidden()
        assert page.url == original_url
    finally:
        context.close()


@pytest.mark.parametrize(
    ("conflict_snapshot", "classification"),
    [
        pytest.param(
            {"known_conflicts": 3_835},
            "3,835 conflicts were already recorded; 0 were newly recorded.",
            id="repeated-conflicts",
        ),
        pytest.param(
            {"known_conflicts": 3_834},
            "3,834 conflicts were already recorded; 1 was newly recorded.",
            id="one-new-conflict",
        ),
        pytest.param(
            {"known_conflicts": 0},
            "0 conflicts were already recorded; 3,835 were newly recorded.",
            id="new-conflicts",
        ),
        pytest.param({}, None, id="legacy-result-without-classification"),
        pytest.param({"known_conflicts": 3_836}, None, id="invalid-classification"),
    ],
)
def test_refresh_conflicts_retain_saved_messages_and_do_not_claim_source_failure(
    disposable_browser, wechat_server, refresh_keys, conflict_snapshot, classification,
):
    context, page = _open_chat(disposable_browser, wechat_server, width=390)
    try:
        refresh = page.get_by_role("button", name="Refresh chat history", exact=True)
        page.route("**/api/browser/wechat/refresh", lambda route: route.fulfill(json={
            "state": "succeeded", "partial": True, "conflicts": 3_835,
            "added": 0, "total": 5_678, **conflict_snapshot,
        }))
        with page.expect_navigation(wait_until="domcontentloaded"):
            refresh.click(no_wait_after=True)
        banner = page.locator("[data-wechat-refresh-banner]")
        expect(banner.locator("[data-wechat-refresh-title]")).to_have_text(
            "Chat history refresh completed with gaps"
        )
        lines = [
            "3,835 source records conflicted with saved messages. Saved messages were kept.",
        ]
        if classification:
            lines.append(classification)
        lines.extend([
            "No new messages were added.",
            "The conversation contains 5,678 messages.",
        ])
        expect(banner.get_by_role("listitem")).to_have_text(lines)
        assert "error" not in banner.get_attribute("class").split()
        assert "Some source" not in banner.inner_text()
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
    finally:
        context.close()


@pytest.mark.parametrize("width", [1280, 390, 320])
@pytest.mark.parametrize("has_changes", [True, False])
def test_refresh_result_places_each_metric_on_a_separate_responsive_line(
    disposable_browser, wechat_server, refresh_keys, width, has_changes
):
    context, page = _open_chat(disposable_browser, wechat_server, width=width)
    writes = []
    page.route("**/api/browser/wechat/refresh", lambda route: writes.append(route.request))
    try:
        lines = (
            [
                "Added 1,234 messages.",
                "Restored 6 message placeholders.",
                "Repaired details for 4 messages.",
                "The conversation now contains 5,678 messages.",
                "Some source records still need verification.",
            ]
            if has_changes
            else ["No new messages found.", "The conversation contains 5,678 messages."]
        )
        page.evaluate("""hasChanges => {
            window.history.replaceState({
                ...window.history.state,
                agenticContextWechatRefreshV1: {
                    version: 1, url: window.location.href,
                    added: hasChanges ? 1234 : 0,
                    upgraded: hasChanges ? 6 : 0,
                    reparsed: hasChanges ? 4 : 0,
                    total: 5678, partial: hasChanges,
                },
            }, '', window.location.href);
        }""", has_changes)
        page.reload(wait_until="networkidle")
        banner = page.locator("[data-wechat-refresh-banner]")
        copy = banner.get_by_role("list")
        expect(banner).to_be_visible()
        expect(copy.get_by_role("listitem")).to_have_text(lines)
        expect(copy).to_have_css("list-style-type", "disc")
        expect(copy).to_have_css("list-style-position", "outside")
        assert copy.evaluate("node => node.tagName") == "UL"
        geometry = copy.evaluate(r"""async node => {
            await document.fonts.ready;
            await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
            const owner = node.getBoundingClientRect();
            const banner = node.closest('[data-wechat-refresh-banner]').getBoundingClientRect();
            const lines = Array.from(node.children, item => {
                const range = document.createRange();
                range.selectNodeContents(item);
                const rects = Array.from(range.getClientRects()).filter(rect => rect.width > 0);
                return {
                    top: rects[0].top,
                    bottom: rects.at(-1).bottom,
                    left: Math.min(...rects.map(rect => rect.left)),
                    right: Math.max(...rects.map(rect => rect.right)),
                    leftSpread: Math.max(...rects.map(rect => rect.left)) - Math.min(...rects.map(rect => rect.left)),
                    wrapped: rects.length > 1,
                };
            });
            return {
                lines,
                owner: {left: owner.left, right: owner.right, top: owner.top, bottom: owner.bottom},
                banner: {left: banner.left, right: banner.right, top: banner.top, bottom: banner.bottom},
                overflow: document.documentElement.scrollWidth - innerWidth,
            };
        }""")
        for previous, current in zip(geometry["lines"], geometry["lines"][1:]):
            assert current["top"] >= previous["bottom"] - 1, geometry
        for line in geometry["lines"]:
            assert line["leftSpread"] <= 1, geometry
            assert line["left"] >= geometry["owner"]["left"] - 1, geometry
            assert line["right"] <= geometry["owner"]["right"] + 1, geometry
            assert line["top"] >= geometry["banner"]["top"] - 1, geometry
            assert line["bottom"] <= geometry["banner"]["bottom"] + 1, geometry
        if width == 320:
            assert any(line["wrapped"] for line in geometry["lines"])
        assert geometry["overflow"] <= 1, geometry
        assert not writes
    finally:
        context.close()


@pytest.mark.parametrize("width", [1280, 390])
def test_refresh_progress_stays_available_in_cache_tasks_after_dismissal(
    disposable_browser, wechat_server, refresh_keys, width
):
    context, page = _open_chat(disposable_browser, wechat_server, width=width)
    status_url = _STATUS_URL
    snapshot = {
        "state": "running", "phase": "reading", "parts_total": 7,
        "parts_completed": 1, "part_current": 2, "checked": 1234,
        "candidates": 56, "added": 0, "upgraded": 0,
        "database_path": "/private/synthetic-source-never-display.db",
    }
    try:
        refresh = page.locator("[data-wechat-conversation-refresh]")
        page.route(
            urljoin(wechat_server, refresh.get_attribute("data-wechat-refresh-url")),
            lambda route: route.fulfill(
                status=202, json={"state": "running", "status_url": status_url}
            ),
        )
        page.route("**" + status_url, lambda route: route.fulfill(json=dict(snapshot)))
        page.route("**/api/cache/activity", lambda route: route.fulfill(json={"tasks": []}))
        modal = page.locator("#cache_wait_modal")
        copy = page.locator("#cache_wait_modal_copy")
        items = modal.get_by_role("listitem")
        close = modal.get_by_role("button", name="Close waiting notification")
        trigger = page.locator("[data-cache-activity-trigger]")
        panel = page.locator("[data-cache-activity-panel]")
        refresh.click()
        expect(modal).to_be_visible()
        expect(close).to_be_focused()
        expect(close).to_have_css("opacity", "1")
        expect(copy).to_have_text("Reading chat sources.")
        expect(items).to_have_text([
            "Source 2 of 7.",
            "1,234 source records checked in total.",
            "56 candidate records selected for verification.",
            "1 / 7 sources processed (14%)",
        ])
        assert "synthetic-source" not in modal.inner_text()
        assert "Added" not in modal.inner_text()
        source_meter = modal.get_by_role("progressbar", name="WeChat refresh source processing progress")
        expect(source_meter).to_have_attribute("aria-valuenow", "14")
        expect(source_meter).to_have_attribute("aria-valuetext", "1 / 7 sources processed (14%)")
        geometry = modal.locator(".workspace-modal-dialog").bounding_box()
        assert geometry["width"] == pytest.approx(min(420, width - 32), abs=1)

        snapshot.update(phase="archive", checked=0, candidates=0, parts_completed=0)
        expect(copy).to_have_text("Preparing the saved conversation for comparison.")
        expect(items).to_have_text(["0 of 7 sources processed."])
        expect(modal.get_by_role("progressbar")).to_have_count(0)

        snapshot.update(phase="comparing", parts_completed=1, part_rows_processed=1_234, part_rows_total=2_000)
        record_meter = modal.get_by_role("progressbar", name="Source 2 of 7 record processing progress")
        expect(record_meter).to_have_attribute("aria-valuenow", "61")
        expect(record_meter).to_have_attribute("aria-valuetext", "1,234 / 2,000 stored records processed (61%)")
        expect(items.nth(1)).to_have_text("1,234 source records checked in total.")

        close.click()
        expect(modal).to_be_hidden()
        expect(trigger).to_have_accessible_name("Show cache tasks")
        trigger.click()
        row = panel.locator("[data-cache-activity-task]")
        task = row.get_by_role("button", name="Refreshing chat history", exact=True)
        meter = row.get_by_role("progressbar", name="Refreshing chat history source processing progress")
        expect(row).to_have_count(1)
        expect(task).to_be_visible()
        expect(meter).to_be_visible()
        expect(row).to_contain_text("1 / 7 sources processed")
        expect(row).to_contain_text("Comparing stored records in source 2 of 7. New messages are counted after saving.")

        snapshot.update(parts_completed=7, part_current=7, part_rows_processed=2_000)
        expect(meter).to_be_hidden()
        expect(row).to_contain_text("Source scan complete (7 of 7).")
        expect(row).to_have_attribute("data-task-state", "running")

        snapshot.update(
            phase="checking", parts_completed=7, part_current=0,
            checked=12_345, candidates=64, skipped_parts=1, unavailable_parts=2,
        )
        details = (
            "12,345 source records checked in total. 64 candidate records selected for verification. "
            "1 source could not be verified. 2 additional account sources need verified keys."
        )
        expect(row).to_contain_text("Validating possible changes.")
        expect(row).to_contain_text(details)
        expect(meter).to_be_hidden()
        snapshot.update(phase="saving")
        expect(row).to_contain_text("Saving verified changes.")
        expect(modal).to_be_hidden()
        expect(refresh).to_be_disabled()

        if width == 390:
            task.focus()
            task.press("Enter")
        else:
            task.click()
        expect(panel).to_be_hidden()
        expect(modal).to_be_visible()
        expect(close).to_be_focused()
        expect(copy).to_have_text("Saving verified changes.")
        expect(items).to_have_text([
            "Source scan complete (7 of 7).",
            "12,345 source records checked in total.",
            "64 candidate records selected for verification.",
            "1 source could not be verified.",
            "2 additional account sources need verified keys.",
        ])
        expect(modal.get_by_role("progressbar")).to_have_count(0)
        expect(refresh).to_be_disabled()
        page.keyboard.press("Escape")
        expect(modal).to_be_hidden()
        expect(trigger).to_be_focused()
        expect(refresh).to_be_disabled()

        snapshot.update(state="failed", message="The synthetic task ended safely.")
        expect(refresh).to_be_enabled()
        expect(row).to_have_count(0)
        expect(trigger).to_be_hidden()
        expect(page.locator("[data-wechat-refresh-copy]")).to_have_text(
            "The synthetic task ended safely."
        )
    finally:
        context.close()


def test_waiting_handle_updates_respect_latest_owner_finish_and_dismissal(
    disposable_browser, wechat_server, refresh_keys
):
    context, page = _open_chat(disposable_browser, wechat_server)
    try:
        page.evaluate("""() => {
            window.waitA = CacheWaitModal.show({title: 'First task', copy: 'Initial first copy'});
            window.waitB = CacheWaitModal.show({title: 'Second task', copy: 'Second copy'});
            waitA.update({copy: 'Updated first copy'});
        }""")
        expect(page.locator("#cache_wait_modal_title")).to_have_text("Second task")
        page.evaluate("waitB.finish()")
        expect(page.locator("#cache_wait_modal_copy")).to_have_text("Updated first copy")
        page.locator("#cache_wait_modal .workspace-modal-dialog").hover()
        page.get_by_role("button", name="Close waiting notification").click()
        page.evaluate("waitA.update({copy: 'Late progress'})")
        expect(page.locator("#cache_wait_modal")).to_be_hidden()
        page.evaluate("waitA.finish(); waitA.update({copy: 'Finished progress'})")
        expect(page.locator("#cache_wait_modal")).to_be_hidden()
    finally:
        context.close()
