"""Collect scoped video-envelope observations from authenticated Mac message shards.

Code version: v1.0.0-codex.0
"""

from __future__ import annotations

import hashlib
from itertools import chain

from . import wechat_macos_recovery as recovery
from . import wechat_macos_recovery_bank as bank
from .wechat_contacts import classify_wechat_identifier
from .wechat_mac_refresh_projection import (
    MAX_ARCHIVE_ANCHOR_ROWS,
    _table,
    is_native_server_id,
    prepare_source_context,
)
from .wechat_mac_refresh_source import (
    _DATABASE,
    RefreshError,
    matches_native_account_directory,
)
from .wechat_text import _Budget, _parse_xml, extract_wechat_text
from .wechat_wcdb import (
    WCDBBackendUnavailableError,
    WCDBDecodeError,
    infer_wcdb_compression_marker,
)
from .wechat_wcdb_compat import decode_wcdb_text_compatible


_BODY_LIMIT = 256 * 1024
_NEARBY_SECONDS = 30
_PERSONAL_NAMES = {"wxid_username", "legacy_username_candidate"}
_NATIVE_NAMES = _PERSONAL_NAMES | {"openim_username", "official_username", "service_username"}
# This token can veto a secondary attribution. It is never a displayable account.
UNRESOLVED_NATIVE_SENDER = "unresolved:native-sender"


def _personal_account(value):
    if not isinstance(value, str) or len(value) > 128:
        return ""
    category = classify_wechat_identifier(value)["category"]
    return value if category in _PERSONAL_NAMES else ""


def _body(sql_row):
    value, marker = sql_row
    if not isinstance(value, (str, bytes)):
        return ""
    try:
        if marker is None:
            try:
                marker = infer_wcdb_compression_marker(value)
            except WCDBBackendUnavailableError:
                # A markerless Zstd frame reached a runtime without its decoder.
                # The compatible decoder independently rejects dictionary frames.
                marker = 5
        return decode_wcdb_text_compatible(value, marker, limit=_BODY_LIMIT)
    except (WCDBDecodeError, WCDBBackendUnavailableError):
        return ""


def _media_account(raw):
    root = _parse_xml(raw, _Budget()) if raw else None
    if root is None or root.tag != "msg":
        return ""
    videos = root.findall("videomsg")
    if len(videos) != 1 or sum(1 for _ in root.iter("videomsg")) != 1:
        return ""
    return _personal_account(videos[0].get("fromusername"))


def _receipt(database, owner, table):
    if not matches_native_account_directory(owner, database.account_directory):
        raise RefreshError("The authenticated video source belongs to another account.")
    source = database.source
    recovery._validate_source({**source, "table": table})
    relative = source["database_relative_path"]
    source_digest = hashlib.sha256((owner + "\0" + relative).encode()).hexdigest()
    snapshot_digest = hashlib.sha256(
        (source["main_sha256"] + source["wal_sha256"]).encode()
    ).hexdigest()
    if (
        not _DATABASE.fullmatch(relative)
        or source["source_id"] != "macos-refresh-" + source_digest[:32]
        or source["snapshot_id"] != "committed-" + snapshot_digest
    ):
        raise RefreshError("The video source receipt differs from its authenticated scope.")
    return {
        key: source[key] for key in (
            "source_id", "snapshot_id", "database_relative_path", "main_sha256", "wal_sha256"
        )
    }


def _content_query(connection, table):
    layout = connection.execute(f'PRAGMA table_info("{table}")').fetchall()
    columns = {row[1].lower() for row in layout}
    required = {
        "local_id", "server_id", "real_sender_id", "local_type", "create_time", "message_content"
    }
    if (
        not required.issubset(columns)
        or [(row[1], row[2].upper()) for row in layout if row[5]] != [("local_id", "INTEGER")]
    ):
        raise RefreshError("A native video table has an unsupported schema.")
    marker = (
        "COALESCE(WCDB_CT_message_content, -1)" if "wcdb_ct_message_content" in columns else "NULL"
    )
    return (
        "SELECT CASE WHEN length(CAST(message_content AS BLOB)) <= ? THEN message_content END, "
        f'{marker} FROM "{table}" WHERE local_id=?'
    )


def _video_neighbors(connection, table, check_cancel):
    # An intervening event of any kind breaks adjacency. Sorting thin coordinates
    # once avoids a time-range scan for each video on tables without a clock index.
    rows = connection.execute(
        f'SELECT local_id, server_id, local_type, create_time, real_sender_id FROM "{table}" '
        "ORDER BY create_time, local_id"
    )
    earlier_time = prior = current = None
    for index, following in enumerate(chain(rows, (None,))):
        if check_cancel and index % 1024 == 0:
            check_cancel()
        if current is not None and current["local_type"] == 43:
            yield earlier_time, prior, current, following["create_time"] if following else None
        earlier_time = prior["create_time"] if prior else None
        prior, current = current, following


