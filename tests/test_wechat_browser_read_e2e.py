"""Pending saved views retain honest content and bounded document navigation.

Code version: v1.10.4-codex.0
"""

from __future__ import annotations

from contextlib import closing
from datetime import UTC, datetime, timedelta
from functools import partial
import sqlite3
from threading import Event, Thread
from time import monotonic
from types import SimpleNamespace
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest
from playwright.sync_api import expect
from werkzeug.serving import make_server

from app.core.config import CrawlConfig
from app.core.wechat_mac_refresh import WechatMacRefreshService
from app.core.wechat_archive import _identifier, import_wechat_archive, wechat_archive_path
from app.core.wechat_contacts import contact_registry_path, initialize_contact_registry
from app.web import local_resource_routes
from app.web.app import create_app
from app.web.config_store import SavedConfigStore
from tests import test_sidebar_e2e as browser_fixtures
from tests.test_wechat_archive import make_archive


disposable_browser = browser_fixtures.disposable_browser
_STATUS_PATTERN = "**/api/browser/wechat/read/**"
_REFRESH_STATUS_URL = "/api/browser/wechat/refresh/synthetic-account-refresh-identifier"


class ControlledRead:
    """Gate only synthetic page loading while the actual read-job service runs."""

    def __init__(self, original):
        self.original = original
        self.phases = []
        self.reset()

    def reset(self):
        self.phase = SimpleNamespace(release=Event(), entered=Event(), fail=False)
        self.phases.append(self.phase)
        return self.phase

    def __call__(self, *args, **kwargs):
        phase = self.phase
        phase.entered.set()
        if not phase.release.wait(timeout=30):
            raise TimeoutError("Synthetic saved-view read was not released.")
        if phase.fail:
            raise ValueError("Synthetic private source failure must remain hidden.")
        return self.original(*args, **kwargs)

    def release_all(self):
        for phase in self.phases:
            phase.release.set()


@pytest.fixture
def read_server(tmp_path, monkeypatch, request):
    store = tmp_path / "store"
    scenario = getattr(request, "param", 6)
    if callable(scenario):
        scenario(store)
    else:
        archive = make_archive(tmp_path / "archive", repeated=scenario)
        import_wechat_archive(archive, store)
    history = wechat_archive_path(store)
    registry = contact_registry_path(store)
    with sqlite3.connect(registry) as connection:
        initialize_contact_registry(connection)
    with sqlite3.connect(history) as connection:
        session = connection.execute(
            "SELECT id FROM conversations WHERE account_key=? AND kind='group' LIMIT 1",
            ("account:wxid_account_a",),
        ).fetchone()[0]
    before = history.read_bytes(), registry.read_bytes()
    controlled = ControlledRead(local_resource_routes.query_chat_history)
    monkeypatch.setattr(local_resource_routes, "query_chat_history", controlled)
    monkeypatch.setattr(
        "app.web.app.SavedConfigStore.load",
        classmethod(lambda _cls: SavedConfigStore(CrawlConfig())),
    )
    application = create_app(
        store,
        computer_use_settings_path=tmp_path / "agent.json",
        computer_use_runtime_root=tmp_path / "runtime",
        agent_external_operations_enabled=False,
    )
    # Source-pin behavior has separate core tests; this fixture fixes only its own input pin.
    application.extensions["wechat_browser_read"]._pin_override = lambda: "synthetic-browser-input-v1"
    server = make_server("127.0.0.1", 0, application, threaded=True)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield SimpleNamespace(
            url=f"http://127.0.0.1:{server.server_port}",
            controlled=controlled, session=session, application=application,
        )
    finally:
        controlled.release_all()
        application.extensions["runtime_shutdown"]()
        server.shutdown()
        thread.join(timeout=5)
        assert (history.read_bytes(), registry.read_bytes()) == before


@pytest.mark.parametrize("read_server", [205], indirect=True)
def test_recalled_switch_keeps_session_search_and_restores_page(disposable_browser, read_server, monkeypatch):
    # Exercise actual query, read-cache, and navigation paths with deterministic pair evidence.
    def pairs(connection, _archive, table, conversation, _events):
        ids = [row[0] for row in connection.execute(
            f"SELECT id FROM {table} WHERE conversation_id=? ORDER BY ordinal", (conversation["id"],)
        )]
        return dict(zip(ids[101:202], ids[:101], strict=True))

    monkeypatch.setattr("app.core.wechat_message_recall_status.visible_recall_pairs", pairs)
    read_server.controlled.release_all()
    url = read_server.url + "/browser?" + urlencode({
        "view": "text", "source": "wechat", "account": "account:wxid_account_a",
        "chat_kind": "group", "session": read_server.session, "session_page": 7, "page": 2,
        "sort": "newest", "session_view": 1,
    })
    context = disposable_browser.new_context(viewport={"width": 661, "height": 1006})
    try:
        page = context.new_page()
        page.goto(url)
        switch = page.get_by_role("switch", name="Recalled messages only")
        rows = page.locator("[data-chat-message-id]")
        expect(rows).to_have_count(4)
        page.wait_for_load_state("load")
        guide = page.get_by_role("dialog", name="Set up WeChat keys", exact=True)
        if guide.is_visible():
            guide.get_by_role("button", name="Close key setup", exact=True).click()
            expect(guide).to_be_hidden()
        expect(switch).not_to_be_checked()
        switch.focus()
        expect(switch).to_be_focused()
        switch.press("Space")
        expect(page.locator(".metric-card").filter(has_text="Recalled messages")).to_contain_text("101")
        expect(page.locator(".wechat-message-header--recalled")).to_have_count(100)
        assert parse_qs(urlsplit(page.url).query)["page"] == ["1"]
        page.locator(".browser-pagination a").filter(has_text="2").first.click()
        expect(rows).to_have_count(1)
        expect(switch).to_be_checked()
        switch.click()
        expect(rows).to_have_count(4)
        expect(switch).not_to_be_checked()
        assert parse_qs(urlsplit(page.url).query) == parse_qs(urlsplit(url).query)
        switch.click()
        expect(rows).to_have_count(100)
        search = page.locator("#browser_search_input")
        search.fill("absent keyword")
        search.press("Enter")
        expect(page.get_by_text("No recalled messages match this search.")).to_be_visible()
        expect(switch).to_be_checked()
        assert parse_qs(urlsplit(page.url).query)["recall_from"] == ["2"]
    finally:
        context.close()


def test_recall_switch_waits_for_navigation_handler(disposable_browser, read_server):
    url = read_server.url + "/browser?" + urlencode({
        "view": "text", "source": "wechat", "account": "account:wxid_account_a",
        "chat_kind": "group", "session": read_server.session, "session_view": 1,
        "recalled_only": 1, "recall_from": 3,
    })
    context = disposable_browser.new_context()
    try:
        page = context.new_page()
        # Let the loading document finish its deferred scripts. Only the ready
        # document has a recall switch whose navigation handler we need to hold.
        page.goto(url, wait_until="domcontentloaded")
        expect(page.locator("[data-wechat-read-pending]")).to_be_visible()
        pending = []
        page.route("**/static/browser-messaging.js?*", lambda route: pending.append(route))
        read_server.controlled.release_all()
        switch = page.locator("[data-wechat-recalled-only]")
        expect(switch).to_be_visible()
        assert len(pending) == 1
        expect(switch).to_be_disabled()
        values = "el => new FormData(el.form).getAll('recalled_only')"
        assert switch.evaluate(values) == ["1"]
        pending[0].continue_()
        expect(switch).to_be_enabled()
        assert switch.evaluate(values) == ["1"]
    finally:
        context.close()


