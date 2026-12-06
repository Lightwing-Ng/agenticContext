"""A pending WeChat list search can preview exactly one verified native account.

Code version: v1.1.0-codex.0
"""

from contextlib import closing
import hashlib
import sqlite3

import pytest

from app.core.storage import wechat_summary_read as reader
from tests import test_wechat_conversation_events as archive


event_store = archive.event_store
_ACCOUNT = "account:" + archive.OWNER


@pytest.fixture
def primary(event_store):
    repo = event_store.repository
    with closing(sqlite3.connect(repo.path)) as db:
        message = list(db.execute("SELECT * FROM messages LIMIT 1").fetchone())
        other = "wxid_other_owner"
        foreign_partition = "ios-" + hashlib.md5(other.encode()).hexdigest()
        db.execute(
            "INSERT INTO partitions VALUES(?,?,?,?,?,?,?,?)",
            (foreign_partition, "account:" + other, other, "Foreign", "Verified archive ID", "iPhone archive", "", ""),
        )
        examples = (
            (archive.NATIVE, _ACCOUNT, "Zulu", "group", 8, ["trouble", "other phrase"]),
            (archive.NATIVE, _ACCOUNT, "Alpha phrase", "group", 7, ["sender Trouble", "a second record"]),
            (archive.NATIVE, _ACCOUNT, "Only keyword", "group", 12, ["trouble"]),
            (archive.NATIVE, _ACCOUNT, "Direct", "direct", 9, ["trouble phrase"]),
            (foreign_partition, "account:" + other, "Foreign", "group", 11, ["trouble phrase"]),
            (foreign_partition, _ACCOUNT, "Misrouted", "group", 10, ["trouble phrase"]),
        )
        for index, (partition, account, title, kind, clock, values) in enumerate(examples):
            session = "wechat:" + hashlib.sha256(title.encode()).hexdigest()
            db.execute(
                "INSERT INTO conversations VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (session, partition, account, str(index) + "@chatroom", title, kind,
                 len(values), clock, clock, "", "", ""),
            )
            for ordinal, value in enumerate(values, 1):
                row = message.copy()
                row[0:3] = (f"synthetic-{index}-{ordinal}", session, ordinal)
                row[-1] = value.casefold()
                db.execute("INSERT INTO messages VALUES(" + ",".join("?" for _ in row) + ")", row)
        db.commit()
    return event_store.store


@pytest.mark.parametrize(("sort", "titles"), [
    ("name", ("Alpha phrase", "Zulu")), ("oldest", ("Alpha phrase", "Zulu")), ("newest", ("Zulu", "Alpha phrase")),
])
def test_primary_search_preserves_list_query_semantics_and_paging(primary, monkeypatch, sort, titles):
    monkeypatch.setattr(reader, "CHAT_HISTORY_PAGE_SIZE", 1)
    for number, title in enumerate(titles, 1):
        page = reader.read_primary_account_summary(
            primary, account=_ACCOUNT, chat_kind="group", sort=sort, page=number,
            query="  TROUBLE    PHRASE  ",
        )
        assert page.total_count == page.total_pages == 2
        assert page.current_page == number
        assert [session.conversation_title for session in page.sessions] == [title]
        assert page.messaging["message_count"] == 4
        assert page.messaging["primary_archive_only"] is True


def test_primary_search_honors_sql_budget_and_unverified_accounts(primary, monkeypatch):
    params = dict(account=_ACCOUNT, chat_kind="group", sort="newest", page=1, query="no match")
    monkeypatch.setattr(reader, "_PRIMARY_SEARCH_OPCODES", 1)
    monkeypatch.setattr(reader, "_PRIMARY_SEARCH_SECONDS", 0.0)
    result = reader.read_primary_account_summary(primary, **params)
    assert result.sessions == ()
    assert result.messaging["primary_search_incomplete"]
    assert result.messaging["primary_search_checked"] == 0
    assert result.messaging["primary_search_total"] == 3
    # A title alone proves a positive match even when a cold scan has no budget.
    title = reader.read_primary_account_summary(primary, **{**params, "query": "alpha phrase"})
    assert [room.conversation_title for room in title.sessions] == ["Alpha phrase"]
    assert title.messaging["primary_search_incomplete"]
    assert title.messaging["primary_search_checked"] == 1
    # No term means ordinary navigation can still use the verified primary.
    assert reader.read_primary_account_summary(primary, **{**params, "query": ""}) is not None
    assert reader.read_primary_account_summary(primary, **{**params, "account": "account:unknown"}) is None


def test_older_and_recent_terms_match_across_rows(primary, monkeypatch):
    monkeypatch.setattr(reader, "_PRIMARY_SEARCH_SAMPLE", 1)
    page = reader.read_primary_account_summary(
        primary, account=_ACCOUNT, chat_kind="group", sort="newest", page=1, query="trouble phrase",
    )
    assert {s.conversation_title for s in page.sessions} == {"Zulu", "Alpha phrase"}
    assert not page.messaging["primary_search_incomplete"]
    assert page.messaging["primary_search_checked"] == page.messaging["primary_search_total"] == 3
