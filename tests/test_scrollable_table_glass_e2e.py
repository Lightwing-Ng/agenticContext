"""Check real table rows pass behind a single fixed or sticky glass header.

Code version: v1.0.1-codex.0
"""

from __future__ import annotations

from urllib.parse import urlencode

import pytest
from playwright.sync_api import Locator, Page, expect

from tests import test_browser_session_columns_e2e as sessions
from tests import test_wechat_contact_analysis_e2e as contacts
from tests import test_wechat_refresh_e2e as wechat
from tests.frosted_glass import STRIPED_BACKGROUND, assert_frosted_glass


disposable_browser = wechat.disposable_browser
wechat_server = wechat.wechat_server
contact_analysis_server = contacts.contact_analysis_server
session_column_browser_server_url = sessions.session_column_browser_server_url
roster_app = wechat.roster_app
roster_server = wechat.roster_server
refresh_keys = wechat.refresh_keys


@pytest.fixture(params=[(1280, "light"), (390, "dark")], ids=["desktop", "phone"])
def table_page(request, disposable_browser):
    width, scheme = request.param
    context = disposable_browser.new_context(
        viewport={"width": width, "height": 900},
        reduced_motion="reduce",
        color_scheme=scheme,
    )
    try:
        yield context.new_page()
    finally:
        context.close()


def _assert_header_paint(page: Page, header: Locator) -> None:
    expect(header).to_be_visible()
    header.scroll_into_view_if_needed()
    metrics = header.evaluate("""async (header, background) => {
        await document.fonts.ready;
        const inline = header.matches('thead');
        const scroll = inline ? header.closest('[role="region"]')
            : header.parentElement.querySelector(':scope > [data-table-scroll]');
        const table = inline ? header.closest('table') : scroll.querySelector('[data-table-body]');
        const rows = table.tBodies[0];
        // Keep the first row intact for the live column measurement controller.
        const cell = rows.insertRow(1).insertCell();
        cell.id = 'glass_probe';
        cell.colSpan = rows.rows[0].cells.length;
        cell.style.height = scroll.clientHeight + 2 * header.offsetHeight + 'px';
        cell.style.background = background;
        const frame = () => new Promise(resolve => requestAnimationFrame(resolve));
        await frame();
        const top = scroll.getBoundingClientRect().top + scroll.clientTop;
        const width = Math.min(scroll.clientWidth, header.getBoundingClientRect().width);
        cell.style.backgroundSize = width + 'px 100%';
        scroll.scrollTop += cell.getBoundingClientRect().top - top;
        await frame();
        await frame();
        const rect = header.getBoundingClientRect();
        return {
            clip: {x: rect.left, y: rect.top, width, height: rect.height},
            scroll: scroll.scrollTop,
            rowOffset: cell.getBoundingClientRect().top - rect.top,
            filter: getComputedStyle(header).backdropFilter,
            background: getComputedStyle(header).backgroundImage,
            cells: [...header.querySelectorAll('th')].map(th => getComputedStyle(th).backdropFilter)
        };
    }""", STRIPED_BACKGROUND)
    assert metrics["scroll"] > 0, metrics
    assert abs(metrics["rowOffset"]) <= 1, metrics
    assert metrics["filter"] == "blur(12px)", metrics
    assert metrics["background"] != "none", metrics
    assert set(metrics["cells"]) == {"none"}, metrics
    assert_frosted_glass(page, header, metrics["clip"], pattern=page.locator("#glass_probe"))


def _check_split_table(page: Page, url: str, selector: str) -> None:
    page.goto(url, wait_until="networkidle")
    wechat._dismiss_key_guide(page)
    toggle = page.locator("#sidebar_toggle")
    if toggle.get_attribute("aria-expanded") == "true":
        toggle.click()
    shell = page.locator(selector)
    expect(shell.locator("[data-table-body]")).to_have_count(1)
    _assert_header_paint(page, shell.locator(":scope > [data-table-header]"))


def test_session_header_blurs_rows(table_page, session_column_browser_server_url):
    _check_split_table(
        table_page,
        session_column_browser_server_url + "/browser?view=text&source=chatgpt&session_view=1",
        ".browser-session-index-shell",
    )


def test_wechat_conversation_header_blurs_rows(table_page, wechat_server):
    _check_split_table(
        table_page, wechat_server + "/browser?view=text&source=wechat", ".wechat-conversations"
    )


def test_wechat_contact_header_blurs_rows(table_page, contact_analysis_server):
    server = contact_analysis_server
    _check_split_table(
        table_page, server.url + "/browser/wechat/contacts/" + server.target_id,
        ".wechat-contact-table-shell",
    )


def test_wechat_membership_header_blurs_rows(table_page, roster_server, roster_app, refresh_keys):
    roster = wechat.roster_fixtures
    roster_app.repository.save(roster_app.state["snapshot"])
    roster_app.repository.save(roster.snapshot(
        *((f"wxid_member_{n:012d}", f"Member {n}") for n in range(24)),
        account=roster_app.owner, peer=roster.ROOM, observed_at=roster.LATE,
    ))
    query = urlencode({
        "view": "text", "source": "wechat", "account": "account:" + roster_app.owner,
        "chat_kind": "group", "session": roster_app.group,
    })
    table_page.goto(roster_server + "/browser?" + query, wait_until="networkidle")
    wechat._dismiss_key_guide(table_page)
    table_page.locator(".wechat-group-membership-history > summary").click()
    _assert_header_paint(table_page, table_page.locator(".wechat-group-membership-history-table thead"))
    assert roster_app.state["calls"] == []
