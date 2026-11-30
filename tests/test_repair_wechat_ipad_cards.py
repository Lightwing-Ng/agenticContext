"""Regression cases for complementary Mac and iPad evidence. Version 1.1.0."""

import json

import pytest

from app.core.wechat_history_browser import _native_quoted_reply_presentation
from app.core.wechat_ipad_supplement import COLUMNS
from app.core.wechat_resources import present_resource
from scripts.repair_wechat_ipad_cards import _retains_card, repair


def case(subtype=57):
    ref = {"kind": "app", "label": "[App message]", "account_id": "owner", "peer_id": "room",
           "unix_timestamp": 100}
    raw = {"ipad_supplement": {"account_id": "owner", "peer_id": "room", "manifest_sha256": "a" * 64},
           "locator": {"local_id": 42, "native_message_sha256": "b" * 64},
           "message_type": 49, "server_id": "29", "unix_timestamp": 100,
           "text_extraction_kind": "resource_placeholder", "resource_reference": ref}
    original = dict.fromkeys(COLUMNS, "")
    original.update(id="stable", conversation_id="session", direction="received", sender_id=None, time_sort=100, ordinal=42,
                    sender_label="Unknown sender", text=ref["label"], quality_flags='["resource_placeholder"]',
                    provenance=json.dumps(raw), search_text="old search")
    ipad = {"message_id": "stable", "account_id": "owner", "peer_id": "room", "server_id": "29",
            "epoch": 100, "direction": "received", "local_id": 42, "raw_sha256": "b" * 64,
            "manifest_sha256": "a" * 64, "message_type": 49, "app_subtype": subtype,
            "sources": {"native": {"sha256": "original"}}, "indexed_display_text": None, "thumbnail": None}
    mac = {"subtype": subtype, "sender_id": "author", "proof": {"source_witnesses": [
        {"account_id": "owner", "source_id": "mac", "snapshot_id": "one", "table": "chat", "local_id": 11}
    ]}, "projection": {}}
    return original, ipad, mac


def test_indexed_reply_survives_until_native_reference_and_author_are_available():
    row, ipad, mac = case()
    ipad["indexed_display_text"] = "Reply from the iPad index"
    first = repair(row, ipad)
    proof = json.loads(first["provenance"])
    assert proof["native_card_witness"]["index_only_reply"]
    assert first["text"] == ipad["indexed_display_text"]
    assert not _native_quoted_reply_presentation(proof)
    mac["projection"] = {"kind": "quoted_reply", "appmsg_subtype": 57,
                         "quoted_reference": {"source_sender_label": "Quoted author"},
                         "text_components": [{"kind": "quoted_text", "text": "Original native text",
                                              "source_sender_label": "Quoted author"}]}
    second = repair({**row, **first}, ipad, mac)
    result = json.loads(second["provenance"])
    displayed = _native_quoted_reply_presentation(result)
    assert displayed["display_text"] == ""
    assert result["native_card_witness"]["indexed_display_text"] == ipad["indexed_display_text"]
    assert displayed["quoted_reply"]["text"] == "Original native text"
    assert displayed["quoted_reply"]["speaker"] == "Quoted author"
    assert second["sender_id"] == "author"
    assert result["native_card_witness"]["original_row_sha256"] == proof["native_card_witness"]["original_row_sha256"]
    assert repair({**row, **second}, ipad, mac) is None


def test_index_excerpt_and_explicit_reply_are_preserved_as_distinct_fields():
    row, ipad, mac = case()
    ipad["indexed_display_text"] = "Search excerpt"
    partial = repair(row, ipad)
    mac["projection"] = {"kind": "quoted_reply", "appmsg_subtype": 57,
                         "text_components": [{"kind": "reply_text", "text": "Exact reply"},
                                             {"kind": "quoted_text", "text": "Original quote"}]}
    updated = repair({**row, **partial}, ipad, mac)
    proof = json.loads(updated["provenance"])
    assert _native_quoted_reply_presentation(proof)["display_text"] == "Exact reply"
    assert proof["native_card_witness"]["indexed_display_text"] == "Search excerpt"
    assert not proof["native_card_witness"]["index_only_reply"]
    assert repair({**row, **updated}, ipad) is None


