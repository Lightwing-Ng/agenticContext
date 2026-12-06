"""Account boundaries, source integrity, and human-chat rendering stay explicit.

Code version: v1.4.0-codex.0
"""

from __future__ import annotations

from contextlib import closing
import gzip
import hashlib
import json
from html import unescape
from pathlib import Path
import re
import sqlite3
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import pytest

from app.core.chat_history_browser import query_chat_history
from app.core.config import CrawlConfig
from app.core.local_media_browser import normalize_browser_filters
from app.core import wechat_history_browser
from app.core.wechat_archive import WechatArchiveRepository, import_wechat_archive, wechat_archive_path
from app.core.wechat_contacts import canonical_contact_id
from app.core.wechat_display_names import display_names_path
from app.web.app import create_app
from app.web.cache_sources import CACHE_SOURCE_BY_KEY
from app.web.config_store import SavedConfigStore
from tests.wechat_browser_markup import get_verified_browser_page


def make_archive(root: Path, *, repeated=1) -> Path:
    root.mkdir()
    sources = []
    files = []
    for owner in ("wxid_account_a", "wxid_account_b", None, None):
        source_id = (
            "ios-" + hashlib.md5(owner.encode()).hexdigest()
            if owner
            else f"xlsx-{len(sources)}"
        )
        folder = root / source_id
        folder.mkdir()
        metadata = {
            "source_id": source_id,
            "source_account_id": owner,
            "source_relative_path": "fixture.xlsx",
        }
        if owner:
            metadata.update(
                account_hash_verified=True,
                account_hash=source_id[4:],
                source_account_alias=owner,
            )
        rows = []
        for ordinal in range(repeated):
            for kind in ("direct", "group"):
                row = {
                    "source_id": source_id,
                    "account_partition": source_id,
                    "extraction_record_id": f"same-id-{kind}-{ordinal}",
                    "text": f"你好 {owner or 'unknown'} {kind} <img src=https://invalid.example/track>",
                    "sender_display_name": "Same display name",
                    "sender_id": "wxid_peer",
                    "sent_at_raw": "2021-08-07 18:59:03",
                    "flags": [],
                    "source_locator": {"row": ordinal + 2},
                }
                if owner:
                    row.update(
                        source_account_id=owner,
                        message_type=1,
                        conversation_id=f"peer-{kind}",
                        conversation_display_name="Same title",
                        conversation_kind=kind,
                        sent_at_utc_iso="2021-08-07T10:59:03+00:00",
                        direction="received",
                        server_id="9223372036854775806",
                    )
                    if ordinal % 2:
                        row.update(direction="sent", sender_id=owner)
                else:
                    row["conversation_label"] = "Group Name is not type evidence"
                rows.append(row)
        payload = b"".join(
            (json.dumps(row, ensure_ascii=False) + "\n").encode() for row in rows
        )
        encoded = gzip.compress(payload, mtime=0)
        relative = f"{source_id}/messages.jsonl.gz"
        (root / relative).write_bytes(encoded)
        (folder / "source.json").write_text(json.dumps(metadata))
        sources.append(
            {
                "source_id": source_id,
                "source_account_id": owner,
                "text_rows": len(rows),
                "messages_file": relative,
            }
        )
        files.append(
            {
                "stored_relative_path": relative,
                "uncompressed_bytes": len(payload),
                "compressed_sha256": hashlib.sha256(encoded).hexdigest(),
                "uncompressed_sha256": hashlib.sha256(payload).hexdigest(),
            }
        )
    (root / "catalog.json").write_text(
        json.dumps(
            {
                "sources": sources,
                "total_source_separated_text_rows": sum(
                    s["text_rows"] for s in sources
                ),
            }
        )
    )
    (root / "compression_manifest.json").write_text(json.dumps({"files": files}))
    return root


@pytest.fixture
def imported(tmp_path):
    archive = make_archive(tmp_path / "archive")
    store = tmp_path / "store"
    report = import_wechat_archive(archive, store)
    return archive, store, report


