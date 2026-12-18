"""Exercise shared author positions and independent conversation proof lifetimes.

Code version: v1.0.6-codex.0
"""

from contextlib import closing
import os
import sqlite3

import pytest

from app.core import wechat_contact_analysis as analysis
from app.core import wechat_contact_candidates as positions
from app.core import wechat_contact_receipts as receipts
from app.core import wechat_contact_supplements as extra
from app.core import wechat_conversation_events as events
from app.core import wechat_secondary_completions as completions
from app.core.wechat_archive import WechatArchiveRepository, _file_identity
from app.core.wechat_browser_snapshot import _cache_storage
from app.core.wechat_contacts import contact_registry_path, initialize_contact_registry
from app.core.wechat_mcp_archive import WechatArchiveQueryError, find_contacts, search_messages
from tests import test_wechat_contact_analysis as ordinary
from tests import test_wechat_contact_conversation_events as grouped
from tests import test_wechat_contact_supplements as supplements
from tests import test_wechat_forwarded_contact_analysis as forwarded
from tests import test_wechat_ipad_mac_card_aliases as aliases
from tests.test_wechat_contacts import bind, insert_contact


contact_analysis_store = ordinary.contact_analysis_store
forwarded_activity_store = forwarded.forwarded_activity_store
event_store = grouped.event_store
unproven_contact_event_store = grouped.unproven_contact_event_store
mac_archive = supplements.mac_archive
bank_archive = supplements.bank_archive
associated_store = supplements.associated_store
source_binding = supplements.source_binding
witness = supplements.witness
completion_fixture = supplements.completion_fixture
paired_cards = aliases.paired_cards


def test_shared_positions_keep_independent_receipts_and_track_republication(
    contact_analysis_store, monkeypatch
):
    f = contact_analysis_store
    monkeypatch.setattr(positions, "MIN_BYTES", 0)
    first = analysis.query_contact_analysis(f.store, ordinary.CID)
    assert {row["id"] for row in first["items"]} == f.expected
    index = analysis.contact_analysis_cache_path(f.store, ordinary.CID).with_name("archive_senders.sqlite3")
    assert index.exists()
    before = index.read_bytes()
    with monkeypatch.context() as patch:
        patch.setattr(positions, "_populate", grouped._no_scan)
        other = analysis.query_contact_analysis(f.store, ordinary.OTHER_CID)
        assert f.other["id"] in {row["id"] for row in other["items"]}
        assert f.expected.isdisjoint(row["id"] for row in other["items"])
    assert index.read_bytes() == before
    with closing(sqlite3.connect(f.history)) as db, db:
        db.execute("UPDATE messages SET sender_id=? WHERE id=?", (ordinary.TARGET, f.other["id"]))
    after = analysis.query_contact_analysis(f.store, ordinary.CID)
    assert index.read_bytes() != before
    assert {row["id"] for row in after["items"]} == f.expected | {f.other["id"]}


def test_html_position_lookup_retains_nested_authors_and_excludes_namesakes(
    forwarded_activity_store, monkeypatch
):
    monkeypatch.setattr(positions, "MIN_BYTES", 0)
    root = forwarded_activity_store["store"]
    first = analysis.query_contact_analysis(root, forwarded.CID)
    other = analysis.query_contact_analysis(root, forwarded.OTHER_CID)
    assert set(forwarded._by_path(first)) == {(1,), (3, 1), (3, 2)}
    assert set(forwarded._by_path(other)) == {(2,), (3, 1, 1)}
    index = analysis.contact_analysis_cache_path(root, forwarded.CID).with_name("archive_senders.sqlite3")
    assert forwarded.FIRST.encode() not in index.read_bytes()


def test_mac_candidates_include_quoted_author_and_reject_outer_reply(bank_archive, monkeypatch):
    f = bank_archive
    monkeypatch.setattr(positions, "MIN_BYTES", 0)
    contact = supplements._register(f)
    body = "Original from a different sender"
    messages = [supplements.bank._message(80, 1, raw=body), supplements._quote(body)]
    supplements.bank._publish(f, packets=[dict(f.group, messages=messages)])
    result = analysis.query_contact_analysis(f.root, contact, query=body)
    item, = result["items"]
    assert item["observation_count"] == 2
    assert analysis.query_contact_analysis(f.root, contact, query="Reply only")["total_count"] == 0
    index = analysis.contact_analysis_cache_path(f.root, contact).with_name("mac_senders.sqlite3")
    assert body.encode() not in index.read_bytes()


