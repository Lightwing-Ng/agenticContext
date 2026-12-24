"""Collapse exactly paired recall notifications in the displayed message stream.

Code version: v1.2.0-codex.0
"""

from collections import defaultdict
from itertools import batched
import hashlib
import json

from .wechat_archived_recall_status import archived_recall_pairs, archived_recall_targets, cached_recall_pairs
from .wechat_live_store import _TABLE, live_checksum_sql, live_event_source
from .wechat_recall_notices import recall_notice
from .wechat_recall_originals import _readable, retained_recall_originals


def _indexed_source(connection):
    source = live_event_source(connection)
    return source + " INDEXED BY live_server" if source == "live_capture.events" else source


def _row_coordinate(row, proof):
    capture = proof["live_capture"]
    return (row["server"], capture["shard"], capture["local_id"])


def _explicit_pairs(connection, archive, timeline, conversation, verified_events, scope, notices):
    if not notices:
        return {}

    def resolve(_layers):
        pairs = {}
        for batch in batched(notices, 1000):
            pairs.update(retained_recall_originals(connection, timeline, conversation, batch))
        return pairs

    # An unrelated new message must not invalidate the expensive archive probe.
    # Fingerprint only these notices and the live rows with an explicitly targeted
    # server ID. A newly visible conflicting original invalidates a positive hit.
    targets = sorted({notice["target_server_id"] for notice in notices})
    digest = hashlib.sha256(json.dumps(notices, sort_keys=True).encode())
    # A retained attachment or its locator can arrive without another message.
    columns = {row[1] for row in connection.execute("PRAGMA temp.table_info(live_scope)")}
    for column in ("media_revision", "locator_revision"):
        if column in columns:
            revision = connection.execute(f"SELECT {column} FROM temp.live_scope").fetchone()[0]
            digest.update(json.dumps((column, revision)).encode())
    for row in connection.execute(
        f"SELECT id,provenance FROM {_indexed_source(connection)} "
        "WHERE account=? AND peer=? AND conversation_id=? AND sequence<=? "
        "AND server IN (SELECT value FROM json_each(?)) ORDER BY server,id",
        (*scope, json.dumps(targets)),
    ):
        digest.update(row[0].encode())
        digest.update(row[1].encode())
    pairs = cached_recall_pairs(connection, archive, conversation, verified_events,
                                ("live_explicit", digest.digest()), resolve)
    return resolve(None) if pairs is None else pairs


def can_match_replacement(notice, proof, text):
    """Conflicting or unparseable explicit targets preclude same-row inference."""
    source_ids = proof.get("system_source_ids", {})
    return (
        not notice["target_server_id"]
        and notice["evidence"] in {"native_recall_projection", "native_recall_xml"}
        and isinstance(source_ids, dict)
        and not {"newmsgid", "revokemsg/newmsgid"}.intersection(source_ids)
        and "newmsgid" not in text
    )


def _live_pairs(connection, archive, timeline, conversation, verified_events, *,
                replacement_servers=None, archived_targets=()):
    if timeline != "temp.live_timeline":
        return {}
    owner, peer, session, revision = connection.execute(
        "SELECT owner,peer,session,revision FROM temp.live_scope"
    ).fetchone()
    if (owner, peer, session) != (conversation["account_id"], conversation["peer_id"], conversation["id"]):
        return {}
    scope = (owner, peer, session, revision)
    query = "SELECT id,sequence,server,text,provenance FROM "
    scope_filter = "WHERE account=? AND peer=? AND conversation_id=? AND sequence<=? "
    by_server = query + _indexed_source(connection) + " " + scope_filter + "AND server IN (SELECT value FROM json_each(?)) "
    notices, params = query + live_event_source(connection) + " " + scope_filter, scope
    if replacement_servers is not None:
        notices, params = by_server, (*scope, json.dumps(sorted(replacement_servers)))
    # Resolve both sources together so a new conflicting version also invalidates a hit.
    explicit = {event["message_id"]: event for event in archived_targets}
    replacements = {}
    for row in connection.execute(notices + "AND ordinal % 2 = 1 ORDER BY sequence", params):
        proof = json.loads(row["provenance"])
        notice = recall_notice(row["text"], proof, peer_id=peer)
        if not notice:
            continue
        if notice["target_server_id"]:
            explicit[row["id"]] = {"message_id": row["id"], "target_server_id": notice["target_server_id"]}
        elif can_match_replacement(notice, proof, row["text"]):
            coordinate = _row_coordinate(row, proof)
            replacements[row["id"]] = (coordinate, row["sequence"], proof["live_capture"]["commit_id"])
    pairs = _explicit_pairs(connection, archive, timeline, conversation, verified_events, scope, list(explicit.values()))
    # Keep explicit misses until after mapping aliases. Either source may
    # otherwise silently override a conflicting or unresolved target.
    for identifier in explicit:
        pairs.setdefault(identifier, None)
    if not replacements:
        return pairs
    originals = defaultdict(list)
    servers = sorted({coord[0] for coord, _, _ in replacements.values()})
    for batch in batched(servers, 256):
        args = (*scope, json.dumps(batch))
        for row in connection.execute(by_server, args):
            proof = json.loads(row["provenance"])
            if proof["message_type"] not in (10000, 10002) and proof["text_extraction_kind"] != "system_text":
                readable = _readable(row, proof, owner=owner, peer=peer, connection=connection)
                identifier = row["id"] if readable else None
                originals[_row_coordinate(row, proof)].append(
                    (row["sequence"], proof["live_capture"]["commit_id"], identifier)
                )
    for notice_id, (coord, sequence, commit) in replacements.items():
        prior = [identifier for order, observed, identifier in originals[coord]
                 if order < sequence and observed != commit]
        if len(prior) == 1 and prior[0] is not None:
            pairs[notice_id] = prior[0]
    return pairs


