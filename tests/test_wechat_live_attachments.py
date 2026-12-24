"""Verify native file-card metadata, private file lookup and inert suffixes.

Code version: v1.0.0-codex.0
"""

from html import escape
import os
from types import SimpleNamespace

import pytest

from app.core import wechat_live_attachments as files
from tests import test_wechat_mac_resources as mac


mac_tree = mac.mac_tree
DATA = b"private file bytes"
DIGEST = mac.native_hash(DATA.decode())
NAME = "Report & notes.PDF"


def _card(*, subtype="6", title=escape(NAME), fields=None, extra=""):
    title_field = "" if title is None else f"<title>{title}</title>"
    if fields is None:
        fields = f"<md5>{DIGEST.upper()}</md5><totallen>{len(DATA)}</totallen>"
    return (
        f"<msg><appmsg><type>{subtype}</type>{title_field}<appattach>{fields}"
        "<cdnattachurl>https://invalid.example/private</cdnattachurl></appattach>"
        f"{extra}</appmsg></msg>"
    )


@pytest.mark.parametrize("wrapped", [False, True])
def test_file_card_keeps_only_the_native_file_evidence(wrapped):
    text = _card(extra=f"<md5>{DIGEST}</md5>")
    parsed = files.attachment_metadata(escape(text) if wrapped else text)
    assert parsed == {"checksum_md5": DIGEST, "byte_size": len(DATA), "filename": NAME}
    assert files.attachment_suffix(parsed) == ".pdf"


def test_checksum_placements_do_not_borrow_unrelated_nested_or_thumbnail_values():
    extra = f"<md5>{DIGEST}</md5>"
    data = files.attachment_metadata(_card(title=None, fields="<totallen>19</totallen>", extra=extra))
    assert data == {"checksum_md5": DIGEST, "byte_size": 19}
    data = files.attachment_metadata(_card(fields=f"<thumbmd5>{DIGEST}</thumbmd5><nested>{extra}</nested>"))
    assert data == {"filename": NAME}
    data = files.attachment_metadata(_card(fields="<md5/><totallen>19</totallen>"))
    assert data == {"filename": NAME, "byte_size": 19}


@pytest.mark.parametrize("value", [
    None, "<msg>", "<!DOCTYPE msg>" + _card(), _card(subtype="5"),
    _card(title="../secret"), _card(title=r"a\b"), _card(title="&lt;msg&gt;secret"),
    _card(title="file</title><title>different"), _card(title="<config>private</config>"),
    _card(fields="<md5>short</md5>"), _card(fields="<md5><md5/></md5>"),
    _card(fields="<totallen>1</totallen><totallen>2</totallen>"),
    _card(fields="<totallen>9223372036854775808</totallen>"),
    _card(extra=f"<md5>{'0' * 32}</md5>"), _card(extra="<appattach/>"),
    _card(extra="<type>6</type>"), _card(fields=f"<md5>{DIGEST}</md5>" * 2),
])
def test_unsafe_or_ambiguous_file_metadata_is_not_used(value):
    assert files.attachment_metadata(value) == {}


@pytest.mark.parametrize("suffix", [
    ".command", ".exe", ".html", ".scpt", ".app", ".dmg", ".js", ".svg", ".xlsm", ".bat",
    ".py", ".dat", ".webloc", ".lnk", ".pdf/other", ".PDF ", ".url", ".sh", "", None, [],
])
def test_active_or_unknown_extensions_get_a_generic_suffix(suffix):
    assert not files.valid_attachment_suffix(suffix)
    assert files.attachment_suffix({"filename": "sample" + str(suffix or "")}) == ".bin"
    assert files.valid_attachment_suffix(".bin")


@pytest.fixture
def scoped(mac_tree):
    native = mac.modern_account(mac_tree)
    folder = native / "msg/file" / mac.MONTH
    temp = native / "cache" / mac.MONTH / "Message" / mac.native_hash(mac.PEER) / "FileTemp"
    for directory in (folder, temp):
        directory.mkdir(parents=True)
    ref = mac.reference(kind="file", **files.attachment_metadata(_card()))
    return SimpleNamespace(
        ref=ref, folder=folder, temp=temp, native=native,
        lookup=lambda: files.attachment_source(mac_tree.resolver, native, ref),
    )


@pytest.mark.parametrize("name", [NAME, "Report & notes(1).PDF", "Report & notes (2).PDF", "renamed.bin"])
def test_renamed_files_are_verified_by_contents(scoped, name):
    path = scoped.folder / name
    path.write_bytes(DATA)
    assert scoped.lookup() == path
    path.write_bytes(b"x" * len(DATA))
    assert scoped.lookup() is None


def test_scoped_temp_cache_can_be_verified_without_filename(scoped):
    path = scoped.temp / "native-temporary-id"
    del scoped.ref["filename"]
    path.write_bytes(DATA)
    assert scoped.lookup() == path
    scoped.ref.update(peer_id="other")
    assert scoped.lookup() is None


def test_two_copies_or_no_checksum_do_not_prove_one_native_source(scoped):
    first = scoped.folder / NAME
    second = scoped.temp / "native-temporary-id"
    first.write_bytes(DATA)
    second.write_bytes(DATA)
    assert scoped.lookup() is None
    second.write_bytes(b"x" * len(DATA))
    assert scoped.lookup() == first
    del scoped.ref["checksum_md5"]
    assert scoped.lookup() is None


def test_verified_name_and_digest_without_length(scoped):
    path = scoped.folder / "Report & notes (2).PDF"
    path.write_bytes(DATA)
    del scoped.ref["byte_size"]
    scoped.ref["safe_title"] = scoped.ref.pop("filename")
    assert scoped.lookup() == path
    assert files.attachment_suffix(scoped.ref) == ".pdf"
    path.rename(scoped.folder / "unrelated.pdf")
    assert scoped.lookup() is None


@pytest.mark.parametrize("mismatch", [
    {"kind": "app"}, {"byte_size": len(DATA) + 1}, {"byte_size": True}, {"variant": "thumbnail"},
    {"account_id": mac.OTHER}, {"peer_id": ""}, {"unix_timestamp": mac.TIMESTAMP + 40 * 86_400},
    {"filename": "../other"}, {"checksum_md5": "0" * 32}, {"checksum_md5": None},
])
def test_incompatible_scope_or_metadata_cannot_resolve(scoped, mismatch):
    (scoped.folder / NAME).write_bytes(DATA)
    scoped.ref.update(mismatch)
    assert scoped.lookup() is None


@pytest.mark.parametrize("link", ["file", "directory", "hard"])
def test_links_do_not_cross_account_boundaries(scoped, tmp_path, link):
    outside = tmp_path / NAME
    outside.write_bytes(DATA)
    if link == "hard":
        os.link(outside, scoped.folder / NAME)
    elif link == "file":
        (scoped.folder / NAME).symlink_to(outside)
    else:
        scoped.folder.rmdir()
        scoped.folder.symlink_to(tmp_path, target_is_directory=True)
    assert scoped.lookup() is None


def test_scan_budget_limits_ambiguity(scoped, monkeypatch):
    path = scoped.folder / NAME
    path.write_bytes(DATA)
    monkeypatch.setattr(files, "_FILE_LIMIT", 0)
    assert scoped.lookup() is None
