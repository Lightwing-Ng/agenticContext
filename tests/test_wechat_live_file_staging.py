"""Exercise pre-recall file and voice staging from typed native rows.

Code version: v1.0.0-codex.0
"""

import json
from threading import Event

import pytest

from app.core import wechat_live_media as media
from app.core import wechat_live_voice_queue as queue
from app.core.wechat_live_recalls import live_recall_summary
from app.core.wechat_mac_refresh_projection import _project_message
from tests import test_wechat_live_media as samples
from tests.test_wechat_live_voice import SILK


fixture = samples.fixture
OWNER, PEER = samples.OWNER, samples.PEER
FILE = b"original attachment bytes"


def _event(kind="audio", *, attributes="", subtype=6, prefix=PEER):
    if kind == "audio":
        envelope = f'<msg><voicemsg length="{len(SILK)}" voicelength="2500" {attributes}/></msg>'
        typ = 34
    else:
        envelope = (
            '<msg><appmsg><type>6</type><title>Receipt &amp; detail.pdf</title>'
            f'<md5>{samples._md5(FILE)}</md5><appattach><totallen>{len(FILE)}</totallen>'
            '<cdnattachurl>private</cdnattachurl></appattach></appmsg></msg>'
        )
        typ = (subtype << 32) | 49
    row = dict(local_type=typ, message_content=prefix + ":\n" + envelope, real_sender_id=1,
               local_id=321, server_id=127, create_time=samples.NOW, compression_marker=0)
    message = _project_message(
        row, OWNER, "group", {1: dict(rowid=1, user_name=PEER, is_session=1)}, peer_id=PEER,
    )
    media.add_media_locator(row, message)
    return dict(samples._original(), message=message)


@pytest.mark.parametrize("kind", ["file", "audio"])
def test_cache_loss_after_staging_and_before_recall_survives_restart(fixture, kind):
    if kind == "file":
        event = _event(kind)
        data, suffix = FILE, ".pdf"
        source = fixture.native / "msg/file/2026-05/renamed.file"
    else:
        event = _event(attributes=f'voicemd5="{samples._md5(SILK)}"')
        data, suffix = SILK, ".silk"
        source = fixture.native / "cache/2026-05/Message" / samples._md5(PEER.encode()) / "VoiceTemp/123"
    source.parent.mkdir(parents=True)
    source.write_bytes(data)
    fixture.publish(event)
    fixture.tick()
    pending = samples._receipt(fixture, "pending_media")
    assert pending["kind"] == kind and pending["suffix"] == suffix
    assert not samples._receipt(fixture)
    source.unlink()
    fixture.publish(samples._notice())
    fixture.new_worker()._step(fixture.db)
    record = samples._receipt(fixture)
    dest = media.retained_destination(fixture.root, record["event_id"])
    assert dest["path"].read_bytes() == data
    assert "private" not in json.dumps(event)
    assert live_recall_summary(fixture.root, OWNER)["original_files"] == 1
    dest["path"].write_bytes(data[:-1] + b"?")
    assert media.retained_destination(fixture.root, record["event_id"]) is None


def test_nonfile_subtype_cannot_be_granted_an_attachment_digest():
    assert "checksum_md5" not in _event("file", subtype=5)["message"]["resource"]


@pytest.mark.parametrize("bad", [
    {"attributes": 'cancelflag="1"'}, {"attributes": 'endflag="0"'}, {"prefix": "another"},
    {"attributes": 'fromusername="another"'}, {"attributes": 'md5="broken"'},
    {"attributes": f'md5="{samples._md5(FILE)}" voicemd5="{samples._md5(SILK)}"'},
])
def test_rejected_voice_envelope_does_not_fall_back_to_database(fixture, bad):
    fixture.publish(_event(**bad))
    fixture.publish(samples._notice())
    fixture.tick()
    assert not fixture.worker.voices.loading and not fixture.worker.voices.waiting
    assert not samples._receipt(fixture, "pending_media") and not samples._receipt(fixture)


@pytest.mark.parametrize("notice_at", ["before", "during", "after"])
def test_voice_without_xml_digest_uses_an_independent_verified_database_record(fixture, monkeypatch, notice_at):
    calls = []
    release = Event()

    def read(owner, native, requests, stop):
        calls.append((owner, native, requests))
        release.wait(timeout=5)
        return {key: SILK for key in requests}

    monkeypatch.setattr(queue, "load_voice_batch", read)
    original = _event()
    fixture.publish(original)
    if notice_at == "before":
        fixture.publish(samples._notice())
    initial = fixture.db.execute("SELECT provenance FROM events ORDER BY sequence LIMIT 1").fetchone()[0]
    fixture.tick()
    assert fixture.worker.voices.loading
    if notice_at == "during":
        fixture.publish(samples._notice())
        fixture.tick()
    release.set()
    assert fixture.worker.wake.wait(timeout=3)
    fixture.worker.wake.clear()
    fixture.tick()
    if notice_at == "after":
        assert samples._receipt(fixture, "pending_media") and not samples._receipt(fixture)
        fixture.publish(samples._notice())
        fixture.tick(1)
    record = samples._receipt(fixture)
    assert record["suffix"] == ".silk" and record["byte_size"] == len(SILK)
    assert len(calls) == 1 and calls[0][:2] == (OWNER, fixture.native)
    request = calls[0][2][record["event_id"]]
    assert "checksum_md5" not in request
    assert (request["peer_id"], request["server_id"], request["local_id"]) == (PEER, "127", 321)
    assert fixture.db.execute("SELECT provenance FROM events WHERE id=?", (record["event_id"],)).fetchone()[0] == initial
    assert media.retained_destination(fixture.root, record["event_id"])["path"].read_bytes() == SILK
    assert live_recall_summary(fixture.root, OWNER)["original_files"] == 1


def test_voice_read_cannot_overrule_late_digest_or_leave_a_receipt(fixture, monkeypatch):
    monkeypatch.setattr(queue, "load_voice_batch", lambda owner, native, rows, stop: dict.fromkeys(rows, SILK))
    fixture.publish(_event())
    fixture.publish(samples._notice())
    fixture.tick()
    assert fixture.worker.wake.wait(timeout=3)
    fixture.worker.wake.clear()
    fixture.publish(_event(attributes=f'voicemd5="{samples._md5(FILE)}"'))
    fixture.tick(1)
    assert not samples._receipt(fixture) and not samples._receipt(fixture, "pending_media")
    assert live_recall_summary(fixture.root, OWNER)["placeholders"] == 1
