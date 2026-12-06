"""Cold pages remain responsive while exact verified results are built once.

Code version: v1.6.0-codex.0
"""

from dataclasses import replace
from threading import Event, current_thread
from types import SimpleNamespace
import time

import pytest
from bs4 import BeautifulSoup

from app.core.chat_history_browser import ChatHistoryPage
from app.core.wechat_browser_read import WechatBrowserReadService
from tests import test_wechat_conversation_events
from tests import test_wechat_group_roster_routes
from tests import test_wechat_session_csv


session_app = test_wechat_session_csv.session_app
event_store = test_wechat_conversation_events.event_store
roster_app = test_wechat_group_roster_routes.roster_app


def _page(status="ready", **metadata):
    return ChatHistoryPage(
        items=(), total_count=7, conversation_count=2, current_page=1, total_pages=1,
        messaging={"resource_index_status": status, **metadata},
    )


def _done(service, token):
    deadline = time.monotonic() + 3
    while service.status(token)["state"] == "running":
        assert time.monotonic() < deadline
        time.sleep(0.002)
    return service.status(token)


def test_account_keyword_search_uses_one_strict_load_without_global_preflight(tmp_path, monkeypatch):
    calls = []

    def load(_root, **kwargs):
        calls.append(kwargs)
        return _page()

    service = WechatBrowserReadService(tmp_path, query_history=load, pin=lambda: "fixed")
    monkeypatch.setattr(
        service, "_validate_list",
        lambda *_: pytest.fail("The archive search already validates its own timeline."),
    )
    try:
        params = {"account": "account:wxid_fixture", "chat_kind": "group", "query": "fixture"}
        _, job = service.acquire(params, wait=False)
        assert _done(service, job["task_id"])["state"] == "succeeded"
        assert calls == [{**params, "source": "wechat", "strict_wechat_timeline": True}]
    finally:
        service.shutdown()


def test_blocked_singleflight_and_status_never_reenter_loader_or_pin(tmp_path):
    entered, release = Event(), Event()
    calls = []
    expected = _page(authority=object())

    def load(parameters):
        calls.append(parameters)
        entered.set()
        assert release.wait(3)
        return expected

    service = WechatBrowserReadService(tmp_path, loader=load, pin=lambda: "unchanged", validator=lambda _value: None)
    try:
        started = time.monotonic()
        page, first = service.acquire({"session": "selected"})
        assert page is None and time.monotonic() - started < 0.3
        assert entered.wait(1)
        assert service.acquire({"session": "selected"}, wait=False)[1] == first
        service._pin_override = lambda: (_ for _ in ()).throw(AssertionError("status attempted filesystem access"))
        started = time.monotonic()
        assert service.status(first["task_id"])["state"] == "running"
        assert time.monotonic() - started < 0.1
        service._pin_override = lambda: "unchanged"
        release.set()
        assert _done(service, first["task_id"])["state"] == "succeeded"
        result, _job = service.acquire({"session": "selected"})
        assert result is expected
        assert result.messaging["authority"] is expected.messaging["authority"]
        assert len(calls) == 1
    finally:
        release.set()
        service.shutdown()


def test_query_keys_separate_sessions_search_and_accounts(tmp_path):
    release = Event()
    calls = []
    service = WechatBrowserReadService(
        tmp_path, loader=lambda parameters: release.wait(3) and calls.append(parameters) or _page(),
        pin=lambda: "fixed", validator=lambda _value: None,
    )
    try:
        jobs = [service.acquire(parameters, wait=False)[1]["task_id"] for parameters in (
            {"session": "a"}, {"session": "b"}, {"query": "exact literal"}, {"account": "other"},
        )]
        assert len(set(jobs)) == 4
        release.set()
        for token in jobs:
            assert _done(service, token)["state"] == "succeeded"
        assert len(calls) == 4
    finally:
        release.set()
        service.shutdown()


@pytest.mark.parametrize("when", ("during", "after", "after_open"))
def test_input_drift_never_delivers_old_result(tmp_path, when):
    release = Event()
    pin = ["first"]
    pages = []

    def load(_parameters):
        assert release.wait(3)
        pages.append(_page(marker=len(pages)))
        return pages[-1]

    service = WechatBrowserReadService(tmp_path, loader=load, pin=lambda: pin[0], validator=lambda _value: None)
    try:
        _, job = service.acquire({"session": "selected"}, wait=False)
        if when == "during":
            pin[0] = "second"
        release.set()
        finished = _done(service, job["task_id"])
        if when != "during":
            assert finished["state"] == "succeeded"
            if when == "after_open":
                assert service.acquire({"session": "selected"}, wait=False)[0] is pages[0]
            pin[0] = "second"
        else:
            assert finished["state"] == "failed"
        first_result = pages[0] if pages else None
        page, fresh = service.acquire({"session": "selected"}, wait=False)
        assert page is None and fresh["task_id"] != job["task_id"]
        assert _done(service, fresh["task_id"])["state"] == "succeeded"
        result, _ = service.acquire({"session": "selected"})
        assert result is not first_result
    finally:
        release.set()
        service.shutdown()


