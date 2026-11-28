"""Check inert Mac share cards and group-bound, replayable iPad display witnesses.

Code version: v1.1.1-codex.0
"""

from collections import Counter
from contextlib import closing
from copy import deepcopy
import hashlib
import json
import sqlite3
from types import SimpleNamespace

import pytest

from scripts import witness_wechat_ipad_cards as cards


OWNER = "wxid_test_owner"
SENDER = "wxid_test_member"
PEER = "000@chatroom"
SCOPE = cards.native.ConversationScope("id", OWNER, PEER, "group")


def _raw(subtype, body):
    return f"<msg><appmsg><type>{subtype}</type>{body}</appmsg><appinfo><appname>Bilibili</appname></appinfo></msg>"


def _message(subtype, raw, owner=OWNER):
    return cards.native._project_message(
        {"local_id": 9, "server_id": 4499, "local_type": subtype << 32 | 49, "create_time": 31415,
         "real_sender_id": 7, "message_content": raw, "compression_marker": 0},
        owner, "group", {7: {"rowid": 7, "user_name": SENDER, "is_session": 1}}, peer_id=PEER,
    )


def test_native_quote_preserves_both_components_and_reference():
    raw = _raw(57, "<title>Reply</title><refermsg><type>1</type><content>Original</content>"
               "<fromusr>original_author</fromusr><svrid>3456</svrid></refermsg>")
    native = _message(57, raw)
    quote, private_destination = cards._projection(native, raw, 0)
    assert [c["text"] for c in quote["text_components"]] == ["Reply", "Original"]
    assert quote["quoted_reference"]["source_ids"]["svrid"] == "3456"
    assert quote == {"kind": "quoted_reply", **native["native_text"]}
    assert private_destination == ""


def test_video_share_title_and_provider_are_separate_from_the_private_destination():
    raw = _raw(4, "<title>Native video title</title>"
               "<url>https://b23.tv/AbCdEf?session=private#private</url><cdnthumburl>secret</cdnthumburl>")
    projected, private_destination = cards._projection(_message(4, raw), raw, 0)
    ref = projected["resource_reference"]
    assert (ref["safe_title"], ref["app_name"], ref["availability"], ref["app_subtype"]) == (
        "Native video title", "Bilibili", "metadata_only", "4",
    )
    assert private_destination == "https://b23.tv/AbCdEf"
    assert not any("url" in k for k in ref) and "private" not in str(projected)


@pytest.mark.parametrize("url", [
    "file:///tmp/video", "https://b23.tv.evil.invalid/AbCd", "https://b23.tv@evil.invalid/AbCd",
    "https://b23.tv:9999/AbCd", "https://cdn.bilibili.com/video/BV1234567890",
    "https://b23.tv/AbCd/../../file", "https://user@b23.tv/AbCd", "https://b23.tv/AbCd%0A",
])
def test_cdn_and_nonshare_destinations_are_not_video_share_cards(url):
    raw = _raw(4, f"<title>Native video title</title><url>{url}</url>")
    assert cards._projection(_message(4, raw), raw, 0) is None


def test_witness_preserves_target_owner_direction_across_accompanying_accounts():
    target = {"account_id": SENDER, "peer_id": PEER, "server_id": "4499",
              "unix_timestamp": 31415, "message_type": 49, "direction": "sent", "expected_sender_id": SENDER}
    raw = _raw(57, "<title>Reply</title>")
    native = _message(57, raw)
    cards._match(target, SCOPE, native)
    for key, replacement in {
        "direction": "received", "server_id": "4411", "unix_timestamp": 31414, "message_type": 43,
        "expected_sender_id": OWNER, "peer_id": "another@chatroom",
    }.items():
        with pytest.raises(ValueError):
            cards._match({**target, key: replacement}, SCOPE, native)


