"""Account lists consume only a verified shard of the current publication.

Code version: v1.7.0-codex.0
"""

from contextlib import closing
import hashlib
import json
import sqlite3
from threading import Event
import time

from bs4 import BeautifulSoup
import pytest

from app.core.storage import wechat_summary_read as summary
from app.core.storage.wechat_summary_worker import WechatSummaryWorker
from app.core.wechat_archive import WechatArchiveRepository, _file_identity, _identifier
from app.core.wechat_contacts import canonical_contact_id, contact_registry_path, initialize_contact_registry
from app.core.wechat_display_names import display_names_path
from app.core.wechat_history_browser import query_wechat_history
from app.core.wechat_live_store import LiveStore, _native_group_session
from app.web.wechat_read_routes import (
    WECHAT_DIRECT_READ_EXTENSION, WECHAT_READ_EXTENSION, WECHAT_SUMMARY_EXTENSION,
)
from app.web.wechat_refresh_routes import WECHAT_REFRESH_EXTENSION
from tests import test_wechat_browser_snapshot as snapshot_tests
from tests import test_wechat_group_names as group_names
from tests import test_wechat_session_csv as session_tests
from tests.test_wechat_context_links import context_link_fixture
from tests.test_wechat_context_links import synthetic_export_clone as synthetic_export_clone
from tests.test_wechat_reconcile import merge, source


event_store = snapshot_tests.event_store
snapshot_store = snapshot_tests.snapshot_store
session_app = session_tests.session_app
_ACCOUNT = "account:wxid_event_owner"


@pytest.mark.parametrize("sort", ("newest", "oldest", "name"))
def test_scope_matches_verified_list_without_opening_the_archive(snapshot_store, monkeypatch, sort):
    repository = snapshot_store.repository
    identity = _file_identity(repository.path)
    pin = summary.snapshot._pin

    def separate_snapshot_identity(repository, history_identity):
        # Model a Windows snapshot's independent change-time token.
        current = pin(repository, history_identity)
        history = current["inputs"][str(repository.path.resolve())]
        history["ctime_ns"] += 1
        return current

    monkeypatch.setattr(summary.snapshot, "_pin", separate_snapshot_identity)
    assert snapshot_tests._load(snapshot_store)[0] is not None
    proof_connection, proof = snapshot_tests.fixtures._run(snapshot_store)
    proof_connection.close()
    assert proof["count_delta"] == 3
    expected = query_wechat_history(
        snapshot_store.store, account=_ACCOUNT, chat_kind="direct", sort=sort, page=1,
    )
    assert summary.publish_account_summaries(repository, identity)

    opened = []
    read = summary._read

    def tracked(directory, filename, key):
        opened.append(filename)
        return read(directory, filename, key)

    monkeypatch.setattr(summary, "_read", tracked)
    monkeypatch.setattr(sqlite3, "connect", lambda *_args, **_kwargs: pytest.fail("Opened SQLite"))
    result = summary.read_account_summary(snapshot_store.store, account=_ACCOUNT, sort=sort, page=1)
    assert result == expected
    assert result.conversation_count == 1
    assert result.messaging["message_count"] == 3
    assert opened == [summary.MANIFEST, summary._account_filename(_ACCOUNT)]