def test_opened_detail_survives_ready_deadline_but_is_revalidated_after_proof_drift(tmp_path, monkeypatch):
    from app.core import wechat_browser_read as reads

    parameters = {"session": "selected", "page": 1233}
    authority = object()
    first = _page(authority=authority)
    updated = _page(authority=object())
    proofs = []
    loaded = []

    def load(_parameters):
        loaded.append(tuple(proofs))
        return updated if proofs else first

    service = WechatBrowserReadService(tmp_path, loader=load, pin=lambda: "fixed", validator=lambda _: None)
    monkeypatch.setattr(service, "_proofs", lambda: tuple(proofs))
    try:
        _, job = service.acquire(parameters, wait=False)
        assert _done(service, job["task_id"])["state"] == "succeeded"
        page, _ = service.acquire(parameters, wait=False)
        assert page.messaging["authority"] is authority
        with monkeypatch.context() as expired:
            expired.setattr(reads, "RESULT_SECONDS", 0)
            assert service.status(job["task_id"])["state"] == "succeeded"
            assert service.acquire(parameters, wait=False)[0].messaging["authority"] is authority
        assert loaded == [()]

        proofs.append("published count proof")
        page, refreshed = service.acquire(parameters, wait=False)
        assert page is None or page.messaging["authority"] is updated.messaging["authority"]
        assert refreshed["task_id"] != job["task_id"]
        assert service.status(job["task_id"])["state"] == "failed"
        assert _done(service, refreshed["task_id"])["state"] == "succeeded"
        assert service.acquire(parameters, wait=False)[0].messaging["authority"] is updated.messaging["authority"]
        assert loaded == [(), ("published count proof",)]
    finally:
        service.shutdown()


@pytest.mark.parametrize("status", ("invalid", "stale", "unavailable"))
def test_unverified_fallback_is_not_ready(tmp_path, status):
    service = WechatBrowserReadService(tmp_path, loader=lambda _: _page(status), pin=lambda: "fixed", validator=lambda _: None)
    try:
        _, job = service.acquire({}, wait=False)
        assert _done(service, job["task_id"])["state"] == "failed"
        assert service.acquire({})[0] is None
    finally:
        service.shutdown()


def test_optional_unavailable_overlay_preserves_verified_source_page(tmp_path):
    expected = _page(event_projection={"status": "unavailable", "count_delta": 0})
    validated = []
    service = WechatBrowserReadService(tmp_path, loader=lambda _: expected,
        pin=lambda: "fixed", validator=lambda _: validated.append(True))
    try:
        _, job = service.acquire({}, wait=False)
        assert _done(service, job["task_id"])["state"] == "succeeded"
        page, _ = service.acquire({})
        assert validated == [True] and page is expected
        assert page.messaging["event_projection"]["status"] == "unavailable"
    finally:
        service.shutdown()


def test_strict_validator_failure_does_not_call_query_and_retry_is_explicit(tmp_path):
    calls = []

    def invalid(_):
        raise ValueError("private details must not escape")

    service = WechatBrowserReadService(tmp_path, loader=lambda _: calls.append(1) or _page(), pin=lambda: "fixed", validator=invalid)
    try:
        _, first = service.acquire({}, wait=False)
        failed = _done(service, first["task_id"])
        assert failed["state"] == "failed" and "private details" not in failed["message"]
        assert not calls
        service.validator = lambda _: None
        retried = service.retry(first["task_id"])
        assert retried["task_id"] != first["task_id"]
        assert _done(service, retried["task_id"])["state"] == "succeeded"
        assert len(calls) == 1
    finally:
        service.shutdown()


def test_an_unverified_replacement_pin_does_not_authorize_an_automatic_retry(tmp_path):
    pin, entered, release = ["old"], Event(), Event()
    def load(_):
        entered.set()
        assert release.wait(2)
        return _page()
    service = WechatBrowserReadService(tmp_path, loader=load, pin=lambda: pin[0],
                                       validator=lambda _: None, source_change_verified=lambda _: False)
    try:
        _, receipt = service.acquire({"account": "verified"}, wait=False)
        assert entered.wait(2)
        pin[0] = "unverified-new-input"
        release.set()
        failed = _done(service, receipt["task_id"])
        assert failed["state"] == "failed" and "reason" not in failed
    finally:
        release.set()
        service.shutdown()


def test_shutdown_stops_queued_work_without_waiting_for_blocked_validation(tmp_path):
    entered, release = Event(), Event()
    calls = []

    def validate(parameters):
        calls.append(parameters)
        entered.set()
        assert release.wait(3)

    service = WechatBrowserReadService(tmp_path, loader=lambda _: _page(), pin=lambda: "fixed", validator=validate)
    _, first = service.acquire({"session": "a"}, wait=False)
    assert entered.wait(1)
    _, second = service.acquire({"session": "b"}, wait=False)
    started = time.monotonic()
    service.shutdown(timeout=0.01)
    assert time.monotonic() - started < 0.2
    assert service.status(second["task_id"])["state"] == "failed"
    with pytest.raises(RuntimeError, match="shutting down"):
        service.acquire({})
    release.set()
    assert _done(service, first["task_id"])["state"] == "failed"
    assert calls == [{"session": "a"}]