def test_unrelated_proof_changes_keep_page_export_and_read_only_queries_ready(
    contact_analysis_store, monkeypatch
):
    f = contact_analysis_store
    contact = ordinary.CID
    page = analysis.query_contact_analysis(f.store, contact)
    cache = analysis.contact_analysis_cache_path(f.store, contact)
    original = cache.read_bytes()
    fingerprint = page["source_fingerprint"]
    monkeypatch.setattr(events, "cache_only_summaries", lambda *a, **kw: {"wechat:" + "a" * 64: 4})
    assert analysis._sources(f.store)[2] != fingerprint
    monkeypatch.setattr(analysis, "_build_index", grouped._no_scan)
    assert analysis.query_contact_analysis(f.store, contact)["total_count"] == len(f.expected)
    assert analysis.contact_analysis_export_context(f.store, contact)["source_fingerprint"] == fingerprint
    exported = analysis.export_contact_analysis_items(f.store, contact, source_fingerprint=fingerprint)
    assert {item["id"] for item in exported} == f.expected
    assert search_messages(f.store, contact_id=contact)["total_count"] == len(f.expected)
    found, = find_contacts(f.store, query=ordinary.TARGET)["contacts"]
    assert found["conversation_count_status"] == "ready"
    assert cache.read_bytes() == original
    with closing(sqlite3.connect(f.registry)) as db, db:
        db.execute("DELETE FROM sender_bindings WHERE source_id='xlsx-3'")
    assert analysis.contact_analysis_export_context(f.store, contact)["status"] == "indexing"


def test_withdrawn_conversation_proof_separates_previous_groups_without_losing_observations(
    unproven_contact_event_store, monkeypatch
):
    f = unproven_contact_event_store
    initial = analysis.query_contact_analysis(f.store, grouped.CID)
    assert initial["total_count"] == 6
    grouped._publish_proof(f)
    monkeypatch.setattr(analysis, "_candidate_batches", grouped._no_scan)
    joined = analysis.query_contact_analysis(f.store, grouped.CID)
    assert joined["total_count"] == 3 and joined["observation_count"] == 6
    events._cache_path(f.repository, grouped.event_fixtures.SESSION).unlink()
    restored = analysis.query_contact_analysis(f.store, grouped.CID)
    assert restored["total_count"] == restored["observation_count"] == 6
    assert {row["id"] for row in restored["items"]} == {row["id"] for row in initial["items"]}


def test_same_count_proof_republication_invalidates_only_matching_contact(
    unproven_contact_event_store,
):
    f = unproven_contact_event_store
    grouped._publish_proof(f)
    original = analysis.query_contact_analysis(f.store, grouped.CID)
    path = events._cache_path(f.repository, grouped.event_fixtures.SESSION)
    state = path.stat()
    os.utime(path, ns=(state.st_atime_ns, state.st_mtime_ns + 1_000_000_000))
    assert analysis.contact_analysis_export_context(f.store, grouped.CID)["status"] == "indexing"
    current = analysis.query_contact_analysis(f.store, grouped.CID)
    assert current["source_fingerprint"] != original["source_fingerprint"]
    assert current["total_count"] == 3 and current["observation_count"] == 6


def test_unrelated_proof_preserves_confirmed_association_until_user_withdraws_it(
    associated_store, monkeypatch
):
    f = associated_store
    first = analysis.query_contact_analysis(f.store, f.member)
    monkeypatch.setattr(events, "cache_only_summaries", lambda *a, **kw: {"wechat:" + "b" * 64: 2})
    monkeypatch.setattr(analysis, "_build_person_index", grouped._no_scan)
    second = analysis.query_contact_analysis(f.store, f.target)
    assert second["source_fingerprint"] == first["source_fingerprint"]
    assert {row["id"] for row in second["items"]} == set(f.expected)
    supplements.associations._association(f, enabled=False)
    member = analysis.query_contact_analysis(f.store, f.member)
    assert member["contact"]["id"] == f.member
    assert {row["sender_id"] for row in member["items"]} == {supplements.associations.SECOND}


