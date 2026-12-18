"""Check author counts against the same source coordinates as the local timeline.

Code version: v1.0.0-codex.0
"""

from contextlib import closing
from copy import deepcopy
import json
import sqlite3

import pytest

from app.core import wechat_contact_analysis as analysis
from app.core import wechat_live_store as capture
from app.core import wechat_sender_overlay as overlay
from app.core.owner_only_files import ensure_owner_only
from app.core.wechat_archive import WechatArchiveRepository
from app.core.wechat_browser_snapshot import _cache_storage
from app.core.wechat_contacts import contact_registry_path, initialize_contact_registry
from app.core.wechat_live_store import LiveStore
from app.core.wechat_mcp_archive import search_messages
from tests import test_wechat_contact_merges_integration as associations
from tests import test_wechat_ipad_supplement as ipad
from tests import test_wechat_macos_recovery_bank as bank
from tests import test_wechat_resource_detail_repair as repairs
from tests import test_wechat_secondary_completions as completions
from tests.test_wechat_contacts import bind, insert_contact


mac_archive = bank.mac_archive
bank_archive = bank.bank_archive
new_group_packet = bank.new_group_packet
source_binding = completions.source_binding
witness = completions.witness
completion_fixture = completions.completion_fixture
fixture = repairs.fixture
repair_fixture = repairs.repair_fixture
associated_store = associations.associated_store
SHARD = "db_storage/message/message_0.db"


def _register(fixture):
    with closing(sqlite3.connect(fixture.history)) as db:
        partition = db.execute("SELECT id FROM partitions").fetchone()[0]
    with closing(sqlite3.connect(contact_registry_path(fixture.root))) as registry, registry:
        initialize_contact_registry(registry)
        identifier = insert_contact(registry, bank.MEMBER)
        bind(registry, identifier, source=partition, sender=bank.MEMBER)
    return identifier


def _group(fixture, message):
    return {"session_id": fixture.group_session, "peer_id": bank.ROOM, "message": message}


def _quote(body, *, server=580, stamp=1700000080):
    return bank._message(
        82, 49, sender=bank.OWNER,
        raw=(
            "<appmsg><type>57</type><title>Reply only</title><refermsg>"
            f"<type>1</type><fromusr>{bank.ROOM}</fromusr><chatusr>{bank.MEMBER}</chatusr>"
            f"<svrid>{server}</svrid><createtime>{stamp}</createtime>"
            f"<content>{body}</content></refermsg></appmsg>"
        ),
    )


@pytest.mark.parametrize("published", [False, True])
def test_quote_observations_preserve_both_anchors_and_conflicting_clocks(bank_archive, published):
    f = bank_archive
    contact = _register(f)
    messages = [bank._message(80, 1, raw="Original [Facepalm]"), _quote("\nOriginal [捂脸]", stamp=1700000081)]
    if published:
        bank._publish(f, packets=[dict(f.group, messages=messages)])
    with closing(LiveStore(f.root)) as live:
        live.publish(bank.OWNER, SHARD, {"frame": 1}, [_group(f, msg) for msg in messages])
        result = analysis.query_contact_analysis(f.root, contact, query="Original")
        assert result["total_count"] == 1
        original, = result["items"]
        assert original["content_text"] == "Original [Facepalm]"
        assert original["time_conflict"]
        assert original["observation_count"] == 2
        for source in original["observations"]:
            location = analysis.message_source_location(f.root, source["id"])
            assert location["conversation_id"] == f.group_session
            assert location["anchor_id"] == source["anchor_id"]
        assert analysis.query_contact_analysis(f.root, contact, query="Reply only")["total_count"] == 0
        raw = list(analysis.export_contact_analysis_items(
            f.root, contact, source_fingerprint=result["source_fingerprint"], source_occurrences=True,
            query="Original",
        ))
        assert len(raw) == 2 and len({r["statement_id"] for r in raw}) == 1