@pytest.mark.parametrize("detail", (False, True))
def test_real_route_returns_pending_shell_and_safe_poll_while_loader_blocked(session_app, monkeypatch, detail):
    from app.core import wechat_browser_read as reads
    from app.core.wechat_archive import WechatArchiveRepository
    from app.web import local_resource_routes as routes
    from tests.test_wechat_resource_timeline import _session

    app, source_root = session_app
    entered, release = Event(), Event()
    request_thread = current_thread()
    loader_threads = []
    readiness_waits = []
    original = routes.query_chat_history

    class BoundedReadyEvent(Event):
        def wait(self, timeout=None):
            assert timeout is not None and 0 <= timeout <= reads.READY_GRACE_SECONDS < 1
            readiness_waits.append(timeout)
            return super().wait(timeout)

    def blocked(*args, **kwargs):
        assert current_thread() is not request_thread
        loader_threads.append(current_thread())
        entered.set()
        assert release.wait(4)
        return original(*args, **kwargs)

    monkeypatch.setattr(reads, "Event", BoundedReadyEvent)
    monkeypatch.setattr(routes, "query_chat_history", blocked)
    service = app.extensions["wechat_browser_read"]
    detail_attaches = []
    timeline = WechatArchiveRepository._timeline_tables

    def observe_timeline(repository, *args, **options):
        assert current_thread() is not request_thread
        detail_attaches.append((options.get("conversation_id"), options.get("strict")))
        return timeline(repository, *args, **options)

    try:
        address = "/browser?view=text&source=wechat&session_view=1"
        if detail:
            session = _session(source_root, kind="group")["id"]
            address += "&session=" + session
        monkeypatch.setattr(WechatArchiveRepository, "_timeline_tables", observe_timeline)
        response = app.test_client().get(address)
        assert response.status_code == 200
        assert len(readiness_waits) <= 1
        assert entered.wait(1)
        lane = "conversation" if detail else "list"
        assert loader_threads == [service._threads[lane]]
        assert b"data-wechat-read-pending" in response.data
        assert b"No WeChat conversations" not in response.data
        assert b"No cached text found" not in response.data
        assert b"Cached text totals" not in response.data
        assert b"data-wechat-conversation-refresh" not in response.data
        if detail:
            assert b'data-browser-search-global-scope="false"' in response.data
            assert b'data-browser-search-scope="session"' in response.data
        job = next(iter(service._tasks.values()))
        status = app.test_client().get("/api/browser/wechat/read/" + job["task_id"])
        assert status.status_code == 200 and status.json["state"] == "running"
        assert set(status.json) == {"task_id", "generation", "state", "message", "status_url", "retry_url"}
        assert status.cache_control.no_store
        release.set()
        assert _done(service, job["task_id"])["state"] == "succeeded"
        ready = app.test_client().get(address)
        assert ready.status_code == 200 and b"data-wechat-read-pending" not in ready.data
        assert b"WeChat conversations" in ready.data if not detail else b"data-chat-message-id" in ready.data
        if detail:
            assert detail_attaches == [(session, True)]
    finally:
        release.set()
        app.extensions["runtime_shutdown"]()


def test_selected_native_resource_failure_retains_refresh_guidance(session_app):
    from tests.test_wechat_resource_timeline import _session

    app, root = session_app
    session = _session(root, kind="group")["id"]
    index = root / "messaging" / "wechat" / "resource_references.sqlite3"
    index.write_bytes(b"Synthetic invalid native resource index")
    service = app.extensions["wechat_browser_read"]
    address = "/browser?view=text&source=wechat&session=" + session
    client = app.test_client()
    try:
        assert client.get(address).status_code == 200
        token = next(iter(service._tasks))
        failed = _done(service, token)
        assert failed["state"] == "failed"
        assert failed["message"] == "Media and file references need refreshing after the archive changed."
        document = client.get(address)
        assert b'Media and file references need refreshing' in document.data
        assert b'data-chat-message-id' not in document.data
    finally:
        app.extensions["runtime_shutdown"]()


def test_stale_media_projection_opens_only_the_selected_primary_transcript(session_app):
    from urllib.parse import parse_qs, urlsplit

    from app.core.wechat_archive import wechat_archive_path
    from tests.test_wechat_resource_timeline import _session

    app, root = session_app
    session = _session(root, kind="group")
    history = wechat_archive_path(root)
    before = history.read_bytes()
    index = history.with_name("media_events.sqlite3")
    index.write_bytes(b"Stale supplemental media fixture")
    index.with_name(index.name + "-wal").touch()
    service = app.extensions["wechat_browser_read"]
    params = {
        "view": "text", "source": "wechat", "account": session["account_key"],
        "session": session["id"], "chat_kind": "all",
    }
    client = app.test_client()
    try:
        assert client.get("/browser", query_string=params).status_code == 200
        assert _done(service, next(iter(service._tasks)))["state"] == "succeeded"
        ready = client.get("/browser", query_string=params)
        assert ready.status_code == 200
        html = BeautifulSoup(ready.data, "html.parser")
        assert html.select_one("[data-wechat-primary-archive-only]")
        assert html.select("[data-chat-message-id]")
        assert html.select_one("[data-wechat-read-pending], [data-exchange-export-trigger]") is None
        refresh = html.select_one("button[data-wechat-refresh-unavailable]")
        assert refresh.has_attr("disabled")
        assert refresh["aria-describedby"] == "wechat_primary_archive_notice"
        assert html.select_one("[data-wechat-conversation-refresh]") is None

        latest = html.select_one("[data-wechat-last-archive-page]")["href"]
        query = parse_qs(urlsplit(latest).query)
        assert query["session"] == [session["id"]]
        assert query["account"] == [session["account_key"]]
        assert int(query["page"][0]) > 1
        assert client.get(latest).status_code == 200
        assert _done(service, next(reversed(service._tasks)))["state"] == "succeeded"
        tail = BeautifulSoup(client.get(latest).data, "html.parser")
        assert tail.select("[data-chat-message-id]")
        assert tail.select_one("[data-wechat-last-archive-page]") is None

        assert client.get("/browser", query_string={**params, "account": "account:wxid_account_b"}).status_code == 200
        other = next(reversed(service._tasks))
        assert _done(service, other)["state"] == "failed"
        assert history.read_bytes() == before
    finally:
        app.extensions["runtime_shutdown"]()