class ReadStatusScenario:
    """Keep genuine task coordinates around controlled status transport outcomes."""

    def __init__(self):
        self.requests = []
        self.state = "running"
        self.status = None
        self.mismatch = None
        self.hold_next = False
        self.held = []

    def __call__(self, route):
        self.requests.append((route.request.method, route.request.url))
        if self.hold_next and route.request.method == "GET":
            self.hold_next = False
            self.held.append(route)
            return
        self.fulfill(route)

    def fulfill(self, route):
        response = route.fetch()
        payload = response.json()
        if route.request.method == "GET":
            if self.state is not None:
                payload["state"] = self.state
            if self.mismatch == "task":
                payload["task_id"] = "another-synthetic-task-identifier"
            elif self.mismatch == "generation":
                payload["generation"] += 1
        route.fulfill(response=response, json=payload, status=self.status or response.status)


def _install_poll_probe(page):
    """Advance actual controller timers without waiting through their backoff."""
    page.clock.install()
    page.clock.pause_at(datetime.now(UTC) + timedelta(seconds=1))
    page.add_init_script("""(() => {
        const probe = window.__wechatReadProbe = {
            attempts: 0, states: [], delays: [], domContentLoaded: false,
        };
        document.addEventListener('DOMContentLoaded', () => {
            probe.domContentLoaded = true;
        }, {once: true});
        const fetch = window.fetch.bind(window);
        window.fetch = async (input, options) => {
            const status = String(input).includes('/api/browser/wechat/read/')
                && (options?.method || 'GET').toUpperCase() === 'GET';
            if (status) probe.attempts++;
            const response = await fetch(input, options);
            if (status) {
                const value = await response.clone().json().catch(() => ({}));
                probe.states.push(value.state || 'invalid');
            }
            return response;
        };
        const timeout = window.setTimeout.bind(window);
        window.setTimeout = (callback, delay, ...args) => {
            if (delay <= 1_000 && new Error().stack.includes('wechat-browser-read.js')) {
                probe.delays.push(Number(delay));
            }
            return timeout(callback, delay, ...args);
        };
    })();""")


def _open_pending(browser, fixture, *, width=1280, detail=False, scenario=None, legacy_timeout=False):
    context = browser.new_context(
        viewport={"width": width, "height": 1157 if width == 836 else 937},
        reduced_motion="reduce",
    )
    page = context.new_page()
    documents, errors = [], []
    page.on("request", lambda incoming: documents.append(incoming.url)
            if incoming.resource_type == "document" else None)
    page.on("pageerror", lambda error: errors.append(str(error)))
    _install_poll_probe(page)
    if legacy_timeout:
        page.add_init_script("Object.defineProperty(AbortSignal, 'timeout', { value: undefined });")
    scenario = scenario or ReadStatusScenario()
    page.route(_STATUS_PATTERN, scenario)
    parameters = {
        "view": "text", "source": "wechat",
        "account": "account:wxid_account_a", "chat_kind": "group",
        "sort": "oldest", "q": "",
    }
    if detail:
        parameters.update(session=fixture.session, session_page="7", page="2")
    page.goto(fixture.url + "/browser?" + urlencode(parameters), wait_until="domcontentloaded")
    key_guide = page.get_by_role("dialog", name="Set up WeChat keys", exact=True)
    if key_guide.is_visible():
        key_guide.get_by_role("button", name="Close key setup", exact=True).click()
        expect(key_guide).to_be_hidden()
    expect(page.locator("[data-wechat-read-pending]")).to_be_visible()
    expect(page.get_by_role("region", name="Saved chat history")).to_have_attribute("aria-busy", "true")
    expect(page.locator("#cache_wait_modal")).to_be_hidden()
    page.wait_for_function("window.__wechatReadProbe.states.length >= 1")
    assert page.evaluate("window.__wechatReadProbe.attempts") == 1
    # The status route can answer before the independent loader starts.
    assert fixture.controlled.phase.entered.wait(1), "The synthetic saved-view loader did not start."

    def close():
        try:
            while scenario.held:
                scenario.held.pop().abort()
            page.unroute_all(behavior="wait")
        finally:
            context.close()

    return SimpleNamespace(
        close=close, page=page, scenario=scenario,
        documents=documents, errors=errors, original_url=page.url,
    )


def _advance_to_next_poll(page):
    attempts = page.evaluate("window.__wechatReadProbe.attempts")
    page.wait_for_function(
        "count => window.__wechatReadProbe.delays.length >= count", arg=attempts
    )
    delay = page.evaluate("window.__wechatReadProbe.delays.at(-1)")
    assert 0 < delay <= 1_000
    page.clock.run_for(delay)
    return attempts


def _request_next_poll(page, *, wait_response=True):
    attempts = _advance_to_next_poll(page)
    page.wait_for_function(
        "count => window.__wechatReadProbe.attempts >= count", arg=attempts + 1
    )
    if wait_response:
        page.wait_for_function(
            "count => window.__wechatReadProbe.states.length >= count", arg=attempts + 1
        )


def _finish_pending_read(page, fixture):
    task = page.locator("[data-wechat-read-pending]").get_attribute("data-task-id")
    fixture.controlled.phase.release.set()
    service = fixture.application.extensions["wechat_browser_read"]
    deadline = monotonic() + 5
    while service.status(task)["state"] == "running":
        assert monotonic() < deadline, "The synthetic saved view did not finish."
        Event().wait(0.01)
    assert service.status(task)["state"] == "succeeded"
    with page.expect_navigation(wait_until="domcontentloaded"), page.expect_request(_STATUS_PATTERN):
        _advance_to_next_poll(page)
    expect(page.locator("[data-wechat-read-pending]")).to_have_count(0)


def _live_group_archive(store):
    from app.core.wechat_live_store import LiveStore
    from tests import test_wechat_group_names as rooms
    from tests.test_wechat_account_summary import _live_rename
    from tests.test_wechat_reconcile import merge, source

    primary = source()
    owner = primary["source_account_id"]
    merge(store, [primary], [
        rooms._record(primary, 3, "Earlier", title="Old name", system=False),
        rooms._record(primary, 5, "Later", peer=rooms.OTHER_ROOM, title="Other room", system=False),
    ])
    existing = "wechat:" + _identifier(primary["source_id"], rooms.ROOM)
    with closing(LiveStore(store)) as live:
        assert live.publish(owner, "message/message_0.db", {"frame": 1}, [
            _live_rename(existing, 1_800_000_000, title="Updated room"),
            _live_rename("", 1_800_000_010, peer="456789@chatroom", title="New room"),
        ]) == 2


