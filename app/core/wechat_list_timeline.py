"""Reconcile account navigation with visible WeChat timelines before pagination.

Code version: v1.0.0-codex.0
"""

from collections import OrderedDict
from contextlib import closing
import sqlite3
from threading import Lock

from . import wechat_conversation_events as events
from . import wechat_live_store as live
from .wechat_archive import WechatTimelineProjectionError, _file_identity
from .wechat_browser_snapshot import _COLUMNS
from .wechat_message_recall_status import recalled_message_timeline


# Keep only counts and clocks. The archive proof, routing and Live generation
# must still match before another page may reuse a room's result.
_LOCK = Lock()
_COUNTS = OrderedDict()
_ARCHIVED = OrderedDict()
_MAX_COUNTS = 4096


def visible_clock(connection, table, session):
    """Read the newest dated message after recall and duplicate suppression."""
    if not live._TABLE.fullmatch(table):
        raise ValueError("Invalid visible timeline.")
    row = connection.execute(
        f"SELECT time_sort,timestamp_value FROM {table} WHERE conversation_id=? "
        "ORDER BY time_sort DESC,ordinal DESC,id DESC LIMIT 1", (session,),
    ).fetchone()
    return tuple(row) if row else (0, "")


def remember_archived_recalls(current, proof):
    """Keep the verified detail count for paired archive notices without retaining text."""
    key = (proof["fingerprint"], current["account_key"], current["id"], current["peer_id"])
    with _LOCK:
        _ARCHIVED[key] = current["message_count"], current["last_sort"], current["last_time"]
        _ARCHIVED.move_to_end(key)
        while len(_ARCHIVED) > _MAX_COUNTS:
            _ARCHIVED.popitem(last=False)


def archived_boundaries(fingerprint, account):
    with _LOCK:
        return {
            (session, peer): boundary for (source, owner, session, peer), boundary in _ARCHIVED.items()
            if source == fingerprint and owner == account
        }


def _bank_peers(db, account):
    """Limit cross-partition probes to exports present in the verified bank."""
    if not db.execute(
        "SELECT 1 FROM temp.sqlite_master WHERE type='table' AND name='macos_recovery_bank_validated'"
    ).fetchone():
        return set()
    return {
        (peer, kind) for peer, kind in db.execute(
            "SELECT b.peer_id,b.kind FROM macos_recovery_bank.conversations b "
            "JOIN main.partitions p ON p.id=b.partition_id AND p.account_key=b.account_key "
            "WHERE b.account_key=? AND p.identity_status='Corroborated export ID'", (account,),
        )
    }


def _visible_boundary(repository, connection, messages, current, identity, pin):
    """Use the same membership, typed overlap and recall rules as an open chat."""
    session = current["id"]
    connection.execute("SAVEPOINT list_room")
    try:
        proof = events.cached_conversation_events(repository, session, identity) or events.conversation_events(
            repository, connection, session, current, messages, identity, persist=False,
        )
        archived = events.canonical_message_table(connection, messages, proof)
        timeline = live.live_timeline(
            connection, repository.path, archived, current, verified_events=proof, read_pin=pin,
        )
        visible, pairs = recalled_message_timeline(connection, archived, timeline, current, proof)
        if proof["status"] in {"ready", "built"}:
            # These tables contain only the rows left after exact overlap checks.
            count = proof["display_count"] - len(pairs)
            if timeline == "temp.live_timeline":
                count += connection.execute("SELECT count(*) FROM temp.live_visible").fetchone()[0]
            if connection.execute("SELECT 1 FROM temp.sqlite_master WHERE name='peer_history_timeline'").fetchone():
                count += connection.execute("SELECT count(*) FROM temp.peer_history_events").fetchone()[0]
        else:
            count = connection.execute(
                f"SELECT count(*) FROM {visible} WHERE conversation_id=?", (session,),
            ).fetchone()[0]
        return count, *visible_clock(connection, visible, session)
    finally:
        connection.execute("ROLLBACK TO list_room")
        connection.execute("RELEASE list_room")


