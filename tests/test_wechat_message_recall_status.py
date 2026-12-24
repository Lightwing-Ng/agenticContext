"""Verify recall labels from scoped native evidence independently of display order.

Code version: v1.2.0-codex.0
"""

from contextlib import closing
import hashlib
import json
import sqlite3
import sys

import pytest

from app.core import wechat_message_recall_status as status
from app.core.wechat_history_browser import query_wechat_history
from app.core.wechat_live_store import LiveStore
from app.core.wechat_notice_history import notice_history
from tests import test_wechat_live_store as source
from tests.test_wechat_conversation_events import NATIVE, OWNER, SESSION


event_store = source.event_store
SHARD = "db_storage/message/message_6.db"


def _notice(*, target=None, local=321, server="127"):
    event = source._event('"Sender" recalled a message', recall=True)
    event["message"].update(local_id=local, server_id=server)
    event["message"]["native_text"]["system_source_ids"] = {"newmsgid": target} if target else {}
    return event


def _verified_partition(event_store):
    with closing(sqlite3.connect(event_store.repository.path)) as db, db:
        db.execute("UPDATE conversations SET partition_id=? WHERE id=?", (NATIVE, SESSION))


def _notice_links(event_store):
    history = notice_history(event_store.store, SESSION)
    return {event["message_id"]: event["original_message_id"]
            for event in history["events"] if event["kind"] == "recalled"}


def test_acknowledged_replacement_marks_only_the_original_across_pages(event_store):
    repo = event_store.repository
    _verified_partition(event_store)
    with closing(LiveStore(event_store.store)) as store:
        original = source._event("Identical text")
        other = source._event("Identical text")
        other["message"].update(local_id=322, server_id="128")
        store.publish(OWNER, SHARD, {"frame": 1}, [original, other])
        store.publish(OWNER, SHARD, {"frame": 2}, [_notice()])
        pages = [repo.query(session=SESSION, query="Identical", page=i, page_size=1)
                 for i in (1, 2)]
        assert [len(page["messages"]) for page in pages] == [1, 1]
        assert [page["messages"][0].get("is_recalled", False) for page in pages] == [True, False]
        notices = repo.query(session=SESSION, query="recalled a message")["messages"]
        assert not notices
        retained = pages[0]["messages"][0]
        assert _notice_links(event_store) == {retained["recalled_notice_ids"][0]: retained["id"]}


def test_recalled_only_filters_verified_originals_before_search_and_paging(event_store):
    _verified_partition(event_store)
    with closing(LiveStore(event_store.store)) as store:
        second = source._event("Second saved message")
        second["message"].update(local_id=322, server_id="128")
        ordinary = source._event("Second saved message")
        ordinary["message"].update(local_id=323, server_id="129")
        store.publish(OWNER, SHARD, {"frame": 1}, [source._event("First saved message"), second, ordinary])
        store.publish(OWNER, SHARD, {"frame": 2}, [
            _notice(), _notice(local=322, server="128"), _notice(local=444, server="666"),
        ])
        options = dict(session=SESSION, recalled_only=True, page_size=1, strict_timeline=True)
        first = query_wechat_history(event_store.store, **options)
        last = query_wechat_history(event_store.store, page=sys.maxsize, **options)
        assert first.total_count == first.total_pages == last.current_page == 2
        assert first.items[0].content_text == "First saved message"
        assert last.items[0].content_text == "Second saved message"
        assert all(page.items[0].messaging["is_recalled"] for page in (first, last))
        matched = query_wechat_history(event_store.store, query="second", **options)
        assert matched.total_count == 1 and matched.items[0].stable_id == last.items[0].stable_id
        empty = query_wechat_history(event_store.store, query="recalled a message", **options)
        assert empty.session_detail and not empty.items and empty.total_count == 0
        assert query_wechat_history(event_store.store, primary_archive_only=True, **options) is None


@pytest.mark.parametrize("mismatch", [
    "shard", "peer", "local", "account", "server", "commit", "target", "malformed", "invalid_ids", "flat",
])
def test_separate_row_or_unverified_notice_cannot_mark_a_message(event_store, mismatch):
    _verified_partition(event_store)
    with closing(LiveStore(event_store.store)) as store:
        original = source._event("Visible text")
        notice = _notice(target={"target": "129", "malformed": "invalid"}.get(mismatch),
                         local=999 if mismatch == "local" else 321,
                         server="128" if mismatch == "server" else "127")
        if mismatch == "peer":
            notice["peer_id"] = "other@chatroom"
        if mismatch == "flat":
            notice["message"]["native_text"].pop("system_message_subtype")
        if mismatch == "invalid_ids":
            notice["message"]["native_text"]["system_source_ids"] = ["newmsgid=127"]
        if mismatch == "commit":
            store.publish(OWNER, SHARD, {"frame": 1}, [original, notice])
        else:
            store.publish(OWNER, SHARD, {"frame": 1}, [original])
            store.publish("other_owner" if mismatch == "account" else OWNER,
                          "message_1.db" if mismatch == "shard" else SHARD, {"frame": 2}, [notice])
        rows = event_store.repository.query(session=SESSION, query="Visible text")["messages"]
        assert len(rows) == 1 and not rows[0].get("is_recalled")
        assert not any(_notice_links(event_store).values())