def test_reused_detail_isolates_roster_feedback_and_rechecks_presentation_inputs(roster_app, monkeypatch):
    from app.web import local_resource_routes as routes

    app, source_root = roster_app.app, roster_app.store
    original = routes.query_chat_history
    calls = []

    def load(*args, **kwargs):
        calls.append(kwargs)
        return original(*args, **kwargs)

    monkeypatch.setattr(routes, "query_chat_history", load)
    monkeypatch.setattr(app.extensions["wechat_mac_refresh"], "available", lambda *_: False)
    service = app.extensions["wechat_browser_read"]
    base = "/browser?view=text&source=wechat&session=" + roster_app.group
    client = roster_app.client
    try:
        assert client.get(base).status_code == 200
        first = next(iter(service._tasks))
        assert _done(service, first)["state"] == "succeeded"
        roster_app.state["available"] = False
        with_feedback = client.get(base + "&roster_result=busy")
        assert b"Another member snapshot is being saved." in with_feedback.data
        assert b"A verified local contact database is required" in with_feedback.data

        roster_app.state["available"] = True
        local = client.get(base)
        assert b"data-chat-message-id" in local.data
        assert b"Another member snapshot is being saved." not in local.data
        assert b"A verified local contact database is required" not in local.data
        assert len(calls) == 1

        (source_root / "messaging/wechat/display_names.json").write_text("{}", encoding="utf-8")
        assert client.get(base).status_code == 200
        refreshed = next(token for token in service._tasks if token != first)
        assert _done(service, refreshed)["state"] == "succeeded"
        assert b"data-chat-message-id" in client.get(base).data
        assert len(calls) == 2
    finally:
        app.extensions["runtime_shutdown"]()


def test_pending_account_shows_previous_conversations_until_current_page_is_ready(
    session_app, monkeypatch,
):
    from app.core import wechat_browser_snapshot

    app, _ = session_app
    service = app.extensions["wechat_browser_read"]
    entered, release = Event(), Event()
    current_loader = service.loader

    def blocked_loader(parameters):
        entered.set()
        assert release.wait(4)
        return current_loader(parameters)

    def install_previous_summary(_repository, connection, _identity):
        connection.execute("CREATE TEMP TABLE prior_conversations AS SELECT * FROM main.conversations")
        connection.execute("UPDATE prior_conversations SET message_count=1234")
        return "prior_conversations", "absent", None

    monkeypatch.setattr(service, "loader", blocked_loader)
    monkeypatch.setattr(service, "validator", lambda _: None)
    monkeypatch.setattr(
        wechat_browser_snapshot,
        "load_previous_conversation_snapshot",
        install_previous_summary,
    )
    account = "account:wxid_account_a"
    parameters = {
        "view": "text", "source": "wechat", "session_view": "1", "account": account,
    }
    client = app.test_client()
    try:
        response = client.get("/browser", query_string=parameters)
        assert response.status_code == 200
        assert entered.wait(1)
        pending = BeautifulSoup(response.data, "html.parser")
        shell = pending.select_one("[data-wechat-read-pending]")
        assert shell["data-state"] == "running"
        assert client.get(shell["data-status-url"]).json["state"] == "running"
        assert "last verified conversations" in shell.select_one("[data-wechat-read-copy]").get_text()
        preview = pending.select_one("[data-wechat-read-preview]")
        rows = preview.select("tr[data-chat-session-id]")
        assert len(rows) == 2
        assert {row["data-wechat-account"] for row in rows} == {account}
        assert "last verified snapshot" in preview.get_text(" ", strip=True)
        assert all(row.select_one("td:last-child").get_text(strip=True) == "1,234" for row in rows)
        assert not pending.select("[data-chat-message-id]")

        release.set()
        assert _done(service, shell["data-task-id"])["state"] == "succeeded"
        response = client.get("/browser", query_string=parameters)
        assert response.status_code == 200
        ready = BeautifulSoup(response.data, "html.parser")
        assert not ready.select("[data-wechat-read-pending], [data-wechat-read-preview]")
        current_rows = ready.select("tr[data-chat-session-id]")
        assert [row["data-chat-session-id"] for row in current_rows] == [
            row["data-chat-session-id"] for row in rows
        ]
        assert all(row.select_one("td:last-child").get_text(strip=True) == "215" for row in current_rows)
    finally:
        release.set()
        app.extensions["runtime_shutdown"]()