def test_mixed_live_pagination_export_and_new_direct_source(bank_archive):
    f = bank_archive
    contact = _register(f)
    before = analysis.query_contact_analysis(f.root, contact)
    cache = analysis.contact_analysis_cache_path(f.root, contact)
    snapshot = cache.read_bytes(), f.history.read_bytes()
    group = _group(f, bank._message(85, 1, raw="Live text"))
    direct = {"session_id": "", "peer_id": bank.MEMBER, "message": bank._message(86, 1, raw="Live private")}
    with closing(LiveStore(f.root)) as live:
        live.publish(bank.OWNER, SHARD, {"frame": 1}, [
            group, direct, _group(f, bank._message(87, 47, resource="sticker")),
            _group(f, bank._message(88, 1, sender=bank.OWNER, raw="Not the author's text")),
            dict(group, peer_id="other@chatroom", message=bank._message(89, 1, raw="Wrong room")),
        ])
        live.publish("wxid_other", SHARD, {"frame": 1}, [group])
        result = analysis.query_contact_analysis(f.root, contact, sort="newest", page_size=1)
        assert result["total_count"] == before["total_count"] + 2
        assert result["counts"]["conversations"] == before["counts"]["conversations"] + 1
        assert result["counts"]["source_accounts"] == 1
        assert result["items"][0]["content_text"] == "Live private"
        assert result["items"][0]["sequence_number"] == result["total_count"]
        second = analysis.query_contact_analysis(f.root, contact, sort="newest", page=2, page_size=1)
        assert second["items"][0]["content_text"] == "Live text"
        rows = list(analysis.export_contact_analysis_items(
            f.root, contact, source_fingerprint=result["source_fingerprint"], query="LIVE",
        ))
        assert [row["content_text"] for row in rows] == ["Live text", "Live private"]
        for row in rows:
            location = analysis.message_source_location(f.root, row["id"], page_size=1)
            assert location["anchor_id"] == row["anchor_id"]
            page = WechatArchiveRepository(f.root).query(
                session=location["conversation_id"], page=location["page"], page_size=1, strict_timeline=True,
            )
            assert [item["id"] for item in page["messages"]] == [row["id"]]
        live.publish(bank.OWNER, SHARD, {"frame": 2}, [_group(f, bank._message(90, 1, raw="Live text"))])
        assert analysis.query_contact_analysis(f.root, contact, query="Live text")["total_count"] == 2
        assert (cache.read_bytes(), f.history.read_bytes()) == snapshot
        assert search_messages(f.root, contact_id=contact, query="Live")["total_count"] == 0


def test_standalone_archived_quote_gains_a_live_original_without_merging_other_events(bank_archive):
    f = bank_archive
    contact = _register(f)
    bank._publish(f, packets=[dict(f.group, messages=[_quote("Earlier quote")])])
    initial = analysis.query_contact_analysis(f.root, contact, query="Earlier quote")
    assert initial["total_count"] == 1
    with closing(LiveStore(f.root)) as live:
        live.publish(bank.OWNER, SHARD, {"frame": 1}, [
            _group(f, bank._message(number, 1, raw="Earlier quote")) for number in (80, 81)
        ])
        current = analysis.query_contact_analysis(f.root, contact, query="Earlier quote")
        assert current["total_count"] == 2
        assert current["observation_count"] == 3
        assert [row["observation_count"] for row in current["items"]] == [2, 1]


def test_source_lookup_uses_one_read_boundary_while_its_group_keeps_talking(bank_archive, monkeypatch):
    f = bank_archive
    contact = _register(f)
    with closing(LiveStore(f.root)) as live:
        live.publish(bank.OWNER, SHARD, {"frame": 1}, [_group(f, bank._message(95, 1, raw="Opened item"))])
        item, = analysis.query_contact_analysis(f.root, contact, query="Opened item")["items"]
        project = capture.live_timeline
        changed = False

        def during_read(*args, **kwargs):
            nonlocal changed
            name = project(*args, **kwargs)
            if not changed:
                changed = True
                live.publish(bank.OWNER, SHARD, {"frame": 2}, [
                    _group(f, bank._message(96, 1, raw="Concurrent arrival")),
                ])
            return name

        monkeypatch.setattr(capture, "live_timeline", during_read)
        location = analysis.message_source_location(f.root, item["id"])
        assert changed and location["anchor_id"] == item["anchor_id"]
        assert analysis.query_contact_analysis(f.root, contact, query="Concurrent arrival")["total_count"] == 1


def test_authenticated_mac_only_group_appears_in_search_csv_and_archive_connector(new_group_packet):
    f, packet = new_group_packet
    contact = _register(f)
    packet = deepcopy(packet)
    packet["messages"] = [bank._message(93, 1, raw="New group statement")]
    bank._publish(f, packets=[packet])
    result = analysis.query_contact_analysis(f.root, contact, query="New group")
    item, = result["items"]
    assert item["conversation_title"] == "Authenticated new group"
    assert analysis.message_source_location(f.root, item["id"])["conversation_id"] == packet["session_id"]
    archived = search_messages(f.root, contact_id=contact, query="New group")
    assert archived["total_count"] == 1 and archived["messages"][0]["id"] == item["id"]
    assert [r["id"] for r in analysis.export_contact_analysis_items(
        f.root, contact, query="New group", source_fingerprint=result["source_fingerprint"]
    )] == [item["id"]]


def test_signed_sender_requires_exact_row_and_signature(bank_archive):
    f = bank_archive
    contact = _register(f)
    with closing(sqlite3.connect(f.history)) as db, db:
        db.row_factory = sqlite3.Row
        identifier = db.execute(
            "SELECT id FROM messages WHERE conversation_id=? ORDER BY ordinal", (f.group_session,)
        ).fetchone()[0]
        db.execute("UPDATE messages SET sender_id=NULL,sender_label='Unknown sender' WHERE id=?", (identifier,))
        original = dict(db.execute("SELECT * FROM messages WHERE id=?", (identifier,)).fetchone())
    directory, key, _ = _cache_storage(f.history.parent / "browser_cache")
    payload = json.dumps({"sender_id": bank.MEMBER, "sender_label": bank.MEMBER}).encode()
    path = directory / overlay.FILENAME
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE senders(id TEXT PRIMARY KEY, projection BLOB, proof BLOB)")
        db.execute("INSERT INTO senders VALUES(?,?,?)", (identifier, payload, overlay.seal(key, original, payload)))
    ensure_owner_only(path)
    actual = analysis.query_contact_analysis(f.root, contact)
    assert identifier in {r["id"] for r in actual["items"]}
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE senders SET proof=zeroblob(32)")
    current = analysis.query_contact_analysis(f.root, contact)
    assert current["total_count"] == actual["total_count"] - 1
    assert identifier not in {r["id"] for r in current["items"]}


