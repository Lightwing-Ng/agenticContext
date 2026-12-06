"""Verify that opening saved notices cannot start an unrequested full archive scan.

Code version: v1.0.0-codex.0
"""

from contextlib import closing
from hashlib import sha256
import sqlite3

import pytest

from app.core import wechat_macos_bank_validation_cache as proof_cache
from app.core import wechat_macos_recovery_bank as bank
from app.core import wechat_notice_sources as sources
from app.core.wechat_archive import WechatArchiveRepository
from tests import test_wechat_macos_recovery_bank as fixtures


bank_archive = fixtures.bank_archive
mac_archive = fixtures.mac_archive


def _read(fixture):
    repository = WechatArchiveRepository(fixture.root)
    with closing(sqlite3.connect(fixture.history.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)) as cx:
        cx.row_factory = sqlite3.Row
        _, table, status = sources.notice_tables(repository, cx, fixture.group_session)
        return status, {r[0] for r in cx.execute(
            "SELECT id FROM " + table + " WHERE conversation_id=?", (fixture.group_session,),
        )}


def test_default_requires_existing_proof_and_never_starts_a_scan(bank_archive, monkeypatch):
    fixture = bank_archive
    initial = _read(fixture)
    fixtures._publish(fixture)
    normal = WechatArchiveRepository(fixture.root).query(session=fixture.group_session)
    expected = {row["id"] for row in normal["messages"]}
    proof = fixture.history.with_name("browser_cache") / proof_cache._FILENAME
    assert proof.is_file()
    bank._VALIDATED.clear()
    bank._SHADOW_VALIDATED.clear()
    monkeypatch.setattr(bank, "_validate_bank", lambda *a, **kw: pytest.fail("cold bank scan"))
    monkeypatch.setattr(bank, "_validate_shadow_scope", lambda *a, **kw: pytest.fail("unrequested shadow scan"))
    originals = [fixture.history, fixture.bank_path]
    before = [sha256(path.read_bytes()).hexdigest() for path in originals]
    assert _read(fixture) == ("ready", expected)
    assert initial[1] < expected
    proof.write_bytes(b"bad signature")
    bank._VALIDATED.clear()
    assert _read(fixture) == ("partial", initial[1])
    assert before == [sha256(path.read_bytes()).hexdigest() for path in originals]


def test_full_read_is_explicit(bank_archive, monkeypatch):
    fixture = bank_archive
    calls = []
    def full(self, connection, identity, **kwargs):
        calls.append(kwargs)
        return "conversations", "messages", "ready"
    monkeypatch.setattr(WechatArchiveRepository, "_timeline_tables", full)
    repository = WechatArchiveRepository(fixture.root)
    with closing(sqlite3.connect(fixture.history)) as cx:
        cx.row_factory = sqlite3.Row
        sources.notice_tables(repository, cx, fixture.group_session)
        assert calls == []
        assert sources.notice_tables(repository, cx, fixture.group_session, full=True)[2] == "ready"
    assert calls == [{"conversation_id": fixture.group_session, "status_conversation_id": fixture.group_session}]


def test_unindexed_auxiliary_never_traverses_other_conversations(bank_archive):
    fixture = bank_archive
    path = fixture.history.with_name(sources.secondary.FILENAME)
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE entries (conversation_id TEXT)")
        db.execute("INSERT INTO entries VALUES(?)", (fixture.group_session,))
        db.commit()
    assert _read(fixture)[0] == "partial"
    with pytest.raises(ValueError, match="indexed conversation"):
        sources._scoped_size(path, ("entries",), fixture.group_session)