def test_batch_conflicts_hold_only_the_affected_message_and_return_the_other_witness(monkeypatch):
    raw = _raw(4, "<title>Native title</title><url>https://b23.tv/share12</url>")
    table = cards.native._table(PEER)
    by_mid = {"good": 907, "badclock": 908, "duplicate": 909, "absent": 999}
    targets = [(mid, {"account_id": OWNER, "peer_id": PEER, "server_id": str(server),
                      "unix_timestamp": 31415, "message_type": 49, "direction": "received"})
               for mid, server in by_mid.items()]
    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.execute("CREATE TABLE Name2Id(user_name TEXT, is_session INTEGER)")
        db.executemany("INSERT INTO Name2Id(rowid,user_name,is_session) VALUES(?,?,1)",
                       [(1, OWNER), (3, PEER), (7, SENDER)])
        db.execute(f'CREATE TABLE "{table}"(local_id INTEGER PRIMARY KEY,server_id INTEGER, local_type INTEGER,'
                   'create_time INTEGER,real_sender_id INTEGER,message_content TEXT)')
        db.executemany(f'INSERT INTO "{table}" VALUES(?,?,?, ?,7,?)',
                       [(idx, srv, 4 << 32 | 49, stamp, raw) for idx, srv, stamp in
                        ((1, 907, 31415), (2, 908, 31000), (3, 909, 31415), (4, 909, 31415))])
        queries = []
        db.set_trace_callback(queries.append)
        fixture = SimpleNamespace(connection=db, account_directory=OWNER, source={
            key: "fixture" for key in ("source_id", "snapshot_id", "main_sha256", "wal_sha256", "database_relative_path")
        })
        bindings = []
        monkeypatch.setattr(cards.native, "_global_binding", lambda *args: bindings.append(1) or {"valid": True})
        accepted, conflicts = {}, set()
        cards._collect_shard(None, None, OWNER, fixture, {SCOPE: targets}, accepted, conflicts, Counter())
        assert set(accepted) == {"good"}
        assert conflicts == {"badclock", "duplicate"}
        good = dict(targets)["good"]
        combined, conflict = cards._combine("good", good, accepted["good"], {})
        assert not conflict
        proof, = combined["proof"]["source_witnesses"]
        assert proof["content_sha256"] == hashlib.sha256(raw.encode()).hexdigest()
        assert bindings == [1]
        assert sum("WHERE server_id IN" in sql for sql in queries) == 1


def test_more_than_128_requested_ids_are_batched_and_other_bodies_are_never_selected():
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE source(local_id INTEGER PRIMARY KEY, server_id INTEGER, body BLOB)")
        db.execute("CREATE INDEX server_lookup ON source(server_id)")
        db.execute("INSERT INTO source VALUES(1,420,NULL)")
        db.execute("INSERT INTO source VALUES(2,1024,NULL)")
        queries = []
        db.set_trace_callback(queries.append)
        assert dict(cards._shard_matches(db, "source", range(1, 701))) == {420: [1]}
        assert len(queries) == 3
        assert all("body" not in query and "IN (" in query for query in queries)


def test_ipad_target_authenticates_source_coordinates_before_registered_reads(tmp_path):
    path = cards.wechat_archive_path(tmp_path).with_name("ipad_supplement.sqlite3")
    path.parent.mkdir(parents=True)
    partition = "ios-" + hashlib.md5(OWNER.encode(), usedforsecurity=False).hexdigest()
    mid = cards._identifier("native-ipad-supplement-v1", OWNER, PEER, "54321")
    proof = {
        "ipad_supplement": {"account_id": OWNER, "peer_id": PEER}, "message_type": 49,
        "text_extraction_kind": "resource_placeholder", "server_id": "54321", "unix_timestamp": 123,
        "locator": {"table": "Chat_"+hashlib.md5(PEER.encode(), usedforsecurity=False).hexdigest(),
                    "database_sha256": "a"*64, "native_message_sha256": "b"*64,
                    "file_id": "c"*40, "database_relative_path": "Documents/test/db",
                    "local_id": 9001, "row_id": 42, "recorded_native_metadata": {
                        "MesSvrID": 54321, "CreateTime": 123, "Type": 49, "Des": 0, "MesLocalID": 9001,
                    }},
    }
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE messages(id TEXT PRIMARY KEY,conversation_id,ordinal,direction,sender_id,provenance)")
        db.execute("INSERT INTO messages VALUES(?,?,?,?,?,?)",
                   (mid, "wechat:"+cards._identifier(partition, PEER), 42, "sent", OWNER, json.dumps(proof)))
    assert cards.load_targets(tmp_path, [mid])[mid]["local_id"] == 9001
    native_source = {
        "table": proof["locator"]["table"], "row_id": 42, "file_id": "c"*40,
        "path": "Documents/test/db", "sha256": "a"*64,
    }
    proof.update(text_extraction_kind="quoted_reply", native_card_witness={
        "original_row_sha256": "d"*64, "ipad": {"native": native_source},
    })
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE messages SET provenance=?", (json.dumps(proof),))
    assert cards.load_targets(tmp_path, [mid])[mid]["local_id"] == 9001
    native_source["row_id"] = 43
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE messages SET provenance=?", (json.dumps(proof),))
    assert cards.load_targets(tmp_path, [mid], allow_unmatched=True) == {}
    native_source["row_id"] = 42
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE messages SET direction='received',provenance=?", (json.dumps(proof),))
    assert cards.load_targets(tmp_path, [mid, "0"*64], allow_unmatched=True) == {}
    with pytest.raises(ValueError):
        cards.load_targets(tmp_path, [mid])