def test_absent_optional_identity_sidecar_keeps_verified_raw_session(session_app):
    from tests.test_wechat_resource_timeline import _session

    app, root = session_app
    session = _session(root, kind="group")
    assert not (root / "messaging/wechat/contacts.sqlite3").exists()
    service = app.extensions["wechat_browser_read"]
    parameters = {"session": session["id"]}
    try:
        _page_value, job = service.acquire(parameters, wait=False)
        assert _done(service, job["task_id"])["state"] == "succeeded"
        result, _ = service.acquire(parameters)
        assert result.items
        assert result.messaging["resource_index_status"] in {"ready", "absent"}
        assert result.messaging["event_projection"]["status"] == "unavailable"
        assert not (root / "messaging/wechat/contacts.sqlite3").exists()
    finally:
        app.extensions["runtime_shutdown"]()


@pytest.mark.parametrize("broken_link", (False, True))
def test_present_corrupt_identity_sidecar_cannot_become_ready(session_app, broken_link):
    app, root = session_app
    contacts = root / "messaging/wechat/contacts.sqlite3"
    if broken_link:
        contacts.symlink_to(contacts.with_name("missing-synthetic-registry"))
    else:
        contacts.write_bytes(b"invalid synthetic identity database")
    service = app.extensions["wechat_browser_read"]
    try:
        if broken_link:
            with pytest.raises(ValueError, match="symbolic link"):
                service.acquire({}, wait=False)
        else:
            _, job = service.acquire({}, wait=False)
            assert _done(service, job["task_id"])["state"] == "failed"
            assert service.acquire({})[0] is None
    finally:
        app.extensions["runtime_shutdown"]()


def test_disappeared_required_archive_is_not_reported_as_empty(session_app):
    app, root = session_app
    history = root / "messaging/wechat/history.sqlite3"
    history.rename(history.with_suffix(".synthetic-unavailable"))
    try:
        response = app.test_client().get("/browser?view=text&source=wechat&session_view=1")
        assert response.status_code == 200
        assert b"data-wechat-read-pending" in response.data
        assert b'data-state="failed"' in response.data
        assert b"No cached text found" not in response.data
        assert b"No WeChat conversations" not in response.data
    finally:
        app.extensions["runtime_shutdown"]()


def test_generated_cache_files_do_not_invalidate_source_pin_but_preferences_do(session_app):
    app, root = session_app
    service = app.extensions["wechat_browser_read"]
    base = root / "messaging/wechat"
    try:
        before = service._pin()
        for name in ("browser_cache", "conversation_events"):
            directory = base / name
            directory.mkdir(exist_ok=True)
            (directory / "synthetic.json").write_text("{}")
        assert service._pin() == before
        (base / "display_names.json").write_text("{}")
        assert service._pin() != before
    finally:
        app.extensions["runtime_shutdown"]()


@pytest.mark.parametrize("has_contacts", [False, True])
def test_relocation_signing_key_changes_the_saved_read_pin(session_app, has_contacts):
    from contextlib import closing
    import sqlite3

    from app.core.owner_only_files import ensure_owner_only
    from app.core.wechat_archive_relocation import FILENAME
    from app.core.wechat_browser_snapshot import _cache_storage
    from app.core.wechat_contacts import initialize_contact_registry

    app, root = session_app
    service = app.extensions["wechat_browser_read"]
    base = root / "messaging/wechat"
    try:
        if has_contacts:
            with closing(sqlite3.connect(base / "contacts.sqlite3")) as connection, connection:
                initialize_contact_registry(connection)
        directory, _key, _identity = _cache_storage(base / "browser_cache")
        replacement_key = directory / "replacement.key"
        replacement_key.write_bytes(b"a" * 32)
        ensure_owner_only(replacement_key)
        before = service._pin()
        replacement_key.replace(directory / "signing.key")
        assert service._pin() == before

        proof = base / FILENAME
        proof.write_bytes(b"synthetic receipt")
        ensure_owner_only(proof)
        with_proof = service._pin()
        replacement_key.write_bytes(b"b" * 32)
        ensure_owner_only(replacement_key)
        replacement_key.replace(directory / "signing.key")
        assert service._pin() != with_proof
    finally:
        app.extensions["runtime_shutdown"]()


def test_snapshot_fingerprint_ignores_only_reviewed_writer_helpers(tmp_path, monkeypatch):
    from app.core import wechat_browser_snapshot as snapshot

    reader = tmp_path / "wechat_archive.py"
    reader.write_text("reader version one")
    monkeypatch.setattr(snapshot, "__file__", str(tmp_path / "wechat_browser_snapshot.py"))
    monkeypatch.setattr(snapshot, "_CODE_DIGEST", None)
    first = snapshot._code_fingerprint()
    for name in ("wechat_global_refresh.py", "wechat_macos_bank_merge.py", "wechat_macos_baseline_copy.py"):
        (tmp_path / name).write_text("maintenance version one")
        assert snapshot._code_fingerprint() == first
        (tmp_path / name).write_text("maintenance version two")
        assert snapshot._code_fingerprint() == first
    (tmp_path / "wechat_archive 2.py").write_text("Unimportable numbered copy")
    assert snapshot._code_fingerprint() == first
    reader.write_text("reader version two")
    assert snapshot._code_fingerprint() != first