@pytest.mark.parametrize("mismatch", ["account", "peer", "unverified"])
def test_visible_notice_needs_an_original_in_the_same_verified_room(event_store, mismatch):
    if mismatch != "unverified":
        _verified_partition(event_store)
    with closing(LiveStore(event_store.store)) as store:
        original = source._event("Private text")
        if mismatch == "peer":
            original["peer_id"] = "other@chatroom"
        owner = "other_owner" if mismatch == "account" else OWNER
        store.publish(owner, SHARD, {"frame": 1}, [original])
        store.publish(OWNER, SHARD, {"frame": 2}, [_notice()])
        assert list(_notice_links(event_store).values()) == [""]


def test_notice_history_invalidates_when_an_earlier_original_is_routed(event_store):
    _verified_partition(event_store)
    with closing(LiveStore(event_store.store)) as store:
        original = source._event("Retained text")
        original["session_id"] = ""
        store.publish(OWNER, SHARD, {"frame": 1}, [original])
        store.publish(OWNER, SHARD, {"frame": 2}, [_notice()])
        assert list(_notice_links(event_store).values()) == [""]
        with closing(sqlite3.connect(store.path)) as capture, capture:
            capture.execute("UPDATE events SET conversation_id=? WHERE conversation_id=''", (SESSION,))
            identifier = capture.execute("SELECT id FROM events WHERE sequence=1").fetchone()[0]
        assert list(_notice_links(event_store).values()) == [identifier]


def test_notice_read_finishes_when_a_recall_arrives_during_the_query(event_store, monkeypatch):
    from app.core import wechat_notice_history as history

    _verified_partition(event_store)
    with closing(LiveStore(event_store.store)) as store:
        store.publish(OWNER, SHARD, {"frame": 1}, [source._event("First")])
        read = history._page

        def append_then_read(*args):
            store.publish(OWNER, SHARD, {"frame": 2}, [_notice()])
            return read(*args)

        with monkeypatch.context() as pending:
            pending.setattr(history, "_page", append_then_read)
            original = notice_history(event_store.store, SESSION, full=True)
        updated = notice_history(event_store.store, SESSION, full=True)
        assert original["snapshot"] != updated["snapshot"]
        previous_ids = {event["message_id"] for event in original["events"]}
        added = [event for event in updated["events"] if event["message_id"] not in previous_ids]
        assert len(added) == 1 and added[0]["kind"] == "recalled" and added[0]["original_message_id"]


def test_explicit_target_resolves_distinct_server_across_pages(event_store):
    _verified_partition(event_store)
    with closing(LiveStore(event_store.store)) as store:
        other = source._event("Different text")
        other["message"].update(local_id=444, server_id="666")
        store.publish(OWNER, SHARD, {"frame": 1}, [source._event("Original text"), other])
        store.publish(OWNER, SHARD, {"frame": 2}, [_notice(server="666", target="127", local=444)])
        rows = event_store.repository.query(session=SESSION, query="Original text")["messages"]
        assert len(rows) == 1 and rows[0]["is_recalled"]
        assert list(_notice_links(event_store).values()) == [rows[0]["id"]]


def test_paging_reuses_explicit_target_probe_until_scoped_candidates_change(event_store, monkeypatch):
    repo = event_store.repository
    with closing(sqlite3.connect(repo.path)) as db, db:
        db.execute("UPDATE conversations SET partition_id=? WHERE id=?", (NATIVE, SESSION))
    queries = []
    resolve = status.retained_recall_originals

    def traced(connection, *args):
        connection.set_trace_callback(queries.append)
        try:
            return resolve(connection, *args)
        finally:
            connection.set_trace_callback(None)

    def scans():
        return sum(q.startswith("SELECT id FROM main.messages WHERE conversation_id=") for q in queries)

    monkeypatch.setattr(status, "retained_recall_originals", traced)
    with closing(LiveStore(event_store.store)) as store:
        store.publish(OWNER, SHARD, {"frame": 1}, [source._event("Target text")])
        store.publish(OWNER, SHARD, {"frame": 2}, [_notice(server="666", target="127", local=444)])
        assert repo.query(session=SESSION, query="Target text")["messages"][0]["is_recalled"]
        assert scans() == 1
        repo.query(session=SESSION, page=2, page_size=2)
        other = source._event("Another message")
        other["message"].update(server_id="923", local_id=942)
        store.publish(OWNER, SHARD, {"frame": 3}, [other])
        repo.query(session=SESSION, page=1, page_size=2)
        assert scans() == 1
        ambiguous = source._event("Conflicting original")
        ambiguous["message"]["local_id"] = 655
        store.publish(OWNER, SHARD, {"frame": 4}, [ambiguous])
        assert not repo.query(session=SESSION, query="Target text")["messages"][0].get("is_recalled")
        assert scans() == 2