def _quote_sample(owner, reply, quote, speaker=""):
    reference = {"source_sender_id": "original-author", "source_sender_label": speaker}
    parts = []
    if reply:
        parts.append({"kind": "reply_text", "text": reply})
    if quote:
        parts.append({"kind": "quoted_text", "text": quote, **reference})
    return (
        {"sender_id": SENDER, "local_type": 57 << 32 | 49},
        {"kind": "quoted_reply", "text_components": parts, "text": "source-form", "quoted_reference": reference,
         "flags": ["quoted_reply_envelope", *([] if quote else ["quoted_text_unavailable"])]},
        {"account_id": owner, "snapshot_id": "snapshot-" + owner},
    )


def test_complementary_native_observations_form_a_complete_quote_without_requiring_a_primary_mac_copy():
    target = {"account_id": SENDER, "peer_id": PEER, "direction": "sent", "expected_sender_id": SENDER}
    a = _quote_sample(OWNER, "reply", "")
    b = _quote_sample("another-observer", "", "original", "Alice")
    subject, conflict = cards._combine("m", target, [a, b], {})
    assert not conflict
    p = subject["projection"]
    assert p["text"] == "reply\n\noriginal"
    assert p["text_components"][1]["source_sender_label"] == "Alice"
    assert p["quoted_reference"]["source_sender_label"] == "Alice"
    assert "quoted_text_unavailable" not in p["flags"]
    assert [s["account_id"] for s in subject["proof"]["source_witnesses"]] == [OWNER, "another-observer"]
    assert cards._combine("m", {**target, "peer_id": "wxid_private_peer"}, [a, b], {})[0] is None
    assert cards._combine("m", {**target, "account_id": "different", "direction": "received",
                                "expected_sender_id": ""}, [a, b], {})[0] is None


def test_disputed_speaker_is_withheld_and_each_value_retains_its_independent_source():
    target = {"account_id": OWNER, "peer_id": PEER, "direction": "received", "expected_sender_id": SENDER}
    evidence = [_quote_sample(OWNER, "agreed reply", "agreed quote", "Old name"),
                _quote_sample(SENDER, "agreed reply", "agreed quote", "Other name"),
                _quote_sample(OWNER, "agreed reply", "agreed quote", "Old name")]
    diagnostics = {}
    subject, conflict = cards._combine("m", target, evidence, diagnostics)
    assert not conflict
    quoted = subject["projection"]["text_components"][1]
    assert quoted["text"] == "agreed quote" and quoted["source_sender_id"] == "original-author"
    assert "source_sender_label" not in quoted and "source_sender_label" not in subject["projection"]["quoted_reference"]
    disputed = subject["proof"]["field_conflicts"]
    assert disputed["quoted_reference.source_sender_label"] == {
        cards._sha("Old name"): [0, 2], cards._sha("Other name"): [1],
    }
    assert diagnostics["m"]["field_conflicts"] == disputed
    assert {v["text"]: v["source_indices"] for v in subject["proof"]["display_alternatives"][
        "quoted_reference.source_sender_label"
    ]} == {"Old name": [0, 2], "Other name": [1]}
    assert "Old name" not in str(diagnostics)