def test_signed_summary_reuse_does_not_promote_authority_to_message_views(event_store, monkeypatch):
    from app.core import wechat_browser_snapshot as snapshots
    from app.core.wechat_archive import WechatArchiveRepository

    calls = []
    original = WechatArchiveRepository._timeline_tables

    def strict_timeline(repository, *args, **options):
        calls.append(options)
        assert options.get("strict") is True
        return original(repository, *args, **options)

    monkeypatch.setattr(WechatArchiveRepository, "_timeline_tables", strict_timeline)
    service = WechatBrowserReadService(event_store.repository.path.parent.parent.parent)
    try:
        service._validate({})
        assert len(calls) == 1
        snapshots._SNAPSHOTS.clear()
        service._validate({})
        assert len(calls) == 1
        service._validate({"session": test_wechat_conversation_events.SESSION})
        assert len(calls) == 2
        assert calls[-1]["conversation_id"] == test_wechat_conversation_events.SESSION
        service._validate({"query": "literal search"})
        assert len(calls) == 3
    finally:
        service.shutdown()


def test_result_memory_budget_fails_closed_without_retaining_page(tmp_path, monkeypatch):
    from app.core import wechat_browser_read as reads

    monkeypatch.setattr(reads, "MAX_RESULT_BYTES", 256)
    service = WechatBrowserReadService(tmp_path, loader=lambda _: _page(payload="synthetic" * 1000),
                                       pin=lambda: "fixed", validator=lambda _: None)
    try:
        _, job = service.acquire({}, wait=False)
        assert _done(service, job["task_id"])["state"] == "failed"
        assert service._result_bytes == 0
        assert service.acquire({})[0] is None
    finally:
        service.shutdown()


def test_pending_queue_is_bounded_and_does_not_start_parallel_workers(tmp_path, monkeypatch):
    from app.core import wechat_browser_read as reads

    monkeypatch.setattr(reads, "MAX_TASKS", 2)
    entered, release = Event(), Event()
    calls = []

    def load(parameters):
        calls.append(parameters)
        entered.set()
        assert release.wait(3)
        return _page()

    service = WechatBrowserReadService(tmp_path, loader=load, pin=lambda: "fixed", validator=lambda _: None)
    try:
        service.acquire({"session": "one"}, wait=False)
        assert entered.wait(1)
        service.acquire({"session": "two"}, wait=False)
        with pytest.raises(RuntimeError, match="Several saved views"):
            service.acquire({"session": "three"}, wait=False)
        assert calls == [{"session": "one"}]
    finally:
        release.set()
        service.shutdown()


@pytest.mark.parametrize("opened", (False, True))
def test_memory_eviction_never_advertises_an_undeliverable_ready_result(tmp_path, monkeypatch, opened):
    from app.core import wechat_browser_read as reads

    size = reads._result_size(_page())
    monkeypatch.setattr(reads, "MAX_RESULT_BYTES", size + 16)
    service = WechatBrowserReadService(tmp_path, loader=lambda _: _page(), pin=lambda: "fixed", validator=lambda _: None)
    try:
        _, first = service.acquire({"session": "one"}, wait=False)
        assert _done(service, first["task_id"])["state"] == "succeeded"
        if opened:
            assert service.acquire({"session": "one"}, wait=False)[0] is not None
        _, second = service.acquire({"session": "two"}, wait=False)
        assert _done(service, second["task_id"])["state"] == "succeeded"
        assert service.status(first["task_id"])["state"] == "failed"
        assert "expired" in service.status(first["task_id"])["message"]
        assert service._result_bytes <= reads.MAX_RESULT_BYTES
    finally:
        service.shutdown()


@pytest.mark.parametrize("parameters", ({}, {"query": "keyword"}, {"account": "account:one", "query": " "}))
def test_list_result_is_still_consumed_by_the_first_open(tmp_path, parameters):
    page = _page()
    service = WechatBrowserReadService(tmp_path, loader=lambda _: page, pin=lambda: "fixed", validator=lambda _: None)
    try:
        _, first = service.acquire(parameters, wait=False)
        assert _done(service, first["task_id"])["state"] == "succeeded"
        assert service.acquire(parameters, wait=False)[0] is page
        assert service.status(first["task_id"])["state"] == "failed"
        _, second = service.acquire(parameters, wait=False)
        assert second["task_id"] != first["task_id"]
    finally:
        service.shutdown()


@pytest.mark.parametrize("change", ["proof", "pin", "capacity"])
def test_two_tabs_can_read_the_same_account_search_until_invalidated(tmp_path, monkeypatch, change):
    from app.core import wechat_browser_read as reads

    loads = []
    pin = ["initial"]
    search = {"account": "account:one", "chat_kind": "group", "query": "keyword"}

    def load(parameters):
        loads.append(parameters)
        return _page()

    service = WechatBrowserReadService(tmp_path, loader=load, pin=lambda: pin[0], validator=lambda _: None)
    try:
        _, job = service.acquire(search, wait=False)
        assert _done(service, job["task_id"])["state"] == "succeeded"
        for _ in range(2):
            result, status = service.acquire(search, wait=False)
            assert result == _page()
            assert status["task_id"] == job["task_id"] and status["state"] == "succeeded"
        assert loads == [search]
        with monkeypatch.context() as expired:
            expired.setattr(reads, "RESULT_SECONDS", 0)
            result, status = service.acquire(search, wait=False)
            assert result == _page() and status["task_id"] == job["task_id"]
            assert loads == [search]
        if change == "proof":
            monkeypatch.setattr(service, "_proofs", lambda: ("republished",))
        elif change == "pin":
            pin[0] = "another source"
        else:
            monkeypatch.setattr(reads, "MAX_RESULT_BYTES", reads._result_size(_page()) + 16)
            _, other = service.acquire({**search, "account": "account:two"}, wait=False)
            assert _done(service, other["task_id"])["state"] == "succeeded"
        result, next_job = service.acquire(search, wait=False)
        assert result is None and next_job["task_id"] != job["task_id"]
    finally:
        service.shutdown()