def test_verified_ipad_addition_is_queryable_without_importing_placeholders(tmp_path):
    history, scope, _, _, addition, _ = ipad.fixture(tmp_path)
    with closing(sqlite3.connect(contact_registry_path(tmp_path))) as registry, registry:
        initialize_contact_registry(registry)
        contact = insert_contact(registry, "peer")
        bind(registry, contact, source=scope["partition_id"], sender="peer")
    with closing(sqlite3.connect(history.with_name(ipad.ipad.FILENAME))) as db, db:
        proof = json.loads(addition["provenance"])
        proof.update(message_type=1, text_extraction_kind="plain_text")
        db.execute("UPDATE messages SET provenance=? WHERE id=?", (json.dumps(proof), addition["id"]))
    page = analysis.query_contact_analysis(tmp_path, contact, query="New from iPad")
    assert [row["id"] for row in page["items"]] == [addition["id"]]
    assert analysis.message_source_location(tmp_path, addition["id"])["conversation_id"] == scope["id"]


def test_associated_person_keeps_live_author_and_excludes_same_display_name(associated_store):
    f = associated_store
    before = analysis.query_contact_analysis(f.store, f.target)
    with closing(LiveStore(f.store)) as live:
        live.publish("wxid_viewer_second", SHARD, {"frame": 1}, [
            {"session_id": "", "peer_id": "12345678999@chatroom", "message": {
                **bank._message(number, 1, sender=sender, raw="Live association"),
                "sender_label": "Identical historical nickname",
            }}
            for number, sender in enumerate((associations.SECOND, associations.NAMESAKE), start=81)
        ])
        page = analysis.query_contact_analysis(f.store, f.member, sort="newest")
        assert page["total_count"] == before["total_count"] + 1
        result, = analysis.query_contact_analysis(f.store, f.target, query="Live association")["items"]
        assert result["contact_id"] == f.target
        assert result["source_contact_id"] == f.member
        assert result["sender_id"] == associations.SECOND
        location = analysis.message_source_location(f.store, result["id"])
        assert location["conversation_id"] == result["conversation_id"]
        source = WechatArchiveRepository(f.store).query(session=location["conversation_id"], strict_timeline=True)
        assert {r["sender_id"] for r in source["messages"]} == {associations.SECOND, associations.NAMESAKE}


def test_completed_native_reply_contributes_only_its_own_text(completion_fixture):
    f = completion_fixture
    username = completions.sender.PRIMARY
    with closing(sqlite3.connect(contact_registry_path(f["root"]))) as registry, registry:
        initialize_contact_registry(registry)
        contact = insert_contact(registry, username)
        bind(registry, contact, source=f["conversation"]["partition_id"], sender=username)
    completions._publish(f, completions._stage(f))
    page = analysis.query_contact_analysis(f["root"], contact, query="Verified reply")
    reply, = page["items"]
    assert reply["id"] == f["quote"]["id"]
    assert reply["content_text"] == "Verified reply"
    assert analysis.message_source_location(f["root"], reply["id"])["conversation_id"] == f["conversation"]["id"]


@pytest.mark.parametrize("indexed", [True, False])
def test_text_sender_recovery_updates_contact_without_changing_history(repair_fixture, tmp_path, indexed):
    f = repair_fixture
    packet = deepcopy(f.packet)
    packet["messages"] = [bank._message(81, 1, raw="Recovered，sender")]
    row, target, _, _, partition = repairs._add_fts_group_text_target(f, packet, "Recovered,sender")
    with closing(sqlite3.connect(contact_registry_path(f.root))) as registry, registry:
        contact = insert_contact(registry, bank.MEMBER)
        bind(registry, contact, source=partition, sender=bank.MEMBER, room=packet["peer_id"])
    before = f.history.read_bytes()
    assert analysis.query_contact_analysis(f.root, contact, query="Recovered,sender")["total_count"] == 0
    suffix = ".sqlite3" if indexed else ".json"
    report = repairs.repair.stage_resource_detail_repair(
        f.root, tmp_path / ("reviewed" + suffix), [packet], indexed=indexed,
        target_sessions={row["id"]: target}, expected_rows={row["id"]: repairs.details.row_sha256(row)},
    )
    repairs._publish(f, report, tmp_path / ("rollback" + suffix))
    page = analysis.query_contact_analysis(f.root, contact, query="Recovered,sender")
    recovered, = page["items"]
    assert recovered["id"] == row["id"]
    assert recovered["sender_id"] == bank.MEMBER
    assert recovered["content_text"] == row["text"]
    assert analysis.message_source_location(f.root, row["id"])["conversation_id"] == target
    assert f.history.read_bytes() == before