def test_video_share_retains_consensus_app_even_if_the_title_is_contested():
    target = {"account_id": OWNER, "peer_id": PEER, "direction": "received", "expected_sender_id": SENDER}

    def sample(title, app, source):
        return ({"sender_id": SENDER, "local_type": 4 << 32 | 49},
                {"kind": "resource", "resource_reference": {"safe_title": title, **({"app_name": app} if app else {})}},
                {"account_id": source, "snapshot_id": "test", "public_share_target": "https://b23.tv/AbCdEf"})

    merged, conflict = cards._combine("m", target, [sample("Title A", "Source app", OWNER),
                                                  sample("Title B", "", SENDER)], {})
    assert not conflict and merged["projection"]["resource_reference"] == {"app_name": "Source app"}
    assert "resource_reference.safe_title" in merged["proof"]["field_conflicts"]


def test_disagreeing_text_can_be_retained_as_private_alternatives_without_publishing_sensitive_values():
    target = {"account_id": OWNER, "peer_id": PEER, "direction": "received", "expected_sender_id": SENDER}
    variants = ["First readable version", "Second readable version", "https://example.org/share?access_token=secret",
                "enc_key=secret", "<appmsg>private metadata</appmsg>", "a"*17_000]
    samples = [_quote_sample(OWNER, text, "") for text in variants]
    withheld, diagnostics = {}, {}
    result, identity_conflict = cards._combine("m", target, samples, diagnostics, withheld)
    assert result is None and not identity_conflict
    proof = withheld["m"]
    alternatives = proof["display_alternatives"]["text_components.reply_text.text"]
    assert {v["text"] for v in alternatives} == set(variants[:2])
    assert set(proof["field_conflicts"]["text_components.reply_text.text"]) == {cards._sha(s) for s in variants}
    assert "First readable version" not in str(diagnostics)


def _bound_group_reply(index_text="Hello, world"):
    target = dict(account_id=OWNER, peer_id=PEER, server_id="123", unix_timestamp=31415,
                  direction="received", message_type=49, local_id=17, expected_sender_id=None)
    ipad = {**target, "epoch": 31415, "message_id": "m", "app_subtype": 57, "indexed_display_text": index_text,
            "snapshot_id": "finished-ipad", "manifest_sha256": "c"*64,
            "sources": {"fts": {"file_id": "d"*40, "table": "fts5_message_table_1_content", "row_id": 3,
                                "text_sha256": hashlib.sha256(index_text.encode()).hexdigest()}}}
    return target, ipad


@pytest.mark.parametrize(("reply", "representation"), [("Hello, world", "exact"), ("Hello， world", "unicode_nfkc")])
def test_cross_owner_sender_requires_the_authenticated_native_reply_and_an_independent_ipad_index(reply, representation):
    target, ipad = _bound_group_reply()
    sample = _quote_sample("other-group-member", reply, "Original")
    sample[2]["sender_row_sha256"] = "a"*64
    joined, conflict = cards._combine("m", target, [sample], {}, ipad=ipad)
    assert not conflict
    assert joined["sender_id"] == SENDER
    evidence = joined["proof"]["sender_binding"]
    assert evidence["matched_role"] == "reply_text"
    assert evidence["indexed_text"] == "Hello, world"
    assert evidence["matches"] == [{"source_index": 0, "representation": representation, "native_text": reply,
                                    "native_text_sha256": hashlib.sha256(reply.encode()).hexdigest()}]
    assert evidence["ipad_fts"]["text_sha256"] == hashlib.sha256(b"Hello, world").hexdigest()
    assert joined["projection"]["text_components"][1]["text"] == "Original"


