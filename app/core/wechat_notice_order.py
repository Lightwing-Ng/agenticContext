"""Order undated HTML system rows without assigning a timestamp to an export.

Code version: v1.0.0-codex.0
"""

from collections import Counter, defaultdict
from itertools import groupby
import json

from .wechat_live_store import _TABLE
from .wechat_macos_recovery import mark_mac_recovery_rows, validated_recovery_receipt
from .wechat_recall_notices import recall_notice


def _source_position(row):
    try:
        proof = json.loads(row["provenance"])
    except (ValueError, TypeError):
        return None
    if not isinstance(proof, dict):
        return None
    snapshot, position = proof.get("source_snapshot"), proof.get("source_order")
    locator = proof.get("locator")
    if (
        type(snapshot) is not int or type(position) is not int or position < 1
        or position != row["ordinal"] or not isinstance(locator, dict)
        or locator.get("message_ordinal") != position
        or not row["time_sort"] and proof.get("text_extraction_kind") != "system_text"
    ):
        return None
    return snapshot, position


def _export_runs(connection, session):
    """Read only unclocked notices and their immediate source neighbors."""
    fields = "SELECT id,ordinal,time_sort,direction,text,provenance FROM main.messages WHERE conversation_id=? "
    notices = {}
    for row in connection.execute(
        fields + "AND time_sort=0 AND timestamp_value='' AND direction='unknown'", (session,),
    ):
        key = _source_position(row)
        if key:
            notices[key] = None if key in notices else row
    if not notices:
        return
    edges = {n + offset for _, n in notices for offset in (-1, 1)}
    dated = {}
    for row in connection.execute(
        fields + "AND time_sort!=0 AND ordinal IN (SELECT value FROM json_each(?))",
        (session, json.dumps(sorted(edges))),
    ):
        key = _source_position(row)
        if key:
            dated[key] = None if key in dated else row

    keys = sorted(key for key, row in notices.items() if row is not None)
    for _, run in groupby(enumerate(keys), lambda pair: (pair[1][0], pair[1][1] - pair[0])):
        positions = [key for _, key in run]
        snapshot, start = positions[0]
        left = dated.get((snapshot, start - 1))
        right = dated.get((snapshot, positions[-1][1] + 1))
        if left and right and left["time_sort"] > right["time_sort"]:
            continue
        if left or right:
            yield left, [notices[key] for key in positions], right


def _matching_notices(connection, table, current, left, notices, right):
    """Require a unique, authenticated Mac notice bracketed by the same two messages."""
    if (
        not left or not right or left["time_sort"] >= right["time_sort"]
        or current["identity_status"] != "Corroborated export ID"
        or left["direction"] == "unknown" or right["direction"] == "unknown"
    ):
        return {}
    rows = [dict(row) for row in connection.execute(
        f"SELECT id,time_sort,direction,text,provenance FROM {table} WHERE conversation_id=? "
        "AND time_sort BETWEEN ? AND ? AND (direction='unknown' OR time_sort IN (?,?)) LIMIT 65",
        (current["id"], left["time_sort"], right["time_sort"], left["time_sort"], right["time_sort"]),
    )]
    if len(rows) > 64:
        return {}
    mark_mac_recovery_rows(connection, rows)
    anchors = set()
    candidates = defaultdict(list)
    for row in rows:
        receipt = validated_recovery_receipt(row)
        if (
            not receipt or receipt.get("session_id") != current["id"]
            or receipt.get("account_id") != current["account_id"] or receipt.get("peer_id") != current["peer_id"]
            or receipt.get("authenticated_pages") is not True or receipt.get("integrity_check") != "ok"
        ):
            continue
        shard, local = receipt.get("database_relative_path"), receipt.get("local_id")
        if not isinstance(shard, str) or not shard or type(local) is not int:
            continue
        proof = json.loads(row["provenance"])
        if proof.get("text_extraction_kind") == "plain_text":
            for side, anchor in ((-1, left), (1, right)):
                if all(row[key] == anchor[key] for key in ("time_sort", "text", "direction")):
                    anchors.add((side, shard, local))
        elif (
            proof.get("text_extraction_kind") == "system_text" and proof.get("message_type") == 10000
            and left["time_sort"] < row["time_sort"] < right["time_sort"]
            and not recall_notice(row["text"], proof, peer_id=current["peer_id"])
        ):
            candidates[row["text"]].append((shard, local, row["id"]))
    counts = Counter(row["text"] for row in notices)
    result = {}
    for row in notices:
        matches = candidates[row["text"]]
        if counts[row["text"]] == len(matches) == 1:
            shard, local, identifier = matches[0]
            if (-1, shard, local - 1) in anchors and (1, shard, local + 1) in anchors:
                result[row["id"]] = identifier
    return result


def notice_order_table(connection, table, current):
    """Build a compact pagination view. Read every visible source row from the original table."""
    if current["source_label"] != "HTML export" or not current["partition_id"].startswith("html-"):
        return table, {}
    if not _TABLE.fullmatch(table):
        raise ValueError("Invalid notice timeline.")
    order, aliases = {}, {}
    for left, notices, right in _export_runs(connection, current["id"]):
        aliases.update(_matching_notices(connection, table, current, left, notices, right))
        anchor = left or right
        for row in notices:
            order[row["id"]] = anchor["time_sort"]
            if row["id"] in aliases:
                # The dated match sits strictly between both source neighbors.
                # Keep later undated notices on its far side in export order.
                anchor = right
    if not order:
        return table, {}
    connection.execute("CREATE TEMP TABLE notice_positions(id TEXT PRIMARY KEY,clock REAL,preferred TEXT) WITHOUT ROWID")
    connection.executemany(
        "INSERT INTO temp.notice_positions VALUES(?,?,?)",
        ((key, clock, aliases.get(key)) for key, clock in order.items()),
    )
    connection.execute(
        "CREATE TEMP VIEW notice_order AS SELECT m.id,m.conversation_id,m.ordinal,m.search_text,"
        f"coalesce(p.clock,m.time_sort) AS time_sort FROM {table} m "
        "LEFT JOIN temp.notice_positions p ON p.id=m.id WHERE p.preferred IS NULL"
    )
    return "temp.notice_order", aliases
