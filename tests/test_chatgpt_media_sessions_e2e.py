"""Disposable-browser coverage for the ChatGPT Media Sessions index.

Code version: v1.3.2-codex.0
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
import re
from threading import Thread

from PIL import Image
import pytest
from playwright.sync_api import Locator, Page, expect
from werkzeug.serving import make_server

from tests import test_sidebar_e2e as fixtures

disposable_browser = fixtures.disposable_browser

SESSION_COUNT = 26
# Scroll offsets round to whole pixels.
CENTER_TOLERANCE = 4
INDEX_PATH = "/browser?view=media&source=chatgpt&kind=all&q=&sort=newest&session_view=1&session_index=1"
# Landscape, 4:5 portrait, and tall portrait covers; any crop would change the rendered ratio.
LATEST_HEIGHTS = (200, 400, 700)
# This session's catalog omits the image size, so nothing reserves its cover before it loads.
UNSIZED_SESSION = 25


def _latest_width(session_number: int) -> int:
    """Give each session's newest image a distinct width so the shown cover is identifiable."""
    return 300 + session_number


def _latest_size(session_number: int) -> tuple[int, int]:
    return _latest_width(session_number), LATEST_HEIGHTS[session_number % len(LATEST_HEIGHTS)]


@pytest.fixture()
def sessions_server_url(tmp_path: Path) -> Iterator[str]:
    from app.web.app import create_app

    root = tmp_path / "local-store"
    project_dir = root / "media" / "chatgpt" / "demo-project"
    project_dir.mkdir(parents=True)
    entries: dict[str, dict[str, object]] = {}
    base = datetime(2026, 7, 1, tzinfo=UTC)
    for session_number in range(1, SESSION_COUNT + 1):
        image_count = (session_number % 3) + 1
        for image_number in range(1, image_count + 1):
            is_latest = image_number == image_count
            width, height = _latest_size(session_number) if is_latest else (100 + image_number, 400)
            filename = f"s{session_number:02d}-{image_number}.png"
            Image.new("RGB", (width, height), (session_number * 9 % 256, 120, 200)).save(project_dir / filename)
            created_at = base + timedelta(days=session_number, hours=image_number)
            entries[f"file-{filename}"] = {
                "file_id": f"file-{filename}",
                "relative_path": filename,
                "conversation_url": f"https://chatgpt.com/c/session-{session_number:02d}",
                "conversation_title": f"Session {session_number:02d}",
                "created_at": created_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
            }
            if session_number != UNSIZED_SESSION:
                entries[f"file-{filename}"].update({"width": width, "height": height})
    (project_dir / ".chatgpt_catalog.json").write_text(json.dumps({"entries": entries}), encoding="utf-8")

    app = create_app(
        root,
        computer_use_settings_path=tmp_path / "settings.json",
        computer_use_runtime_root=tmp_path / "runtime",
        agent_external_operations_enabled=False,
    )
    app.config.update(TESTING=True)
    server = make_server("127.0.0.1", 0, app, threaded=True)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _column_count(page: Page, selector: str) -> int:
    """Count cards on the first rendered row regardless of track spans."""
    return page.locator(selector).evaluate(
        """element => {
            const cards = [...element.querySelectorAll(':scope > [data-chatgpt-session-card]')];
            const firstTop = cards[0]?.offsetTop;
            return cards.filter(card => card.offsetTop === firstTop).length;
        }"""
    )


def _cover_geometry(card: Locator) -> dict[str, float | str]:
    return card.evaluate(
        """card => {
            const cover = card.querySelector('.browser-session-cover');
            const image = cover.querySelector('img');
            const coverBox = cover.getBoundingClientRect();
            const imageBox = image.getBoundingClientRect();
            return {
                naturalWidth: image.naturalWidth,
                naturalHeight: image.naturalHeight,
                coverLeft: coverBox.left, coverTop: coverBox.top,
                coverRight: coverBox.right, coverBottom: coverBox.bottom,
                coverWidth: coverBox.width, coverHeight: coverBox.height,
                imageLeft: imageBox.left, imageTop: imageBox.top,
                imageRight: imageBox.right, imageBottom: imageBox.bottom,
                imageWidth: imageBox.width, imageHeight: imageBox.height,
                fit: getComputedStyle(image).objectFit,
                titleTop: card.querySelector('.browser-session-card-title').getBoundingClientRect().top,
            };
        }"""
    )