def test_legacy_combined_groups_without_membership_history_do_not_outlive_proof(
    unproven_contact_event_store,
):
    f = unproven_contact_event_store
    grouped._publish_proof(f)
    assert analysis.query_contact_analysis(f.store, grouped.CID)["total_count"] == 3
    cache = analysis.contact_analysis_cache_path(f.store, grouped.CID)
    with closing(sqlite3.connect(cache)) as db, db:
        db.execute("DROP TABLE event_origins")
        db.execute("DELETE FROM info WHERE key IN ('event_sessions','event_scope_digest')")
    events._cache_path(f.repository, grouped.event_fixtures.SESSION).unlink()
    restored = analysis.query_contact_analysis(f.store, grouped.CID)
    assert restored["total_count"] == restored["observation_count"] == 6


def test_sender_positions_reject_a_changed_source_before_publication(
    contact_analysis_store, monkeypatch
):
    f = contact_analysis_store
    monkeypatch.setattr(positions, "MIN_BYTES", 0)
    original = positions._populate

    def change_source(*args):
        original(*args)
        state = f.history.stat()
        os.utime(f.history, ns=(state.st_atime_ns, state.st_mtime_ns + 1_000_000_000))

    monkeypatch.setattr(positions, "_populate", change_source)
    with pytest.raises(ValueError, match="sender source changed"):
        analysis.query_contact_analysis(f.store, ordinary.CID)
    target = analysis.contact_analysis_cache_path(f.store, ordinary.CID)
    assert not target.exists()
    assert not target.with_name("archive_senders.sqlite3").exists()
    assert not list(target.parent.glob(".contact-senders-*"))


def _project_subset(f, ids, *, superseded=False):
    session = f["conversation"]["id"]
    with closing(completions._readonly(f["history"])) as db:
        contexts, messages, status = WechatArchiveRepository(f["root"])._resource_timeline_tables(
            db, _file_identity(f["history"]), conversation_id=session
        )
        assert status == "ready"
        if superseded:
            db.execute("CREATE TEMP TABLE newer AS SELECT * FROM " + messages)
            db.execute("UPDATE newer SET text='New upstream' WHERE id=?", (f["quote"]["id"],))
            messages = "temp.newer"
        options = {"contact_message_ids": ids} if ids is not None else {}
        _, table, status = completions.attach_secondary_message_completions(
            db, f["history"], contexts, messages, conversation_id=session, **options
        )
        return status, dict(db.execute("SELECT id,text FROM " + table))


def test_partial_contact_validation_never_certifies_unrelated_entries(completion_fixture):
    f = completion_fixture
    supplements.completions._publish(f, supplements.completions._stage(f))
    with closing(sqlite3.connect(completions.completion_path(f["root"]))) as db, db:
        db.execute("UPDATE messages SET text='Corrupt projection' WHERE id=?", (f["image"]["id"],))
    quote = f["quote"]["id"]
    status, rows = _project_subset(f, {quote})
    assert status == "ready" and rows[quote] == "Verified reply"
    assert _project_subset(f, {quote}, superseded=True)[1][quote] == "New upstream"
    assert _project_subset(f, {f["image"]["id"]})[0] == "invalid"
    assert _project_subset(f, None)[0] == "invalid"


@pytest.mark.parametrize("missing", ["entries", "messages"])
def test_contact_validation_rejects_an_unpaired_selected_row(completion_fixture, missing):
    f = completion_fixture
    supplements.completions._publish(f, supplements.completions._stage(f))
    quote = f["quote"]["id"]
    with closing(sqlite3.connect(completions.completion_path(f["root"]))) as db, db:
        db.execute(f"DELETE FROM {missing} WHERE id=?", (quote,))
    assert _project_subset(f, {quote})[0] == "invalid"


