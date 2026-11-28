"""Primary overview preserves verified and source-only partition boundaries.

Code version: v1.0.0-codex.0
"""

from contextlib import closing
import hashlib
import sqlite3

from app.core.storage.wechat_primary_overview import read_primary_overview
from app.core.wechat_archive import _SCHEMA, wechat_archive_path


def test_primary_overview_matches_partition_and_account_without_opening_message_bodies(tmp_path):
    owner = "wxid_synthetic_primary_overview"
    native = "ios-" + hashlib.md5(owner.encode(), usedforsecurity=False).hexdigest()
    native_key = "account:" + owner
    export_key = "account:wxid_synthetic_export_only"
    unknown_key = "source:xlsx-1"
    history = wechat_archive_path(tmp_path)
    history.parent.mkdir(parents=True)

    def conversation(index, partition, account, kind):
        return (
            f"wechat:{index:064x}", partition, account, None, f"Chat {index:04d}", kind,
            1, index, index, "", "", "Private synthetic message body",
        )

    with closing(sqlite3.connect(history)) as source, source:
        source.executescript(_SCHEMA)
        source.executemany("INSERT INTO partitions VALUES(?,?,?,?,?,?,?,?)", (
            (native, native_key, owner, "Native", "Verified archive ID", "iPhone", "a", "a"),
            ("export", export_key, "wxid_synthetic_export_only", "Export", "Corroborated export ID", "HTML", "b", "b"),
            ("xlsx-1", unknown_key, None, "Unknown", "Source account unconfirmed", "Spreadsheet", "c", "c"),
        ))
        source.executemany("INSERT INTO conversations VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", (
            *(conversation(index, native, native_key, "direct") for index in range(1, 102)),
            conversation(102, "export", export_key, "group"),
            conversation(103, "xlsx-1", unknown_key, "unclassified"),
            conversation(104, native, unknown_key, "direct"),
        ))

    page = read_primary_overview(tmp_path, sort="newest", page=1)
    assert page.messaging["primary_archive_only"]
    assert page.messaging["message_count"] == page.conversation_count == 103
    assert page.page_size == len(page.sessions) == 100
    assert page.total_pages == 2
    assert not page.items
    assert not any(row.latest_message for row in page.sessions)
    unknown, exported = page.sessions[:2]
    assert unknown.messaging["account_key"] == unknown_key
    assert unknown.messaging["account_id"] is None
    assert unknown.messaging["identity_status"] == "Source account unconfirmed"
    assert exported.messaging["account_key"] == export_key
    assert exported.messaging["identity_status"] == "Corroborated export ID"
    assert {option["key"] for option in page.messaging["account_options"]} == {
        native_key, export_key, unknown_key,
    }
    groups = read_primary_overview(tmp_path, sort="name", page=1, chat_kind="group")
    assert groups.sessions == (exported,)
    page_two = read_primary_overview(tmp_path, sort="oldest", page=10)
    assert page_two.current_page == 2
    assert len(page_two.sessions) == 3
    assert not (history.parent / "browser_cache").exists()