def _assert_uncropped(geometry: dict[str, float | str], cover_width: float | None = None) -> None:
    """The whole image is drawn at the full cover width in its own ratio and inside the cover."""
    natural_ratio = geometry["naturalWidth"] / geometry["naturalHeight"]
    rendered_ratio = geometry["imageWidth"] / geometry["imageHeight"]
    assert abs(rendered_ratio - natural_ratio) <= 0.02 * natural_ratio, geometry
    assert abs(geometry["imageWidth"] - geometry["coverWidth"]) <= 1, geometry
    if cover_width is not None:
        assert round(geometry["coverWidth"]) == cover_width, geometry
    for edge in ("Left", "Top"):
        assert geometry[f"image{edge}"] >= geometry[f"cover{edge}"] - 0.5, geometry
    for edge in ("Right", "Bottom"):
        assert geometry[f"image{edge}"] <= geometry[f"cover{edge}"] + 0.5, geometry
    assert geometry["fit"] == "contain", geometry


@pytest.mark.parametrize("sessions_index", [False, True], ids=["media", "sessions"])
@pytest.mark.parametrize("list_view", [False, True], ids=["grid", "list"])
def test_gallery_card_bottom_edge_stays_hovered(
    disposable_browser, sessions_server_url, sessions_index, list_view,
):
    media_path = "/browser?view=media&source=chatgpt&session_view=1&session=chatgpt:session:demo-project:session-24"
    path = f"{INDEX_PATH}&page=2" if sessions_index else media_path
    width = 560 if list_view else 1_093
    context = disposable_browser.new_context(viewport={"width": width, "height": 950})
    try:
        page = context.new_page()
        page.goto(f"{sessions_server_url}{path}")
        if list_view:
            page.get_by_role("button", name="List view").click()
            expect(page.locator(".browser-gallery")).to_have_attribute("data-view", "list")

        selector = ".browser-session-card" if sessions_index else ".browser-media-card"
        card = page.locator(selector).first
        # The preview observer assigns src after the card enters the viewport.
        image = card.locator("img")
        expect(image).to_have_attribute("src", re.compile(r".+"))
        image.evaluate("image => image.decode()")
        page.evaluate("document.fonts.ready")
        page.mouse.move(2, 2)
        point = card.evaluate(
            """card => {
                const scrollport = card.closest('[data-layout-role="content-scrollport"]');
                const viewport = scrollport.getBoundingClientRect();
                scrollport.scrollBy({
                    top: card.getBoundingClientRect().bottom - viewport.bottom + 64,
                    behavior: 'instant',
                });
                const { left, width, bottom } = card.getBoundingClientRect();
                const x = Math.floor(left + width / 2);
                const y = Math.floor(bottom) - 1;
                return { x, y, bottom, hits: card.contains(document.elementFromPoint(x, y)) };
            }"""
        )
        assert point["hits"], point
        resting_shadow = card.evaluate("card => getComputedStyle(card).boxShadow")
        page.mouse.move(point["x"], point["y"])
        assert card.evaluate(
            """(card, { x, y, bottom }) => new Promise(resolve => {
                const end = performance.now() + 300;
                function sample(now) {
                    if (!card.matches(':hover') || !card.contains(document.elementFromPoint(x, y))
                        || Math.abs(card.getBoundingClientRect().bottom - bottom) >= 0.5) {
                        resolve(false);
                    } else if (now < end) {
                        requestAnimationFrame(sample);
                    } else {
                        resolve(true);
                    }
                }
                requestAnimationFrame(sample);
            })""",
            point,
        )
        expect(card).not_to_have_css("box-shadow", resting_shadow)

        page.mouse.move(2, 2)
        page.keyboard.press("Tab")
        control = card.locator(".browser-session-open" if sessions_index else "[data-media-open]")
        control.focus()
        expect(control).to_be_focused()
        expect(card).to_have_css("box-shadow", re.compile(r"0px 0px 0px 3px"))
    finally:
        context.close()