def test_signed_selection_reopens_rows_and_falls_back_on_tamper(completion_fixture, monkeypatch):
    f = completion_fixture
    root = f["root"]
    username = supplements.completions.sender.PRIMARY
    with closing(sqlite3.connect(contact_registry_path(root))) as registry, registry:
        initialize_contact_registry(registry)
        contact = insert_contact(registry, username)
        bind(registry, contact, source=f["conversation"]["partition_id"], sender=username)
    supplements.completions._publish(f, supplements.completions._stage(f))
    directory, _, _ = _cache_storage(f["history"].parent / "browser_cache")
    first = analysis.query_contact_analysis(root, contact)
    path, = directory.glob("contact-selection-*.validation")
    known = path.read_bytes()
    assert b"Verified reply" not in known
    with monkeypatch.context() as patch:
        patch.setattr(extra, "_contact_timeline", grouped._no_scan)
        warm = analysis.query_contact_analysis(root, contact)
        assert warm["items"] == first["items"]
        assert search_messages(root, contact_id=contact, query="Verified reply")["total_count"] == 1
    path.write_bytes(bytes([known[0] ^ 1]) + known[1:])
    invalid = path.read_bytes()
    assert search_messages(root, contact_id=contact, query="Verified reply")["total_count"] == 1
    assert path.read_bytes() == invalid
    assert analysis.query_contact_analysis(root, contact)["items"] == first["items"]
    assert path.read_bytes() == known
    with closing(sqlite3.connect(completions.completion_path(root))) as db, db:
        db.execute("UPDATE messages SET text='Altered' WHERE id=?", (f["quote"]["id"],))
    with pytest.raises(analysis.ContactAnalysisUnavailable):
        analysis.query_contact_analysis(root, contact)


def test_selection_replays_both_sides_of_a_joined_ipad_card(paired_cards):
    f, _, tablet = paired_cards
    with aliases._timeline_reader(f.history) as db:
        contexts, timeline, _ = WechatArchiveRepository(f.root)._timeline_tables(
            db, _file_identity(f.history), strict=True, conversation_id=f.group_session
        )
        scope = db.execute(f"SELECT * FROM {contexts} WHERE id=?", (f.group_session,)).fetchone()
        identifier = tablet["563"]["id"]
        row = db.execute(f"SELECT * FROM {timeline} WHERE id=?", (identifier,)).fetchone()
        digest = receipts.row_sha256(row)
        assert digest != receipts.row_sha256(tablet["563"])
        recovered, = receipts._coordinates(db, f.history, scope, [("ipad-", identifier, digest)])
        assert receipts.row_sha256(recovered) == digest
        assert receipts._coordinates(db, f.history, scope, [("ipad-", identifier, "0" * 64)]) is None


def test_verified_empty_selection_is_reusable_only_for_its_exact_candidates(
    completion_fixture, monkeypatch
):
    f = completion_fixture
    username = supplements.completions.sender.PRIMARY
    with closing(sqlite3.connect(contact_registry_path(f["root"]))) as registry, registry:
        initialize_contact_registry(registry)
        contact = insert_contact(registry, username)
        bind(registry, contact, source=f["conversation"]["partition_id"], sender=username)
    supplements.completions._publish(f, supplements.completions._stage(f))
    _cache_storage(f["history"].parent / "browser_cache")
    with closing(sqlite3.connect(":memory:", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("ATTACH DATABASE ? AS archive", (f["history"].as_uri() + "?mode=ro&immutable=1",))
        accounts = {r["id"]: r for r in db.execute("SELECT * FROM archive.partitions")}
        extra._candidate_table(db)
        db.execute(
            "INSERT INTO contact_candidates VALUES(?,?,0)",
            (f["image"]["id"], f["conversation"]["id"]),
        )

        def projected():
            return list(extra._saved_rows(db, f["history"], {username: contact}, accounts, publish=True))

        assert projected() == []
        with monkeypatch.context() as patch:
            patch.setattr(extra, "_contact_timeline", grouped._no_scan)
            assert projected() == []
        db.execute("UPDATE contact_candidates SET id=?", (f["quote"]["id"],))
        assert [row["id"] for row in projected()] == [f["quote"]["id"]]


def test_interrupted_supplement_query_reports_timeout(contact_analysis_store, monkeypatch):
    f = contact_analysis_store
    analysis.query_contact_analysis(f.store, ordinary.CID)

    def interrupted(*args, **kwargs):
        error = sqlite3.OperationalError("interrupted")
        error.sqlite_errorcode = sqlite3.SQLITE_INTERRUPT
        raise error

    monkeypatch.setattr(extra, "contact_rows", interrupted)
    with pytest.raises(WechatArchiveQueryError) as result:
        search_messages(f.store, contact_id=ordinary.CID)
    assert result.value.code == "query_timeout"