@pytest.mark.parametrize("sort", ("newest", "name"))
def test_all_chats_preserve_account_scope_kinds_and_verified_titles(snapshot_store, monkeypatch, sort):
    repository = snapshot_store.repository
    selected_partition = snapshot_tests.fixtures.NATIVE
    other_account = "account:wxid_other"
    group_id = "wechat:" + "a" * 64
    group_notice = 'You changed the group name to "A renamed group"'
    with closing(sqlite3.connect(repository.path)) as connection, connection:
        connection.execute(
            "INSERT INTO partitions VALUES(?,?,?,?,?,?,?,?)",
            ("other", other_account, "wxid_other", "Other", "Archived", "Other source", "Other.zip", ""),
        )
        connection.executemany(
            "INSERT INTO conversations VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                (group_id, selected_partition, _ACCOUNT, "fixture@chatroom", "Zulu group", "group",
                 1, 6, 6, "", "", group_notice),
                ("wechat:" + "b" * 64, selected_partition, _ACCOUNT, "gh_fixture", "Official title", "direct",
                 2, 4, 4, "", "", "Official preview"),
                ("wechat:" + "c" * 64, selected_partition, _ACCOUNT, None, "Unclassified title", "unclassified",
                 2, 0, 0, "", "", "Unclassified preview"),
                ("wechat:" + "d" * 64, "other", other_account, "other@chatroom", "Foreign group", "group",
                 20, 10, 10, "", "", "Other account preview"),
            ),
        )
        connection.execute(
            "INSERT INTO messages VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "rename-notice", group_id, 0, None, "", "incoming", group_notice, 6,
                "2026-01-02T03:04:05+00:00", "", "UTC+00:00",
                '{"text_extraction_kind":"system_text","message_type":10000}',
                '["system_notice"]', group_notice.lower(),
            ),
        )
    assert snapshot_tests._load(snapshot_store)[0] is not None
    assert summary.publish_account_summaries(repository, _file_identity(repository.path))

    scopes = ("all", "direct", "group", "unclassified")
    expected = {
        kind: query_wechat_history(
            snapshot_store.store, account=_ACCOUNT, chat_kind=kind, sort=sort, page=1,
        )
        for kind in scopes
    }
    monkeypatch.setattr(sqlite3, "connect", lambda *_args, **_kwargs: pytest.fail("Opened SQLite"))
    for kind in scopes:
        page = summary.read_account_summary(
            snapshot_store.store, account=_ACCOUNT, chat_kind=kind, sort=sort, page=1,
        )
        assert page == expected[kind]
        assert {session.messaging["account_key"] for session in page.sessions} == {_ACCOUNT}
    assert {
        (session.conversation_title, session.messaging["conversation_kind_label"])
        for session in expected["all"].sessions
    } == {
        ("A renamed group", "Group chat"),
        ("Official title", "Official account"),
        ("Synthetic conversation", "Private chat"),
        ("Unclassified title", "Unclassified chat"),
    }


def _live_rename(session, timestamp, *, peer=group_names.ROOM, title="Live title"):
    text = f'You changed the group name to "{title}"'
    return {
        "session_id": session, "peer_id": peer,
        "message": {
            "local_id": 11, "local_type": 10000, "server_id": "511",
            "sender_id": "", "sender_label": "System Message", "direction": "unknown",
            "create_time": timestamp, "text": text,
            "content_sha256": hashlib.sha256(text.encode()).hexdigest(),
            "native_text": {"text_extraction_kind": "system_text", "text": text, "flags": ["system_notice"]},
        },
    }


@pytest.mark.parametrize("kind,sort,offset,expected", [
    ("all", "newest", 1, "Live title"),
    ("group", "name", 1, "Live title"),
    ("group", "newest", 0, group_names.ARCHIVED_TITLE),
    ("all", "newest", -1, "Saved title"),
])
def test_live_group_rename_after_publication_matches_chat_detail(tmp_path, monkeypatch, kind, sort, offset, expected):
    primary = source()
    owner = primary["source_account_id"]
    saved = group_names._record(primary, 10, 'You changed the group name to "Saved title"')
    merge(tmp_path, [primary], [
        saved,
        group_names._record(
            primary, 9, "Unrelated message", peer=group_names.OTHER_ROOM, title="Other room", system=False,
        ),
    ])
    with closing(sqlite3.connect(contact_registry_path(tmp_path))) as connection, connection:
        initialize_contact_registry(connection)
    repository = WechatArchiveRepository(tmp_path)
    scope = dict(account="account:" + owner, chat_kind=kind, sort=sort, page=1)
    before = query_wechat_history(tmp_path, **scope)
    assert summary.publish_account_summaries(repository, _file_identity(repository.path))
    assert summary.read_account_summary(tmp_path, **scope) == before
    session = next(row.stable_id for row in before.sessions if row.conversation_title == "Saved title")

    event = _live_rename(session, saved["unix_timestamp"] + offset)
    with closing(LiveStore(tmp_path)) as live:
        wrong_owner = _live_rename(session, saved["unix_timestamp"] + 3, title="Other account")
        wrong_room = _live_rename(session, saved["unix_timestamp"] + 4, peer=group_names.OTHER_ROOM)
        assert live.publish("wxid_account_b", "message/message_0.db", {"frame": 1}, [wrong_owner]) == 1
        ordinary = _live_rename(session, saved["unix_timestamp"] + 5, title="Member quotation")
        ordinary["message"].update(
            local_type=1, server_id="512",
            native_text={"text_extraction_kind": "plain_text", "flags": []},
        )
        with monkeypatch.context() as scoped:
            scoped.setattr(
                WechatArchiveRepository, "_query_uncached",
                lambda *_a, **_kw: pytest.fail("The other owner's event should reuse this account list."),
            )
            assert query_wechat_history(tmp_path, **scope) == before
        assert live.publish(owner, "message/message_0.db", {"frame": 1}, [ordinary]) == 1
        updated = query_wechat_history(tmp_path, **scope)
        changed = next(row for row in updated.sessions if row.stable_id == session)
        assert changed.message_count == 2
        assert changed.conversation_title == "Saved title"
        assert live.publish(owner, "message/message_0.db", {"frame": 2}, [wrong_room]) == 1
        assert summary.read_account_summary(tmp_path, **scope) == updated
        assert live.publish(owner, "message/message_0.db", {"frame": 3}, [event]) == 1
        overview = query_wechat_history(tmp_path, **scope)
        detail = query_wechat_history(tmp_path, account=scope["account"], session=session)
        assert detail.current_session.conversation_title == expected
        page = summary.read_account_summary(tmp_path, **scope)
        assert page is not None
        for result in (page, overview):
            assert [row.conversation_title for row in result.sessions] == [
                detail.current_session.conversation_title, "Other room",
            ]
            assert result.sessions[0].stable_id == session
            assert result.sessions[0].message_count == detail.total_count == 3


