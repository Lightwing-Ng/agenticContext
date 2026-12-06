"""Preserve WeChat list search membership, pagination, and adjusted totals.

Code version: v1.1.0-codex.0
"""

from contextlib import closing
from functools import partial
import hashlib
import sqlite3

import pytest

from app.core import wechat_conversation_events as projections
from app.core.chat_history_browser import query_chat_history
from app.core.wechat_browser_read import WechatBrowserReadService
from tests import test_wechat_conversation_events as events
from tests.test_wechat_browser_read import _done


event_store = events.event_store


@pytest.fixture
def search_store(event_store):
    repository = event_store.repository
    owner = "account:" + events.OWNER
    other_owner = "account:other-search-owner"
    sessions = {}
    with sqlite3.connect(repository.path) as connection:
        conversation = list(connection.execute("SELECT * FROM conversations").fetchone())
        message = list(connection.execute("SELECT * FROM messages LIMIT 1").fetchone())
        partition = list(connection.execute("SELECT * FROM partitions LIMIT 1").fetchone())
        partition[0:3] = ["other-partition", other_owner, "other-search-owner"]
        connection.execute("INSERT INTO partitions VALUES(?,?,?,?,?,?,?,?)", partition)
        for title, account, kind, clock, bodies in (
            ("Synthetic Alpha", other_owner, "group", 20, ("Private in body",)),
            ("Zulu", owner, "group", 10, ("Synthetic term", "Private term")),
            ("Synthetic unmatched", owner, "group", 30, ("Unrelated",)),
            ("Other unmatched", owner, "group", 40, ("Private term",)),
        ):
            identifier = "wechat:" + hashlib.sha256(title.encode()).hexdigest()
            sessions[title] = identifier
            row = conversation.copy()
            row[0] = identifier
            if account == other_owner:
                row[1:3] = partition[:2]
            row[4:9] = [title, kind, len(bodies), clock, clock]
            connection.execute("INSERT INTO conversations VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", row)
            for ordinal, body in enumerate(bodies, 1):
                row = message.copy()
                row[0:3] = [
                    hashlib.sha256(f"{identifier}:{ordinal}".encode()).hexdigest(),
                    identifier,
                    ordinal,
                ]
                row[6], row[7], row[-1] = body, clock, body.casefold()
                connection.execute("INSERT INTO messages VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)", row)
    connection, proof = events._run(event_store)
    with closing(connection):
        assert proof["count_delta"] == 3
    return repository, owner, other_owner, sessions


@pytest.mark.parametrize("sort", ["newest", "oldest", "name"])
def test_search_counts_each_matching_conversation_once(search_store, sort):
    repository, owner, other_owner, sessions = search_store
    expected = {
        "newest": ["Synthetic Alpha", "Zulu", "Synthetic conversation"],
        "oldest": ["Synthetic conversation", "Zulu", "Synthetic Alpha"],
        "name": ["Synthetic Alpha", "Synthetic conversation", "Zulu"],
    }[sort]
    query = "SYNTHETIC PRIVATE"
    all_rows = repository.query(query=query, sort=sort)
    assert [row["title"] for row in all_rows["conversations"]] == expected
    assert all_rows["count"] == all_rows["conversation_count"] == 3
    assert all_rows["message_count"] == 6
    assert {
        row["title"]: row["message_count"] for row in all_rows["conversations"]
    } == {"Synthetic Alpha": 1, "Synthetic conversation": 3, "Zulu": 2}

    last = repository.query(query=query, sort=sort, page_size=1, page=999)
    assert (last["page"], last["pages"], last["count"], last["message_count"]) == (3, 3, 3, 6)
    assert [row["title"] for row in last["conversations"]] == [expected[-1]]

    for account, title, count in ((owner, "Zulu", 2), (other_owner, "Synthetic Alpha", 1)):
        scoped = repository.query(account=account, kind="group", query=query, sort=sort)
        assert (scoped["count"], scoped["message_count"]) == (1, count)
        assert [row["id"] for row in scoped["conversations"]] == [sessions[title]]
    absent = repository.query(account=other_owner, kind="direct", query=query)
    assert (absent["conversations"], absent["count"], absent["message_count"]) == ([], 0, 0)


def test_account_search_binds_only_matching_proofs_including_later_pages(search_store, monkeypatch):
    repository, owner, _, sessions = search_store
    original = projections.cache_only_summaries
    off_page = projections._cache_path(repository, events.SESSION)
    unrelated = projections._cache_path(repository, sessions["Synthetic Alpha"])
    other_bytes = off_page.read_bytes()
    monkeypatch.setattr(projections, "MAX_SUMMARY_SCAN_BYTES", len(other_bytes) + 1)
    reads = []

    def publish_during_read(*args, sessions=None):
        assert sessions is not None
        reads.append(sessions)
        unrelated.write_bytes(other_bytes)
        return original(*args, sessions=sessions)

    monkeypatch.setattr(projections, "cache_only_summaries", publish_during_read)
    service = WechatBrowserReadService(
        repository.path.parent.parent.parent, query_history=partial(query_chat_history, page_size=1),
    )
    params = {"query": "SYNTHETIC PRIVATE", "account": owner, "sort": "newest"}
    try:
        _, job = service.acquire(params, wait=False)
        assert _done(service, job["task_id"])["state"] == "succeeded"
        first, _ = service.acquire(params)
        assert first.total_pages == 2 and [item.stable_id for item in first.sessions] == [sessions["Zulu"]]
        assert first.messaging["message_count"] == 5
        assert first._wechat_search_counts is None and "search_count_proofs" not in first.messaging
        assert reads == [tuple(sorted((events.SESSION, sessions["Zulu"])))]
        unrelated.unlink()
        assert service.acquire(params, wait=False)[0] is first
        off_page.unlink()
        result, fresh = service.acquire(params, wait=False)
        assert result is None and fresh["task_id"] != job["task_id"]
        assert _done(service, fresh["task_id"])["state"] == "succeeded"
        updated, _ = service.acquire(params)
        assert updated.messaging["message_count"] == 8
    finally:
        service.shutdown()


@pytest.mark.parametrize("keep_publishing", [False, True])
def test_matched_count_change_retries_counts_without_repeating_the_search(search_store, monkeypatch, keep_publishing):
    repository, owner, _, _ = search_store
    target = projections._cache_path(repository, events.SESSION)
    saved = target.read_bytes()
    original = projections.cache_only_summaries
    count_reads = []

    def change_off_page_file(*args, sessions=None):
        value = original(*args, sessions=sessions)
        count_reads.append(sessions)
        if len(count_reads) == 1:
            target.unlink()
        elif keep_publishing:
            target.write_bytes(saved)
        return value

    monkeypatch.setattr(projections, "cache_only_summaries", change_off_page_file)
    service = WechatBrowserReadService(repository.path.parent.parent.parent)
    params = {"query": "SYNTHETIC PRIVATE", "account": owner, "sort": "newest", "page_size": 1}
    try:
        _, job = service.acquire(params, wait=False)
        status = _done(service, job["task_id"])
        if keep_publishing:
            assert status["state"] == "failed" and status["reason"] == "source_generation_changed"
        else:
            assert status["state"] == "succeeded"
            assert service.acquire(params)[0].messaging["message_count"] == 8
        assert len(count_reads) == 2 and count_reads[0] == count_reads[1]
    finally:
        service.shutdown()
