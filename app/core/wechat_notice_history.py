"""On-demand, source-pinned pages of saved WeChat departures and recalls.

Code version: v1.1.0-codex.0
"""

from collections import OrderedDict
from contextlib import closing
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import re
import sqlite3
from threading import Lock

from .wechat_archive import WechatArchiveRepository
from .wechat_conversation_events import _inputs
from .wechat_group_membership import _verified_account, group_departure_notice
from .wechat_recall_notices import recall_notice

_PAGE_SIZE = 50
_ROW_WINDOW = 2048
_CACHE = OrderedDict()
_CACHE_LOCK = Lock()
_SESSION = re.compile(r"wechat:[0-9a-f]{64}")
_DIGEST = re.compile(r"[0-9a-f]{64}")
# Coalesce concurrent reads for the same page; unrelated readers use other locks.
_LOCKS = tuple(Lock() for _ in range(16))


class NoticeHistoryChanged(RuntimeError):
    """The published sources changed or are not available for a consistent read."""


class NoticeSourcesPending(RuntimeError):
    """The selected conversation may exist in sources awaiting verification."""


def _snapshot(repository, session, *, through=None):
    from .wechat_live_store import session_read_pin

    try:
        inputs = _inputs(repository, require_contacts=False)
        live = session_read_pin(repository.path, session, through=through)
    except (OSError, ValueError) as error:
        raise NoticeHistoryChanged("Saved sources are being updated.") from error
    # Routing an earlier original into this room leaves the maximum sequence unchanged.
    revision = (live.database, live.sequence, live.rows, live.media_revision, live.locator_revision)
    digest = hashlib.sha256(json.dumps([session, inputs, revision], sort_keys=True).encode()).hexdigest()
    return digest, live


def _page(connection, table, conversation, before, archived_table="main.messages"):
    from .wechat_history_browser import _system_notice_display_text
    from .wechat_live_store import has_direct_projection
    from .wechat_message_recall_status import can_match_replacement, visible_recall_pairs
    from .wechat_recall_originals import _verified_source, retained_recall_originals

    session = conversation["id"]
    projected = table == "temp.live_timeline" and has_direct_projection(connection)
    args = [session]
    boundary = ""
    if before:
        position = connection.execute(
            f"SELECT time_sort,ordinal,id FROM {table} WHERE conversation_id=? AND id=?",
            (session, before),
        ).fetchone()
        if position is None:
            raise ValueError("Unknown notice cursor.")
        boundary = " AND (m.time_sort,m.ordinal,m.id)<(?,?,?)"
        args.extend(position)
    # Fetch compact coordinates first. An empty section of a very large room
    # costs at most one window, and the cursor includes rows with no usable clock.
    positions = connection.execute(
        f"SELECT m.id FROM {table} m WHERE m.conversation_id=?" + boundary
        + " ORDER BY m.time_sort DESC,m.ordinal DESC,m.id DESC LIMIT ?",
        [*args, _ROW_WINDOW + 1],
    ).fetchall()
    ids = [row[0] for row in positions[:_ROW_WINDOW]]
    events = []
    live_notices = {}
    snapshots = {}
    partition = None
    cursor = ids[-1] if len(positions) > _ROW_WINDOW else ""
    for start in range(0, len(ids), 128):
        batch = ids[start:start + 128]
        marks = ",".join("?" for _ in batch)
        # Bind literal IDs for index pushdown through compound source views.
        # Unary + keeps SQLite from preferring a full conversation index walk
        # for every ID batch. The bound session and stored IDs are both text.
        rows = {row["id"]: row for row in connection.execute(
            f"SELECT m.* FROM {table} m "
            f"WHERE +m.conversation_id=? AND m.id IN ({marks}) "
            """AND (instr(m.quality_flags,'"system_notice"')>0 OR instr(m.provenance,'"system_text"')>0)""",
            (session, *batch),
        )}
        for offset, identifier in enumerate(batch, start):
            row = rows.get(identifier)
            if row is None:
                continue
            proof = json.loads(row["provenance"])
            text = row["text"]
            recall = recall_notice(text, proof, peer_id=conversation["peer_id"])
            target = ""
            if recall:
                if recall["target_server_id"] and conversation.get("account_id"):
                    if partition is None:
                        partition = connection.execute(
                            "SELECT * FROM main.partitions WHERE id=? AND account_id=?",
                            (conversation["partition_id"], conversation["account_id"]),
                        ).fetchone()
                    if _verified_source(connection, dict(row), proof, conversation, partition, snapshots):
                        target = recall["target_server_id"]
                if table == "temp.live_timeline" and (
                    target or (_verified_account(conversation) and can_match_replacement(recall, proof, text)
                               and proof.get("server_id"))
                ):
                    live_notices[identifier] = str(proof.get("server_id") or "")
                kind = "recalled"
                text = _system_notice_display_text(text, peer_id=conversation["peer_id"])
            else:
                departure = group_departure_notice(text, conversation, proof)
                if departure is None:
                    continue
                kind, text = departure["kind"], departure["text"]
            events.append({
                "message_id": identifier, "kind": kind, "text": text,
                "timestamp_value": row["timestamp_value"], "timestamp_label": row["timestamp_label"],
                "target_server_id": target,
                "original_message_id": "",
            })
            if len(events) == _PAGE_SIZE:
                cursor = identifier if offset + 1 < len(positions) else ""
                break
        if len(events) == _PAGE_SIZE:
            break
    if live_notices or (projected and any(event["kind"] == "recalled" for event in events)):
        # An exported alias carries no Live proof of its own. For native
        # rooms, probe only the notice servers on this page. In both cases,
        # reconcile explicit targets from both sources before linking a row.
        targets = [{"message_id": event["message_id"], "target_server_id": event["target_server_id"]}
                   for event in events if event["target_server_id"]]
        pairs = visible_recall_pairs(
            connection, archived_table, table, conversation,
            replacement_servers=None if projected else set(live_notices.values()), page_targets=targets,
        )
        originals = pairs if projected else {key: pairs[key] for key in live_notices if key in pairs}
    else:
        originals = retained_recall_originals(connection, table, conversation, events)
    for event in events:
        event["original_message_id"] = originals.get(event["message_id"], "")
    return events, cursor