def reconcile_rows(repository, account, kind, rows, *, connection=None, messages=None):
    """Return account rows and the IDs whose counts already exclude duplicate events."""
    if not account.startswith("account:") or kind == "unclassified":
        return rows, set()
    history = repository.path
    routes = live.live_account_sessions(history, account, peers={row[0]: row[3] for row in rows})
    adjusted = set()
    if _ARCHIVED:
        saved = archived_boundaries(events._fingerprint(events._inputs(repository, require_contacts=False)), account)
        for index, row in enumerate(rows):
            if row[0] not in routes and (boundary := saved.get((row[0], row[3]))):
                updated = list(row)
                updated[6], updated[8], updated[10] = boundary
                rows[index] = updated
                adjusted.add(row[0])
    # A corroborated export may own bank events displayed in its native sibling.
    siblings = set()
    if history.with_name("macos_recovery.sqlite3").exists():
        exports = {row[3] for row in rows if not row[1].startswith("ios-")}
        siblings = {row[0] for row in rows if row[1].startswith("ios-") and row[3] in exports}
    if not routes and not siblings:
        return rows, adjusted
    if connection is None:
        with closing(sqlite3.connect(history.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA temp_store=MEMORY")
            return _project(repository, db, messages, account, kind, rows, routes, siblings, adjusted)
    return _project(repository, connection, messages, account, kind, rows, routes, siblings, adjusted)


def _project(repository, db, messages, account, kind, rows, routes, siblings, adjusted):
    history = repository.path
    owner = account.removeprefix("account:")
    identity = _file_identity(history)
    inputs = events._inputs(repository, identity, require_contacts=False)
    fingerprint = events._fingerprint(inputs)
    if routes and kind in {"all", "group"}:
        discovered = live.live_group_rows(db, history, account, existing=(row[0] for row in rows))
        rows = rows + [row for row in discovered if row[0] in routes]
    result, pending = [], {}
    bank_peers = None
    for row in rows:
        session = row[0]
        pin = routes.get(session)
        if (row[5] == "direct" and row[1].startswith("html-")
                and (pin or live.direct_session(owner, row[3]) in routes)):
            pin = live.session_read_pin(history, session)
        if pin is None and session in siblings:
            pin = live.LiveSessionPin(live._database_generation(live._path(history)))
        if pin is None:
            result.append(row)
            continue
        key = (fingerprint, account, session, row[3], pin)
        with _LOCK:
            boundary = _COUNTS.get(key)
            if boundary is not None:
                _COUNTS.move_to_end(key)
        if boundary is None:
            if messages is None:
                _, messages, status = repository._timeline_tables(
                    db, identity, strict=True, search_account=account, search_kind=kind,
                )
                if status not in {"ready", "absent"}:
                    raise WechatTimelineProjectionError(status)
            if session in siblings and not pin.sequence:
                if bank_peers is None:
                    bank_peers = _bank_peers(db, account)
                if (row[3], row[5]) not in bank_peers:
                    result.append(row)
                    continue
            partition = db.execute(
                "SELECT account_id,identity_status,source_label,source_file,account_label FROM main.partitions "
                "WHERE id=? AND account_key=?", (row[1], account),
            ).fetchone()
            if not partition or partition["account_id"] != owner:
                result.append(row)
                continue
            current = dict(zip(_COLUMNS, row, strict=True), **dict(partition))
            boundary = _visible_boundary(repository, db, messages, current, identity, pin)
            pending[key] = boundary
        updated = list(row)
        updated[6], updated[8], updated[10] = boundary
        adjusted.add(session)
        result.append(updated)
    if events._inputs(repository, identity, require_contacts=False) != inputs or (
        routes and live._database_generation(live._path(history)) != next(iter(routes.values())).database
    ):
        raise live.LiveReadSourceChanged("The archive changed during account reconciliation.")
    with _LOCK:
        _COUNTS.update(pending)
        while len(_COUNTS) > _MAX_COUNTS:
            _COUNTS.popitem(last=False)
    return result, adjusted