def _visible_live_ids(connection, upstream, session, identifiers):
    """Mirror live_timeline's typed row equality, probing indexed source times."""
    aliases = {}
    checksum = "lower(coalesce(json_extract(provenance,'$.resource_reference.checksum_md5'),''))"
    live_checksum = live_checksum_sql(connection)
    for batch in batched(identifiers, 256):
        marks = ",".join("?" for _ in batch)
        by_value = defaultdict(list)
        for row in connection.execute(
            f"SELECT id,server,time_sort,text,json_extract(provenance,'$.message_type'),{live_checksum} "
            f"FROM {live_event_source(connection)} m WHERE id IN ({marks}) AND conversation_id=?", (*batch, session)
        ):
            by_value[tuple(row[1:5])].append((row[0], row[5]))
        if not by_value:
            continue
        times = sorted({key[1] for key in by_value})
        slots = ",".join("?" for _ in times)
        matches = defaultdict(list)
        for row in connection.execute(
            "SELECT id,CAST(json_extract(provenance,'$.server_id') AS TEXT),time_sort,text,"
            f"json_extract(provenance,'$.message_type'),{checksum} FROM " + upstream
            + f" WHERE conversation_id=? AND time_sort IN ({slots}) AND json_valid(provenance)", (session, *times)
        ):
            for identifier, locator in by_value.get(tuple(row[1:5]), ()):
                if not locator or not row[5] or locator == row[5]:
                    matches[identifier].append(row[0])
        for identifier, found in matches.items():
            aliases[identifier] = found[0] if len(found) == 1 else None
    return aliases


def visible_recall_pairs(connection, archived_table, timeline, conversation, verified_events=None,
                         *, replacement_servers=None, page_targets=None):
    """Resolve visible IDs for the transcript or just a notice page's replacement candidates."""
    if not _TABLE.fullmatch(timeline) or not _TABLE.fullmatch(archived_table):
        raise ValueError("Invalid recall display source.")
    archived = archived_table
    if connection.execute(
        "SELECT 1 FROM temp.sqlite_master WHERE type='view' AND name='peer_history_timeline'"
    ).fetchone():
        archived = "temp.peer_history_timeline"
    if timeline != "temp.live_timeline":
        if replacement_servers is not None:
            return {}
        return archived_recall_pairs(connection, archived, conversation, verified_events)
    targets = page_targets if page_targets is not None else archived_recall_targets(
        connection, archived, conversation, verified_events,
    )
    live = _live_pairs(connection, archived, timeline, conversation, verified_events,
                       replacement_servers=replacement_servers, archived_targets=targets)
    pairs = {}
    if any(live.values()):
        identifiers = set(live).union(filter(None, live.values()))
        aliases = _visible_live_ids(connection, archived, conversation["id"], identifiers)
        for notice_id, original_id in live.items():
            notice = aliases.get(notice_id, notice_id)
            original = aliases.get(original_id, original_id)
            if notice and pairs.setdefault(notice, original) != original:
                pairs[notice] = None
    return {notice: original for notice, original in pairs.items() if original}


def recalled_message_timeline(connection, archived_table, timeline, conversation, verified_events):
    """Build display-only pairs before filtering, ranking, and pagination."""
    pairs = visible_recall_pairs(connection, archived_table, timeline, conversation, verified_events)
    if not pairs:
        return timeline, pairs
    connection.execute("DROP VIEW IF EXISTS temp.retained_recall_timeline")
    connection.execute("CREATE TEMP TABLE IF NOT EXISTS recall_display_pairs(notice TEXT PRIMARY KEY) WITHOUT ROWID")
    connection.execute("DELETE FROM temp.recall_display_pairs")
    connection.executemany("INSERT INTO recall_display_pairs VALUES(?)", ((notice,) for notice in pairs))
    connection.execute(
        "CREATE TEMP VIEW retained_recall_timeline AS SELECT m.* FROM " + timeline
        + " m WHERE NOT EXISTS(SELECT 1 FROM recall_display_pairs p WHERE p.notice=m.id)"
    )
    return "temp.retained_recall_timeline", pairs