@pytest.mark.parametrize("parameters", ({}, {"session": "selected"}, {"account": "account:one", "query": "term"}))
def test_status_expires_a_ready_result_without_filesystem_or_database_access(tmp_path, monkeypatch, parameters):
    from app.core import wechat_browser_read as reads

    service = WechatBrowserReadService(tmp_path, loader=lambda _: _page(), pin=lambda: "fixed", validator=lambda _: None)
    try:
        _, job = service.acquire(parameters, wait=False)
        assert _done(service, job["task_id"])["state"] == "succeeded"
        monkeypatch.setattr(reads, "RESULT_SECONDS", 0)
        service._pin_override = lambda: (_ for _ in ()).throw(AssertionError("status attempted I/O"))
        assert service.status(job["task_id"])["state"] == "failed"
        assert service._result_bytes == 0
    finally:
        service.shutdown()


def test_retry_does_not_consume_a_result_that_completes_before_post_returns(tmp_path, monkeypatch):
    calls = []
    expected = _page()

    def initially_invalid(_):
        raise ValueError("synthetic first attempt")

    service = WechatBrowserReadService(tmp_path, loader=lambda _: calls.append(1) or expected,
                                       pin=lambda: "fixed", validator=initially_invalid)
    try:
        _, failed = service.acquire({}, wait=False)
        assert _done(service, failed["task_id"])["state"] == "failed"
        service.validator = lambda _: None
        acquire = service.acquire

        def eagerly_finished(parameters, **options):
            options["wait"] = True
            return acquire(parameters, **options)

        monkeypatch.setattr(service, "acquire", eagerly_finished)
        retried = service.retry(failed["task_id"])
        assert retried["state"] == "succeeded"
        page, _ = acquire({})
        assert page is expected and calls == [1]
    finally:
        service.shutdown()


def test_source_change_during_ready_proof_inventory_cannot_transfer_old_page(tmp_path, monkeypatch):
    pin = ["before"]
    first = _page(marker="original")
    service = WechatBrowserReadService(tmp_path, loader=lambda _: first, pin=lambda: pin[0], validator=lambda _: None)
    try:
        _, job = service.acquire({}, wait=False)
        assert _done(service, job["task_id"])["state"] == "succeeded"
        changed = []

        def publication_during_proofs():
            if not changed:
                pin[0] = "published"
                changed.append(True)
            return ()

        monkeypatch.setattr(service, "_proofs", publication_during_proofs)
        result, replacement = service.acquire({}, wait=False)
        assert result is None
        assert replacement["task_id"] != job["task_id"]
        assert service.status(job["task_id"])["state"] == "failed"
    finally:
        service.shutdown()


