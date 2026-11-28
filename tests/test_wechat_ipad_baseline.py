"""Regression checks for additive iPad comparison against retained presentations.

Code version: v1.1.0-codex.0
"""

import hashlib
import json
import sqlite3

from app.core.wechat_completion_json_codec import encode_json_cell
from app.core.wechat_resource_details import COLUMNS, row_sha256
from scripts.index_wechat_ipad_baseline import (
    effective_rows,
    resolved_peer,
    row_quality,
)


def test_readable_card_and_verified_details_never_become_repairable_stubs():
    row = {"id": "original", "text": "[App message]"}
    stub = {
        "message_type": 49,
        "text_extraction_kind": "resource_placeholder",
        "resource_reference": {"kind": "app"},
    }
    assert row_quality(row, stub, set()) == "placeholder"
    assert row_quality(row, stub, {"original"}) == "readable"
    for field, value in (
        ("safe_title", "A title"),
        ("quoted_reference", {"text": "A quote"}),
        ("forwarded_references", [{"text": "A retained forward"}]),
    ):
        assert row_quality(row, {**stub, field: value}, set()) == "readable"
    assert (
        row_quality(row, {**stub, "resource_reference": {"kind": "file"}}, set())
        != "placeholder"
    )
    assert row_quality(row, {"text_extraction_kind": "plain_text"}, set()) == "readable"


def test_unresolved_native_peer_never_matches_a_different_account():
    digest = hashlib.md5(b"peer", usedforsecurity=False).hexdigest()
    unique = {("account", digest): "peer"}
    assert resolved_peer("account", None, "Chat_" + digest, unique) == "peer"
    assert resolved_peer("unrelated", digest, None, unique) == ""
    assert resolved_peer("account", "another", "Chat_" + digest, unique) == "another"


def test_repair_hash_uses_logical_row_even_when_completion_cells_are_encoded():
    with sqlite3.connect(":memory:") as db:
        db.row_factory = sqlite3.Row
        db.execute("CREATE TABLE messages(" + ",".join(COLUMNS) + ")")
        proof = {
            "unix_timestamp": 100,
            "server_id": "0012",
            "message_type": 49,
            "resource_reference": {"kind": "app"},
            "text_extraction_kind": "resource_placeholder",
            "snapshot_id": "x" * 500,
        }
        logical = dict(
            zip(
                COLUMNS,
                (
                    "id",
                    "conversation",
                    1,
                    "u",
                    "name",
                    "received",
                    "[App message]",
                    100.0,
                    "100",
                    "100",
                    "unix",
                    json.dumps(proof),
                    "[]",
                    "search",
                ),
                strict=True,
            )
        )
        encoded = {**logical, "provenance": encode_json_cell(logical["provenance"])}
        assert isinstance(encoded["provenance"], bytes)
        db.execute(
            "INSERT INTO messages VALUES(" + ",".join("?" for _ in COLUMNS) + ")",
            tuple(encoded.values()),
        )
        (result,) = effective_rows(
            db,
            "secondary_message_completions",
            {"conversation": ("owner", "peer", "part")},
            {},
            set(),
        )
    assert result[:6] == ("owner", "peer", "12", 100, 49, "received")
    assert result[8] == "placeholder"
    assert result[-2:] == ("conversation", row_sha256(logical))


def test_http_witness_detects_flattened_quote_but_ignores_page_chrome():
    from bs4 import BeautifulSoup
    from scripts.verify_wechat_ipad_readback import signature

    def article(header, body):
        return BeautifulSoup(
            "<article><header>" + header + "</header>" + body + "</article>",
            "html.parser",
        ).article

    quote = '<blockquote class="wechat-message-quote">Original words</blockquote>'
    assert signature(article("Before", quote)) == signature(article("After", quote))
    assert signature(article("Before", quote)) != signature(
        article("Before", '<span class="wechat-resource-label">App message</span>')
    )


def test_readback_verifies_readable_app_cards_and_plain_messages_separately():
    from scripts.verify_wechat_ipad_readback import candidate_rows

    with sqlite3.connect(":memory:") as db:
        db.execute("CREATE TABLE conversations(id TEXT,message_count INTEGER)")
        db.execute("INSERT INTO conversations VALUES('c',2)")
        db.execute(
            "CREATE TABLE messages(id TEXT,conversation_id TEXT,text TEXT,provenance TEXT,time_sort INTEGER)"
        )
        receipt = {"ipad_supplement": {"source_file": "Verified snapshot"}}
        for kind in ("plain_text", "app_text"):
            db.execute(
                "INSERT INTO messages VALUES(?,?,?,?,?)",
                (
                    kind,
                    "c",
                    "Readable content",
                    json.dumps({**receipt, "text_extraction_kind": kind}),
                    1,
                ),
            )
        assert {row[2] for row in candidate_rows(db, "messages")} == {
            "text",
            "app_text",
        }


def test_signed_delta_separates_mac_ipad_aliases_event_adjustments_and_residuals():
    from scripts.attribute_wechat_ipad_counts import attribute_session

    inputs = dict(old_display=100, new_display=121, old_raw=102, new_raw=122,
                  mac_delta=8, ipad=15, suppressed=1, aliases=2)
    value = attribute_session(**inputs)
    assert value["event_adjustment"] == 1
    assert value["unexplained_delta"] == 0
    assert attribute_session(**{**inputs, "new_display": 119, "new_raw": 120})["unexplained_delta"] == -2


def test_attribution_checks_only_physical_mac_ipad_identity_candidates(tmp_path):
    from scripts.attribute_wechat_ipad_counts import native_overlap_scopes

    ipad, mac = tmp_path / "ipad.sqlite3", tmp_path / "mac.sqlite3"
    with sqlite3.connect(ipad) as connection:
        connection.executescript("""
            CREATE TABLE conversations(id PRIMARY KEY,account_key,peer_id);
            CREATE TABLE messages(id PRIMARY KEY,conversation_id,provenance);
        """)
        for index, (owner, peer, server) in enumerate((
            ("owner","peer","17"), ("owner","different","17"), ("different","peer","17"), ("owner","peer","99"),
        )):
            key = str(index)
            connection.execute("INSERT INTO conversations VALUES(?,?,?)", (key, "account:"+owner, peer))
            connection.execute("INSERT INTO messages VALUES(?,?,?)", ("id"+key, key, json.dumps({"server_id":server})))
    with sqlite3.connect(mac) as connection:
        connection.executescript("""
            CREATE TABLE messages(id PRIMARY KEY);
            CREATE TABLE event_keys(account_id,peer_id,server_id,UNIQUE(account_id,peer_id,server_id));
            INSERT INTO messages VALUES('id3');
            INSERT INTO event_keys VALUES('owner','peer','17');
        """)
    assert native_overlap_scopes(ipad, mac) == {"0", "3"}