def test_account_orders_new_live_rooms_and_existing_arrivals_before_paging(tmp_path, monkeypatch):
    primary = source()
    owner = primary["source_account_id"]
    account = "account:" + owner
    merge(tmp_path, [primary], [
        group_names._record(primary, 3, "Earlier", system=False),
        group_names._record(primary, 5, "Later", peer=group_names.OTHER_ROOM, system=False),
    ])
    with closing(sqlite3.connect(contact_registry_path(tmp_path))) as db, db:
        initialize_contact_registry(db)
    repo = WechatArchiveRepository(tmp_path)
    params = dict(account=account, chat_kind="all", sort="newest", page=1)
    before = query_wechat_history(tmp_path, **params)
    first = before.sessions[-1].stable_id
    assert summary.publish_account_summaries(repo, _file_identity(repo.path))
    peer = "456789@chatroom"
    new = _native_group_session(owner, peer)
    monkeypatch.setattr(summary, "CHAT_HISTORY_PAGE_SIZE", 1)
    with closing(LiveStore(tmp_path)) as live:
        live.publish(owner, "message/message_0.db", {"frame": 1}, [
            _live_rename(first, 1_800_000_000, title="Updated"),
            _live_rename(new, 1_800_000_010, peer=peer, title="New room"),
        ])
        for kind in ("all", "group"):
            for number, expected in enumerate((new, first, before.sessions[0].stable_id), 1):
                params.update(page=number, chat_kind=kind)
                page = summary.read_account_summary(tmp_path, **params)
                assert page.total_pages == 3
                assert page.messaging["message_count"] == 4
                row, = page.sessions
                assert row.stable_id == expected
                detail = query_wechat_history(tmp_path, account=account, session=expected)
                assert row.message_count == detail.total_count
                assert row.conversation_title == detail.current_session.conversation_title
                assert row.last_seen_at == detail.current_session.last_seen_at
                assert query_wechat_history(tmp_path, **params, page_size=1) == page
        with monkeypatch.context() as cached:
            cached.setattr(
                WechatArchiveRepository, "_timeline_tables",
                lambda *_a, **_kw: pytest.fail("An unchanged room should reuse its verified count and clock."),
            )
            params.update(page=1)
            assert summary.read_account_summary(tmp_path, **params).sessions[0].stable_id == new
        results = query_wechat_history(tmp_path, account=account, query="new room", strict_timeline=True)
        assert [item.stable_id for item in results.sessions] == [new]
        assert not query_wechat_history(tmp_path, account=account, chat_kind="direct").sessions


def test_archived_recall_proof_corrects_account_count_without_live_events(snapshot_store):
    from tests import test_wechat_archived_recall_status as notices

    repo = snapshot_store.repository
    with closing(sqlite3.connect(repo.path)) as db:
        target = notices.fixture._proof(db, snapshot_store.ids[0][1])["server_id"]
    notices._save_notice(snapshot_store, target)
    assert snapshot_tests._load(snapshot_store)[0] is not None
    assert summary.publish_account_summaries(repo, _file_identity(repo.path))
    repo.query(account=_ACCOUNT)
    detail = repo.query(session=notices.SESSION, strict_timeline=True)
    assert any(row.get("is_recalled") for row in detail["messages"])
    result = summary.read_account_summary(snapshot_store.store, account=_ACCOUNT, sort="newest", page=1)
    assert result.sessions[0].message_count == detail["count"]
    assert repo.query(account=_ACCOUNT)["message_count"] == detail["count"]