def test_similar_or_wrong_role_text_other_target_and_disputed_senders_cannot_confirm_a_cross_owner_event():
    target, ipad = _bound_group_reply()
    source = _quote_sample("other-observer", "Hello, world", "Quoted message")
    source[2]["sender_row_sha256"] = "a"*64
    assert cards._combine("m", target, [source], {}, ipad=None)[0] is None
    for field, replacement in (("message_id", "another"), ("server_id", "125"), ("peer_id", "elsewhere@chatroom"),
                               ("account_id", "other"), ("epoch", 31416), ("local_id", 18), ("direction", "sent"),
                               ("message_type", 1), ("app_subtype", 4)):
        assert cards._combine("m", target, [source], {}, ipad={**ipad, field: replacement})[0] is None
    for other_index in ("hello, world", "Hello, world ", "Hello world", "Quoted message", "Hello, world\n\nQuoted message"):
        _, different = _bound_group_reply(other_index)
        assert cards._combine("m", target, [source], {}, ipad=different)[0] is None
    assert cards._combine("m", {**target, "peer_id": "direct"}, [source], {}, ipad=ipad)[0] is None
    incompatible = deepcopy(source)
    incompatible[0]["sender_id"] = "competing-sender"
    assert cards._combine("m", target, [source, incompatible], {}, ipad=ipad) == (None, True)
    tampered = deepcopy(ipad)
    tampered["sources"]["fts"]["text_sha256"] = "9"*64
    assert cards._combine("m", target, [source], {}, ipad=tampered)[0] is None


def test_a_source_that_changes_or_fails_before_its_last_scope_cannot_publish_partial_observations(monkeypatch):
    def open_source(ref):
        if ref == "changed":
            raise cards.SourceSnapshotChanged("fixture")
        return sqlite3.connect(":memory:")

    def scan(root, history, owner, db, peers, results, conflicts, counts, *, allow_clock=False, disagreements=None):
        results["target"] = [peers]
        conflicts.add("disputed-" + peers)
        counts["counted"] = 1
        if peers == "unreadable":
            raise sqlite3.DatabaseError("fixture")

    monkeypatch.setattr(cards, "read_database", open_source)
    monkeypatch.setattr(cards, "_collect_shard", scan)
    results, conflicts, counts = {}, set(), Counter()
    for name in ("unreadable", "good", "changed"):
        cards._read_shard(None, None, OWNER, name, name, results, conflicts, counts)
    assert results == {"target": ["good"]} and conflicts == {"disputed-good"}
    assert counts == {"unavailable_shards": 2, "changed_shards": 1, "registered_shards_read": 1, "counted": 1}


@pytest.mark.parametrize(("peer", "kind"), [(PEER, "group"), ("wxid_private_contact", "direct")])
def test_new_ipad_conversation_requires_own_exact_finder_event_and_intact_existing_partition(peer, kind):
    target, ipad = _bound_group_reply()
    target["peer_id"] = ipad["peer_id"] = peer
    scope = cards._verified_owner_scope(target, ipad, OWNER, set(), True)
    assert (scope.account_id, scope.peer_id, scope.kind) == (OWNER, peer, kind)
    partition = "ios-" + hashlib.md5(OWNER.encode(), usedforsecurity=False).hexdigest()
    assert scope.session_id == "wechat:" + cards._identifier(partition, peer)
    assert cards._verified_owner_scope(target, None, OWNER, set(), True) is None
    assert cards._verified_owner_scope(target, ipad, OWNER, {peer}, True) is None
    assert cards._verified_owner_scope(target, ipad, OWNER, set(), False) is None
    assert cards._verified_owner_scope(target, ipad, "another-account", set(), True) is None
    assert cards._verified_owner_scope(target, {**ipad, "local_id": 88}, OWNER, set(), True) is None


