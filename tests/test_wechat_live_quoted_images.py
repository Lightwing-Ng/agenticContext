"""Keep image-type evidence in Live replies across page and archive boundaries.

Code version: v1.0.0-codex.0
"""

from contextlib import closing
import sqlite3

from bs4 import BeautifulSoup
import pytest

from app.core.wechat_display_names import WechatDisplayNames
from app.core.wechat_history_browser import query_wechat_history
from app.core.wechat_live_store import LiveStore
from app.core.wechat_quoted_resources import project_native_quoted_resources
from tests import test_wechat_conversation_events as fixture
from tests.test_wechat_html_forwarded import _message_macro_module
from tests.test_wechat_live_store import _event


event_store = fixture.event_store
ROOM = "12345@chatroom"


@pytest.fixture
def image_reply(event_store):
    with closing(sqlite3.connect(event_store.repository.path)) as db, db:
        db.execute("UPDATE conversations SET kind='group',peer_id=?,partition_id=? WHERE id=?",
                   (ROOM, fixture.NATIVE, fixture.SESSION))
    image = _event("[Image]")
    image["peer_id"] = ROOM
    msg = image["message"]
    del msg["native_text"]
    msg.update(local_type=3, resource={"kind": "image", "native_time": msg["create_time"]})
    reply = _event("Reply about the photo")
    reply["peer_id"] = ROOM
    reply["message"].update(
        local_id=322, server_id="128", local_type=49, create_time=msg["create_time"] + 17,
        sender_id="wxid_replier", sender_label="Replier",
        native_text={
            "appmsg_subtype": 57, "text_extraction_kind": "quoted_reply", "original_message_type": 3,
            "text_components": [{"kind": "reply_text", "text": reply["message"]["text"]}],
            "quoted_reference": {
                "original_message_type": 3, "source_chat_id": fixture.PEER, "source_sender_id": ROOM,
                "source_sender_label": "Photo sender", "source_timestamp": str(msg["create_time"] - 1),
                "source_ids": {"svrid": "127"},
            },
        },
    )
    with closing(LiveStore(event_store.store)) as live:
        live.publish(fixture.OWNER, "message/message_0.db", {"frame": 1}, [image, reply])
    page = query_wechat_history(event_store.store, session=fixture.SESSION, query="Reply about", strict_timeline=True)
    assert len(page.items) == 1
    return page.items[0]


def test_live_image_quote_renders_a_card_without_claiming_the_missing_payload(image_reply):
    quote = image_reply.messaging["quoted_reply"]
    assert quote["resource"]["kind"] == "image"
    assert quote["resource"]["status"] == "metadata_only" and not quote["resource"]["can_reveal"]
    assert "resource_original" not in quote
    assert not image_reply.messaging["is_recalled"]
    module = _message_macro_module()
    soup = BeautifulSoup(str(module.message_row(image_reply)), "html.parser")
    assert soup.select_one('blockquote [data-wechat-resource-kind="image"] .wechat-resource-icon')
    assert "Original quoted content is unavailable." not in soup.get_text()
    assert "Photo sender" in soup.get_text() and "Reply about the photo" in soup.get_text()


@pytest.mark.parametrize("change", ["account", "peer", "capture", "server", "text", "reference"])
def test_live_quote_requires_the_same_reply_scope_and_native_evidence(image_reply, change, event_store):
    ctx = image_reply.messaging
    quote = ctx["quoted_reply"]
    assert "resource" in quote
    proof = ctx["provenance"]
    if change in {"account", "peer"}:
        ctx[change + "_id"] = "other"
    elif change == "capture":
        proof["live_capture"]["commit_id"] = ""
    elif change == "server":
        proof["server_id"] = "999"
    elif change == "text":
        proof["text_components"][0]["text"] = "different"
    else:
        quote["reference"] = {"original_message_type": 3}
    project_native_quoted_resources([image_reply], WechatDisplayNames(event_store.store), [], {})
    assert "resource" not in quote and "resource_basis" not in quote