def test_bound_keyword_lookup_work_is_independent_of_unrelated_conversation_size():
    from app.core.wechat_archive import _account_keyword_matches

    with closing(sqlite3.connect(":memory:")) as connection:
        connection.executescript("""
            CREATE TABLE primary_messages(conversation_id TEXT, search_text TEXT);
            CREATE INDEX primary_scope ON primary_messages(conversation_id);
            CREATE TABLE supplements(conversation_id TEXT, search_text TEXT);
            CREATE INDEX supplement_scope ON supplements(conversation_id);
            CREATE VIEW timeline AS SELECT * FROM primary_messages UNION ALL SELECT * FROM supplements;
            INSERT INTO primary_messages VALUES('selected', 'first'), ('another', 'second');
            INSERT INTO supplements VALUES('selected', 'second');
        """)

        def instructions():
            ticks = 0

            def progress():
                nonlocal ticks
                ticks += 1
                return 0

            connection.set_progress_handler(progress, 1)
            try:
                rows = list(_account_keyword_matches(
                    connection, "timeline", [("selected", ""), ("missing", "")], ("second", "first")
                ))
                assert rows == [("selected",)]
                return ticks
            finally:
                connection.set_progress_handler(None, 0)

        baseline = instructions()
        connection.executemany(
            "INSERT INTO primary_messages VALUES('unrelated', ?)", (("first",) for _ in range(20_000))
        )
        assert instructions() <= baseline + 10


def test_same_ids_and_names_never_merge_accounts_or_unknown_sources(imported):
    _, store, report = imported
    assert report["messages"] == 8
    page = query_chat_history(store, source="wechat")
    assert len(page.messaging["accounts"]) == 4
    assert len(page.sessions) == 6
    assert len({s.stable_id for s in page.sessions}) == 6
    groups = query_chat_history(store, source="wechat", chat_kind="group")
    assert len(groups.sessions) == 2
    assert all(s.messaging["kind"] == "group" for s in groups.sessions)
    unknown = query_chat_history(store, source="wechat", chat_kind="unclassified")
    assert len(unknown.sessions) == 2


def test_account_filter_cannot_open_another_accounts_session(imported):
    _, store, _ = imported
    account_a = "account:wxid_account_a"
    page = query_chat_history(store, source="wechat", account=account_a)
    assert len(page.sessions) == 2
    selected = page.sessions[0]
    blocked = query_chat_history(
        store,
        source="wechat",
        account="account:wxid_account_b",
        session=selected.stable_id,
    )
    assert not blocked.items and blocked.current_session is None
    assert not query_chat_history(
        store, source="wechat", account="unknown-account"
    ).sessions
    assert (
        query_chat_history(
            store, source="wechat", account=account_a, query="你好"
        ).conversation_count
        == 2
    )


def test_primary_conversation_preserves_paging_and_exact_scope_without_overlays(tmp_path, monkeypatch):
    store = tmp_path / "store"
    import_wechat_archive(make_archive(tmp_path / "archive", repeated=3), store)
    account = "account:wxid_account_a"
    owner = account.removeprefix("account:")
    foreign = "account:wxid_account_b"
    history = wechat_archive_path(store)
    with closing(sqlite3.connect(history.as_uri() + "?mode=ro&immutable=1", uri=True)) as connection:
        native_sessions = dict(connection.execute(
            "SELECT account_key,id FROM conversations WHERE kind='direct'"
        ))
        session = native_sessions[account]
        originals = connection.execute(
            "SELECT id,text FROM messages WHERE conversation_id=? ORDER BY time_sort,ordinal,id", (session,),
        ).fetchall()

    display_names_path(store).write_text(json.dumps({
        "schema_version": 1,
        "contacts": {canonical_contact_id(owner, authority="native_account_owner"): "Current account"},
    }), encoding="utf-8")

    def optional_read(*_args, **_kwargs):
        pytest.fail("Primary-only conversation opened an optional source.")

    monkeypatch.setattr(WechatArchiveRepository, "_timeline_tables", optional_read)
    monkeypatch.setattr(wechat_history_browser, "WechatContactRepository", optional_read)
    monkeypatch.setattr(wechat_history_browser, "WechatTextObservations", optional_read)
    query = wechat_history_browser.query_wechat_history
    view = query(
        store, primary_archive_only=True, account=account, chat_kind="direct",
        session=session, page=2, page_size=1, query="你好",
    )
    assert view.session_detail and view.messaging["primary_archive_only"]
    assert view.current_page == 2
    assert view.total_pages == view.total_count == view.current_session.message_count == 3
    assert [(item.stable_id, item.content_text) for item in view.items] == originals[1:2]
    assert not view.items[0].content_html
    assert view.items[0].messaging["account_key"] == account
    assert view.items[0].messaging["account_id"] == owner
    assert view.items[0].messaging["viewer_account_label"] == f"Current account · {owner[-6:]}"
    assert view.items[0].messaging["account_label"] == f"{owner} · {owner[-6:]}"
    assert not (history.parent / "browser_cache").exists()
    assert query(store, primary_archive_only=True, session=session).current_session.messaging["account_key"] == account
    assert query(store, primary_archive_only=True, session=native_sessions[foreign], account=account) is None
    assert query(store, primary_archive_only=True, session=session, chat_kind="group") is None
    assert query(store, primary_archive_only=True, account=account) is None