def test_sessions_index_shows_each_sessions_latest_image_in_grid_and_list(
    disposable_browser, sessions_server_url,
):
    context = disposable_browser.new_context(viewport={"width": 1280, "height": 900})
    try:
        page = context.new_page()
        errors: list[str] = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto(f"{sessions_server_url}{INDEX_PATH}")

        cards = page.locator("[data-chatgpt-session-card]")
        gallery = page.locator(".browser-session-gallery")
        expect(cards).to_have_count(24)
        expect(gallery).to_have_attribute("data-view", "grid")
        assert _column_count(page, ".browser-session-gallery") == 4
        expect(page.get_by_role("group", name="Media view")).to_be_visible()

        # Sessions are newest first, and each cover is the newest image of its own session.
        first_row = [cards.nth(offset) for offset in range(4)]
        for offset, card in enumerate(first_row):
            session_number = SESSION_COUNT - offset
            expect(card.locator(".browser-session-card-title")).to_have_text(f"Session {session_number:02d}")
            expect(card.locator("img")).to_have_js_property("naturalWidth", _latest_width(session_number))
            image_count = (session_number % 3) + 1
            expect(card.locator(".browser-session-card-count")).to_have_text(
                f"{image_count} image" + ("" if image_count == 1 else "s")
            )
        expect(cards.nth(1).locator("img")).not_to_have_attribute("height", re.compile(r".+"))
        expect(cards.first.locator("img")).to_have_attribute("height", "700")

        # Landscape, portrait, tall, and size-less covers all render whole at the full card width.
        # The row's covers share the tallest image's height, so every title stays aligned.
        geometries = [_cover_geometry(card) for card in first_row]
        for geometry in geometries:
            _assert_uncropped(geometry)
        assert max(g["coverHeight"] for g in geometries) - min(g["coverHeight"] for g in geometries) <= 1
        assert max(g["titleTop"] for g in geometries) - min(g["titleTop"] for g in geometries) <= 1
        tallest = max(geometries, key=lambda g: g["imageHeight"])
        assert abs(tallest["imageHeight"] - tallest["coverHeight"]) <= 1, tallest

        page.get_by_role("button", name="List view").click()
        expect(gallery).to_have_attribute("data-view", "list")
        expect(gallery).to_have_attribute("aria-label", "ChatGPT sessions list")
        assert _column_count(page, ".browser-session-gallery") == 1
        expect(cards.first.locator("img")).to_have_js_property("naturalWidth", _latest_width(SESSION_COUNT))
        for card in first_row:
            _assert_uncropped(_cover_geometry(card), cover_width=112)

        # The layout choice is shared with the media gallery and survives a reload.
        page.reload()
        expect(gallery).to_have_attribute("data-view", "list")
        page.get_by_role("button", name="Grid view").click()
        expect(gallery).to_have_attribute("data-view", "grid")
        assert _column_count(page, ".browser-session-gallery") == 4
        assert not errors
    finally:
        context.close()


