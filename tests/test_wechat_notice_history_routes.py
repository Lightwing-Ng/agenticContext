"""Exercise on-demand notice navigation with synthetic archive records.

Code version: v1.1.2-codex.0
"""

from html import unescape
import re
import sqlite3

from bs4 import BeautifulSoup
import pytest

from app.core import storage as notices
from app.core.wechat_history_browser import query_wechat_history
from app.web.app import create_app
from tests.test_wechat_group_names import ROOM, _record
from tests.test_wechat_reconcile import merge, source
from tests.wechat_browser_markup import get_verified_browser_page


@pytest.fixture
def client(tmp_path):
    return create_app(
        tmp_path / "store",
        computer_use_settings_path=tmp_path / "agent.json",
        computer_use_runtime_root=tmp_path / "runtime",
        agent_external_operations_enabled=False,
    ).test_client()


def test_group_transcript_keeps_notices_inline_and_notice_routes_open_on_demand(
    client, tmp_path, monkeypatch,
):
    store = tmp_path / "store"
    primary = source()
    merge(store, [primary], [
        _record(primary, 10, 'You have left the group chat.', peer=ROOM),
        _record(primary, 11, "Synthetic direct message", peer="wxid_direct_test", system=False),
        _record(primary, 12, 'You recalled a message.', peer="wxid_direct_test"),
        _record(primary, 13, "Between the group notices", system=False),
        _record(primary, 14, 'You recalled a message.'),
    ])
    account = "account:" + primary["source_account_id"]
    sessions = query_wechat_history(store, account=account).sessions
    reads, links = [], []
    read = notices.notice_history

    def observe(*args, **kwargs):
        reads.append(args[1])
        return read(*args, **kwargs)

    monkeypatch.setattr(notices, "notice_history", observe)
    assert len(sessions) == 2
    for session in sessions:
        response = get_verified_browser_page(client, "/browser", query_string={
            "view": "text", "source": "wechat", "session_view": "1", "session": session.stable_id,
            "account": account, "chat_kind": session.messaging["kind"],
        })
        assert response.status_code == 200
        link = f"/browser/wechat/conversations/{session.stable_id}/notices"
        html = response.get_data(as_text=True)
        transcript = BeautifulSoup(html, "html.parser")
        assert not transcript.select(f'a[href^="{link}"]')
        navigation = {
            item.get("aria-label") or item.get_text(" ", strip=True)
            for item in transcript.select('a,button,[role="link"]')
        }
        assert navigation.isdisjoint({"Departures and recalls", "Recalled messages"})
        switch = transcript.select_one('input[role="switch"][name="recalled_only"]')
        assert switch and switch.find_parent("label").get_text(strip=True) == "Recalled messages only"
        if session.messaging["kind"] == "group":
            assert html.index("You have left the group chat.") < html.index("Between the group notices")
            assert html.index("Between the group notices") < html.index("You recalled a message.")
        else:
            assert html.index("Synthetic direct message") < html.index("You recalled a message.")
        links.append((session, link))
    assert reads == []
    for session, link in links:
        response = client.get(link)
        assert response.status_code == 200
        html = response.get_data(as_text=True)
        expected = "You have left the group chat." if session.messaging["kind"] == "group" else "You recalled a message."
        assert expected in html
        target = re.search(r'href="(/browser/wechat/messages/[^"]+)">View notice', html)
        location = client.get(target.group(1))
        assert location.status_code == 302 and session.stable_id in location.headers["Location"]
    assert reads == [session.stable_id for session in sessions]


def test_notice_pages_keep_scoped_links_and_escaped_evidence(client, monkeypatch):
    session = "wechat:" + "a" * 64
    cursor, snapshot = "b" * 64, "c" * 64
    url = f"/browser/wechat/conversations/{session}/notices"
    event = {
        "kind": "recalled", "text": "<b>A synthetic recall</b>", "timestamp_value": "2026-12-04T02:10:00Z",
        "timestamp_label": "4 Dec 2026 10:10:00", "message_id": "1" * 64,
        "original_message_id": "2" * 64, "target_server_id": "3",
    }
    calls = []

    def history(root, selected, *, before, snapshot, full):
        calls.append((selected, before, snapshot, full))
        return {
            "conversation": {"id": selected, "title": "Fixture group", "kind": "group", "account_key": "account:wxid_test"},
            "coverage": "partial", "events": [event, {**event, "message_id": "4" * 64, "original_message_id": ""}],
            "next_before": cursor if not before else "", "snapshot": "c" * 64,
        }

    monkeypatch.setattr(notices, "notice_history", history)
    response = client.get(url)
    assert response.status_code == 200
    assert response.cache_control.no_store
    html = response.get_data(as_text=True)
    assert "&lt;b&gt;A synthetic recall&lt;/b&gt;" in html
    assert "Only part of this conversation" in html
    assert "Back to Fixture group" in html
    assert "A matching original message could not be verified" in html
    for record in (event["message_id"], event["original_message_id"]):
        assert f'href="/browser/wechat/messages/{record}"' in html
    assert f'href="{url}?full=1">Check all saved sources</a>' in html
    full_page = client.get(url, query_string={"full": "1"}).get_data(as_text=True)
    older = unescape(re.search(r'<a rel="next" href="([^"]+)">', full_page).group(1))
    second = client.get(older)
    assert second.status_code == 200
    assert b'rel="next"' not in second.data
    assert calls == [(session, "", "", False), (session, "", "", True), (session, cursor, snapshot, True)]


@pytest.mark.parametrize(("error", "status"), [
    (None, 404), (ValueError, 400), (notices.NoticeHistoryChanged, 409),
    (OSError, 503), (sqlite3.DatabaseError, 503),
])
def test_notice_errors_are_private_and_retryable(client, monkeypatch, error, status):
    def history(*args, **kwargs):
        if error is not None:
            raise error("sensitive internal details")

    monkeypatch.setattr(notices, "notice_history", history)
    url = "/browser/wechat/conversations/wechat:" + "a" * 64 + "/notices"
    response = client.get(url, query_string={"before": "b" * 64, "snapshot": "c" * 64})
    assert response.status_code == status
    assert response.cache_control.no_store
    assert b"sensitive internal details" not in response.data
    if status != 404:
        assert f'href="{url}">Open latest notices</a>' in response.get_data(as_text=True)