def test_independent_clocks_are_kept_only_for_a_unique_server_event_with_two_other_replayable_group_anchors():
    other = "other-group-account"
    current, observed = _bound_group_reply()
    bound, ipads, samples, hits = {}, {}, {}, {}
    for i, (mid, delta) in enumerate((("target", -1), ("earlier", 0), ("later", 0))):
        server, stamp = str(3333 + i), 31415 + (0, -120, 240)[i]
        bound[mid] = {**current, "server_id": server, "unix_timestamp": stamp}
        ipads[mid] = {**observed, "message_id": mid, "epoch": stamp, "server_id": server,
                      "sources": {**observed["sources"], "native": {"row_id": i+1, "sha256": "b"*64}}}
        m, projection, proof = _quote_sample(other, "Hello， world", "Original")
        proof.update(server_id=int(server), local_id=i+111, unix_timestamp=stamp+delta, table="Msg_fixture",
                     direction="received", sender_row_sha256="1"*64, peer_id=PEER, source_id="mac-1",
                     content_sha256="2"*64)
        samples[mid] = [(m, projection, proof)]
        hits[(other, mid)] = 1
    anchors = cards._same_clock_anchors(bound, ipads, samples, set(), hits)
    unique = {"ordinary_shards_checked": 4}

    def check(group_anchors, observed_hits=hits, finder_unique=unique):
        return cards._clock_binding(
            "target", bound["target"], ipads["target"], samples["target"][0],
            finder_unique, observed_hits, group_anchors,
        )

    clock = check(anchors)
    assert clock["matched_role"] == "reply_text" and clock["representation"] == "unicode_nfkc"
    assert (clock["ipad_unix_timestamp"], clock["mac_unix_timestamp"], clock["delta_seconds"]) == (31415, 31414, -1)
    assert {a["ipad_message_id"] for a in clock["group_anchors"]} == {"earlier", "later"}
    assert check(anchors, finder_unique={}) is None
    assert check(anchors, {**hits, (other, "target"): 2}) is None
    key, = anchors
    assert check({key: [anchors[key][0], anchors[key][0]]}) is None
    assert check({key: [{**a, "unix_timestamp": 9999999} for a in anchors[key]]}) is None
    samples["target"][0][2]["unix_timestamp"] = 31405
    assert check(anchors) is None


def test_quoted_forwarded_items_keep_native_item_paths_and_their_own_original_speaker():
    target = {"account_id": OWNER, "peer_id": PEER, "direction": "received", "expected_sender_id": SENDER}
    data = {"kind": "quoted_forwarded_text", "text": "Original text", "source_sender_id": "forwarder",
            "appmsg_subtype": 19, "forwarded_record_title": "Record", "text_components": [
                {"kind": "forwarded_text", "text": "Original text", "forwarded_item_path": [1], "source_sender_id": "author"}]}
    a = _quote_sample(OWNER, "Reply", "")
    b = _quote_sample("another-observer", "Reply", "")
    for example in (a, b):
        example[1]["text_components"].append(deepcopy(data))
    b[1]["text_components"][1]["text_components"][0]["source_sender_label"] = "Original speaker"
    baseline = {**a[0], "native_text": {**a[1], "text_extraction_kind": "quoted_reply", "appmsg_subtype": 57}}
    assert cards._projection(baseline, b"", 0)[0]["text_components"][1] == data
    subject, conflict = cards._combine("m", target, [a, b], {})
    assert not conflict
    outer = subject["projection"]["text_components"][1]
    assert outer["source_sender_id"] == "forwarder"
    assert outer["text_components"][0] == {**data["text_components"][0], "source_sender_label": "Original speaker"}
    c = _quote_sample(OWNER, "Reply", "A different kind of quote")
    disputed, conflict = cards._combine("m", target, [a, c], {})
    assert not conflict
    assert [p["kind"] for p in disputed["projection"]["text_components"]] == ["reply_text"]
    assert "quoted_component_kind" in disputed["proof"]["field_conflicts"]


def test_outgoing_private_clock_proof_needs_both_native_owners_exact_reply_and_two_same_chat_anchors():
    target, ipad = _bound_group_reply()
    peer = "private-contact"
    target.update(peer_id=peer, direction="sent", expected_sender_id=OWNER)
    ipad.update(peer_id=peer, direction="sent")
    m, projection, witness = _quote_sample(OWNER, "Hello, world", "Original")
    m["sender_id"] = OWNER
    witness.update(source_id="authenticated", local_id=11, unix_timestamp=31416, table="Msg_fixture",
                   peer_id=peer, direction="sent", server_id=int(target["server_id"]), sender_row_sha256="a"*64)
    key = cards._clock_anchor_key(target, witness)
    anchors = {key: [{"unix_timestamp": 31398, "server_id": "456"}, {"unix_timestamp": 31489, "server_id": "789"}]}
    def verify():
        return cards._clock_binding("m", target, ipad, (m, projection, witness), {"occurrences": 1},
                                    {(witness["account_id"], "m"): 1}, anchors)
    assert verify()["basis"].startswith("unique_own_direct")
    projection["text_components"][0]["text"] = "Hello， world"
    assert verify()["representation"] == "unicode_nfkc"
    projection["text_components"][0]["text"] = "hello, world"
    assert verify() is None
    projection["text_components"][0]["text"] = "Hello, world"
    witness["account_id"] = "different-owner"
    assert verify() is None
    witness["account_id"] = OWNER
    witness["direction"] = "received"
    assert verify() is None
    witness["direction"] = "sent"
    target["peer_id"] = "different-private-contact"
    assert verify() is None