def test_session_covers_open_their_session_and_back_link_returns_to_the_same_page(
    disposable_browser, sessions_server_url,
):
    context = disposable_browser.new_context(viewport={"width": 848, "height": 1218})
    try:
        page = context.new_page()
        page.goto(f"{sessions_server_url}{INDEX_PATH}&page=2")
        cards = page.locator("[data-chatgpt-session-card]")
        sessions_link = page.locator("[data-chatgpt-session-index]")
        session_view_button = page.locator("[data-chatgpt-session-view]")

        # 26 sessions leave the two oldest on the second page of covers.
        expect(cards).to_have_count(2)
        expect(sessions_link).to_have_count(0)
        expect(session_view_button).to_have_attribute("aria-pressed", "false")
        expect(cards.first.locator(".browser-session-card-title")).to_have_text("Session 02")

        cards.first.locator("a").click()
        page.wait_for_url(re.compile(r"session=chatgpt:session:demo-project:session-02"))
        expect(page.locator(".browser-session-name-metric strong")).to_have_text("Session 02")
        expect(page.locator(".browser-media-card")).to_have_count((2 % 3) + 1)
        expect(sessions_link).to_have_count(1)
        expect(sessions_link).to_have_text("Back to all sessions")
        expect(sessions_link).to_have_attribute("href", re.compile(r"session_index=1.*page=2"))
        expect(session_view_button).to_have_attribute("aria-pressed", "true")
        assert "session_index" not in page.url

        sessions_link.focus()
        expect(sessions_link).to_be_focused()
        page.keyboard.press("Enter")
        page.wait_for_url(re.compile(r"session_index=1"))
        assert "page=2" in page.url
        expect(cards).to_have_count(2)
        expect(sessions_link).to_have_count(0)
        expect(cards.first.locator(".browser-session-card-title")).to_have_text("Session 02")
        # The index marks the session just left, and keyboard focus returns to its cover.
        origin = page.locator("[data-session-return-origin]")
        expect(origin).to_have_count(1)
        expect(origin.locator(".browser-session-card-title")).to_have_text("Session 02")
        expect(origin.locator("a")).to_be_focused()

        # Session View leaves the index for the one-session-per-page view.
        session_view_button.click()
        page.wait_for_url(lambda url: "session_index" not in url and "session_view=1" in url)
        expect(page.locator("[data-chatgpt-session-card]")).to_have_count(0)
        expect(page.locator(".browser-media-card").first).to_be_visible()
        expect(sessions_link).to_have_text("Back to all sessions")

        # The flat gallery uses the shorter label and the same native index link.
        session_view_button.click()
        page.wait_for_url(re.compile(r"session_view=0"))
        expect(sessions_link).to_have_text("All sessions")
        sessions_link.click()
        page.wait_for_url(re.compile(r"session_index=1"))
        expect(cards).to_have_count(24)
        expect(sessions_link).to_have_count(0)
    finally:
        context.close()


@pytest.fixture
def session_refresh_page(disposable_browser, sessions_server_url) -> Iterator[Page]:
    context = disposable_browser.new_context(reduced_motion="reduce")
    try:
        page = context.new_page()
        page.clock.install()
        page.goto(
            f"{sessions_server_url}/browser?view=media&source=chatgpt&session_view=1"
            "&session=chatgpt:session:demo-project:session-24"
        )
        page.evaluate("""() => {
            const fetch = window.fetch.bind(window);
            const probe = window.refreshProbe = {reads: 0, errors: [], statuses: []};
            window.alert = message => probe.errors.push(message);
            window.fetch = async (url, options) => {
                const start = url === "/api/browser/chatgpt/session/refresh";
                if (!start && url !== "/test/refresh-status") return fetch(url, options);
                const payload = start
                    ? {status_url: "/test/refresh-status", resource_count: 99_999_999}
                    : probe.statuses[probe.reads++] ?? {running: false, phase: "finished", downloaded_images: 100_000_000};
                if (probe.hold === (start ? "start" : "status")) {
                    // Simulate a transport that delivers a late response despite cancellation.
                    probe.signal = options.signal;
                    await new Promise(resolve => { probe.release = resolve; });
                }
                return {ok: payload !== 503, status: payload === 503 ? 503 : 200, json: async () => payload};
            };
        }""")
        yield page
    finally:
        context.close()