@pytest.mark.parametrize("read_server", [_live_group_archive], indirect=True)
@pytest.mark.parametrize("width,title,count", [(852, "Updated room", 2), (1280, "New room", 1)])
def test_slow_global_summary_replaces_primary_preview_with_current_groups(
    disposable_browser, read_server, monkeypatch, width, title, count,
):
    from app.web.wechat_read_routes import WECHAT_READ_EXTENSION, WECHAT_SUMMARY_EXTENSION

    app = read_server.application
    worker = app.extensions[WECHAT_SUMMARY_EXTENSION]
    monkeypatch.setattr(type(worker), "active", property(lambda _: True))
    monkeypatch.setattr(worker, "wait_for_publication", lambda: "running")
    monkeypatch.setattr(local_resource_routes, "_ACCOUNT_SUMMARY_WAIT_SECONDS", 0)
    monkeypatch.setattr(app.extensions[WECHAT_READ_EXTENSION], "_pin_override", None)
    url = read_server.url + "/browser?" + urlencode({
        "view": "text", "source": "wechat", "account": "account:wxid_account_a",
        "chat_kind": "all", "sort": "newest", "page": 1,
    })
    context = disposable_browser.new_context(viewport={"width": width, "height": 789}, reduced_motion="reduce")
    try:
        page = context.new_page()
        page.goto(url)
        primary = page.locator("[data-wechat-primary-archive-only]")
        rows = page.locator("tr[data-chat-session-id]")
        titles = rows.locator(".browser-session-table-title")
        counts = rows.locator("td:last-child")
        expect(primary).to_be_visible()
        expect(titles).to_have_text(["Other room", "Old name"])
        expect(counts).to_have_text(["1", "1"])
        read_server.controlled.release_all()
        expect(titles).to_have_text(["New room", "Updated room", "Other room"], timeout=10_000)
        expect(counts).to_have_text(["1", "2", "1"])
        expect(primary).to_have_count(0)
        expect(page.locator("[data-wechat-read-pending]")).to_have_count(0)
        messages = page.locator(".metric-card").filter(has_text="Messages").locator("strong")
        expect(messages).to_have_attribute("data-numeric-display-value", "4")
        assert page.url == url
        page.wait_for_load_state("load")
        guide = page.get_by_role("dialog", name="Set up WeChat keys", exact=True)
        if guide.is_visible():
            guide.get_by_role("button", name="Close key setup", exact=True).click()
            expect(guide).to_be_hidden()
        page.get_by_role("link", name=title, exact=True).click()
        expect(page.get_by_role("heading", name=title, exact=True)).to_be_visible(timeout=10_000)
        expect(messages).to_have_attribute("data-numeric-display-value", str(count))
        expect(page.locator("[data-chat-message-id]")).to_have_count(count)
    finally:
        read_server.controlled.release_all()
        context.close()


def test_signed_overview_follows_republication_while_its_account_refresh_remains_open(
    disposable_browser, read_server, monkeypatch
):
    from app.core.storage import wechat_summary_read as summary
    from app.core.wechat_archive import WechatArchiveRepository, _file_identity
    from app.web.wechat_read_routes import WECHAT_DIRECT_READ_EXTENSION, WECHAT_SUMMARY_EXTENSION

    app = read_server.application
    repository = WechatArchiveRepository(app.extensions[WECHAT_DIRECT_READ_EXTENSION].root)
    identity = _file_identity(repository.path)
    def publish():
        with sqlite3.connect(repository.path) as db:
            assert summary.snapshot.load_conversation_snapshot(repository, db, identity)
        assert summary.publish_account_summaries(repository, identity)
    publish()
    version = ["pending-code"]
    monkeypatch.setattr(summary.snapshot, "_code_fingerprint", lambda: version[0])
    worker, release, entered = app.extensions[WECHAT_SUMMARY_EXTENSION], Event(), Event()
    def wait_for_publication():
        entered.set()
        release.wait(10)
        return "ready" if release.is_set() else "running"
    monkeypatch.setattr(type(worker), "active", property(lambda _: True))
    monkeypatch.setattr(worker, "wait_for_publication", wait_for_publication)
    monkeypatch.setattr(WechatMacRefreshService, "account_available", lambda *_a: True)
    context = disposable_browser.new_context(reduced_motion="reduce")
    page = context.new_page()
    page.route("**/api/browser/wechat/live/recalls?*", lambda route: route.fulfill(json={"summary": {
        "notices": 3, "paired": 1, "texts": 1, "cards": 0, "original_files": 0, "native_files": 0,
        "image_references": 0, "placeholders": 1, "unmatched": 1, "shards": 1, "affected_shards": 1,
        "gap_records": 1, "undated_gaps": 1,
    }}))
    page.route("**/api/browser/wechat/refresh/account", lambda r: r.fulfill(
        status=202, json={"state": "running", "status_url": _REFRESH_STATUS_URL}))
    page.route("**" + _REFRESH_STATUS_URL, lambda r: r.fulfill(json={"state": "running"}))
    documents = []
    page.on("request", lambda r: documents.append(r.url) if r.resource_type == "document" else None)
    try:
        page.goto(read_server.url + "/browser?" + urlencode({"view": "text", "source": "wechat",
                  "account": "account:wxid_account_a", "chat_kind": "all"}))
        panel = page.locator("[data-wechat-read-account-preview]:not([data-wechat-read-primary-preview])")
        expect(panel).to_be_visible()
        expect(page.locator("[data-wechat-recalls-url] summary")).to_contain_text("1 of 3 matched")
        first = panel.get_attribute("data-task-id")
        assert entered.wait(2)
        page.get_by_role("button", name="Refresh WeChat account", exact=True).click()
        dialog = page.get_by_role("dialog", name="Refreshing WeChat account")
        expect(dialog).to_be_visible()
        version[0] = "published-code"
        publish()
        release.set()
        expect(panel).not_to_have_attribute("data-task-id", first)
        expect(panel).to_have_attribute("data-state", "running")
        expect(panel.locator("tr[data-chat-session-id]").first).to_be_visible()
        expect(panel.locator("[data-wechat-read-title]")).to_be_hidden()
        expect(dialog).to_be_visible()
        assert len(documents) == 1
    finally:
        release.set()
        context.close()


@pytest.mark.parametrize("width", [1280, 832, 390])
def test_selected_account_refresh_keeps_search_right_after_saved_view_fails(
    disposable_browser, read_server, monkeypatch, width
):
    monkeypatch.setattr(WechatMacRefreshService, "account_available", lambda *_args: True)
    opened = _open_pending(disposable_browser, read_server, width=width)
    page = opened.page
    try:
        toggle = page.locator("#sidebar_toggle")
        if toggle.get_attribute("aria-expanded") == "true":
            toggle.click()
        refresh = page.get_by_role("button", name="Refresh WeChat account", exact=True)
        expect(refresh).to_be_enabled()
        opened.scenario.state = "failed"
        _request_next_poll(page)
        expect(page.locator("[data-wechat-read-retry]")).to_be_visible()
        expect(page.locator("[data-wechat-exchange-import-trigger]")).to_have_count(0)
        geometry = refresh.evaluate("""node => {
            const toolbar = node.parentElement;
            const search = node.nextElementSibling.querySelector('.browser-search-control');
            const refreshBounds = node.getBoundingClientRect();
            const searchBounds = search.getBoundingClientRect();
            const glyph = node.querySelector('.icon');
            return {
                rightOffset: toolbar.getBoundingClientRect().right - searchBounds.right,
                gap: searchBounds.left - refreshBounds.right,
                gapToken: parseFloat(getComputedStyle(toolbar).columnGap),
                mask: getComputedStyle(glyph).maskImage,
                overflow: document.documentElement.scrollWidth - innerWidth,
            };
        }""")
        assert geometry["rightOffset"] == pytest.approx(0, abs=1)
        assert geometry["gap"] == pytest.approx(geometry["gapToken"], abs=1)
        assert geometry["mask"].endswith('/square.and.arrow.down.on.square.svg")')
        assert geometry["overflow"] <= 1
        assert opened.errors == []
    finally:
        opened.close()