def test_account_uses_detail_recall_count_after_ordinary_arrivals(snapshot_store):
    from tests.test_wechat_live_store import _event

    repo = snapshot_store.repository
    session = snapshot_tests.fixtures.SESSION
    with closing(sqlite3.connect(repo.path)) as db, db:
        db.execute("UPDATE conversations SET partition_id=?", (snapshot_tests.fixtures.NATIVE,))
    assert snapshot_tests._load(snapshot_store)[0] is not None
    assert summary.publish_account_summaries(repo, _file_identity(repo.path))
    with closing(LiveStore(snapshot_store.store)) as live:
        live.publish(snapshot_tests.fixtures.OWNER, "message/message_0.db", {"frame": 1}, [
            _event("Retained original"), _event('"Sender" recalled a message', recall=True),
        ])
        for kind in ("direct", "all"):
            result = summary.read_account_summary(
                snapshot_store.store, account=_ACCOUNT, chat_kind=kind, sort="newest", page=1,
            )
            detail = repo.query(session=session, strict_timeline=True)
            assert any(message["is_recalled"] for message in detail["messages"] if message["text"] == "Retained original")
            row = next(item for item in result.sessions if item.stable_id == session)
            assert row.message_count == detail["count"]


def test_group_summary_folds_verified_html_supplement_before_count_and_pagination(
    tmp_path, monkeypatch, synthetic_export_clone,
):
    fixture = context_link_fixture(tmp_path)
    repository = WechatArchiveRepository(tmp_path)
    with closing(sqlite3.connect(contact_registry_path(tmp_path))) as connection:
        initialize_contact_registry(connection)
        connection.commit()
    account = "account:wxid_owner_a"
    other_group = "wechat:" + _identifier("separate HTML room")
    with closing(sqlite3.connect(repository.path)) as connection, connection:
        connection.row_factory = sqlite3.Row
        base_id = connection.execute(
            "SELECT conversation_id FROM messages WHERE id=?", (fixture["target_id"],),
        ).fetchone()[0]
        supplement = dict(connection.execute(
            "SELECT * FROM messages WHERE id=?", (fixture["source_id"],),
        ).fetchone())
        supplement_id = supplement["conversation_id"]
        supplement.update(
            id=_identifier("supplement-only occurrence"), ordinal=supplement["ordinal"] + 1,
            provenance="{}",
        )
        connection.execute(
            "INSERT INTO messages VALUES(" + ",".join("?" for _ in supplement) + ")",
            tuple(supplement.values()),
        )
        connection.execute("UPDATE conversations SET last_sort=100 WHERE id=?", (base_id,))
        connection.execute(
            "UPDATE conversations SET last_sort=300,message_count=2 WHERE id=?", (supplement_id,),
        )
        connection.execute(
            "INSERT INTO conversations SELECT ?,partition_id,account_key,'different@chatroom',"
            "title,kind,0,200,200,'','','' FROM conversations WHERE id=?", (other_group, base_id),
        )
    identity = _file_identity(repository.path)
    with closing(sqlite3.connect(repository.path.as_uri() + "?mode=ro&immutable=1", uri=True)) as connection:
        assert summary.snapshot.load_conversation_snapshot(repository, connection, identity)
    assert summary.publish_account_summaries(repository, identity)
    monkeypatch.setattr(summary, "CHAT_HISTORY_PAGE_SIZE", 1)
    for sort, first_id in (("newest", base_id), ("oldest", other_group)):
        pages = []
        for page in (1, 2):
            scope = dict(account=account, chat_kind="group", sort=sort, page=page)
            expected = query_wechat_history(tmp_path, **scope, page_size=1)
            actual = summary.read_account_summary(tmp_path, **scope)
            assert actual == expected
            assert actual.total_count == actual.total_pages == 2
            assert actual.messaging["message_count"] == 2
            pages.append(actual.sessions[0])
        assert pages[0].stable_id == first_id
        base = next(session for session in pages if session.stable_id == base_id)
        assert base.message_count == 2
        assert base.messaging["html_supplement"]["id"] == supplement_id
        assert base.messaging["html_supplement"]["additional_count"] == 1


