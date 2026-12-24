"""Check voice evidence and cache lookup using only disposable local files.

Code version: v1.0.0-codex.0
"""

import hashlib
import os
from types import SimpleNamespace
from xml.etree import ElementTree

import pytest

from app.core import wechat_live_voice as voice
from app.core.wechat_mac_resources import WechatMacResourceResolver


OWNER = "wxid_voice_example"
PEER = "123456@chatroom"
NOW = 1_778_480_608
SILK = b"\x02#!SILK_V3\x08\x00fixture!"
AMR = b"#!AMR\n\x04" + b"fixture-data"


def _md5(data):
    return hashlib.md5(data, usedforsecurity=False).hexdigest()


def _metadata(attributes):
    return voice.voice_metadata(ElementTree.fromstring(f"<msg><voicemsg {attributes}/></msg>"))


@pytest.mark.parametrize("digest", ["voicemd5", "md5"])
def test_voice_locator_is_content_scoped_and_never_keeps_transport_fields(digest):
    value = _md5(SILK)
    saved = _metadata(
        f'{digest}="{value.upper()}" length="{len(SILK)}" voicelength="1950" endflag="1" '
        f'cancelflag="0" voiceurl="https://example.invalid" aeskey="secret" '
        f'cdnvoiceurl="private" clientmsgid="sensitive" encmd5="{"a" * 32}"'
    )
    assert saved == {"checksum_md5": value, "byte_size": len(SILK), "voice_duration_ms": 1950}


@pytest.mark.parametrize("attribute", ["encmd5", "aeskey", "voiceid", "clientmsgid", "bufid", "fileid"])
def test_unrelated_identifiers_never_become_voice_locators(attribute):
    assert _metadata(f'{attribute}="{_md5(SILK)}" voicelength="4000"') == {"voice_duration_ms": 4000}


def test_empty_silk_length_does_not_replace_the_native_byte_count():
    fields = 'endflag="1" cancelflag="0" length="8192" silklength="0" voicelength="2900"'
    metadata = _metadata(fields + ' voicemd5=""')
    assert metadata == {"byte_size": 8192, "voice_duration_ms": 2900}
    digest = _md5(SILK)
    assert _metadata(fields + f' voicemd5="{digest}" md5="{digest.upper()}"') == {
        **metadata, "checksum_md5": digest,
    }


@pytest.mark.parametrize("fields", [
    'md5="../wrong"', 'voicemd5="☃"', 'voicemd5="a" md5="' + _md5(SILK) + '"',
    f'voicemd5="{_md5(AMR)}" md5="{_md5(SILK)}"', f'voicemd5="{_md5(SILK)}" length="-1"',
    f'voicemd5="{_md5(SILK)}" endflag="0"', f'voicemd5="{_md5(SILK)}" cancelflag="1"',
])
def test_malformed_and_conflicting_fields_cannot_grant_a_file(fields):
    assert "checksum_md5" not in _metadata(fields)


@pytest.mark.parametrize("body", [
    "<msg><voicemsg/><voicemsg/></msg>", "<msg><voicemsg/><appmsg/></msg>",
    "<msg><wrapper><voicemsg/></wrapper></msg>", "<voicemsg/>", "<root><voicemsg/></root>",
    "<msg><voicemsg/><x:voicemsg xmlns:x='test'/></msg>",
])
def test_ambiguous_or_nested_voice_declarations_are_not_evidence(body):
    root = ElementTree.fromstring(body)
    for node in root.iter("voicemsg"):
        node.set("md5", _md5(SILK))
    assert not voice.voice_metadata(root)


@pytest.mark.parametrize(("data", "suffix"), [
    (SILK, ".silk"), (SILK[1:], ".silk"), (AMR, ".amr"), (b"", ""),
    (SILK[:-1], ""), (b"#!SILK_V3\xff\xff", ""), (b"#!SILK_V3\x00\x00", ""),
    (AMR[:-1], ""), (b"#!AMR\n\xff" + b"X" * 20, ""), (b"ID3" + b"X" * 20, ""),
])
def test_voice_container_requires_a_complete_first_packet(data, suffix):
    assert voice.voice_suffix(data[:32], len(data)) == suffix


@pytest.fixture
def cache(tmp_path):
    resolver = WechatMacResourceResolver(tmp_path / "store", home=tmp_path / "home")
    native = resolver.modern_root / (OWNER + "_abcd")
    folder = native / "cache/2026-05/Message" / _md5(PEER.encode()) / "VoiceTemp"
    folder.mkdir(parents=True)
    ref = dict(
        kind="audio", account_id=OWNER, peer_id=PEER, unix_timestamp=NOW,
        checksum_md5=_md5(SILK), byte_size=len(SILK),
    )
    return SimpleNamespace(folder=folder, native=native, resolver=resolver, ref=ref)


def _source(cache):
    return voice.voice_source(cache.resolver, cache.native, cache.ref)


@pytest.mark.parametrize(("name", "data"), [
    ("server-id.tmp", SILK), ("voice", SILK[1:]), ("random name.bin", AMR),
])
def test_voice_lookup_checks_bytes_across_file_names_and_refuses_ambiguity(cache, name, data):
    cache.ref.update(byte_size=len(data), checksum_md5=_md5(data))
    (cache.folder / (_md5(data) + ".silk")).write_bytes(b"z" * len(data))
    actual = cache.folder / name
    actual.write_bytes(data)
    assert _source(cache) == actual
    del cache.ref["byte_size"]
    assert _source(cache) == actual
    (cache.folder / "duplicate").write_bytes(data)
    assert _source(cache) is None


@pytest.mark.parametrize(("field", "invalid"), [
    ("account_id", "wxid_another"), ("peer_id", "a"), ("unix_timestamp", NOW + 32 * 86_400),
    ("byte_size", len(SILK) + 1), ("byte_size", True), ("checksum_md5", _md5(AMR)),
    ("variant", "thumbnail"), ("kind", "file"), ("checksum_md5", None),
])
def test_disagreeing_voice_reference_blocks_cache_lookup(cache, field, invalid):
    (cache.folder / "body").write_bytes(SILK)
    cache.ref[field] = invalid
    assert _source(cache) is None


@pytest.mark.parametrize("kind", ["hard", "soft", "directory"])
def test_voice_cache_does_not_follow_links(cache, tmp_path, kind):
    source = tmp_path / "external"
    source.write_bytes(SILK)
    path = cache.folder / "body"
    if kind == "hard":
        os.link(source, path)
    elif kind == "soft":
        path.symlink_to(source)
    else:
        cache.folder.rmdir()
        cache.folder.symlink_to(tmp_path, target_is_directory=True)
    assert _source(cache) is None


@pytest.mark.parametrize("limit", ["_MAX_ENTRIES", "_MAX_SCAN"])
def test_voice_cache_never_selects_a_first_match_after_hitting_a_scan_bound(cache, monkeypatch, limit):
    (cache.folder / "first").write_bytes(SILK)
    (cache.folder / "last").write_bytes(SILK)
    monkeypatch.setattr(voice, limit, 1 if limit == "_MAX_ENTRIES" else len(SILK))
    assert _source(cache) is None
