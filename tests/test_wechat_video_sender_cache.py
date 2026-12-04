"""Exercise scope boundaries, independent corroboration and partial video evidence.

Code version: v1.0.0-codex.0
"""

from types import SimpleNamespace

import pytest

from app.core import wechat_video_sender_cache as cache
from app.core.wechat_mac_refresh_projection import ConversationScope, _table


_SCOPE = ConversationScope("session", "wxid_test_owner", "123456@chatroom", "group")
_EVENT = ("1001", 1750000000)
_SENDER = "wxid_test_person"


def _row(local, server, epoch, native="", *, media=_SENDER, nearby=False):
    return dict(source={"local_id": local}, server_id=server, unix_timestamp=epoch,
                native_sender_id=native, media_account_id=media, nearby_sender_agrees=nearby)


@pytest.fixture
def index(tmp_path, monkeypatch):
    history = tmp_path / "history.sqlite3"
    def observe(rows, *, source="A", snapshot="one", partial=False, before_scan=None):
        db = SimpleNamespace(source={"source_id": source, "snapshot_id": snapshot}, partial=partial)
        context = SimpleNamespace(tables={_table(_SCOPE.peer_id)}, require_current=lambda *_: None)

        def collect(*_args, **_kw):
            if before_scan:
                before_scan()
            yield from rows

        with monkeypatch.context() as patch:
            patch.setattr(cache, "iter_video_media_evidence", collect)
            cache.observe_video_source(history, db, _SCOPE, context=context)
    def lookup(owner=_SCOPE.account_id, room=_SCOPE.peer_id, event=_EVENT):
        return cache.video_sender_candidates(history, owner, room, [event])
    return history, observe, lookup


def test_requires_a_different_verified_video_and_exact_scope(index):
    history, observe, lookup = index
    assert not lookup() and not cache.video_sender_cache_path(history).exists()
    observe([_row(1, *_EVENT, nearby=True)])
    assert not lookup()
    observe([_row(2, "2002", 1750000010, _SENDER)], source="B")
    assert lookup() == {_EVENT: _SENDER}
    assert not lookup(owner="wxid_other")
    assert not lookup(room="987654@chatroom")
    assert not lookup(event=(_EVENT[0], _EVENT[1] + 1))
    observe([], before_scan=lambda: pytest.fail("unchanged source rescanned"))
    assert lookup() == {_EVENT: _SENDER}


@pytest.mark.parametrize("conflict", [
    _row(1, *_EVENT, media="wxid_another"),
    _row(1, *_EVENT, "wxid_another", media=""),
    _row(1, *_EVENT, _SENDER),
    _row(1, _EVENT[0], _EVENT[1] + 7, nearby=True),
    _row(1, "3003", _EVENT[1] + 8, "wxid_another"),
])
def test_partial_reread_preserves_contradictions_until_complete(index, conflict):
    _, observe, lookup = index
    base = [_row(1, *_EVENT, nearby=True), _row(2, "2002", 1750000010, _SENDER)]
    observe(base)
    assert lookup()
    observe([conflict], source="B")
    assert not lookup()
    observe([base[0]], source="B", snapshot="two", partial=True)
    assert not lookup()
    observe([], source="B", snapshot="three")
    assert lookup() == {_EVENT: _SENDER}


def test_failure_and_concurrent_scan_preserve_committed_result(index):
    _, observe, lookup = index
    base = [_row(1, *_EVENT, nearby=True), _row(2, "2002", 1750000010, _SENDER)]
    observe(base)
    def fail():
        raise OSError("simulated source error")
    with pytest.raises(OSError):
        observe([], snapshot="two", before_scan=fail)
    assert lookup()
    observe(base, snapshot="stale", before_scan=lambda: observe([], snapshot="new"))
    assert not lookup()