def test_published_aliases_replace_one_pair_and_leave_an_unmatched_notice(event_store):
    repo = event_store.repository
    _verified_partition(event_store)
    with closing(LiveStore(event_store.store)) as store:
        store.publish(OWNER, SHARD, {"frame": 1}, [source._event("Kept text")])
        store.publish(OWNER, SHARD, {"frame": 2}, [_notice(), _notice(server="374", local=874)])
        with closing(sqlite3.connect(store.path)) as capture, closing(sqlite3.connect(repo.path)) as db, db:
            capture.row_factory = sqlite3.Row
            columns = [row[1] for row in db.execute("PRAGMA table_info(messages)")]
            published = {}
            for row in capture.execute("SELECT * FROM events WHERE server='127' ORDER BY sequence"):
                archived = dict(row)
                identifier = hashlib.sha256(("published-" + row["id"]).encode()).hexdigest()
                proof = json.loads(row["provenance"])
                del proof["live_capture"]
                archived.update(id=identifier, provenance=json.dumps(proof), search_text=row["text"].casefold())
                db.execute("INSERT INTO messages VALUES(" + ",".join("?" for _ in columns) + ")",
                           [archived[key] for key in columns])
                published[proof["message_type"]] = identifier
            db.execute("UPDATE conversations SET message_count=message_count+2 WHERE id=?", (SESSION,))
        page = repo.query(session=SESSION, strict_timeline=True)
        visible = {row["id"]: row for row in page["messages"]}
        assert visible[published[1]]["recalled_notice_ids"] == [published[10000]]
        assert published[10000] not in visible
        unpaired = [row for row in visible.values() if 'recalled a message' in row["text"]]
        assert len(unpaired) == 1 and not unpaired[0].get("is_recalled")
        filtered = repo.query(session=SESSION, strict_timeline=True, recalled_only=True)
        assert [row["id"] for row in filtered["messages"]] == [published[1]]
        assert _notice_links(event_store) == {published[10000]: published[1], unpaired[0]["id"]: ""}


@pytest.mark.parametrize("explicit", [False, True])
def test_live_images_keep_the_card_and_only_the_paired_image_gets_a_badge(event_store, explicit):
    _verified_partition(event_store)
    with closing(LiveStore(event_store.store)) as store:
        images = []
        for offset in range(2):
            event = source._event("[Image]")
            message = event["message"]
            del message["native_text"]
            message.update(
                local_id=321 + offset, server_id=str(127 + offset), local_type=3,
                resource={"kind": "image", "label": "[Image]", "native_time": message["create_time"]},
            )
            if offset:
                message.update(direction="sent", sender_id=OWNER, sender_label=OWNER)
            images.append(event)
        literal = source._event("[Image]")
        literal["message"].update(local_id=323, server_id="129")
        store.publish(OWNER, SHARD, {"frame": 1}, [*images, literal])
        notice = _notice(target="127", local=324, server="130") if explicit else _notice()
        store.publish(OWNER, SHARD, {"frame": 2}, [notice])
        page = query_wechat_history(event_store.store, session=SESSION, strict_timeline=True)
        visible = {m.messaging["provenance"].get("server_id"): m for m in page.items
                   if m.messaging["provenance"].get("live_capture")}
        assert set(visible) == {"127", "128", "129"}
        for server in ("127", "128"):
            context = visible[server].messaging
            assert context["resource"]["kind"] == "image"
            assert context["resource"]["label"] == "Image"
            assert context["resource"]["can_reveal"] is False
            assert context["is_recalled"] == (server == "127")
        assert not visible["129"].messaging.get("resource")
        assert not visible["129"].messaging["is_recalled"]
        original = visible["127"]
        assert _notice_links(event_store) == {original.messaging["recalled_notice_ids"][0]: original.stable_id}


@pytest.mark.parametrize("duplicate", [False, True])
def test_unreadable_or_ambiguous_retained_content_keeps_notice(event_store, duplicate):
    _verified_partition(event_store)
    with closing(LiveStore(event_store.store)) as store:
        first = source._event("[Image]")
        first["message"]["local_type"] = 3
        first["message"]["native_text"]["text_extraction_kind"] = "resource_placeholder"
        store.publish(OWNER, SHARD, {"frame": 1}, [first])
        if duplicate:
            store.publish(OWNER, SHARD, {"frame": 2}, [source._event("Another value")])
        store.publish(OWNER, SHARD, {"frame": 3}, [_notice()])
        rows = event_store.repository.query(session=SESSION)["messages"]
        assert any("recalled a message" in row["text"] for row in rows)
        assert not any(row.get("is_recalled") for row in rows)
        assert list(_notice_links(event_store).values()) == [""]
