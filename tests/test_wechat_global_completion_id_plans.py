"""Global completion ID batches probe the two scoped message layers by primary key.

Code version: v1.0.0-codex.0
"""

from contextlib import closing
import sqlite3

from app.core import wechat_completion_selection as selection
from app.core import wechat_macos_recovery_bank as bank
from tests import test_wechat_media_event_global_timeline as media
from tests import test_wechat_macos_recovery_bank as bank_fixtures


global_media_store = media.global_media_store
placeholder_store = media.placeholder_store
mac_archive = bank_fixtures.mac_archive
bank_archive = bank_fixtures.bank_archive


def _assert_bounded_lookup(connection, messages, alias):
    with selection.BoundedActiveSelection(connection, messages) as active:
        sql = active._replacement_query(selection.ENTRY_BATCH_SIZE)
        ids = [f"absent-{i}" for i in range(selection.ENTRY_BATCH_SIZE)]
        plan = [row[3] for row in connection.execute("EXPLAIN QUERY PLAN " + sql, ids)]
        assert any(f"SEARCH {alias} USING INDEX sqlite_autoindex_messages_1 (id=?)" in line
                   for line in plan), plan
        assert not any(line.startswith(f"SEARCH {alias} USING INDEX message_conversation_time")
                       for line in plan), plan


def test_global_media_lookups_do_not_walk_every_conversation_per_batch(global_media_store):
    connection, (_, messages, status) = media._attach(global_media_store, legacy=False)
    with closing(connection):
        assert status == "ready"
        _assert_bounded_lookup(connection, messages, "e")


def test_global_bank_lookups_do_not_walk_every_conversation_per_batch(bank_archive):
    bank_fixtures._publish(bank_archive)
    with closing(sqlite3.connect(bank_archive.history.as_uri() + "?mode=ro&immutable=1", uri=True)) as connection:
        connection.row_factory = sqlite3.Row
        _, messages, status = bank.attach_mac_recovery_bank(
            connection, bank_archive.history, "main.conversations", "main.messages",
        )
        assert status == "ready"
        _assert_bounded_lookup(connection, messages, "b")