def test_account_refresh_from_pending_view_posts_only_account_and_keeps_the_url(
    disposable_browser, read_server, monkeypatch
):
    monkeypatch.setattr(WechatMacRefreshService, "account_available", lambda *_args: True)
    opened = _open_pending(disposable_browser, read_server)
    page = opened.page
    try:
        refresh = page.get_by_role("button", name="Refresh WeChat account", exact=True)
        endpoint = read_server.url + refresh.get_attribute("data-wechat-refresh-url")
        requests = []

        def refresh_account(route):
            requests.append((route.request.method, route.request.post_data_json))
            route.fulfill(json={
                "state": "succeeded", "partial": True,
                "parts_completed": 7, "parts_total": 7, "checked": 21_000,
                "added": 1_234, "conflicts": 230, "known_conflicts": 229, "excluded": 34,
                "excluded_reasons": {"row_missing_authenticated_sender": 34},
            })

        page.route(endpoint, refresh_account)
        with page.expect_navigation(wait_until="domcontentloaded"):
            refresh.click(no_wait_after=True)
        assert page.url == opened.original_url
        assert requests == [("POST", {"account_id": "wxid_account_a"})]
        banner = page.locator("[data-wechat-refresh-banner]")
        expect(banner.locator("[data-wechat-refresh-title]")).to_have_text("WeChat account refresh completed with gaps")
        expect(banner.get_by_role("listitem")).to_have_text([
            "Added 1,234 messages.",
            "7 of 7 selected sources completed.",
            "21,000 source records checked in total.",
            "230 source records conflicted with saved messages. Saved messages were kept.",
            "229 conflicts were already recorded; 1 was newly recorded.",
            "34 records could not be processed.",
            "34 records had an unverified sender.",
        ])
        assert opened.errors == []
    finally:
        opened.close()


@pytest.mark.parametrize("outcome,copy", [
    ("saved", "Member snapshots saved."),
    ("partial", "Some member snapshots were saved; others could not be saved."),
    ("unavailable", "Local member lists unavailable."),
    ("failed", "Member snapshots could not be saved."),
])
def test_account_refresh_preserves_member_snapshot_result_after_reload(
    disposable_browser, read_server, monkeypatch, outcome, copy,
):
    monkeypatch.setattr(WechatMacRefreshService, "account_available", lambda *_args: True)
    opened = _open_pending(disposable_browser, read_server)
    page = opened.page
    try:
        refresh = page.get_by_role("button", name="Refresh WeChat account", exact=True)
        endpoint = read_server.url + refresh.get_attribute("data-wechat-refresh-url")
        page.route(endpoint, lambda route: route.fulfill(json={
            "state": "succeeded", "added": 0, "member_snapshot": outcome,
        }))
        with page.expect_navigation(wait_until="domcontentloaded"):
            refresh.click(no_wait_after=True)
        banner = page.locator("[data-wechat-refresh-banner]")
        expect(banner.locator("[data-wechat-refresh-title]")).to_have_text("WeChat account refreshed")
        expect(banner.get_by_role("listitem")).to_have_text(["No new messages found.", copy])
        assert page.evaluate("history.state.agenticContextWechatRefreshV1.member_snapshot") == outcome
        page.reload(wait_until="domcontentloaded")
        expect(banner.get_by_role("listitem")).to_have_text(["No new messages found.", copy])
        assert page.url == opened.original_url and opened.errors == []
    finally:
        opened.close()


@pytest.mark.parametrize("width", [390, 1280])
def test_account_refresh_shows_measured_progress_within_a_source(
    disposable_browser, read_server, monkeypatch, width,
):
    monkeypatch.setattr(WechatMacRefreshService, "account_available", lambda *_args: True)
    opened = _open_pending(disposable_browser, read_server, width=width)
    page = opened.page
    snapshot = {
        "state": "running",
        "phase": "comparing",
        "parts_total": 7,
        "part_current": 1,
        "parts_completed": 0,
        "checked": 1_217_045,
        "part_rows_processed": 1_217_045,
        "part_rows_total": 2_000_000,
        "reused_rows": 400_000,
        "repair_dependent_scopes": 30,
        "candidates": 38_484,
        "unavailable_parts": 13,
        "excluded": 2_537,
    }
    try:
        refresh = page.locator("[data-wechat-account-refresh]")
        endpoint = read_server.url + refresh.get_attribute("data-wechat-refresh-url")
        page.route(endpoint, lambda route: route.fulfill(
            status=202, json={"state": "running", "status_url": _REFRESH_STATUS_URL},
        ))
        page.route("**" + _REFRESH_STATUS_URL, lambda route: route.fulfill(json=dict(snapshot)))
        page.route("**/api/cache/activity", lambda route: route.fulfill(json={"tasks": []}))
        modal = page.get_by_role("dialog", name="Refreshing WeChat account")
        refresh.click()
        expect(modal).to_be_visible()
        expect(modal.get_by_role("progressbar")).to_have_count(0)
        page.wait_for_function("history.state?.agenticContextWechatPendingRefreshV1")

        page.clock.run_for(1_000)
        meter = modal.get_by_role("progressbar", name="Source 1 of 7 record processing progress")
        expect(meter).to_have_attribute("aria-valuenow", "60")
        expect(meter).to_have_attribute("aria-valuetext", "1,217,045 / 2,000,000 scheduled records processed (60%)")
        expect(modal.locator("#cache_wait_modal_copy")).to_have_text("Comparing stored records. New messages are counted after saving.")
        details = modal.get_by_role("list")
        items = details.get_by_role("listitem")
        expect(items).to_have_text([
            "Source 1 of 7.",
            "1,217,045 source records checked in total.",
            "38,484 candidate records selected for verification.",
            "Reused prior comparisons for 400,000 source records.",
            "30 conversations had a repair or conflict during this refresh.",
            "13 additional account sources need verified keys.",
            "2,537 records could not be processed.",
            "1,217,045 / 2,000,000 scheduled records processed (60%)",
        ])
        expect(details).to_have_css("list-style-type", "disc")
        expect(details).to_have_css("list-style-position", "outside")
        expect(modal.locator("[data-wait-modal-progress-copy]")).to_be_hidden()
        lines = items.last.evaluate("""(item) => {
            const range = document.createRange();
            range.selectNodeContents(item);
            return Array.from(range.getClientRects(), ({ left, right }) => ({ left, right }));
        }""")
        item_bounds = items.last.bounding_box()
        assert all(line["left"] == pytest.approx(item_bounds["x"], abs=1) for line in lines)
        assert all(line["right"] <= item_bounds["x"] + item_bounds["width"] + 1 for line in lines)
        if width == 390:
            assert len(lines) > 1
        measured_fill = meter.locator(".status-progress-fill").bounding_box()
        assert measured_fill["width"] == pytest.approx(meter.bounding_box()["width"] * 1_217_045 / 2_000_000, abs=1)
        dialog_width = modal.locator(".workspace-modal-dialog").bounding_box()["width"]
        assert dialog_width == pytest.approx(min(420, width - 32), abs=1)

        modal.get_by_role("button", name="Close waiting notification").click()
        snapshot.update(checked=1_500_000, part_rows_processed=1_500_000)
        page.clock.run_for(1_000)
        expect(modal).to_be_hidden()
        trigger = page.get_by_role("button", name="Show cache tasks")
        expect(trigger).to_be_focused()
        trigger.click()
        page.locator("[data-cache-activity-panel]").get_by_role("button", name="Refreshing WeChat account").click()
        expect(meter).to_have_attribute("aria-valuenow", "75")
        expect(items.last).to_have_text("1,500,000 / 2,000,000 scheduled records processed (75%)")

        page.evaluate("window.otherWait = CacheWaitModal.show({ title: 'Another local task' })")
        another = page.get_by_role("dialog", name="Another local task")
        expect(another).to_be_visible()
        expect(another.get_by_role("progressbar")).to_have_count(0)
        expect(another.get_by_role("list")).to_have_count(0)
        page.evaluate("window.otherWait.finish()")
        expect(meter).to_have_attribute("aria-valuenow", "75")

        snapshot.update(phase="verifying", parts_completed=7, part_rows_processed=0, part_rows_total=0)
        page.clock.run_for(1_000)
        expect(modal.get_by_role("progressbar")).to_have_count(0)
        expect(modal.locator("#cache_wait_modal_copy")).to_have_text("Checking the updated account.")
        expect(items.first).to_have_text("Source scan complete (7 of 7).")
        expect(refresh).to_be_disabled()
        snapshot.update(state="failed", message="The synthetic refresh ended safely.")
        page.clock.run_for(1_000)
        expect(modal).to_be_hidden()
        expect(refresh).to_be_enabled()
        assert opened.errors == []
    finally:
        opened.close()