def iter_video_media_evidence(database, scope, *, check_cancel=None, context=None):
    """Yield independent XML account observations, including contradictory native authors.

    A native-only observation or unresolved nonempty native mapping can veto
    another source's candidate. The sentinel never names a sender.
    The neighbor flag describes two events in this room and committed shard.
    It requires a distinct, immediately preceding, independently authored text.
    Neither the XML field nor chronological agreement identifies the video sender.
    """
    if check_cancel:
        check_cancel()
    if scope.kind != "group" or not scope.peer_id.endswith(("@chatroom", "@im.chatroom")):
        return
    table = _table(scope.peer_id)
    source = _receipt(database, scope.account_id, table)
    context = context or prepare_source_context(scope.account_id, database)
    context.require_current(database, scope.account_id)
    if table not in context.tables:
        return
    connection = database.connection
    peer_row = context.peer_rows.get(scope.peer_id)
    bank._checked_name_row(peer_row, expected_user=scope.peer_id)
    if len(connection.execute(
        "SELECT rowid FROM Name2Id WHERE user_name=? LIMIT 2", (scope.peer_id,)
    ).fetchall()) != 1:
        raise RefreshError("The native video conversation has an ambiguous peer mapping.")
    content_query = _content_query(connection, table)
    if not connection.execute(f'SELECT 1 FROM "{table}" WHERE local_type=43 LIMIT 1').fetchone():
        return
    if connection.execute(f'SELECT count(*) FROM "{table}"').fetchone()[0] > MAX_ARCHIVE_ANCHOR_ROWS:
        raise RefreshError("The native video conversation exceeds its bounded row budget.")
    checked_names = {}

    def read_body(local_id):
        return _body(connection.execute(content_query, (_BODY_LIMIT, local_id)).fetchone())

    def native_name(sender_id):
        if sender_id is None or type(sender_id) is int and sender_id == 0:
            return ""
        if type(sender_id) is not int or sender_id < 1:
            return UNRESOLVED_NATIVE_SENDER
        if sender_id in checked_names:
            return checked_names[sender_id]
        name_row = context.names.get(sender_id)
        if name_row is not None and name_row["user_name"] == "":
            return ""
        try:
            name = bank._checked_name_row(name_row, expected_row=sender_id)["user_name"]
        except ValueError:
            return UNRESOLVED_NATIVE_SENDER
        if (
            len(name) <= 128
            and classify_wechat_identifier(name)["category"] in _NATIVE_NAMES
            and len(connection.execute(
                "SELECT rowid FROM Name2Id WHERE user_name=? LIMIT 2", (name,)
            ).fetchall()) == 1
        ):
            checked_names[sender_id] = name
        else:
            checked_names[sender_id] = UNRESOLVED_NATIVE_SENDER
        return checked_names[sender_id]

    for earlier_time, prior, row, next_time in _video_neighbors(connection, table, check_cancel):
        timestamp = row["create_time"]
        server = str(row["server_id"])
        if not (is_native_server_id(server) and bank._exact_epoch(timestamp) and row["local_id"] > 0):
            continue
        candidate = _media_account(read_body(row["local_id"]))
        native_sender = native_name(row["real_sender_id"])
        if not candidate and not native_sender:
            continue
        previous = prior["create_time"] if prior else None
        nearby = False
        if (
            candidate
            and native_sender != UNRESOLVED_NATIVE_SENDER
            and bank._exact_epoch(previous)
            and 0 < timestamp - previous <= _NEARBY_SECONDS
            and previous != earlier_time
            and timestamp != next_time
            and prior["local_type"] == 1
            and prior["local_id"] > 0
            and is_native_server_id(str(prior["server_id"]))
            and str(prior["server_id"]) != server
            and native_name(prior["real_sender_id"]) == candidate
        ):
            body = read_body(prior["local_id"])
            for prefix in (candidate + ":\r\n", candidate + ":\n"):
                if body.startswith(prefix):
                    body = body[len(prefix):]
                    break
            nearby = bool(extract_wechat_text(1, body))
        yield {
            "account_id": scope.account_id,
            "peer_id": scope.peer_id,
            "server_id": server,
            "unix_timestamp": timestamp,
            "message_type": 43,
            "media_account_id": candidate,
            "native_sender_id": native_sender,
            "nearby_sender_agrees": nearby,
            "source": {**source, "local_id": row["local_id"]},
        }
    context.require_current(database, scope.account_id)
    if check_cancel:
        check_cancel()