@pytest.mark.parametrize(("dismiss", "width"), [("close", 1_280), ("escape", 390), ("pagehide", 1_280)])
def test_session_refresh_aborts_without_late_navigation(session_refresh_page, dismiss, width):
    page = session_refresh_page
    page.set_viewport_size({"width": width, "height": 844})
    toggle = page.locator("#sidebar_toggle")
    if width == 390 and toggle.get_attribute("aria-expanded") == "true":
        toggle.click()
    original = page.url
    navigations = []
    page.on("request", lambda request: request.is_navigation_request() and navigations.append(request.url))
    hold = "start" if dismiss == "pagehide" else "status"
    page.evaluate("hold => { refreshProbe.hold = hold; }", hold)
    button = page.locator("[data-chatgpt-session-refresh]")
    button.click()
    page.clock.run_for(1_100)
    assert page.evaluate("Boolean(refreshProbe.release)")
    expect(button).to_be_disabled()
    if dismiss == "close":
        page.locator("#cache_wait_modal .workspace-modal-dialog").hover()
        page.get_by_role("button", name="Close waiting notification").click()
    elif dismiss == "escape":
        page.keyboard.press("Escape")
    else:
        page.evaluate("window.dispatchEvent(new PageTransitionEvent('pagehide', {persisted: true}))")
    assert page.evaluate("refreshProbe.signal?.aborted")
    expect(button).to_be_enabled()
    page.evaluate("refreshProbe.release()")
    page.clock.run_for(2_100)
    expect(page.locator("#cache_wait_modal")).to_be_hidden()
    expect(button).to_be_enabled()
    assert page.evaluate("refreshProbe.reads") == (0 if hold == "start" else 1)
    assert page.evaluate("refreshProbe.errors") == []
    assert not navigations
    expect(page).to_have_url(original)


@pytest.mark.parametrize("phase", ["stopped", "failed", "unreachable", "malformed"])
def test_session_refresh_fails_without_redirecting(session_refresh_page, phase):
    page = session_refresh_page
    original = page.url
    if phase in {"unreachable", "malformed"}:
        statuses = [503 if phase == "unreachable" else {"running": "false"}] * 5
    else:
        statuses = [{"running": False, "phase": phase}]
    page.evaluate("statuses => { refreshProbe.statuses = statuses; }", statuses)
    button = page.locator("[data-chatgpt-session-refresh]")
    button.click()
    page.clock.run_for(6_100)
    assert page.evaluate("refreshProbe.reads") == len(statuses)
    assert len(page.evaluate("refreshProbe.errors")) == 1
    expect(page.locator("#cache_wait_modal")).to_be_hidden()
    expect(button).to_be_enabled()
    expect(page).to_have_url(original)


def test_session_refresh_stays_indeterminate_until_finished(session_refresh_page):
    page = session_refresh_page
    page.evaluate("""refreshProbe.statuses = [
        {running: true, downloaded_images: 99_999_999, discovered_images: 100_000_000},
        {running: true, downloaded_images: 100_000_000, discovered_images: 100_000_000}
    ]""")
    page.locator("[data-chatgpt-session-refresh]").click()
    dialog = page.get_by_role("dialog", name="Refreshing ChatGPT session")
    for count in (1, 2):
        page.clock.run_for(1_000)
        assert page.evaluate("refreshProbe.reads") == count
        expect(dialog).to_be_visible()
        expect(dialog).to_have_attribute("aria-busy", "true")
        expect(dialog.get_by_role("progressbar")).to_have_count(0)
        expect(dialog).not_to_contain_text("%")
    page.clock.run_for(1_100)
    expect(page.locator("[data-session-refresh-title]")).to_have_text("Added 1 generated image")
    expect(dialog).to_be_hidden()


def _return_origin_state(origin: Locator) -> dict[str, float | bool | str]:
    """Measure the marked cover against its scrollport and the standard blue glow."""
    return origin.evaluate(
        """card => {
            const scrollport = card.closest('[data-layout-role="content-scrollport"]');
            const box = card.getBoundingClientRect();
            const port = scrollport.getBoundingClientRect();
            const reference = document.createElement('span');
            reference.style.border = '1px solid var(--accent-border-medium)';
            reference.style.boxShadow = '0 0 0 4px var(--accent-focus-ring), 0 0 18px var(--accent-focus-glow)';
            card.append(reference);
            const glow = getComputedStyle(reference).boxShadow;
            const border = getComputedStyle(reference).borderTopColor;
            reference.remove();
            const style = getComputedStyle(card);
            return {
                centerOffset: (box.top + box.bottom) / 2 - (port.top + port.bottom) / 2,
                visible: box.bottom > port.top && box.top < port.bottom,
                scrollTop: scrollport.scrollTop,
                atEnd: scrollport.scrollTop + scrollport.clientHeight >= scrollport.scrollHeight - 2,
                glows: glow !== 'none' && style.boxShadow.endsWith(glow),
                accentBorder: style.borderTopColor === border,
                documentOverflow: document.documentElement.scrollWidth - innerWidth,
            };
        }"""
    )