@pytest.mark.parametrize("result", ["failed", "expired", "interrupted", "publication-unknown"])
def test_account_refresh_result_stays_visible_when_retrying_the_saved_view(
    disposable_browser, read_server, monkeypatch, result
):
    monkeypatch.setattr(WechatMacRefreshService, "account_available", lambda *_args: True)
    opened = _open_pending(disposable_browser, read_server)
    page = opened.page
    try:
        opened.scenario.state = "failed"
        _request_next_poll(page)
        retry = page.get_by_role("button", name="Try again", exact=True)
        expect(retry).to_be_enabled()
        refresh = page.locator("[data-wechat-account-refresh]")
        endpoint = read_server.url + refresh.get_attribute("data-wechat-refresh-url")
        refresh_methods, status_methods = [], []
        failure = "WeChat account refresh timed out while checking changes."

        def begin_refresh(route):
            refresh_methods.append(route.request.method)
            route.fulfill(status=202, json={"state": "running", "status_url": _REFRESH_STATUS_URL})

        def read_refresh_status(route):
            status_methods.append(route.request.method)
            if result == "expired":
                route.fulfill(status=404, json={"error": "The refresh status was lost."})
            elif result == "failed":
                route.fulfill(json={"state": "failed", "message": failure})
            else:
                route.fulfill(json={
                    "state": "interrupted", "publication_unknown": result == "publication-unknown",
                })

        page.route(endpoint, begin_refresh)
        page.route("**" + _REFRESH_STATUS_URL, read_refresh_status)
        with page.expect_response(endpoint):
            refresh.click()
        expect(page.get_by_role("dialog", name="Refreshing WeChat account")).to_be_visible()
        expect(retry).to_be_disabled()
        page.wait_for_function("history.state?.agenticContextWechatPendingRefreshV1")
        if result != "failed":
            page.reload(wait_until="domcontentloaded")
            expect(refresh).to_have_attribute("aria-busy", "true")
        page.clock.run_for(1_000)
        banner = page.locator("[data-wechat-refresh-banner]")
        expect(banner).to_be_visible()
        title = banner.locator("[data-wechat-refresh-title]")
        copy = banner.locator("[data-wechat-refresh-copy]")
        if result == "failed":
            expect(title).to_have_text("Unable to refresh WeChat account")
            expect(copy).to_have_text(failure)
            assert "error" in banner.get_attribute("class").split()
        elif result == "interrupted":
            expect(title).to_have_text("WeChat account refresh interrupted")
            expect(copy).to_have_text("The local service stopped before this refresh finished. You can try again.")
            assert "notice" in banner.get_attribute("class").split()
        else:
            expect(title).to_have_text("WeChat account refresh status unavailable")
            expect(copy).to_contain_text("The local service could not confirm the result.")
            assert "notice" in banner.get_attribute("class").split()
        message = copy.inner_text()
        assert refresh_methods == ["POST"]
        assert status_methods == ["GET"]
        assert page.evaluate("history.state?.agenticContextWechatPendingRefreshV1") is None
        expect(retry).to_be_enabled()
        with page.expect_navigation(wait_until="domcontentloaded"):
            retry.click()
        expect(copy).to_have_text(message)
        assert page.url == opened.original_url
        banner.get_by_role("button", name="Close refresh result").press("Enter")
        page.reload(wait_until="domcontentloaded")
        expect(banner).to_be_hidden()
        assert refresh_methods == ["POST"]
        assert status_methods == ["GET"]
        assert opened.errors == []
    finally:
        opened.close()


def test_legacy_lost_account_refresh_status_is_restored_as_an_uncertain_outcome(
    disposable_browser, read_server
):
    opened = _open_pending(disposable_browser, read_server)
    page = opened.page
    try:
        page.evaluate("""() => history.replaceState({
            ...history.state,
            agenticContextWechatRefreshV1: {
                url: location.href, version: 1, account: true,
                error: "The refresh status was lost. The local service may have restarted. "
                    + "Reload this conversation to check for updates before trying again.",
            },
        }, "", location.href)""")
        page.reload(wait_until="domcontentloaded")
        banner = page.locator("[data-wechat-refresh-banner]")
        expect(banner.locator("[data-wechat-refresh-title]")).to_have_text("WeChat account refresh status unavailable")
        expect(banner.locator("[data-wechat-refresh-copy]")).to_contain_text("The local service could not confirm the result.")
        assert "notice" in banner.get_attribute("class").split()
        saved = page.evaluate("history.state.agenticContextWechatRefreshV1")
        assert saved["interrupted"] is True
        assert saved["publicationUnknown"] is True
        assert "error" not in saved
        assert opened.errors == []
    finally:
        opened.close()


def test_saved_view_and_account_refresh_poll_without_abort_signal_timeout(
    disposable_browser, read_server, monkeypatch
):
    monkeypatch.setattr(WechatMacRefreshService, "account_available", lambda *_args: True)
    opened = _open_pending(disposable_browser, read_server, legacy_timeout=True)
    page = opened.page
    try:
        refresh = page.locator("[data-wechat-account-refresh]")
        endpoint = read_server.url + refresh.get_attribute("data-wechat-refresh-url")
        methods = []

        def begin(route):
            methods.append(route.request.method)
            route.fulfill(status=202, json={"state": "running", "status_url": _REFRESH_STATUS_URL})

        def read_refresh_status(route):
            methods.append(route.request.method)
            route.fulfill(json={"state": "interrupted", "publication_unknown": False})

        page.route(endpoint, begin)
        page.route("**" + _REFRESH_STATUS_URL, read_refresh_status)
        refresh.click()
        page.wait_for_function("history.state?.agenticContextWechatPendingRefreshV1")
        with page.expect_response("**" + _REFRESH_STATUS_URL):
            page.clock.fast_forward(1_000)

        expect(page.locator("[data-wechat-refresh-title]")).to_have_text("WeChat account refresh interrupted")
        assert methods == ["POST", "GET"]
        assert all(method == "GET" for method, _url in opened.scenario.requests)
        assert opened.errors == []
    finally:
        opened.close()


def test_account_refresh_reconnects_after_a_transport_outage_without_replaying_the_post(
    disposable_browser, read_server, monkeypatch
):
    monkeypatch.setattr(WechatMacRefreshService, "account_available", lambda *_args: True)
    opened = _open_pending(disposable_browser, read_server)
    page = opened.page
    try:
        refresh = page.locator("[data-wechat-account-refresh]")
        endpoint = read_server.url + refresh.get_attribute("data-wechat-refresh-url")
        refresh_methods, status_methods = [], []

        def begin_refresh(route):
            refresh_methods.append(route.request.method)
            route.fulfill(status=202, json={"state": "running", "status_url": _REFRESH_STATUS_URL})

        def read_refresh_status(route):
            status_methods.append(route.request.method)
            if len(status_methods) <= 3:
                route.fulfill(status=503, json={"error": "Temporarily unavailable."})
            else:
                route.fulfill(json={"state": "interrupted", "publication_unknown": False})

        def advance_to_poll(milliseconds):
            with page.expect_response("**" + _REFRESH_STATUS_URL):
                page.clock.fast_forward(milliseconds)

        page.route(endpoint, begin_refresh)
        page.route("**" + _REFRESH_STATUS_URL, read_refresh_status)
        refresh.click()
        page.wait_for_function("history.state?.agenticContextWechatPendingRefreshV1")
        advance_to_poll(1_000)
        advance_to_poll(9_000)
        expect(refresh).to_have_attribute("aria-busy", "true")
        assert refresh_methods == ["POST"]
        advance_to_poll(22_000)

        banner = page.locator("[data-wechat-refresh-banner]")
        title = banner.locator("[data-wechat-refresh-title]")
        expect(title).to_have_text("WeChat account refresh status unavailable")
        expect(refresh).to_be_enabled()
        assert page.evaluate("history.state.agenticContextWechatPendingRefreshV1.statusUrl") == _REFRESH_STATUS_URL
        refresh.click()
        advance_to_poll(1_000)
        expect(title).to_have_text("WeChat account refresh interrupted")
        assert refresh_methods == ["POST"]
        assert status_methods == ["GET"] * 4
        assert page.evaluate("history.state?.agenticContextWechatPendingRefreshV1") is None
        assert opened.errors == []
    finally:
        opened.close()