def test_independent_thumbnail_survives_card_title_and_sender_enrichment():
    row, ipad, mac = case(4)
    ipad["indexed_display_text"] = "Indexed caption and source"
    ipad["thumbnail"] = {"width": 600, "height": 600, "sha256": "c" * 64}
    initial = repair(row, ipad)
    mac["projection"] = {"kind": "resource", "resource_reference": {
        "kind": "app", "label": "[App message]", "safe_title": "A native video",
        "app_name": "Bilibili", "app_subtype": "4", "availability": "metadata_only"}}
    update = repair({**row, **initial}, ipad, mac)
    proof = json.loads(update["provenance"])
    shown = present_resource(proof["resource_reference"], None)
    assert (shown["label"], shown["publisher_name"]) == ("A native video", "Bilibili")
    assert proof["native_card_witness"]["thumbnail"] == ipad["thumbnail"]
    assert proof["native_card_witness"]["indexed_display_text"] == ipad["indexed_display_text"]
    assert ipad["indexed_display_text"].casefold() in update["search_text"]
    assert update["sender_id"] == "author"
    assert repair({**row, **update}, ipad) is None


def test_mismatched_native_scope_is_rejected_even_if_text_agrees():
    row, ipad, mac = case()
    ipad["peer_id"] = "another room"
    with pytest.raises(ValueError, match="coordinates"):
        repair(row, ipad, mac)


def test_partial_reread_preserves_each_source_field_and_prior_disagreements():
    row, ipad, mac = case()
    ipad["indexed_display_text"] = "Verified search text"
    ipad["sources"]["fts"] = {"digest": "fts"}
    first = repair(row, ipad)
    sparse = {**ipad, "indexed_display_text": None, "sources": {"native": {}}}
    assert repair({**row, **first}, sparse) is None
    mac["projection"] = {"kind": "quoted_reply", "appmsg_subtype": 57, "text_components": [
        {"kind": "reply_text", "text": "Verified search text"},
        {"kind": "quoted_text", "text": "Earlier native text"}]}
    witness = mac["proof"]["source_witnesses"][0]
    witness["actor_proof"] = {"sender": "native"}
    mac["proof"]["sender_binding"] = {"basis": "independent", "matches": [{"source_index": 0}]}
    mac["proof"]["field_conflicts"] = {"original": {"variant-one": [0]}}
    merged = repair({**row, **first}, ipad, mac)
    mac["proof"]["source_witnesses"] = [
        {k: v for k, v in witness.items() if k != "actor_proof"},
        {**witness, "snapshot_id": "two"}]
    mac["proof"]["sender_binding"]["matches"] = [{"source_index": 1}]
    mac["proof"]["field_conflicts"] = {"original": {"variant-two": [1]}}
    for change in ("Additional original", "Third original"):
        mac["projection"]["text_components"][1]["text"] = change
        merged = repair({**row, **merged}, sparse, mac)
    evidence = json.loads(merged["provenance"])["native_card_witness"]
    assert evidence["indexed_display_text"] == "Verified search text"
    assert evidence["ipad"]["fts"] == {"digest": "fts"}
    assert all(v["actor_proof"] == {"sender": "native"} for v in evidence["mac_observations"].values())
    assert len(evidence["sender_binding"]["matches"]) == 2
    assert set(evidence["mac_field_conflicts"]["original"]) == {"variant-one", "variant-two"}
    assert evidence["field_conflicts"]["quoted_text.text"] == [
        "Earlier native text", "Additional original", "Third original"]
    assert repair({**row, **merged}, sparse, mac) is None


def test_publication_detects_loss_even_if_message_id_and_count_stay_constant():
    row, ipad, mac = case()
    ipad["indexed_display_text"] = "Indexed reply"
    partial = repair(row, ipad)
    prior = json.loads(partial["provenance"])
    mac["projection"] = {"kind": "quoted_reply", "appmsg_subtype": 57, "text_components": [
        {"kind": "reply_text", "text": "Indexed reply"}, {"kind": "quoted_text", "text": "Quoted text"}]}
    complete = repair({**row, **partial}, ipad, mac)
    current = json.loads(complete["provenance"])
    assert _retains_card(prior, current, partial["text"], complete["text"])
    assert not _retains_card(current, prior, complete["text"], partial["text"])
    reduced = {**current, "text_components": current["text_components"][:1]}
    assert not _retains_card(current, reduced, complete["text"], complete["text"])