def test_corrupt_shard_or_changed_source_cannot_serve_as_current(snapshot_store):
    repository = snapshot_store.repository
    identity = _file_identity(repository.path)
    assert snapshot_tests._load(snapshot_store)[0] is not None
    assert summary.publish_account_summaries(repository, identity)
    directory = repository.path.with_name("browser_cache")
    path = directory / summary._account_filename(_ACCOUNT)
    path.write_bytes(path.read_bytes() + b"tampered")

    def read():
        return summary.read_account_summary(snapshot_store.store, account=_ACCOUNT, sort="newest", page=1)

    assert read() is None
    assert summary.publish_account_summaries(repository, identity)
    assert read() is not None
    with sqlite3.connect(repository.path) as connection:
        connection.execute("UPDATE conversations SET title='Published replacement'")
    assert read() is None
    assert not summary.publish_account_summaries(repository, _file_identity(repository.path))
    assert snapshot_tests._load(snapshot_store)[0] is not None
    assert summary.publish_account_summaries(repository, _file_identity(repository.path))
    assert read().sessions[0].conversation_title == "Published replacement"


def test_previous_shard_retains_preview_rules_and_hides_message_previews(snapshot_store, monkeypatch):
    repository = snapshot_store.repository
    with sqlite3.connect(repository.path) as connection:
        connection.execute("UPDATE conversations SET latest_text='A saved message preview'")
    identity = _file_identity(repository.path)
    assert snapshot_tests._load(snapshot_store)[0] is not None
    assert summary.publish_account_summaries(repository, identity)
    scope = dict(account=_ACCOUNT, sort="newest", page=1)
    assert summary.read_account_summary(snapshot_store.store, **scope).sessions[0].latest_message
    assert summary.read_account_summary(snapshot_store.store, **scope, previous=True) is None

    monkeypatch.setattr(summary.snapshot, "_code_fingerprint", lambda: "reader-code-v2")
    assert summary.read_account_summary(snapshot_store.store, **scope) is None
    preview = summary.read_account_summary(snapshot_store.store, **scope, previous=True)
    assert preview.messaging["message_count"] == 0
    assert preview.sessions[0].latest_message == ""

    with sqlite3.connect(repository.path) as connection:
        connection.execute("UPDATE conversations SET title='Published replacement'")
    assert summary.read_account_summary(snapshot_store.store, **scope, previous=True) is None


def test_primary_summary_shows_only_selected_primary_rows_without_previews(snapshot_store, monkeypatch):
    repository = snapshot_store.repository
    selected_partition = snapshot_tests.fixtures.NATIVE
    owner = _ACCOUNT.removeprefix("account:")
    foreign_owner = "wxid_synthetic_other"
    foreign_account = f"account:{foreign_owner}"
    foreign_partition = "ios-" + hashlib.md5(foreign_owner.encode(), usedforsecurity=False).hexdigest()
    with closing(sqlite3.connect(repository.path)) as connection, connection:
        connection.execute(
            "INSERT INTO partitions VALUES(?,?,?,?,?,?,?,?)",
            (foreign_partition, foreign_account, foreign_owner, "Other", "Verified archive ID", "iPad archive", "", ""),
        )
        conversations = (
            (selected_partition, _ACCOUNT, "Direct original 1", "direct", 1),
            (selected_partition, _ACCOUNT, "Direct original 2", "direct", 2),
            (selected_partition, _ACCOUNT, "Primary group", "group", 4),
            (foreign_partition, foreign_account, "Other account", "direct", 5),
            (foreign_partition, _ACCOUNT, "Wrong partition", "direct", 6),
        )
        connection.executemany(
            "INSERT INTO conversations VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            [(f"wechat:{order:064x}", partition, account, "wxid_peer", title, kind,
              order, order, order, "", "", "Hidden original preview")
             for partition, account, title, kind, order in conversations],
        )

    viewer_name = "Current account name"
    display_names_path(snapshot_store.store).write_text(json.dumps({
        "schema_version": 1,
        "contacts": {canonical_contact_id(owner, authority="native_account_owner"): viewer_name},
    }), encoding="utf-8")

    def optional_read(*_args, **_kwargs):
        pytest.fail("Primary-only navigation opened an optional source.")

    monkeypatch.setattr(summary, "WechatMacResourceResolver", optional_read)
    monkeypatch.setattr(summary.snapshot, "_read_signing_key", optional_read)
    monkeypatch.setattr(summary, "CHAT_HISTORY_PAGE_SIZE", 1)
    for index, title in enumerate(("Direct original 2", "Direct original 1"), 1):
        page = summary.read_primary_account_summary(
            snapshot_store.store, account=_ACCOUNT, chat_kind="direct", sort="newest", page=index,
        )
        assert page.current_page == index
        assert page.total_pages == page.total_count == 2
        assert page.messaging["primary_archive_only"] is True
        assert page.messaging["message_count"] == 3
        assert {row["key"] for row in page.messaging["accounts"]} == {_ACCOUNT}
        assert {row["key"]: row["viewer_name"] for row in page.messaging["account_options"]} == {
            _ACCOUNT: f"{viewer_name} · {owner[-6:]}", foreign_account: "",
        }
        assert not page.items and len(page.sessions) == 1
        assert page.sessions[0].conversation_title == title
        assert page.sessions[0].latest_message == ""
        assert page.sessions[0].messaging["account_id"] == owner
        assert page.sessions[0].messaging["account_label"] == "Native"
        assert page.sessions[0].messaging["viewer_account_label"] == f"{viewer_name} · {owner[-6:]}"


