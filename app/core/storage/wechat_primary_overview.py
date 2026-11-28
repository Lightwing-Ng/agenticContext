"""Read the primary WeChat overview without attaching supplemental timelines.

Code version: v1.0.0-codex.0
"""

from contextlib import closing
import sqlite3

from .. import wechat_browser_snapshot as snapshot
from ..wechat_archive import WechatArchiveRepository
from .wechat_summary_read import (
    ACCOUNT_SUMMARY_KINDS,
    _MAX_PRIMARY_ACCOUNTS,
    _PARTITION_FIELDS,
    _page,
    _primary_account_summary_pin,
    _primary_partitions,
)


def read_primary_overview(root, *, sort, page, chat_kind="all"):
    """List bounded primary summaries attributed to their exact stored partition."""
    if chat_kind not in ACCOUNT_SUMMARY_KINDS:
        return None
    history = WechatArchiveRepository(root).path
    try:
        pin = _primary_account_summary_pin(root)
        with closing(sqlite3.connect(
            history.resolve().as_uri() + "?mode=ro&immutable=1", uri=True,
        )) as connection:
            connection.execute("PRAGMA query_only=ON")
            native = _primary_partitions(connection)
            partitions = {}
            byte_count = 0
            for index, row in enumerate(connection.execute(
                "SELECT account_key,account_label,identity_status,account_id,id,source_label,source_file "
                "FROM main.partitions ORDER BY account_label COLLATE NOCASE,id LIMIT ?",
                (_MAX_PRIMARY_ACCOUNTS + 1,),
            )):
                if index == _MAX_PRIMARY_ACCOUNTS:
                    return None
                key, _, status, _, partition_id = row[:5]
                if status == "Verified archive ID" and (
                    key not in native or native[key][4] != partition_id
                ):
                    continue
                byte_count += len(snapshot._json(row))
                partitions[partition_id] = row
            if not partitions or byte_count > snapshot.MAX_SNAPSHOT_BYTES:
                return None

            kind_filter = "" if chat_kind == "all" else " WHERE c.kind=?"
            parameters = () if chat_kind == "all" else (chat_kind,)
            columns = ",".join("c." + column for column in snapshot._COLUMNS[:-1])
            rows = []
            for index, raw in enumerate(connection.execute(
                f"SELECT {columns},'' FROM main.conversations c JOIN main.partitions p "
                "ON p.id=c.partition_id AND p.account_key=c.account_key"
                + kind_filter + " LIMIT ?", (*parameters, snapshot.MAX_ROWS + 1),
            )):
                if index == snapshot.MAX_ROWS:
                    return None
                row = list(raw)
                if row[1] not in partitions:
                    continue
                if not snapshot._valid_row(row):
                    return None
                byte_count += len(snapshot._json(row))
                if byte_count > snapshot.MAX_SNAPSHOT_BYTES:
                    return None
                rows.append(row)

        partition_rows = tuple(partitions.values())
        options = tuple(dict(zip(_PARTITION_FIELDS[:5], row[:5], strict=True)) for row in partition_rows)
        manifest = {
            "partitions": partition_rows, "account_options": options,
            "resource_status": "absent", "resource_index_accounts": None,
        }
        result = _page(
            root, "", chat_kind, sort, page, rows, manifest, {}, {},
            previous=False, primary_only=True,
        )
        if _primary_account_summary_pin(root) == pin:
            return result
    except (OSError, ValueError, TypeError, RecursionError, sqlite3.DatabaseError):
        pass
    return None
