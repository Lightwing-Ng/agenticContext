"""Resolve explicitly targeted archive recalls once per verified conversation.

Code version: v1.2.0-codex.0
"""

from collections import OrderedDict
from itertools import batched
import json
from threading import Lock

from .wechat_group_membership import _verified_account
from .wechat_recall_notices import recall_notice
from .wechat_recall_originals import _TABLE, _verified_source, retained_recall_originals


_CACHE = OrderedDict()
_CACHE_LOCK = Lock()
_SCOPE_LOCKS = tuple(Lock() for _ in range(16))
_MAX_CACHED_PAIRS = 32_768


def _notice_ids(connection, session, layers):
    tables = ["main.messages"]
    if "macos_recovery_bank_validated" in layers:
        tables.append("macos_recovery_bank.messages")
    if "macos_recovery_validated" in layers:
        tables.append("temp.macos_recovery_messages")
    if "ipad_timeline_messages" in layers:
        tables.extend(("ipad_data.messages", "ipad_data.repairs"))
    # These indexed conversation ranges contain the rows whose native source
    # the recall resolver can authenticate. Apply the full parser to accepted
    # rows only, including older archives which retained the XML as text.
    for table in tables:
        yield from (row[0] for row in connection.execute(
            f"SELECT id FROM {table} WHERE conversation_id=? "
            """AND instr(provenance,'"system_text"')>0 """
            "AND (instr(provenance,'newmsgid')>0 OR instr(text,'newmsgid')>0)",
            (session,),
        ))


def _targets(connection, table, conversation, layers):
    session, owner = conversation["id"], conversation["account_id"]
    partition = None
    snapshots = {}
    for batch in batched(_notice_ids(connection, session, layers), 128):
        marks = ",".join("?" for _ in batch)
        rows = connection.execute(
            f"SELECT * FROM {table} WHERE +conversation_id=? AND id IN ({marks})",
            (session, *batch),
        )
        for row in rows:
            try:
                proof = json.loads(row["provenance"])
            except (ValueError, TypeError):
                continue
            event = recall_notice(row["text"], proof, peer_id=conversation["peer_id"])
            if not event or not event["target_server_id"]:
                continue
            if partition is None:
                partition = connection.execute(
                    "SELECT * FROM main.partitions WHERE id=? AND account_id=?",
                    (conversation["partition_id"], owner),
                ).fetchone()
                if partition is None:
                    return
            if _verified_source(connection, dict(row), proof, conversation, partition, snapshots):
                yield {"message_id": row["id"], "target_server_id": event["target_server_id"]}


def cached_recall_pairs(connection, table, conversation, verified_events, evidence, resolve):
    """Resolve once per pinned archive scope and caller-supplied evidence identity.

    The caller includes any live revision or other source-specific inputs in
    the hashable evidence key. An unpinned scope returns None without probing.
    """
    if not _TABLE.fullmatch(table):
        raise ValueError("Recall pairs require a validated timeline table.")
    conversation = dict(conversation)
    owner = _verified_account(conversation)
    if (
        not owner or not conversation.get("peer_id") or not verified_events
        or verified_events.get("session") != conversation["id"]
        or verified_events.get("status") not in {"ready", "built"}
        or not verified_events.get("fingerprint")
    ):
        return None
    layers = dict(connection.execute(
        "SELECT name,sql FROM temp.sqlite_master WHERE (type='view' AND name!='live_timeline') "
        "OR name IN ('macos_recovery_bank_validated','macos_recovery_validated') ORDER BY name"
    ))
    key = (
        owner, conversation["peer_id"], conversation["id"], conversation["partition_id"], table,
        verified_events["fingerprint"], verified_events["display_count"], tuple(layers.items()), evidence,
    )
    with _SCOPE_LOCKS[hash(key) % len(_SCOPE_LOCKS)]:
        with _CACHE_LOCK:
            if key in _CACHE:
                _CACHE.move_to_end(key)
                return dict(_CACHE[key])
        pairs = resolve(layers)
        with _CACHE_LOCK:
            _CACHE[key] = pairs
            while len(_CACHE) > 64 or sum(map(len, _CACHE.values())) > _MAX_CACHED_PAIRS:
                _CACHE.popitem(last=False)
        return dict(pairs)


def archived_recall_targets(connection, archived_table, conversation, verified_events):
    """Pin authenticated notice targets independently of changing Live originals."""
    def resolve(layers):
        targets = {}
        for event in _targets(connection, archived_table, conversation, layers):
            notice = event["message_id"]
            server = event["target_server_id"]
            if targets.setdefault(notice, server) != server:
                targets[notice] = None
        return targets

    targets = cached_recall_pairs(
        connection, archived_table, conversation, verified_events, ("archived_targets",), resolve,
    ) or {}
    return [
        {"message_id": notice, "target_server_id": server}
        for notice, server in targets.items() if server
    ]


def archived_recall_pairs(connection, archived_table, conversation, verified_events):
    """Resolve an archive with no Live overlay using its own publication pin."""
    targets = archived_recall_targets(connection, archived_table, conversation, verified_events)
    if not targets:
        return {}

    def resolve(_layers):
        pairs = {}
        for batch in batched(targets, 1000):
            pairs.update(retained_recall_originals(connection, archived_table, conversation, batch))
        return pairs

    return cached_recall_pairs(
        connection, archived_table, conversation, verified_events, ("archived",), resolve,
    ) or {}