def test_returning_to_the_index_scrolls_to_and_glows_the_session_just_left(
    disposable_browser, sessions_server_url,
):
    context = disposable_browser.new_context(viewport={"width": 812, "height": 700})
    try:
        page = context.new_page()
        errors: list[str] = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto(f"{sessions_server_url}{INDEX_PATH}")
        cards = page.locator("[data-chatgpt-session-card]")
        expect(cards).to_have_count(24)
        expect(page.locator("[data-session-return-origin]")).to_have_count(0)

        # Session 05 sits near the end of the first index page, far below the fold.
        expect(cards.nth(21).locator(".browser-session-card-title")).to_have_text("Session 05")
        cards.nth(21).locator("a").click()
        page.wait_for_url(re.compile(r"session=chatgpt:session:demo-project:session-05"))
        # Moving on inside Session View forgets the index page, yet the link still names the session.
        page.locator('[data-pagination-target="23"]').first.click()
        expect(page.locator(".browser-session-name-metric strong")).to_have_text("Session 04")
        back_link = page.locator("[data-chatgpt-session-index]")
        expect(back_link).to_have_attribute(
            "href", re.compile(r"session_index=1&session=chatgpt:session:demo-project:session-04$"),
        )
        back_link.click()
        page.wait_for_url(re.compile(r"session_index=1"))

        origin = page.locator("[data-session-return-origin]")
        expect(origin).to_have_count(1)
        expect(origin.locator(".browser-session-card-title")).to_have_text("Session 04")
        expect(cards).to_have_count(24)
        expect(origin.locator("a")).to_be_focused()
        # Focus lifts the card through its usual shadow transition; measure the settled state.
        page.wait_for_function(
            "() => !document.querySelector('[data-session-return-origin]').getAnimations().length"
        )
        state = _return_origin_state(origin)
        assert state["visible"], state
        assert state["scrollTop"] > 0, state
        assert abs(state["centerOffset"]) <= CENTER_TOLERANCE or state["atEnd"], state
        assert state["glows"] and state["accentBorder"], state
        assert state["documentOverflow"] <= 1, state
        # Only the origin carries the glow.
        assert not _return_origin_state(cards.first)["glows"]

        # A sidebar filter change starts over without the origin.
        page.locator('select[name="sort"]').evaluate(
            """select => {
                select.value = "oldest";
                select.dispatchEvent(new Event("change", {bubbles: true}));
            }"""
        )
        page.wait_for_url(re.compile(r"sort=oldest"))
        assert "session=" not in page.url
        expect(cards.first.locator(".browser-session-card-title")).to_have_text("Session 01")
        expect(page.locator("[data-session-return-origin]")).to_have_count(0)
        assert not errors
    finally:
        context.close()


def test_return_origin_stays_centered_while_a_cover_above_it_loads(
    disposable_browser, sessions_server_url,
):
    context = disposable_browser.new_context(viewport={"width": 812, "height": 520})
    try:
        page = context.new_page()
        page.goto(f"{sessions_server_url}{INDEX_PATH}")
        page.get_by_role("button", name="List view").click()
        cards = page.locator("[data-chatgpt-session-card]")
        # Session 25 has no recorded size, so its list row grows once its cover loads.
        expect(cards.nth(1).locator(".browser-session-card-title")).to_have_text(f"Session {UNSIZED_SESSION}")
        expect(cards.nth(2).locator(".browser-session-card-title")).to_have_text("Session 24")
        cards.nth(2).locator("a").click()
        page.wait_for_url(re.compile(r"session=chatgpt:session:demo-project:session-24"))
        page.locator("[data-chatgpt-session-index]").click()
        page.wait_for_url(re.compile(r"session_index=1"))

        # The row right above the origin is in view, so its cover loads after the first scroll.
        origin = page.locator("[data-session-return-origin]")
        expect(origin.locator(".browser-session-card-title")).to_have_text("Session 24")
        expect(page.locator(".browser-session-gallery")).to_have_attribute("data-view", "list")
        expect(cards.nth(1).locator("img")).to_have_js_property("naturalWidth", _latest_width(UNSIZED_SESSION))
        page.wait_for_function(
            """tolerance => {
                const card = document.querySelector('[data-session-return-origin]');
                const scrollport = card.closest('[data-layout-role="content-scrollport"]');
                const box = card.getBoundingClientRect();
                const port = scrollport.getBoundingClientRect();
                return scrollport.scrollTop > 0
                    && Math.abs((box.top + box.bottom) / 2 - (port.top + port.bottom) / 2) <= tolerance;
            }""",
            arg=CENTER_TOLERANCE,
        )
    finally:
        context.close()


