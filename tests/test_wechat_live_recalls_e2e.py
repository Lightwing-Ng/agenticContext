"""Verify Live recall coverage on the selected account without a native listener.

Code version: v1.0.2-codex.0
"""

from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import expect
import pytest

from tests import test_wechat_browser_e2e as fixtures


pytestmark = pytest.mark.usefixtures("wechat_archive_without_key_setup")

disposable_browser = fixtures.disposable_browser
wechat_server = fixtures.wechat_server


@pytest.mark.parametrize("width", [390, 1280])
def test_live_recall_coverage_is_scoped_responsive_and_honest(disposable_browser, wechat_server, width):
    context = disposable_browser.new_context(viewport={"width": width, "height": 844}, reduced_motion="reduce")
    page = context.new_page()
    summary = dict(
        notices=4100, paired=3600, texts=2500, cards=600, native_files=20, original_files=30,
        image_references=450, placeholders=400, unmatched=100, shards=2, affected_shards=1,
        gap_records=8, last_gap_at=1720000000, undated_gaps=2, started_at=1700000000,
    )
    observed = []

    def status(route):
        observed.append(parse_qs(urlsplit(route.request.url).query))
        if len(observed) == 2:
            route.fulfill(status=503, json={"error": "Recall statistics are temporarily unavailable."})
            return
        route.fulfill(json={"summary": summary})

    page.route("**/api/browser/wechat/live/recalls?*", status)
    try:
        base = wechat_server + "/browser?view=text&source=wechat&chat_kind=group"
        page.goto(base, wait_until="networkidle")
        panel = page.locator("[data-wechat-recalls-url]")
        expect(panel).to_have_count(0)
        assert not observed
        page.goto(base + "&account=account:wxid_account_a", wait_until="networkidle")
        expect(panel).to_be_visible()
        assert observed == [{"account_id": ["wxid_account_a"]}]
        expect(panel.locator("summary")).to_contain_text("3,600 of 4,100 matched")
        warning = panel.get_by_text("Possible gaps", exact=True)
        expect(warning).to_be_visible()
        assert warning.evaluate("node => getComputedStyle(node).cornerShape") in {"squircle", "superellipse(2)"}
        panel.locator("summary").press("Enter")
        expect(panel.locator("[data-recall-count=texts]")).to_have_text("2,500")
        expect(panel.locator("[data-recall-gaps]")).to_contain_text("Older records lack exact times")
        assert panel.evaluate("el => el.scrollWidth <= el.clientWidth + 1 && el.getBoundingClientRect().right <= innerWidth + 1")
        assert panel.locator("[role=region]").evaluate("el => el.scrollWidth <= el.clientWidth + 1")
        page.evaluate("window.dispatchEvent(new PageTransitionEvent('pageshow', {persisted: true}))")
        expect(panel.locator("summary")).to_contain_text("Statistics unavailable")
        expect(panel.locator("[data-recall-count=texts]")).to_have_text("—")
        expect(panel.locator("[data-recall-warning]")).to_be_hidden()
        expect(panel.locator("[data-recall-coverage]")).to_contain_text("Retrying shortly")
        summary.update(gap_records=0, affected_shards=0, undated_gaps=0, last_gap_at=None)
        page.evaluate("window.dispatchEvent(new PageTransitionEvent('pageshow', {persisted: true}))")
        expect(panel.locator("[data-recall-count=texts]")).to_have_text("2,500")
        expect(panel.locator("[data-recall-warning]")).to_be_hidden()
        expect(panel.locator("[data-recall-gaps]")).to_contain_text("No gaps recorded")
    finally:
        context.close()
