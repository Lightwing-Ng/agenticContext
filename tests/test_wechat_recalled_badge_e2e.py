"""Verify the original-message badge after the clock moves to its timeline rail.

Code version: v1.0.1-codex.0
"""

from pathlib import Path

from playwright.sync_api import expect
import pytest

from tests import test_sidebar_e2e
from tests.test_wechat_html_forwarded import _macro_message, _message_macro_module


disposable_browser = test_sidebar_e2e.disposable_browser
STATIC = Path(__file__).resolve().parents[1] / "app" / "web" / "static"


@pytest.mark.parametrize(("width", "scheme"), [(865, "light"), (320, "dark")])
def test_confirmed_recall_shares_sender_line_at_the_right_edge(disposable_browser, width, scheme):
    template = _message_macro_module()
    cards = []
    for key in ("received", "sent", "retained", "quoted", "embedded", "notice"):
        message = _macro_message(text="你撤回了一条消息" if key == "notice" else "Testing")
        message.stable_id = key
        message.messaging.update(
            direction="sent" if key == "sent" else "received",
            show_sender_name=False,
            is_recalled=key not in {"retained", "quoted"},
            is_system_notice=key == "notice",
            recalled_notice_ids=["a" * 64] if key == "received" else [],
        )
        if key == "quoted":
            message.messaging["quoted_reply"] = {"speaker": "Probe", "text": "Testing", "is_recalled": True}
        cards.append(template.message_row(message, embedded=key == "embedded"))

    page = disposable_browser.new_page(viewport={"width": width, "height": 1100}, color_scheme=scheme)
    try:
        page.set_content('<section class="wechat-resources" data-wechat-resources>'
                         + "".join(cards) + '</section>')
        for stylesheet in ("style.css", "wechat-kind-badge.css", "browser-messaging.css"):
            page.add_style_tag(path=STATIC / stylesheet)
        page.add_script_tag(path=STATIC / "browser-messaging.js")
        expect(page.get_by_text("Recalled", exact=True)).to_have_count(2)
        expect(page.locator(".wechat-system-notice")).to_have_text("你撤回了一条消息")
        alias = page.locator("#wechat_message_" + "a" * 64)
        expect(alias).to_have_count(1)
        expect(alias).to_be_hidden()
        assert alias.evaluate("node => node.hasAttribute('data-wechat-source-alias')"
                              " && node.closest('article').id === 'wechat_message_received'")
        for key in ("received", "sent"):
            card = page.locator("#wechat_message_" + key)
            badge = card.locator(".wechat-message-header > .wechat-kind-badge")
            expect(badge).to_be_visible()
            expect(badge).to_have_text("Recalled")
            expect(badge).to_have_attribute("lang", "en-US")
            expect(card.locator(".wechat-speaker")).to_be_visible()
            expect(card).to_have_attribute("aria-describedby", f"wechat_time_{key} wechat_recalled_{key}")
            assert badge.evaluate("""badge => {
                const header = badge.parentElement;
                const label = header.querySelector(".wechat-speaker").getBoundingClientRect();
                const clock = badge.closest(".wechat-message-row").querySelector(":scope > time").getBoundingClientRect();
                const tag = badge.getBoundingClientRect();
                const bubble = badge.closest("article");
                const style = getComputedStyle(bubble);
                const inset = parseFloat(style.borderRightWidth) + parseFloat(style.paddingRight);
                return Math.abs(bubble.getBoundingClientRect().right - tag.right - inset) < 1
                    && Math.abs(tag.right - header.getBoundingClientRect().right) < 1
                    && tag.left > label.left && tag.top < label.bottom && tag.bottom > label.top
                    && (clock.left >= tag.right || clock.top >= tag.bottom);
            }""")
    finally:
        page.close()
