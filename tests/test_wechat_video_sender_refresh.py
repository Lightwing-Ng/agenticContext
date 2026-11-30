"""Verify video evidence runs with the live scope and remains optional for publication.

Code version: v1.0.0-codex.0
"""

from types import SimpleNamespace

import pytest

from app.core import wechat_global_refresh as preparation
from app.core import wechat_mac_refresh as refresh
from app.core import wechat_mac_refresh_projection as projection
from app.core import wechat_macos_recovery_bank as bank
from app.core import wechat_video_sender_cache
from app.core.wechat_mac_refresh_source import _source_receipt
from tests import test_wechat_global_refresh as account
from tests import test_wechat_mac_refresh as conversation


mac_archive = conversation.mac_archive
refresh_archive = conversation.refresh_archive
group_refresh_archive = conversation.group_refresh_archive


@pytest.mark.parametrize("account_refresh", (False, True), ids=("conversation", "account"))
@pytest.mark.parametrize("cancel", (False, True), ids=("cache_failure_and_retry", "cancel"))
def test_live_group_video_evidence_survives_checkpoint_reuse_and_respects_cancellation(
    group_refresh_archive, tmp_path, monkeypatch, account_refresh, cancel,
):
    root, history, session, records = group_refresh_archive
    scope = projection.resolve_scope(root, session)
    registry = account.Registry(tmp_path)
    service = refresh.WechatMacRefreshService(
        root, key_registry=registry, platform="darwin", durable_status=True,
    )
    monkeypatch.setattr(refresh, "sys", SimpleNamespace(version_info=(3, 14)))
    monkeypatch.setattr(conversation.roster_source, "roster_source_available", lambda *a, **k: False)
    calls = []

    def read(*_args, **_kwargs):
        return conversation._database(scope, records)

    def observe(path, database, selected, *, context, check_cancel):
        context.require_current(database, selected.account_id)
        calls.append((path, selected))
        if cancel:
            service.shutdown(wait=False)
        check_cancel()
        if len(calls) == 1:
            raise OSError("Synthetic optional cache write failure")

    def run():
        job = service.start_account(scope.account_id) if account_refresh else service.start(session)
        return conversation._wait(service, job["task_id"])

    monkeypatch.setattr(refresh, "read_database", read)
    monkeypatch.setattr(preparation, "read_database", read)
    monkeypatch.setattr(wechat_video_sender_cache, "observe_video_source", observe)
    try:
        assert list(preparation.iter_global_refresh_packets(root, registry=registry))
        assert calls == []
        first = run()
        assert calls == [(history, scope)]
        if cancel:
            assert first["state"] in {"interrupted", "failed"}
            assert not bank.mac_recovery_bank_path(root).exists()
            return
        assert (first["state"], first["added"]) == ("succeeded", 2)
        second = run()
        assert (second["state"], second["added"]) == ("succeeded", 0)
        assert calls == [(history, scope), (history, scope)]
        if account_refresh:
            assert (second["reused_rows"], second["checked"]) == (len(records), 0)
    finally:
        service.shutdown()


def test_repeated_account_refresh_collects_and_reuses_video_hint(group_refresh_archive, tmp_path, monkeypatch):
    root, history, session, records = group_refresh_archive
    scope = projection.resolve_scope(root, session)
    registry = account.Registry(tmp_path)
    monkeypatch.setattr(refresh, "sys", SimpleNamespace(version_info=(3, 14)))
    epoch = 1_700_001_000
    target = ("106", epoch + 1)
    member = conversation.MEMBER
    video = f'<msg><videomsg fromusername="{member}"/></msg>'

    def read(reference, **_kwargs):
        database = conversation._database(scope, records)
        database.source = _source_receipt(reference, "a" * 64, "b" * 64, {
            "encrypted_pages_authenticated": True, "output_page_count": 1,
            "authenticated_output_page_count": 1, "lock_byte_page_count": 0,
        })
        database.connection.execute("INSERT INTO Name2Id(rowid,user_name,is_session) VALUES(5,'',0)")
        database.connection.executemany(
            f'INSERT INTO "{projection._table(scope.peer_id)}" VALUES(?,?,?,?,?,?,?)',
            (
                (5, 105, 1, epoch, 3, member + ":\nPrevious text", 0),
                (6, 106, 43, epoch + 1, 5, video, 0),
                (7, 107, 43, epoch + 2, 3, video, 0),
            ),
        )
        return database

    monkeypatch.setattr(preparation, "read_database", read)
    index = wechat_video_sender_cache.video_sender_cache_path(history)
    service = refresh.WechatMacRefreshService(root, key_registry=registry, platform="darwin")
    try:
        assert list(preparation.iter_global_refresh_packets(root, registry=registry))
        assert not index.exists()
        scans = []
        collect = wechat_video_sender_cache.iter_video_media_evidence

        def observed(*args, **kwargs):
            scans.append(scope.session_id)
            yield from collect(*args, **kwargs)

        monkeypatch.setattr(wechat_video_sender_cache, "iter_video_media_evidence", observed)
        for _ in range(2):
            result = conversation._wait(service, service.start_account(scope.account_id)["task_id"])
            assert result["state"] == "succeeded", result
            assert wechat_video_sender_cache.video_sender_candidates(
                history, scope.account_id, scope.peer_id, [target],
            ) == {target: member}
        assert scans == [session]
    finally:
        service.shutdown()