@pytest.mark.parametrize("primary", [False, True])
@pytest.mark.parametrize(
    ("room_labels", "expected"),
    [
        (("Member A",), {"label": "Member A"}),
        (("Member A", "Member B"), None),
        (("wxid_video_candidate",), None),
        ((), None),
    ],
)
def test_video_sender_hint_reads_exact_events_and_keeps_author_unknown(
    imported, monkeypatch, primary, room_labels, expected
):
    from app.core.wechat_contacts import contact_registry_path, initialize_contact_registry
    from app.core.wechat_history_browser import query_wechat_history
    from tests.test_wechat_contacts import insert_contact, observe

    _, store, _ = imported
    history = wechat_archive_path(store)
    owner = "wxid_account_a"
    room = "13579@chatroom"
    candidate = "wxid_video_candidate"
    server = "9223372036854775806"
    epoch = 1_628_333_943
    with closing(sqlite3.connect(history)) as connection, connection:
        session, source = connection.execute(
            "SELECT id,partition_id FROM conversations WHERE account_key=? AND kind='group'",
            ("account:" + owner,),
        ).fetchone()
        connection.execute("UPDATE conversations SET peer_id=? WHERE id=?", (room, session))
        connection.execute(
            "UPDATE messages SET sender_id=NULL,sender_label='Unknown sender',text='Video',provenance=? "
            "WHERE conversation_id=?",
            (json.dumps({"message_type": 43, "server_id": server, "unix_timestamp": epoch}), session),
        )
    with closing(sqlite3.connect(contact_registry_path(store))) as connection, connection:
        initialize_contact_registry(connection)
        contact = insert_contact(connection, candidate)
        for subject, group, label in (
            (owner, "6789@chatroom", "Other room"),
            ("wxid_account_b", room, "Other account"),
        ):
            observe(connection, contact, "source_sender_label", label, source=source, owner=subject, room=group)
        for label in room_labels:
            observe(connection, contact, "source_sender_label", label, source=source, owner=owner, room=room)
    looked_up = []

    def read(path, account, peer, events):
        looked_up.append((path, account, peer, tuple(events)))
        return {(server, epoch): candidate}

    monkeypatch.setattr("app.core.wechat_video_sender_cache.video_sender_candidates", read)
    page = query_wechat_history(store, session=session, primary_archive_only=primary)
    assert looked_up == [(history, owner, room, ((server, epoch),))]
    assert page.total_count == 1
    item, = page.items
    assert item.messaging.get("probable_video_sender") == expected
    assert item.author_label == "Unknown sender"
    assert not item.messaging["sender_id"]
    assert item.messaging["show_sender_name"]


@pytest.mark.parametrize("message_type", [43, 62])
def test_optional_video_evidence_failure_preserves_unresolved_author(tmp_path, message_type):
    from app.core.wechat_display_names import WechatDisplayNames
    from app.core.wechat_history_browser import _project_probable_video_senders

    owner = "wxid_account_a"
    origin = {
        "kind": "group", "peer_id": "13579@chatroom", "account_id": owner,
        "account_key": "account:" + owner, "identity_status": "Verified archive ID",
        "partition_id": "ios-" + hashlib.md5(owner.encode(), usedforsecurity=False).hexdigest(),
    }
    metadata = {
        **origin, "direction": "received", "sender_id": "", "sender_identifier_namespace": "native_user_name",
        "provenance": {"message_type": message_type, "server_id": "1234", "unix_timestamp": 123},
    }
    item = SimpleNamespace(author_label="Unknown sender", messaging=metadata)
    with (
        patch("app.core.wechat_video_sender_cache.video_sender_candidates",
              return_value={("1234", 123): "wxid_candidate"}) as reader,
        patch("app.core.wechat_contacts.WechatContactRepository.query_observations",
              side_effect=sqlite3.OperationalError("database is locked")) as contacts,
    ):
        _project_probable_video_senders(tmp_path, [item], origin, WechatDisplayNames(tmp_path), {})
    assert "probable_video_sender" not in item.messaging
    assert item.author_label == "Unknown sender"
    assert reader.call_count == contacts.call_count == int(message_type == 43)