def test_alternate_search_form_requires_exact_group_event_and_independent_anchors(monkeypatch):
    target, ipad = _bound_group_reply("繁体")
    m, projection, witness = _quote_sample("another-owner", "繁體", "Original")
    witness.update(source_id="mac", local_id=11, unix_timestamp=target["unix_timestamp"], table="Msg_fixture",
                   peer_id=PEER, direction="received", server_id=123, sender_row_sha256="a"*64)
    anchors = {cards._clock_anchor_key(target, witness): [
        {"unix_timestamp": 31400, "server_id": "456"}, {"unix_timestamp": 31500, "server_id": "789"}]}
    monkeypatch.setattr(cards, "simplified_index_reply", lambda native, index: (
        {"representation": "unicode_nfkc_then_icu_traditional_simplified", "native_text": native}
        if (native, index)==("繁體", "繁体") else None))
    def observe(group_anchors=anchors, occurrences=1):
        return cards._alternate_index_observation("m", target, ipad, (m, projection, witness),
                                                  {("another-owner","m"): occurrences}, group_anchors)
    proof = observe()
    assert len(proof["group_anchors"]) == 2 and proof["role"]["native_text"] == "繁體"
    assert observe({}) is None and observe(occurrences=2) is None
    witness["unix_timestamp"] += 1
    assert observe() is None
    witness["unix_timestamp"] -= 1
    target["peer_id"] = "other@chatroom"
    assert observe() is None


def test_one_initial_lf_needs_an_independent_example_on_the_same_observed_shard(monkeypatch):
    target, ipad = _bound_group_reply("Reply")
    m, projection, witness = _quote_sample("observer", "\nReply", "Original")
    witness.update(source_id="source", unix_timestamp=target["unix_timestamp"], peer_id=PEER, direction="received",
                   server_id=123, sender_row_sha256="a"*64)
    anchors = {cards._clock_anchor_key(target, witness): [
        {"unix_timestamp": 31400, "server_id": "456"}, {"unix_timestamp": 31500, "server_id": "789"}]}
    monkeypatch.setattr(cards, "simplified_index_reply", lambda *args: None)
    def proof(examples):
        return cards._alternate_index_observation("m", target, ipad, (m, projection, witness), {("observer", "m"): 1},
                                                  anchors, examples)
    assert proof({}) is None
    ref = {"mac": {"server_id": "432"}, "ipad": {"server_id": "432", "occurrences": 1}}
    key = "m", "source", witness["snapshot_id"]
    assert proof({("m", "unrelated", witness["snapshot_id"]): ref}) is None
    role = proof({key: ref})["role"]
    assert role["native_text"] == "\nReply" and role["indexed_text"] == "Reply"
    assert role["independent_example"] == ref
    projection["text_components"][0]["text"] = "\n\nReply"
    assert proof({key: ref}) is None


def test_installed_index_conversion_replays_both_raw_strings_and_engine_fingerprint():
    from scripts import wechat_ipad_index_forms as forms
    if not forms._icu_installation():
        pytest.skip("The optional ICU conversion package is unavailable.")
    proof = forms.simplified_index_reply("繁體，", "繁体,")
    assert proof["native_text"] == "繁體，" and proof["indexed_text"] == "繁体,"
    assert proof["native_text_sha256"] == hashlib.sha256("繁體，".encode()).hexdigest()
    assert len(proof["icu_sha256"]) == 4
    assert forms.simplified_index_reply("繁體，", "繁体, ") is None
    assert forms.simplified_index_reply("繁體", "繁体\n") is None