def test_primary_summary_rejects_unpublished_or_replaced_primary_archive(snapshot_store, monkeypatch):
    history = snapshot_store.repository.path
    sidecar = history.with_name(history.name + "-wal")
    parameters = dict(account=_ACCOUNT, sort="newest", page=1)
    sidecar.touch()
    assert summary.read_primary_account_summary(snapshot_store.store, **parameters) is None
    sidecar.unlink()
    identity = summary._primary_account_summary_pin(snapshot_store.store)
    changing = iter((identity, {**identity, "inode": identity["inode"] + 1}))
    monkeypatch.setattr(summary, "_primary_account_summary_pin", lambda _root: next(changing))
    assert summary.read_primary_account_summary(snapshot_store.store, **parameters) is None


def test_worker_republishes_a_verified_shard_after_archive_changes(snapshot_store, monkeypatch):
    root = snapshot_store.store
    # Give the worker's own connection the real source path, without preparing a
    # snapshot in the test or invoking any browser request.
    worker = WechatSummaryWorker(root, interval_seconds=0.02)
    updated = Event()
    set_state = worker._set_state

    def pause_after_publication(state):
        set_state(state)
        if state == "ready":
            # Keep the next poll outside the fixture's uncommitted SQLite transaction.
            updated.wait()

    monkeypatch.setattr(worker, "_set_state", pause_after_publication)

    def wait_for_title(title):
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            # The manifest is readable before the worker finishes validating its source.
            state = worker.wait_for_publication(timeout=0.03)
            assert state in {"running", "ready"}
            if state != "ready":
                continue
            page = summary.read_account_summary(root, account=_ACCOUNT, sort="newest", page=1)
            if page is not None and page.sessions[0].conversation_title == title:
                return
        pytest.fail("The worker did not publish the expected summary.")

    worker.start()
    try:
        wait_for_title("Synthetic conversation")
        with closing(sqlite3.connect(snapshot_store.repository.path)) as connection, connection:
            connection.execute("UPDATE conversations SET title='Background replacement'")
        updated.set()
        wait_for_title("Background replacement")
    finally:
        updated.set()
        worker.shutdown()