def test_source_clocks_stay_naive_and_ids_keep_integer_precision(imported):
    _, store, _ = imported
    sessions = query_chat_history(store, source="wechat").sessions
    for session in sessions:
        message = query_chat_history(
            store, source="wechat", session=session.stable_id
        ).items[0]
        assert message.messaging["timestamp_label"] == "7 Aug 2021 18:59:03"
        if session.messaging["account_id"]:
            assert message.messaging["provenance"]["server_id"] == "9223372036854775806"
        else:
            assert message.messaging["time_basis"] == "Source clock; timezone unknown"
            assert message.last_seen_at == "2021-08-07T18:59:03"


def test_failed_import_preserves_previous_database(imported):
    archive, store, _ = imported
    before = wechat_archive_path(store).read_bytes()
    catalog = json.loads((archive / "catalog.json").read_text())
    first = archive / catalog["sources"][0]["messages_file"]
    first.write_bytes(b"corrupt gzip fixture")
    with pytest.raises(ValueError, match="integrity"):
        import_wechat_archive(archive, store)
    assert wechat_archive_path(store).read_bytes() == before


def test_excluded_sources_are_not_opened_or_reimported(imported):
    archive, store, _ = imported
    old = query_chat_history(store, source="wechat", account="source:xlsx-2").sessions[
        0
    ]
    policy = wechat_archive_path(store).with_name("exclusions.json")
    policy.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "sources": [
                    {"source_id": "xlsx-2", "reason": "User-curated compilation"}
                ],
            }
        )
    )
    (archive / "xlsx-2/messages.jsonl.gz").unlink()
    (archive / "xlsx-2/source.json").unlink()
    report = import_wechat_archive(archive, store)
    assert report["messages"] == 6
    assert report["excluded_sources"] == [
        {
            "source_id": "xlsx-2",
            "declared_text_rows": 2,
            "reason": "User-curated compilation",
        }
    ]
    assert not query_chat_history(
        store, source="wechat", account="source:xlsx-2"
    ).sessions
    assert not query_chat_history(store, source="wechat", session=old.stable_id).items
    assert len(query_chat_history(store, source="wechat").messaging["accounts"]) == 3
    assert all("xlsx-2/" not in path for path in report["read_files"])
    assert query_chat_history(store, source="wechat", account="source:xlsx-3").sessions


def test_invalid_exclusion_policy_preserves_previous_database(imported):
    archive, store, _ = imported
    path = wechat_archive_path(store)
    before = path.read_bytes()
    path.with_name("exclusions.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "sources": [{"source_id": "../outside"}],
            }
        )
    )
    with pytest.raises(ValueError, match="excluded source"):
        import_wechat_archive(archive, store)
    assert path.read_bytes() == before
    assert not list(wechat_archive_path(store).parent.glob(".wechat-import-*"))


def test_reading_missing_catalog_has_no_write_side_effects(tmp_path):
    assert not query_chat_history(tmp_path / "absent", source="wechat").sessions
    assert not (tmp_path / "absent").exists()
    assert (
        normalize_browser_filters(source="wechat", view="media")["source"] == "chatgpt"
    )
    assert (
        normalize_browser_filters(source="wechat", view="prompts")["source"]
        == "chatgpt"
    )
    assert "wechat" not in CACHE_SOURCE_BY_KEY


def test_local_resources_reuses_filters_escapes_messages_and_exports_origin(imported):
    _, store, _ = imported
    with patch(
        "app.web.app.SavedConfigStore.load",
        return_value=SavedConfigStore(CrawlConfig()),
    ):
        application = create_app(
            store,
            computer_use_settings_path=store / "settings/agent.json",
            computer_use_runtime_root=store / "runtime",
            agent_external_operations_enabled=False,
        )
    application.config.update(TESTING=True)
    client = application.test_client()
    account = "account:wxid_account_a"
    with patch.object(
        application.extensions["local_media_catalog"],
        "snapshot",
        side_effect=AssertionError("WeChat must not enumerate media"),
    ):
        response = get_verified_browser_page(
            client,
            "/browser",
            query_string={
                "view": "text",
                "source": "wechat",
                "account": account,
                "chat_kind": "group",
            },
        )
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert "WeChat account" in html and "Conversation type" in html
    assert 'data-wechat-conversation-kind="group"' in html
    links = [unescape(value) for value in re.findall(r'href="([^"]+)"', html)]
    assert any(
        parse_qs(urlsplit(link).query).get("account") == [account] for link in links
    )
    session = query_chat_history(
        store, source="wechat", account=account, chat_kind="group"
    ).sessions[0]
    response = get_verified_browser_page(
        client,
        "/browser",
        query_string={
            "source": "wechat",
            "session": session.stable_id,
            "account": account,
            "chat_kind": "group",
        },
    )
    html = response.get_data(as_text=True)
    assert "wechat-chat--group" in html and "wechat-message--received" in html
    assert "&lt;img src=https://invalid.example/track&gt;" in html
    assert '<img src="https://invalid.example/track"' not in html
    assert "data-prompt-add" not in html
    export = client.get(
        f"/browser/session/{session.stable_id}/export",
        query_string={"source": "wechat", "account": account, "chat_kind": "group"},
    )
    assert export.status_code == 200
    assert "Source account: wxid_account_a" in export.get_data(as_text=True)
    assert "Conversation type: group" in export.get_data(as_text=True)
    assert "Time basis: UTC+08:00" in export.get_data(as_text=True)
    assert "9223372036854775806" in export.get_data(as_text=True)
    assert "Direction: received" in export.get_data(as_text=True)
    assert "Source record:" in export.get_data(as_text=True)