@pytest.mark.parametrize("width", [1280, 836, 390])
@pytest.mark.parametrize("detail", [False, True])
def test_pending_view_shows_no_messages_false_zero_totals_or_exports(
    disposable_browser, read_server, width, detail
):
    opened = _open_pending(disposable_browser, read_server, width=width, detail=detail)
    page = opened.page
    try:
        metrics = page.locator(".browser-metric-grid")
        expect(metrics).to_have_attribute("aria-hidden", "true")
        expect(metrics.locator(".wechat-read-metric")).to_have_count(3)
        expect(metrics.locator("[data-numeric-display-value]")).to_have_count(0)
        search = page.locator("[data-browser-search-input]")
        expect(search).to_have_attribute("data-browser-search-scope", "session" if detail else "global")
        account = page.locator("#browser_wechat_account")
        expect(account).to_have_value("account:wxid_account_a")
        expect(account.locator("option:checked")).to_contain_text("wxid_account_a")
        expect(account.locator('option[value="account:wxid_account_b"]')).to_have_count(1)
        pending = page.locator("[data-wechat-read-pending]")
        status = pending.get_by_role("status")
        expect(status).to_have_text(
            "Checking saved records before displaying this view.", use_inner_text=True
        )
        expect(pending.locator("[data-wechat-read-title]")).to_be_hidden()
        assert status.evaluate("node => node.closest('[aria-busy]') === null")
        assert metrics.locator(".wechat-read-metric").first.evaluate(
            "node => getComputedStyle(node, '::after').animationName"
        ) == "none"
        if detail:
            expect(page.locator(".browser-wechat-session")).to_have_count(1)
            expect(page.get_by_role("heading", name="WeChat conversation", exact=True)).to_be_visible()
            expect(page.locator("[data-browser-session-tag]")).to_contain_text("This session")
            expect(pending.locator(".wechat-message-list")).to_have_attribute("inert", "")
            expect(pending.locator(".wechat-read-bubble")).to_have_count(6)
            assert pending.locator(".wechat-read-kind").bounding_box()["width"] > 40
            back = page.locator(".wechat-conversation-back").get_attribute("href")
            assert parse_qs(urlsplit(back).query) == {
                "view": ["text"], "source": ["wechat"], "account": ["account:wxid_account_a"],
                "chat_kind": ["group"], "sort": ["oldest"], "page": ["7"],
            }
        else:
            expect(page.get_by_role("heading", name="WeChat conversations", exact=True)).to_be_visible()
            expect(pending.locator(".wechat-conversations")).to_have_attribute("inert", "")
            expect(pending.locator("[data-table-body] tr")).to_have_count(8)
        expect(page.locator("[data-chat-message-id], tr[data-chat-session-id]")).to_have_count(0)
        expect(page.locator("button.wechat-exchange-import-button, .wechat-conversation-share")).to_have_count(0)
        expect(page.get_by_role("link", name="Export conversation as CSV", exact=True)).to_have_count(0)
        expect(page.get_by_text("No cached text found.", exact=True)).to_have_count(0)
        expect(page.get_by_text("No text messages match this search.", exact=True)).to_have_count(0)
        expect(page.get_by_text("No WeChat conversations match these filters.", exact=True)).to_have_count(0)
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        assert opened.documents == [opened.original_url]
        assert opened.errors == []
    finally:
        opened.close()


def test_pending_read_leaves_search_focus_and_polls_without_a_dialog(
    disposable_browser, read_server
):
    opened = _open_pending(disposable_browser, read_server, width=390)
    page = opened.page
    try:
        search = page.locator("[data-browser-search-input]")
        search.focus()
        _request_next_poll(page)
        _request_next_poll(page)
        expect(search).to_be_focused()
        expect(page.locator("#cache_wait_modal")).to_be_hidden()
        expect(page.get_by_role("region", name="Saved chat history")).to_have_attribute("aria-busy", "true")
        assert all(method == "GET" for method, _url in opened.scenario.requests)
        assert not read_server.controlled.phase.release.is_set()
        assert opened.documents == [opened.original_url]
        assert opened.errors == []
    finally:
        opened.close()


def test_ready_reloads_the_exact_url_once_even_if_the_same_task_remains_pending(
    disposable_browser, read_server
):
    opened = _open_pending(disposable_browser, read_server, detail=True)
    page = opened.page
    try:
        page.evaluate("history.replaceState({unrelated: {value: 'preserved'}}, '', location.href)")
        opened.scenario.state = "succeeded"
        with page.expect_navigation(wait_until="domcontentloaded"), page.expect_request(_STATUS_PATTERN):
            _advance_to_next_poll(page)
        expect(page.locator("[data-wechat-read-retry]")).to_be_visible()
        expect(page.locator("#cache_wait_modal")).to_be_hidden()
        page.clock.run_for(30_000)
        assert opened.documents == [opened.original_url, opened.original_url]
        assert page.url == opened.original_url
        assert page.evaluate("history.state.unrelated") == {"value": "preserved"}
        assert opened.errors == []
    finally:
        opened.close()


def test_restored_pending_page_resumes_the_inline_skeleton(
    disposable_browser, read_server
):
    opened = _open_pending(disposable_browser, read_server)
    page = opened.page
    try:
        opened.scenario.hold_next = True
        _request_next_poll(page, wait_response=False)
        assert len(opened.scenario.held) == 1
        page.evaluate("""() => {
            window.dispatchEvent(new PageTransitionEvent('pagehide', {persisted: true}));
            window.dispatchEvent(new PageTransitionEvent('pageshow', {persisted: true}));
        }""")
        page.wait_for_function("window.__wechatReadProbe.states.length === 2")
        assert page.evaluate("window.__wechatReadProbe.attempts") == 3
        expect(page.get_by_role("region", name="Saved chat history")).to_have_attribute("aria-busy", "true")
        expect(page.locator("#cache_wait_modal")).to_be_hidden()

        # A pre-restore response cannot complete the replacement polling run.
        opened.scenario.state = "succeeded"
        opened.scenario.fulfill(opened.scenario.held.pop())
        page.wait_for_function("window.__wechatReadProbe.states.length === 3")
        assert opened.documents == [opened.original_url]
        expect(page.locator("#cache_wait_modal")).to_be_hidden()
        assert page.evaluate("window.__wechatReadProbe.delays") == [250, 250]
        with page.expect_navigation(wait_until="domcontentloaded"):
            page.clock.run_for(250)
        expect(page.locator("[data-wechat-read-retry]")).to_be_visible()
        expect(page.locator("#cache_wait_modal")).to_be_hidden()
        page.clock.run_for(30_000)
        assert opened.documents == [opened.original_url, opened.original_url]
        assert page.url == opened.original_url
        assert opened.errors == []
    finally:
        opened.close()