@pytest.mark.parametrize(
    ("chat_kind", "expected_kinds"),
    (("direct", {"direct"}), ("group", {"group"}), ("all", {"direct", "group"})),
)
@pytest.mark.parametrize("available", (True, False))
def test_http_miss_waits_for_worker_and_never_falls_back_to_global_read(
    session_app, monkeypatch, chat_kind, expected_kinds, available,
):
    app, root = session_app
    worker = app.extensions[WECHAT_SUMMARY_EXTENSION]
    repository = WechatArchiveRepository(root)
    with closing(sqlite3.connect(contact_registry_path(root))) as connection:
        initialize_contact_registry(connection)
        connection.commit()
    release = Event()
    scoped = app.extensions[WECHAT_DIRECT_READ_EXTENSION]

    def wait_for_publication():
        return "ready" if release.wait(2) else "running"

    monkeypatch.setattr(type(worker), "active", property(lambda _: True))
    monkeypatch.setattr(worker, "wait_for_publication", wait_for_publication)
    monkeypatch.setattr(
        app.extensions[WECHAT_READ_EXTENSION], "acquire",
        lambda *_args, **_kwargs: pytest.fail("Used the global read service"),
    )
    account = "account:wxid_account_a"
    url = (
        f"/browser?view=text&session_view=1&source=wechat&account={account}"
        f"&chat_kind={chat_kind}&sort=newest&q="
    )
    client = app.test_client()
    try:
        refresh_checks = []
        def account_available(owner):
            refresh_checks.append(owner)
            return available

        monkeypatch.setattr(app.extensions[WECHAT_REFRESH_EXTENSION], "account_available", account_available)
        preview_document = BeautifulSoup(client.get(url).data, "html.parser")
        pending = preview_document.select_one("[data-wechat-read-pending]")
        assert pending["data-state"] == "running"
        assert pending["data-wechat-read-primary-preview"] == "true"
        assert pending["data-wechat-read-account-preview"] == "true"
        primary_preview = pending.select_one("[data-wechat-read-preview]")
        assert primary_preview.select_one("[data-wechat-primary-archive-only]")
        assert "last verified snapshot" not in primary_preview.get_text(" ", strip=True)
        rows = primary_preview.select("tr[data-chat-session-id]")
        assert rows and {row["data-wechat-account"] for row in rows} == {account}
        assert {row["data-wechat-conversation-kind"] for row in rows} == expected_kinds
        assert preview_document.select_one(".wechat-read-skeleton, [data-chat-message-id]") is None
        button = preview_document.select_one("[data-wechat-account-refresh]")
        assert button.has_attr("disabled") is (not available)
        assert (button["title"] == "Refresh WeChat account") is available
        assert refresh_checks == [account.removeprefix("account:")]
        assert client.get(pending["data-status-url"]).json["state"] == "running"
        with closing(sqlite3.connect(repository.path.as_uri() + "?mode=ro&immutable=1", uri=True)) as connection:
            assert summary.snapshot.load_conversation_snapshot(
                repository, connection, _file_identity(repository.path),
            ) is not None
        assert summary.publish_account_summaries(repository, _file_identity(repository.path))
        release.set()
        deadline = time.monotonic() + 3
        while scoped.status(pending["data-task-id"])["state"] == "running":
            assert time.monotonic() < deadline
            time.sleep(0.005)
        assert client.get(pending["data-status-url"]).json["state"] == "succeeded"
        html = BeautifulSoup(client.get(url).data, "html.parser")
        assert html.select_one("[data-wechat-read-pending]") is None
        assert html.select_one("[data-wechat-account-refresh]").has_attr("disabled") is (not available)
        assert refresh_checks == [account.removeprefix("account:")] * 2
        rows = html.select("tr[data-chat-session-id]")
        assert rows and {row["data-wechat-account"] for row in rows} == {account}
        assert {row["data-wechat-conversation-kind"] for row in rows} == expected_kinds
    finally:
        release.set()
        app.extensions["runtime_shutdown"]()


@pytest.mark.parametrize("preview", ("signed", "tampered", "wrong-pin"))
def test_failed_account_view_keeps_only_the_authenticated_preview(session_app, monkeypatch, preview):
    app, root = session_app
    worker = app.extensions[WECHAT_SUMMARY_EXTENSION]
    repository = WechatArchiveRepository(root)
    contacts = contact_registry_path(root)
    with closing(sqlite3.connect(contacts)) as connection, connection:
        initialize_contact_registry(connection)
    identity = _file_identity(repository.path)
    with closing(sqlite3.connect(repository.path.as_uri() + "?mode=ro&immutable=1", uri=True)) as connection:
        assert summary.snapshot.load_conversation_snapshot(repository, connection, identity)
    assert summary.publish_account_summaries(repository, identity)

    account = "account:wxid_account_a"
    if preview == "tampered":
        shard = repository.path.with_name("browser_cache") / summary._account_filename(account)
        shard.write_bytes(shard.read_bytes() + b"tampered")
    elif preview == "wrong-pin":
        with closing(sqlite3.connect(contacts)) as connection, connection:
            connection.execute("CREATE TABLE replaced_registry_fixture (value TEXT)")
    monkeypatch.setattr(summary.snapshot, "_code_fingerprint", lambda: "reader-update")
    if preview != "signed":
        monkeypatch.setattr(summary, "_primary_partitions", lambda _connection: {})

    release = Event()

    def reject_publication():
        assert release.wait(4)
        return "failed"

    monkeypatch.setattr(type(worker), "active", property(lambda _: True))
    monkeypatch.setattr(worker, "wait_for_publication", reject_publication)
    client = app.test_client()
    parameters = {
        "view": "text", "source": "wechat", "session_view": "1", "account": account, "chat_kind": "all",
    }

    def saved_view(state):
        response = client.get("/browser", query_string=parameters)
        assert response.status_code == 200
        html = BeautifulSoup(response.data, "html.parser")
        panel = html.select_one("[data-wechat-read-pending]")
        assert panel["data-state"] == state
        rows = html.select("tr[data-chat-session-id]")
        assert bool(rows) is (preview == "signed")
        assert panel.has_attr("data-wechat-read-account-preview") is (preview == "signed")
        assert html.select_one("[data-chat-message-id], .browser-metric-grid [data-numeric-display-value]") is None
        if rows:
            assert {row["data-wechat-account"] for row in rows} == {account}
            assert "last verified snapshot" in html.select_one("[data-wechat-read-preview]").get_text()
        if state == "failed":
            assert "Saved records could not be checked" in panel.select_one("[data-wechat-read-copy]").get_text()
            assert not panel.select_one("[data-wechat-read-retry]").has_attr("hidden")
        return panel, [row["data-chat-session-id"] for row in rows]

    def wait_until_failed(status_url):
        deadline = time.monotonic() + 3
        while (status := client.get(status_url).json["state"]) == "running":
            assert time.monotonic() < deadline
            time.sleep(0.005)
        assert status == "failed"

    try:
        pending, previous = saved_view("running")
        release.set()
        wait_until_failed(pending["data-status-url"])
        failed, after_reload = saved_view("failed")
        assert after_reload == previous
        retried = client.post(failed["data-retry-url"]).json
        assert retried["task_id"] != failed["data-task-id"]
        wait_until_failed(retried["status_url"])
        _, after_retry = saved_view("failed")
        assert after_retry == previous
    finally:
        release.set()
        app.extensions["runtime_shutdown"]()