@pytest.mark.parametrize(
    ("kind", "peer", "title", "expected"),
    [
        ("direct", "gh_fixture_news", "Daily fixture", "Official account"),
        ("unclassified", "gh_fixture_news", "Daily fixture", "Official account"),
        ("group", "gh_fixture_news", "Daily fixture", "Group chat"),
        ("direct", "wxid_fixture_peer", "Official account", "Private chat"),
        ("direct", "filehelper", "Official account", "Private chat"),
        ("unclassified", "wxid_fixture_peer", "Group chat", "Unclassified chat"),
        ("unclassified", "", "Official account", "Unclassified chat"),
    ],
)
def test_kind_badges_use_native_peers_without_rewriting_source_identity(
    imported, kind, peer, title, expected
):
    """Presentation labels never promote names into identities or change filters."""
    _, store, _ = imported
    account = "account:wxid_account_a"
    original = next(
        session
        for session in query_chat_history(
            store, source="wechat", account=account
        ).sessions
        if session.messaging["kind"] == "direct"
    )
    database = wechat_archive_path(store)
    with sqlite3.connect(database) as connection:
        connection.execute(
            "UPDATE conversations SET kind=?, peer_id=?, title=? WHERE id=?",
            (kind, peer, title, original.stable_id),
        )
    before = database.read_bytes()
    page = query_chat_history(store, source="wechat", account=account, chat_kind=kind)
    session = next(row for row in page.sessions if row.stable_id == original.stable_id)
    detail = query_chat_history(
        store,
        source="wechat",
        account=account,
        chat_kind=kind,
        session=session.stable_id,
    )
    for context in (session.messaging, detail.current_session.messaging):
        assert context["conversation_kind_label"] == expected
        assert context["kind"] == kind
        assert context["peer_id"] == peer
        assert context["account_key"] == account
        assert context["partition_id"] == original.messaging["partition_id"]
    assert detail.current_session.stable_id == original.stable_id
    assert detail.items[0].messaging["provenance"]["server_id"] == "9223372036854775806"
    with patch(
        "app.web.app.SavedConfigStore.load",
        return_value=SavedConfigStore(CrawlConfig()),
    ):
        application = create_app(
            store,
            computer_use_settings_path=store / "settings/agent.json",
            computer_use_runtime_root=store / "runtime",
            agent_external_operations_enabled=False,
        )
    application.config.update(TESTING=True)
    client = application.test_client()
    query = {"view": "text", "source": "wechat", "account": account, "chat_kind": kind}
    index = get_verified_browser_page(client, "/browser", query_string=query)
    assert index.status_code == 200
    row = re.search(
        rf'<tr data-chat-session-id="{re.escape(original.stable_id)}"[^>]*>.*?</tr>',
        index.get_data(as_text=True),
        re.DOTALL,
    ).group()
    assert f'<span class="wechat-kind-badge">{expected}</span>' in row
    assert f'data-wechat-conversation-kind="{kind}"' in row
    assert f'data-wechat-account="{account}"' in row
    rendered = get_verified_browser_page(
        client, "/browser", query_string={**query, "session": original.stable_id}
    )
    assert rendered.status_code == 200
    html = rendered.get_data(as_text=True)
    assert f'<span class="wechat-kind-badge">{expected}</span>' in html
    assert f'aria-label="{expected} messages"' in html
    assert database.read_bytes() == before