@pytest.mark.parametrize("primary", [False, True], ids=["full", "primary_preview"])
def test_group_video_evidence_changes_without_reloading_verified_messages(tmp_path, monkeypatch, primary):
    import hashlib
    import sqlite3

    from app.core import wechat_video_sender_cache as evidence
    from app.core.chat_history_browser import ChatHistoryMessage
    from app.core.wechat_archive import WechatTimelineProjectionError, wechat_archive_path
    from app.core.wechat_contacts import WechatContactRepository

    owner, room, sender = "wxid_reader", "123456@chatroom", "wxid_group_member"
    label = "Room member"
    origin = {
        "kind": "group", "account_id": owner, "account_key": "account:" + owner,
        "peer_id": room, "identity_status": "Verified archive ID",
        "partition_id": "ios-" + hashlib.md5(owner.encode(), usedforsecurity=False).hexdigest(),
    }
    video = ChatHistoryMessage(
        "video", "wechat", "selected", "", "Group", "video", 1, "received", "Unknown sender",
        "", "", (), "", "", "", messaging={
            **origin, "direction": "received", "sender_id": "", "sender_identifier_namespace": "native_user_name",
            "provenance": {"message_type": 43, "server_id": "1001", "unix_timestamp": 123},
            "probable_video_sender": {"label": label},
        },
    )
    text = replace(video, stable_id="text", messaging={"provenance": {"message_type": 1}})
    original = replace(
        _page(primary_archive_only=primary), items=(text, video), session_id="selected",
        current_session=SimpleNamespace(stable_id="selected", messaging=origin),
    )
    entered, release = Event(), Event()
    loads = []

    def load(_root, *, primary_wechat_archive=False, **parameters):
        loads.append(primary_wechat_archive)
        if primary and not primary_wechat_archive:
            raise WechatTimelineProjectionError("stale")
        entered.set()
        assert release.wait(3)
        return original

    monkeypatch.setattr(WechatContactRepository, "query_observations", lambda *a, **k: {
        "total_count": 1, "items": [{"kind": "room_display_name", "value": label}],
    })
    history = wechat_archive_path(tmp_path)
    history.parent.mkdir(parents=True)
    path = evidence.video_sender_cache_path(history)

    def publish(selected_room, snapshot, *, conflict=False):
        from contextlib import closing
        with closing(evidence._open(path, create=True)) as db, db:
            db.execute("INSERT OR REPLACE INTO sources VALUES(?,?,?,?,?)",
                       (owner, selected_room, "shard", snapshot, evidence._RULE))
            db.execute("DELETE FROM videos WHERE owner=? AND room=?", (owner, selected_room))
            db.executemany("INSERT INTO videos VALUES(?,?,?,?,?,?,?,?,?)", [
                (owner, selected_room, "shard", 1, "1001", 123, sender, "", 1),
                (owner, selected_room, "shard", 2, "1002", 124, sender, "wxid_other" if conflict else sender, 0),
            ])

    publish(room, "first")
    service = WechatBrowserReadService(tmp_path, query_history=load, pin=lambda: "same verified archive")
    params = {"session": "selected", "chat_kind": "all"}
    try:
        _, job = service.acquire(params, wait=False)
        assert entered.wait(3)
        publish("987654@chatroom", "other")
        release.set()
        assert _done(service, job["task_id"])["state"] == "succeeded"
        first, job1 = service.acquire(params)
        assert first is original and job1["task_id"] == job["task_id"]

        publish(room, "conflicting", conflict=True)
        with monkeypatch.context() as guard:
            guard.setattr(service, "_video_evidence_pin", lambda: pytest.fail("status inspected files"))
            guard.setattr(sqlite3, "connect", lambda *a, **kw: pytest.fail("status used SQLite"))
            assert service.status(job["task_id"])["state"] == "succeeded"
        removed, job2 = service.acquire(params)
        assert job2["task_id"] == job["task_id"]
        assert "probable_video_sender" not in removed.items[1].messaging
        assert first.items[1].messaging["probable_video_sender"] == {"label": label}
        assert removed.items[0] is text and removed.current_session is original.current_session

        publish(room, "confirmed-again")
        restored, job3 = service.acquire(params)
        assert job3["task_id"] == job["task_id"]
        assert restored.items[1].messaging["probable_video_sender"] == {"label": label}
        assert "probable_video_sender" not in removed.items[1].messaging
        assert restored.items[0] is text and restored.items[1].author_label == "Unknown sender"
        with monkeypatch.context() as guard:
            guard.setattr(evidence, "video_sender_candidates", lambda *a: pytest.fail("unchanged group reprojected"))
            assert service.acquire(params)[0] is restored
        # A second commit during the optional lookup must not preserve a superseded hint.
        publish("987654@chatroom", "another")
        read_candidates = evidence.video_sender_candidates

        def publish_conflict_during_lookup(*args):
            prior = read_candidates(*args)
            publish(room, "during-lookup", conflict=True)
            return prior

        with monkeypatch.context() as guard:
            guard.setattr(evidence, "video_sender_candidates", publish_conflict_during_lookup)
            changing, public = service.acquire(params)
        assert public["state"] == "succeeded" and public["task_id"] == job["task_id"]
        assert "probable_video_sender" not in changing.items[1].messaging
        assert restored.items[1].messaging["probable_video_sender"] == {"label": label}
        assert loads == ([False, True] if primary else [False])
    finally:
        release.set()
        service.shutdown()


@pytest.mark.parametrize("session", ["", "direct"])
def test_overview_and_direct_pages_do_not_read_video_evidence(tmp_path, monkeypatch, session):
    expected = _page()
    if session:
        expected = replace(expected, current_session=SimpleNamespace(messaging={"kind": "direct"}))
    service = WechatBrowserReadService(tmp_path, loader=lambda _: expected, pin=lambda: "fixed", validator=lambda _: None)
    monkeypatch.setattr(service, "_video_evidence_pin", lambda: pytest.fail("unrelated view inspected videos"))
    params = {"session": session, "chat_kind": "direct" if session else "all"}
    try:
        _, job = service.acquire(params, wait=False)
        assert _done(service, job["task_id"])["state"] == "succeeded"
        assert service.acquire(params)[0] is expected
    finally:
        service.shutdown()


def test_selected_chat_survives_unrelated_event_publication(tmp_path, monkeypatch):
    session = "wechat:" + "a" * 64
    directory = tmp_path / "messaging" / "wechat" / "conversation_events"
    directory.mkdir(parents=True)
    selected = directory / ("a" * 64 + ".json")
    selected.write_text("first proof")
    expected = _page(marker="selected")
    service = WechatBrowserReadService(tmp_path, loader=lambda _: expected, validator=lambda _: None)
    monkeypatch.setattr(service, "_pin", lambda: "same archive")
    try:
        parameters = {"session": session}
        _, task = service.acquire(parameters, wait=False)
        assert _done(service, task["task_id"])["state"] == "succeeded"
        assert service.acquire(parameters)[0] is expected
        other = directory / ("b" * 64 + ".json")
        other.write_text("unrelated valid proof")
        assert service.acquire(parameters)[0] is expected
        selected.write_text("updated proof for selected chat")
        _, fresh = service.acquire(parameters, wait=False)
        assert fresh["task_id"] != task["task_id"]
    finally:
        service.shutdown()