def _cached(key):
    with _CACHE_LOCK:
        result = _CACHE.get(key)
        if result is not None:
            _CACHE.move_to_end(key)
        return result


def _remember(key, result):
    if sum(len(event["text"].encode()) for event in result["events"]) <= 512 * 1024:
        with _CACHE_LOCK:
            _CACHE[key] = result
            if len(_CACHE) > 32:
                _CACHE.popitem(last=False)


def _read(root, session, before, pin, full, expected):
    from .wechat_live_store import LiveReadSourceChanged, live_timeline
    from .wechat_notice_sources import notice_tables

    digest, read_pin = pin
    repository = WechatArchiveRepository(root)
    uri = repository.path.resolve().as_uri() + "?mode=ro&immutable=1"
    with closing(sqlite3.connect(uri, uri=True)) as connection:
        connection.row_factory = sqlite3.Row
        conversations, messages, status = notice_tables(repository, connection, session, full=full)
        # Verification can finish between two reads without rewriting the source
        # files. Bind the cursor to the layers actually visible to this reader.
        layers = [row[0] for row in connection.execute(
            "SELECT name FROM temp.sqlite_master WHERE type IN ('table','view') ORDER BY name"
        )]
        generation = hashlib.sha256(json.dumps([digest, messages, status, layers, full]).encode()).hexdigest()
        if expected and generation != expected:
            raise NoticeHistoryChanged("The available sources changed. Reopen the notice history.")
        complete = status in {"ready", "absent"}
        partial_key = (root, session, before, pin, full, generation)
        if not complete:
            saved = _cached(partial_key)
            if saved is not None:
                return saved
        row = connection.execute(
            f"SELECT c.id,c.title,c.peer_id,c.kind,c.account_key,c.partition_id,p.account_id,"
            f"p.identity_status FROM {conversations} c JOIN main.partitions p ON p.id=c.partition_id "
            "WHERE c.id=? AND p.account_key=c.account_key", (session,),
        ).fetchone()
        if row is None:
            if not complete:
                raise NoticeSourcesPending("Supplemental sources still require verification.")
            return None
        conversation = dict(row)
        try:
            timeline = live_timeline(connection, repository.path, messages, conversation, read_pin=read_pin)
        except LiveReadSourceChanged as error:
            raise NoticeHistoryChanged("Saved sources changed during the read.") from error
        events, cursor = _page(connection, timeline, conversation, before, messages)
    # The query was pinned before opening the timeline. Newer commits cannot
    # affect it, but a replaced database or a rerouted earlier row can.
    if pin != _snapshot(repository, session, through=read_pin.sequence):
        raise NoticeHistoryChanged("Saved sources changed during the read.")
    result = {
        "conversation": conversation, "coverage": "complete" if complete else "partial",
        "events": events, "next_before": cursor, "snapshot": generation,
    }
    if not complete:
        _remember(partial_key, result)
    return result


def notice_history(local_store_root, session, *, before="", snapshot="", full=False):
    """Open one conversation on demand. Continuations refer to the same publication."""
    if not isinstance(session, str) or not _SESSION.fullmatch(session):
        raise ValueError("Invalid conversation.")
    if bool(before) != bool(snapshot) or any(
        not isinstance(value, str) or (value and not _DIGEST.fullmatch(value)) for value in (before, snapshot)
    ):
        raise ValueError("Invalid notice cursor.")
    root = Path(local_store_root).absolute()
    repository = WechatArchiveRepository(root)
    if not repository.path.exists():
        return None
    pin = _snapshot(repository, session)
    key = (root, session, before, pin, full)
    with _LOCKS[hash(key) % len(_LOCKS)]:
        result = _cached(key)
        if result is None:
            result = _read(root, session, before, pin, full, snapshot)
            if result is not None and result["coverage"] == "complete":
                _remember(key, result)
    if snapshot and result is not None and result["snapshot"] != snapshot:
        raise NoticeHistoryChanged("The available sources changed. Reopen the notice history.")
    if _snapshot(repository, session, through=pin[1].sequence) != pin:
        raise NoticeHistoryChanged("Saved sources changed during the read.")
    return deepcopy(result)
