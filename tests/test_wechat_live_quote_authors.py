"""Resolve missing group quote names from authenticated, scoped Live originals.

Code version: v1.0.0-codex.0
"""

from contextlib import closing
from copy import deepcopy
import sqlite3

import pytest

from app.core.wechat_contacts import canonical_contact_id
from app.core.wechat_history_browser import query_wechat_history
from app.core.wechat_live_store import LiveStore, session_read_pin
from tests import test_wechat_conversation_events as fixture
from tests.test_wechat_contacts import bind, observe
from tests.test_wechat_live_store import _event


event_store = fixture.event_store
ROOM = "12345@chatroom"
BODY = "Same text could have been sent by someone else"


def _group(store):
    with closing(sqlite3.connect(store.repository.path)) as db, db:
        db.execute("UPDATE conversations SET kind='group',peer_id=?,partition_id=? WHERE id=?",
                   (ROOM, fixture.NATIVE, fixture.SESSION))
    with closing(sqlite3.connect(store.registry)) as db, db:
        contact = canonical_contact_id(fixture.PEER, authority="native_message_sender")
        bind(db, contact, source=fixture.NATIVE, sender=fixture.PEER)
        observe(db, contact, "nickname", "Original author", source=fixture.NATIVE,
                snapshot="", owner=fixture.OWNER)


def _reply(server, *, label="", source="127", quote=BODY, room=ROOM, author=fixture.PEER, clock="1800000010"):
    text = f"Following up {server}"
    event = _event(text + "\n\n" + quote)
    event["peer_id"] = ROOM
    msg = event["message"]
    reference = {
        "source_sender_id": room, "source_chat_id": author, "source_sender_label": label,
        "original_message_type": 1, "source_timestamp": clock, "source_ids": {"svrid": source},
    }
    msg.update(
        direction="sent", sender_id=fixture.OWNER, sender_label=fixture.OWNER,
        local_id=200 + int(server), server_id=server, create_time=1800000010 + int(server), local_type=49,
        native_text={
            "text": msg["text"], "text_extraction_kind": "quoted_reply", "appmsg_subtype": 57,
            "original_message_type": 1, "quoted_reference": reference,
            "text_components": [{"kind": "reply_text", "text": text},
                                {"kind": "quoted_text", "text": quote, **reference}],
        },
    )
    return event


def _original():
    original = _event(BODY)
    original["peer_id"] = ROOM
    return original


def _publish(store, events):
    with closing(LiveStore(store.store)) as live:
        live.publish(fixture.OWNER, "message/message_0.db", {"frame": 1}, events)


def _quotes(store, **params):
    return [item.messaging["quoted_reply"] for item in query_wechat_history(
        store.store, session=fixture.SESSION, strict_timeline=True, **params,
    ).items if "quoted_reply" in item.messaging]


def test_live_group_replies_resolve_the_same_original_across_pages_and_search(event_store):
    _group(event_store)
    _publish(event_store, [_original(), _reply("128"), _reply("129")])
    for options in ({}, {"query": "Following up"}, {"page_size": 1, "page": 8}):
        quotes = _quotes(event_store, **options)
        assert len(quotes) == (1 if "page_size" in options else 2)
        for quote in quotes:
            assert quote.get("viewer_display_name") == "Original author"
            assert quote["reference"]["source_sender_label"] == ""
            assert quote["text"] == BODY


@pytest.mark.parametrize("case", [
    "room", "author", "clock", "text", "server", "duplicate", "label", "missing", "later_revision",
])
def test_unconfirmed_original_never_replaces_a_source_label(event_store, case):
    _group(event_store)
    changes = {
        "room": {"room": "98765@chatroom"}, "author": {"author": "wxid_another_person"},
        "clock": {"clock": "1800000007"}, "text": {"quote": "Different"},
        "server": {"source": "128"}, "label": {"label": "Retained source"},
    }
    original = _original()
    events = [_reply("128", **changes.get(case, {}))]
    if case not in {"missing", "later_revision"}:
        events.insert(0, original)
    if case == "duplicate":
        other = deepcopy(original)
        other["message"].update(text="Conflicting body", local_id=329)
        events.append(other)
    _publish(event_store, events)
    pin = session_read_pin(event_store.repository.path, fixture.SESSION)
    if case == "later_revision":
        _publish(event_store, [original])
    quote, = _quotes(event_store, query="Following up", live_read_pin=pin)
    assert quote["speaker"] == ("Retained source" if case == "label" else "Quoted message")
    assert "viewer_display_name" not in quote and "contact" not in quote