@pytest.mark.parametrize("replace_during_wait", (False, True))
def test_scoped_wait_retains_signed_preview_through_an_extended_rebuild(session_app, monkeypatch, replace_during_wait):
    from app.web import local_resource_routes as routes

    app, root = session_app
    repository = WechatArchiveRepository(root)
    with closing(sqlite3.connect(contact_registry_path(root))) as connection, connection:
        initialize_contact_registry(connection)
    identity = _file_identity(repository.path)
    def publish():
        with closing(sqlite3.connect(repository.path)) as connection:
            assert summary.snapshot.load_conversation_snapshot(repository, connection, identity)
        assert summary.publish_account_summaries(repository, identity)
    publish()
    version = ["reader-update"]
    monkeypatch.setattr(summary.snapshot, "_code_fingerprint", lambda: version[0])
    worker = app.extensions[WECHAT_SUMMARY_EXTENSION]
    monkeypatch.setattr(type(worker), "active", property(lambda _: True))
    monkeypatch.setattr(routes, "_ACCOUNT_SUMMARY_WAIT_SECONDS", 0)
    deadline_passed, release = Event(), Event()
    def worker_state():
        if deadline_passed.is_set():
            release.wait(3)
        deadline_passed.set()
        return "ready" if release.is_set() else "running"
    monkeypatch.setattr(worker, "wait_for_publication", worker_state)
    client = app.test_client()
    params = {"view": "text", "source": "wechat", "session_view": 1, "account": "account:wxid_account_a"}
    try:
        html = BeautifulSoup(client.get("/browser", query_string=params).data, "html.parser")
        panel = html.select_one("[data-wechat-read-account-preview]")
        assert panel is not None and not panel.has_attr("data-wechat-read-primary-preview")
        assert deadline_passed.wait(3)
        assert client.get(panel["data-status-url"]).json["state"] == "running"
        if replace_during_wait:
            version[0] = "new-publication"
        publish()
        release.set()
        deadline = time.monotonic() + 3
        while client.get(panel["data-status-url"]).json["state"] == "running":
            assert time.monotonic() < deadline
            time.sleep(.01)
        if replace_during_wait:
            stale = client.get(panel["data-status-url"]).json
            assert (stale["state"], stale["reason"]) == ("failed", "source_generation_changed")
            replacement = client.post(stale["retry_url"]).json
            assert replacement["task_id"] != stale["task_id"]
            while client.get(replacement["status_url"]).json["state"] == "running":
                assert time.monotonic() < deadline
                time.sleep(.01)
            assert client.get(replacement["status_url"]).json["state"] == "succeeded"
        ready = BeautifulSoup(client.get("/browser", query_string=params).data, "html.parser")
        assert not ready.select("[data-wechat-primary-archive-only], [data-wechat-read-pending]")
        assert ready.select("[data-chat-session-id]")
    finally:
        release.set()
        app.extensions["runtime_shutdown"]()
