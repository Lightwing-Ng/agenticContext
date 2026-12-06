"""Check scope isolation and navigation between independently saved archives.

Code version: v1.0.0-codex.0
"""

from contextlib import closing
import hashlib
from html import unescape
import re
import sqlite3
from urllib.parse import parse_qs, urlsplit

from app.core.wechat_archive import WechatArchiveRepository
from app.web.app import create_app
from tests.test_wechat_reconcile import merge, record, source
from tests.wechat_browser_markup import get_verified_browser_page


def test_related_exports_use_exact_owner_peer_kind_and_source(tmp_path):
    owner = "wxid_account_a"
    native, other = source(owner), source("wxid_account_b")
    merge(tmp_path, [native, other], [record(native), record(other)])
    repo = WechatArchiveRepository(tmp_path)
    with closing(sqlite3.connect(repo.path)) as db, db:
        session = db.execute(
            "SELECT id FROM conversations WHERE partition_id=?", (native["source_id"],)
        ).fetchone()[0]

        def add(partition, account, peer="peer-direct", kind="direct", status="Corroborated export ID"):
            identifier = "wechat:" + hashlib.sha256(partition.encode()).hexdigest()
            key = "account:" + account
            db.execute("INSERT INTO partitions VALUES(?,?,?,?,?,?,?,?)", (
                partition, key, account, "Owner", status, "HTML export", "Saved.zip", ""
            ))
            db.execute("INSERT INTO conversations VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", (
                identifier, partition, key, peer, "Alias from export", kind,
                0, 1, 2, "2025-01-01T09:00:00", "2025-03-01T11:00:00", ""
            ))
            return identifier

        base = "html-" + "a" * 24
        linked = add(base, owner)
        add(base + "-text-completion-v1", owner)
        add("html-" + "b" * 24, "wxid_account_b")
        add("html-" + "c" * 24, owner, peer="unrelated")
        add("html-" + "d" * 24, owner, kind="group")
        add("html-" + "e" * 24, owner, status="Source account unconfirmed")
    primary = repo.query_primary_conversation(session=session)
    assert [row["id"] for row in primary["current"]["archive_copies"]] == [linked]
    app = create_app(tmp_path, computer_use_settings_path=tmp_path / "settings/agent.json",
                     computer_use_runtime_root=tmp_path / "runtime", agent_external_operations_enabled=False)
    try:
        client = app.test_client()
        response = get_verified_browser_page(client, "/browser", query_string={
            "source": "wechat", "view": "text", "account": "account:" + owner,
            "chat_kind": "direct", "session": session, "session_view": "1"
        })
        markup = response.get_data(as_text=True)
        details = re.search(r'<details class="ui-collapse wechat-archive-copies">(.*?)</details>', markup, re.S)
        assert details and "Alias from export" in details[1] and "Saved.zip" in details[1]
        links = [unescape(url) for url in re.findall(r'href="([^"]+)"', details[1])]
        assert len(links) == 1
        params = parse_qs(urlsplit(links[0]).query)
        assert params["session"] == [linked] and params["account"] == ["account:" + owner]
        target = get_verified_browser_page(client, links[0])
        assert target.status_code == 200
        assert session in target.get_data(as_text=True)
    finally:
        app.extensions["runtime_shutdown"]()