def _assert_conversation_search_axis(page):
    search = page.locator(".browser-search-control").bounding_box()
    theme = page.locator("#global_theme_toggle").bounding_box()
    assert search is not None and theme is not None
    assert search["x"] + search["width"] - search["height"] / 2 == pytest.approx(
        theme["x"] + theme["width"] / 2, abs=1
    )


@pytest.mark.parametrize("width", [1280, 735, 390])
@pytest.mark.parametrize("detail", [False, True])
def test_successful_read_reloads_into_the_same_layout_with_validated_records(
    disposable_browser, read_server, monkeypatch, width, detail
):
    paginated_detail = detail and width == 735
    if paginated_detail:
        read_server.controlled.original = partial(read_server.controlled.original, page_size=1)
        refresh_service = read_server.application.extensions["wechat_mac_refresh"]
        monkeypatch.setattr(refresh_service, "available", lambda *_args: True)
    scenario = ReadStatusScenario()
    scenario.state = None
    opened = _open_pending(disposable_browser, read_server, width=width, detail=detail, scenario=scenario)
    page = opened.page
    result_selector = ".wechat-message-list" if detail else ".wechat-conversations"
    layout = (
        "[data-layout-role=title-rail]", ".browser-content-toolbar",
        ".browser-search-control", ".browser-metric-grid", result_selector,
    )

    try:
        # Fallback fonts can change the normal line height of metric labels.
        page.evaluate("document.fonts.ready")
        if detail:
            _assert_conversation_search_axis(page)
        pending_boxes = [page.locator(selector).bounding_box() for selector in layout]
        _finish_pending_read(page, read_server)
        expect(page.locator(".browser-metric-grid [data-numeric-display-value]")).to_have_count(3)
        records = page.locator("[data-chat-message-id]" if detail else "[data-chat-session-id]")
        expect(records.first).to_be_visible()
        expect(page.locator("[data-wechat-conversation-refresh]")).to_have_count(
            1 if paginated_detail else 0
        )
        expect(page.get_by_role("navigation", name="Message pages")).to_have_count(
            1 if paginated_detail else 0
        )
        page.evaluate("document.fonts.ready")
        if detail:
            _assert_conversation_search_axis(page)
        for selector, pending in zip(layout, pending_boxes, strict=True):
            ready = page.locator(selector).bounding_box()
            assert pending is not None and ready is not None, selector
            assert ready["x"] == pytest.approx(pending["x"], abs=1), selector
            assert ready["width"] == pytest.approx(pending["width"], abs=1), selector
            if selector != result_selector or (detail and width == 735):
                assert ready["y"] == pytest.approx(pending["y"], abs=1), selector
        expect(page.locator("#cache_wait_modal")).to_be_hidden()
        # A same-URL reload can expose parsed body content before deferred scripts finish.
        page.wait_for_function("window.__wechatReadProbe.domContentLoaded")
        assert page.evaluate("history.state?.agenticContextWechatReadReloadV1 || null") is None, {
            "errors": opened.errors,
            "lifecycle": page.evaluate("window.__wechatReadProbe"),
            "ready_state": page.evaluate("document.readyState"),
        }
        page.clock.run_for(30_000)
        assert opened.documents == [opened.original_url, opened.original_url]
        assert page.url == opened.original_url
        assert opened.errors == []
    finally:
        opened.close()


@pytest.mark.parametrize("read_server", [101], indirect=True)
def test_manual_reload_of_ready_conversation_keeps_messages_without_loading_again(disposable_browser, read_server):
    scenario = ReadStatusScenario()
    scenario.state = None
    opened = _open_pending(disposable_browser, read_server, detail=True, scenario=scenario)
    page = opened.page
    try:
        _finish_pending_read(page, read_server)
        messages = page.locator("[data-chat-message-id]")
        expect(messages.first).to_be_visible()
        message_ids = messages.evaluate_all("rows => rows.map(row => row.dataset.chatMessageId)")
        blocked = read_server.controlled.reset()
        for _ in range(2):
            page.reload(wait_until="domcontentloaded")
            assert page.url == opened.original_url
            expect(page.locator("[data-wechat-read-pending]")).to_have_count(0)
            expect(messages.first).to_be_visible()
            assert messages.evaluate_all("rows => rows.map(row => row.dataset.chatMessageId)") == message_ids
        assert not blocked.entered.is_set()
        assert opened.documents == [opened.original_url] * 4
    finally:
        opened.close()


@pytest.mark.parametrize("read_server", [101], indirect=True)
@pytest.mark.parametrize(("width", "size"), [(626, 30), (390, 28), (320, 24)])
def test_pending_pagination_matches_ready_page_button_geometry(
    disposable_browser, read_server, width, size
):
    scenario = ReadStatusScenario()
    scenario.state = None
    opened = _open_pending(disposable_browser, read_server, width=width, detail=True, scenario=scenario)
    page = opened.page
    geometry = """nodes => nodes.map(node => {
        const {width, height} = node.getBoundingClientRect();
        const {borderRadius, cornerShape} = getComputedStyle(node);
        return {width, height, borderRadius, cornerShape};
    })"""
    try:
        pending = page.locator(".wechat-read-pagination")
        expect(pending).to_be_visible()
        expect(pending).to_have_attribute("aria-hidden", "true")
        pending_box = pending.bounding_box()
        pending_slots = pending.locator(".navigation-skeleton-line").evaluate_all(geometry)
        assert pending_slots

        _finish_pending_read(page, read_server)
        ready = page.get_by_role("navigation", name="Message pages", exact=True)
        expect(ready.get_by_role("link", name="Message page 2", exact=True)).to_have_attribute(
            "aria-current", "page"
        )
        ready_box = ready.bounding_box()
        ready_slots = ready.locator(".local-store-page-button")
        expect(ready_slots).to_have_count(2)
        ready_shapes = ready_slots.evaluate_all(geometry)
        assert all(slot == ready_shapes[0] for slot in pending_slots)
        assert ready_shapes[0]["width"] == ready_shapes[0]["height"] == size
        assert ready_shapes[0]["borderRadius"] == "50%"
        assert pending_box["y"] == pytest.approx(ready_box["y"], abs=1)
        assert pending_box["height"] == ready_box["height"]
        assert pending_box["x"] + pending_box["width"] / 2 == pytest.approx(
            ready_box["x"] + ready_box["width"] / 2, abs=1
        )
        assert opened.errors == []
    finally:
        opened.close()


@pytest.mark.parametrize(("width", "early_failure", "changes"), [
    (390, True, 1),
    (1280, False, 1),
    (1280, False, 2),
])
def test_conversation_follows_one_source_change_and_keeps_the_message_link(
    disposable_browser, read_server, monkeypatch, width, early_failure, changes
):
    from app.core import wechat_browser_read as reads

    service = read_server.application.extensions["wechat_browser_read"]
    load = partial(read_server.controlled.original, page_size=2)
    query = dict(source="wechat", account="account:wxid_account_a", chat_kind="group",
                 session=read_server.session, page=2, sort="newest")
    target = load(service.root, **query).items[-1].stable_id
    url = read_server.url + "/browser?view=text&" + urlencode(query) + "#wechat_message_" + target
    attempts = []

    def read_changing_source(*args, **kwargs):
        attempts.append(kwargs["page"])
        if len(attempts) <= changes:
            raise reads.WechatReadSourceChanged
        return load(*args, **kwargs)

    read_server.controlled.original = read_changing_source
    if early_failure:
        # Complete the failed task before Flask renders the first document.
        monkeypatch.setattr(reads, "READY_GRACE_SECONDS", 2)
        read_server.controlled.phase.release.set()
    context = disposable_browser.new_context(viewport={"width": width, "height": 840})
    page = context.new_page()
    posts, documents = [], []
    page.on("request", lambda r: posts.append(r.url) if r.method == "POST" else None)
    page.on("request", lambda r: documents.append(r.url) if r.resource_type == "document" else None)
    try:
        page.goto(url, wait_until="domcontentloaded")
        if not early_failure:
            expect(page.locator("[data-wechat-read-pending]")).to_have_attribute("data-state", "running")
            read_server.controlled.phase.release.set()
        if changes == 1:
            expect(page.locator("#wechat_message_" + target)).to_be_in_viewport()
            expect(page.locator("[data-wechat-read-pending]")).to_have_count(0)
            assert len(documents) == 2
        else:
            expect(page.locator("[data-wechat-read-retry]")).to_be_visible()
            expect(page.locator("[data-chat-message-id]")).to_have_count(0)
            assert len(documents) == 1
        assert page.url == url
        assert attempts == [2, 2]
        assert len(posts) == 1 and "/api/browser/wechat/read/" in posts[0]
    finally:
        context.close()