def test_sessions_index_survives_filter_changes_pagination_and_dock_navigation(
    disposable_browser, sessions_server_url,
):
    context = disposable_browser.new_context(viewport={"width": 1280, "height": 900})
    try:
        page = context.new_page()
        page.goto(f"{sessions_server_url}{INDEX_PATH}")
        cards = page.locator("[data-chatgpt-session-card]")
        expect(cards).to_have_count(24)
        expect(page.locator('select[name="sort"]')).to_have_value("newest")
        expect(page.locator("label.browser-filter-field", has_text="Session order")).to_be_visible()

        # A sidebar filter change keeps the index instead of dropping back to Session View.
        page.locator('select[name="sort"]').evaluate(
            """select => {
                select.value = "oldest";
                select.dispatchEvent(new Event("change", {bubbles: true}));
            }"""
        )
        page.wait_for_url(re.compile(r"sort=oldest"))
        assert "session_index=1" in page.url
        expect(cards.first.locator(".browser-session-card-title")).to_have_text("Session 01")

        page.locator('[data-pagination-target="2"]').first.click()
        page.wait_for_url(re.compile(r"page=2"))
        assert "session_index=1" in page.url
        expect(cards).to_have_count(2)

        # Leaving for another dock section and returning restores the same index.
        page.locator('[data-dock-section="settings"]').click()
        page.wait_for_url(re.compile(r"/settings"))
        restored = page.locator('[data-dock-section="local-resources"]').get_attribute("href")
        assert restored is not None
        assert "session_index=1" in restored
        assert "sort=oldest" in restored
    finally:
        context.close()


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_sessions_index_fits_a_phone_in_grid_and_list(disposable_browser, sessions_server_url, theme):
    context = disposable_browser.new_context(
        viewport={"width": 390, "height": 844},
        color_scheme=theme,
        has_touch=True,
        is_mobile=True,
    )
    try:
        page = context.new_page()
        page.goto(f"{sessions_server_url}{INDEX_PATH}")
        cards = page.locator("[data-chatgpt-session-card]")
        gallery = page.locator(".browser-session-gallery")
        expect(cards).to_have_count(24)
        assert _column_count(page, ".browser-session-gallery") == 2
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        first_box = cards.first.bounding_box()
        assert 0 <= first_box["x"] and first_box["x"] + first_box["width"] <= 390

        for offset in range(2):
            expect(cards.nth(offset).locator("img")).to_have_js_property(
                "naturalWidth", _latest_width(SESSION_COUNT - offset),
            )
            _assert_uncropped(_cover_geometry(cards.nth(offset)))

        page.get_by_role("button", name="List view").click()
        expect(gallery).to_have_attribute("data-view", "list")
        assert _column_count(page, ".browser-session-gallery") == 1
        _assert_uncropped(_cover_geometry(cards.first), cover_width=88)
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")

        # The back link fits on a phone and remains reachable by touch.
        cards.first.locator("a").tap()
        page.wait_for_url(re.compile(r"session=chatgpt:session:demo-project:session-26"))
        back_link = page.get_by_role("link", name="Back to all sessions")
        expect(back_link).to_be_visible()
        back_box = back_link.bounding_box()
        assert back_box is not None
        assert 0 <= back_box["x"] and back_box["x"] + back_box["width"] <= 390
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        back_link.tap()
        page.wait_for_url(re.compile(r"session_index=1"))
        expect(cards).to_have_count(24)
    finally:
        context.close()