@pytest.mark.parametrize("detail", [False, True])
def test_failed_read_requires_manual_retry_and_then_starts_a_fresh_task(
    disposable_browser, read_server, detail
):
    scenario = ReadStatusScenario()
    scenario.state = None
    opened = _open_pending(
        disposable_browser, read_server, width=735 if detail else 1280,
        detail=detail, scenario=scenario,
    )
    page = opened.page
    try:
        original_task = page.locator("[data-wechat-read-pending]").get_attribute("data-task-id")
        read_server.controlled.phase.fail = True
        read_server.controlled.phase.release.set()
        for _ in range(5):
            if page.locator("[data-wechat-read-retry]").is_visible():
                break
            _request_next_poll(page)
        expect(page.locator("[data-wechat-read-retry]")).to_be_visible()
        expect(page.locator("[data-wechat-read-pending]")).to_have_attribute("data-state", "failed")
        if detail:
            _assert_conversation_search_axis(page)
        expect(page.locator("[data-wechat-read-placeholder]:not([hidden])")).to_have_count(0)
        expect(page.locator("[data-wechat-read-pending] [aria-busy=true]")).to_have_count(0)
        expect(page.locator("#cache_wait_modal")).to_be_hidden()
        assert opened.documents == [opened.original_url]
        assert "Synthetic private source failure" not in page.locator("body").inner_text()
        page.evaluate("""() => {
            window.dispatchEvent(new PageTransitionEvent('pagehide', {persisted: true}));
            window.dispatchEvent(new PageTransitionEvent('pageshow', {persisted: true}));
        }""")
        next_phase = read_server.controlled.reset()
        with page.expect_navigation(wait_until="domcontentloaded"):
            page.locator("[data-wechat-read-retry]").click()
        expect(page.get_by_role("region", name="Saved chat history")).to_have_attribute("aria-busy", "true")
        expect(page.locator("#cache_wait_modal")).to_be_hidden()
        expect(page.locator("[data-wechat-read-pending]")).not_to_have_attribute(
            "data-task-id", original_task
        )
        assert next_phase.entered.wait(1), "The retried saved-view loader did not start."
        assert len([method for method, _url in scenario.requests if method == "POST"]) == 1
        assert opened.documents == [opened.original_url, opened.original_url]
        assert opened.errors == []
    finally:
        opened.close()


def test_ready_read_yields_to_committed_conversation_back_navigation(
    disposable_browser, read_server
):
    opened = _open_pending(disposable_browser, read_server, detail=True)
    page = opened.page
    try:
        opened.scenario.hold_next = True
        _request_next_poll(page, wait_response=False)
        assert len(opened.scenario.held) == 1
        back = page.locator(".wechat-conversation-back")
        destination = back.evaluate("link => link.href")
        back.evaluate("link => link.click()")
        expect(page.locator("html")).to_have_attribute("data-navigation-target", "browser-text")
        opened.scenario.state = "succeeded"
        opened.scenario.fulfill(opened.scenario.held.pop())
        page.wait_for_function("window.__wechatReadProbe.states.includes('succeeded')")
        assert page.evaluate("history.state?.agenticContextWechatReadReloadV1 || null") is None
        assert opened.documents == [opened.original_url]
        opened.scenario.state = "running"
        with page.expect_navigation(wait_until="domcontentloaded"):
            page.clock.run_for(120)
        assert opened.documents == [opened.original_url, destination]
        assert page.url == destination
        assert opened.errors == []
    finally:
        opened.close()


def test_ready_response_for_an_old_url_cannot_reload_the_new_url(
    disposable_browser, read_server
):
    opened = _open_pending(disposable_browser, read_server)
    page = opened.page
    try:
        opened.scenario.hold_next = True
        _request_next_poll(page, wait_response=False)
        assert len(opened.scenario.held) == 1
        new_url = opened.original_url + "&read_test_navigation=changed"
        page.evaluate("url => history.replaceState(history.state, '', url)", new_url)
        opened.scenario.state = "succeeded"
        opened.scenario.fulfill(opened.scenario.held.pop())
        page.wait_for_function("window.__wechatReadProbe.states.includes('succeeded')")
        page.clock.run_for(30_000)
        assert page.url == new_url
        assert opened.documents == [opened.original_url]
        assert opened.errors == []
    finally:
        opened.close()


@pytest.mark.parametrize("mismatch", ["task", "generation"])
def test_mismatched_status_coordinates_cannot_trigger_a_ready_reload(
    disposable_browser, read_server, mismatch
):
    opened = _open_pending(disposable_browser, read_server)
    page = opened.page
    try:
        opened.scenario.state = "succeeded"
        opened.scenario.mismatch = mismatch
        _request_next_poll(page)
        expect(page.locator("[data-wechat-read-retry]")).to_be_visible()
        expect(page.locator("#cache_wait_modal")).to_be_hidden()
        page.clock.run_for(30_000)
        assert opened.documents == [opened.original_url]
        assert opened.errors == []
    finally:
        opened.close()


def test_status_transport_failure_budget_stops_polling_without_a_reload(
    disposable_browser, read_server
):
    scenario = ReadStatusScenario()
    scenario.status = 503
    opened = _open_pending(disposable_browser, read_server, scenario=scenario)
    page = opened.page
    try:
        retry = page.locator("[data-wechat-read-retry]")
        for _ in range(4):
            _request_next_poll(page)
        expect(retry).to_be_hidden()
        assert len(scenario.requests) == 5
        with page.expect_response(_STATUS_PATTERN):
            page.clock.fast_forward(30_000)
        expect(retry).to_be_visible()
        expect(page.locator("#cache_wait_modal")).to_be_hidden()
        assert len(scenario.requests) == 6
        page.clock.run_for(30_000)
        assert len(scenario.requests) == 6
        assert opened.documents == [opened.original_url]
        assert opened.errors == []
    finally:
        opened.close()


def test_expired_saved_view_retries_the_exact_document_without_posting_the_old_task(
    disposable_browser, read_server
):
    opened = _open_pending(disposable_browser, read_server, detail=True)
    page, scenario = opened.page, opened.scenario
    try:
        scenario.status = 404
        _request_next_poll(page)
        retry = page.locator("[data-wechat-read-retry]")
        expect(retry).to_be_visible()
        expect(page.locator("[data-wechat-read-copy]")).to_contain_text("The saved-view task expired.")
        assert [method for method, _url in scenario.requests] == ["GET", "GET"]
        assert opened.documents == [opened.original_url]
        scenario.status = None
        with page.expect_navigation(wait_until="domcontentloaded") as navigation:
            retry.click()
        assert navigation.value.request.method == "GET"
        assert opened.documents == [opened.original_url, opened.original_url]
        assert all(method == "GET" for method, _url in scenario.requests)
        assert opened.errors == []
    finally:
        opened.close()
