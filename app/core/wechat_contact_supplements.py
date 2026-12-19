"""Select verified local contact rows that are not in the frozen history table.

Code version: v1.2.1-codex.0

Candidate maps retain only lookup coordinates. Recheck every selected message
against its source. The live database is an append-only WAL publication and
must never be read using SQLite's immutable option.
"""

from collections import defaultdict
from contextlib import closing, contextmanager
from functools import lru_cache
import hashlib
from itertools import batched
import json
import sqlite3

from . import wechat_live_store as live
from . import wechat_resource_detail_index as detail_index
from . import wechat_resource_details as details
from . import wechat_secondary_completions as completions
from . import wechat_sender_overlay as overlay
from .wechat_archive import WechatArchiveRepository, _file_identity
from .wechat_browser_snapshot import _cache_file_state, _directory_identity
from .wechat_contact_embedded import _authors
from .wechat_contacts import canonical_contact_id
from .wechat_ipad_supplement import FILENAME as IPAD
from .wechat_ipad_supplement import attach_ipad_supplement
from .wechat_macos_recovery_bank import _identity


def _candidate_table(connection):
    connection.execute(
        "CREATE TABLE IF NOT EXISTS contact_candidates("
        "id TEXT PRIMARY KEY,conversation_id TEXT NOT NULL,base_detail INTEGER NOT NULL) WITHOUT ROWID"
    )


@lru_cache(maxsize=1)
def _completion_candidates(history, state, checkpoint):
    """Discover coordinates once per publication. Never retain bodies or trust a hint as proof."""
    index = defaultdict(set)
    path = history.with_name(completions.FILENAME)
    if path.is_file():
        completions._identity(path)
        with closing(completions._readonly(path)) as db:
            db.execute("PRAGMA trusted_schema=OFF")
            for identifier, sender, proof, session in db.execute(
                "SELECT id,sender_id,provenance,conversation_id FROM messages "
                "WHERE instr(quality_flags,'secondary_native_quote_completed')>0"
            ):
                checkpoint()
                _hints(index, identifier, sender, completions.decode_json_cell(proof), (session, 0))

    def observe(entry):
        checkpoint()
        message = entry["packet"]["messages"][0]
        kind = message["local_type"]
        if kind in (1, (57 << 32) | 49) and message.get("sender_id"):
            index[message["sender_id"]].add(
                (entry["message_id"], (entry["conversation"]["id"], int(kind == 1)))
            )

    for entry in details.load_registry(history)[0]:
        observe(entry)
    indexed = history.with_name(detail_index.FILENAME)
    for entry, _, _ in detail_index.indexed_entries(indexed, detail_index.index_identity(indexed)):
        observe(entry)
    if _completion_state(history) != state:
        raise ValueError("Contact completion evidence changed while selecting candidates.")
    return dict(index)


def _completion_state(history):
    return json.dumps(
        completions.completion_input_identities(history) | details.detail_input_identities(history),
        sort_keys=True,
    )


def index_candidates(history, output, username, checkpoint):
    _candidate_table(output)
    candidates = _completion_candidates(history, _completion_state(history), checkpoint)
    output.executemany(
        "INSERT OR IGNORE INTO contact_candidates VALUES(?,?,?)",
        ((identifier, *scope) for identifier, scope in sorted(candidates.get(username, ()))),
    )


def copy_candidates(member, output):
    _candidate_table(output)
    if member.execute("SELECT 1 FROM sqlite_master WHERE name='contact_candidates'").fetchone():
        output.executemany(
            "INSERT OR IGNORE INTO contact_candidates VALUES(?,?,?)",
            member.execute("SELECT * FROM contact_candidates"),
        )


def _native_partition(owner):
    return "ios-" + hashlib.md5(owner.encode(), usedforsecurity=False).hexdigest()


def _identities(contact):
    result = {}
    for member in contact["member_native_identities"]:
        username = member["username"]
        try:
            expected = canonical_contact_id(username, authority="native_message_sender")
        except ValueError:
            continue
        if expected == member["contact_id"]:
            result[username] = expected
    return result


def _source(row, partition, conversation, label, prefix):
    owner = partition["account_id"]
    sender = row["sender_id"]
    direction = "sent" if sender == owner else "received"
    # A verified text-sender replacement can retain an unknown historical
    # direction. An incoming live event must always have a matching direction.
    retained_unknown = prefix in ("detail-", "completion-") and row["direction"] == "unknown"
    if (
        not owner or not sender
        or partition["account_key"] != "account:" + owner
        or conversation["account_key"] != partition["account_key"]
        or conversation["partition_id"] != partition["id"]
        or conversation["kind"] not in ("group", "direct")
        or not retained_unknown and row["direction"] != direction
        or conversation["kind"] == "direct" and sender not in (owner, conversation["peer_id"])
    ):
        return None
    return {
        **row, "source_id": prefix + partition["id"],
        "account_id": owner, "account_key": partition["account_key"],
        "container_account_key": partition["account_key"],
        "account_label": partition["account_label"], "identity_status": partition["identity_status"],
        "source_label": label, "source_file": label,
        "peer_id": conversation["peer_id"], "kind": conversation["kind"],
        "conversation_title": conversation["title"], "conversation_id": conversation["id"],
    }


def _live_scope(connection, accounts, owner, peer, session, macos):
    partition = accounts.get(_native_partition(owner))
    if not partition or partition["identity_status"] != "Verified archive ID" or partition["account_id"] != owner:
        return None
    session = session or live.direct_session(owner, peer)
    if not session:
        return None
    row = connection.execute("SELECT * FROM archive.conversations WHERE id=?", (session,)).fetchone()
    if not row and macos:
        row = connection.execute(
            "SELECT * FROM macos_recovery_bank.conversations WHERE id=?", (session,)
        ).fetchone()
    if not row:
        group = live._native_group_session(owner, peer) == session
        if not group and live.direct_session(owner, peer) != session:
            return None
        row = {
            "id": session, "partition_id": partition["id"], "account_key": partition["account_key"],
            "kind": "group" if group else "direct", "peer_id": peer, "title": peer,
        }
    if row["peer_id"] != peer or row["account_key"] != partition["account_key"]:
        return None
    selected = accounts.get(row["partition_id"])
    if not selected or selected["account_id"] != owner or selected["identity_status"] not in (
        "Verified archive ID", "Corroborated export ID"
    ):
        return None
    return selected, row


def _live_rows(connection, history, identities, accounts, macos):
    path = live._path(history)
    generation = live._database_generation(path)
    uri = live._reader_uri(path)
    if not uri:
        return
    scopes = {}
    with closing(sqlite3.connect(uri, uri=True)) as capture:
        if live._database_generation(path) != generation:
            raise live.LiveReadSourceChanged("Live storage changed while opening a contact.")
        capture.row_factory = sqlite3.Row
        capture.execute("BEGIN")
        marks = ",".join("?" for _ in identities)
        # Keep the two probes separate so each can use its own index. Older
        # captures without the optional lookup indexes remain readable.
        candidates = capture.execute(
            f"SELECT * FROM events WHERE sender_id IN ({marks}) UNION ALL "
            """SELECT * FROM events WHERE instr(provenance,'"text_components"')>0 AND """
            f"sender_id NOT IN ({marks}) AND ("
            + " OR ".join("instr(provenance,?)>0" for _ in identities) + ")",
            [*identities, *identities, *(live._json(name) for name in identities)],
        )
        for event in candidates:
            owner, peer = event["account"], event["peer"]
            proof = json.loads(event["provenance"])
            if (
                proof.get("message_type") not in (1, 49)
                or proof.get("server_id") != event["server"]
                or not live.matches_live_message(
                    event["id"], event["text"], proof, owner, peer, proof["message_type"]
                )
            ):
                continue
            key = (owner, peer, event["conversation_id"])
            if key not in scopes:
                scopes[key] = _live_scope(connection, accounts, *key, macos)
            if not scopes[key]:
                continue
            row = _source(event, *scopes[key], "WeChat for Mac live capture", "live-")
            if row:
                yield row
    if live._database_generation(path) != generation:
        raise live.LiveReadSourceChanged("Live storage changed while reading a contact.")


def _hints(index, identifier, sender, raw, session=None):
    if sender:
        index[sender].add((identifier, session))
    if raw and '"text_components"' in raw:
        for username in _authors(json.loads(raw)):
            index[username].add((identifier, session))


@lru_cache(maxsize=2)
def _signed_candidates(path, state):
    index = defaultdict(set)
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as cache:
        cache.execute("PRAGMA trusted_schema=OFF")
        for identifier, payload in cache.execute(
            "SELECT id,projection FROM senders WHERE length(projection)<=?", (overlay.MAX_BYTES,)
        ):
            try:
                change = json.loads(payload)
                if isinstance(change, dict) and isinstance(change.get("sender_id"), str):
                    _hints(index, identifier, change["sender_id"], change.get("provenance"))
            except (TypeError, ValueError, RecursionError):
                continue
    if _cache_file_state(path) != state:
        raise ValueError("Group sender evidence changed while selecting candidates.")
    return dict(index)


@lru_cache(maxsize=2)
def _ipad_candidates(path, state):
    index = defaultdict(set)
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        for identifier, sender, proof, session in db.execute(
            "SELECT id,sender_id,provenance,conversation_id FROM messages UNION ALL "
            "SELECT id,sender_id,provenance,conversation_id FROM repairs"
        ):
            if '"resource_placeholder"' not in proof:
                _hints(index, identifier, sender, proof, session)
    if tuple(sorted(_identity(path).items())) != state:
        raise ValueError("The iPad publication changed while selecting candidates.")
    return dict(index)


def _text_details(history, ids, accounts):
    """Replay only the requested primary rows with the same native proof as the timeline."""
    with closing(sqlite3.connect(history.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        db.row_factory = sqlite3.Row
        _, _, status = details.attach_resource_details(
            db, history, "main.conversations", "main.messages", message_ids=ids,
        )
        if status == "absent":
            return
        if status != "ready":
            raise ValueError("Native contact sender details could not be verified.")
        for row in db.execute("SELECT * FROM temp.resource_detail_replacements"):
            scope = db.execute("SELECT * FROM conversations WHERE id=?", (row["conversation_id"],)).fetchone()
            if scope and scope["partition_id"] in accounts:
                projected = _source(row, accounts[scope["partition_id"]], scope,
                                    "Verified native text", "detail-")
                if projected:
                    yield projected


def _contact_timeline(db, history, session, ids, ipad_ids):
    """Apply the browser's replacement rules only where they can affect these IDs."""
    repository = WechatArchiveRepository(history.parents[2])
    conversations, messages, _ = repository._timeline_tables(
        db, _file_identity(history), conversation_id=session, strict=True,
        include_secondary=False, include_resource_details=False, include_ipad=False,
    )
    selected = set(ids)
    if ipad_ids:
        # The iPad overlay also suppresses equivalent upstream rows at the
        # same time. Include every possible match before applying that rule.
        with closing(sqlite3.connect(
            history.with_name(IPAD).as_uri() + "?mode=ro&immutable=1", uri=True,
        )) as ipad:
            clocks = [row[0] for row in ipad.execute(
                "SELECT DISTINCT time_sort FROM messages WHERE conversation_id=? "
                "AND id IN (SELECT value FROM json_each(?))", (session, json.dumps(sorted(ipad_ids))),
            )]
        for values in batched(clocks, 300):
            marks = ",".join("?" for _ in values)
            selected.update(row[0] for row in db.execute(
                f"SELECT id FROM {messages} WHERE conversation_id=? AND time_sort IN ({marks})",
                (session, *values),
            ))
    for attach, options in (
        (completions.attach_secondary_message_completions, {"contact_message_ids": selected}),
        (details.attach_resource_details, {"message_ids": selected}),
    ):
        conversations, messages, status = attach(
            db, history, conversations, messages, conversation_id=session, **options
        )
        if status not in {"absent", "ready"}:
            raise ValueError("A contact replacement lost its source evidence.")
    if ipad_ids:
        conversations, messages, _ = attach_ipad_supplement(
            db, history, conversations, messages, conversation_id=session
        )
    return conversations, messages


@contextmanager
def _session_rows(history, session, ids, ipad_ids, saved):
    """Check the actual timeline before recording any reusable coordinates."""
    if saved is not None:
        yield saved
        return
    with closing(sqlite3.connect(history.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA temp_store=MEMORY")
        conversations, messages = _contact_timeline(db, history, session, ids, ipad_ids)
        scope = db.execute(f"SELECT * FROM {conversations} WHERE id=?", (session,)).fetchone()

        def selected_rows():
            for batch in batched(sorted(ids), 300):
                marks = ",".join("?" for _ in batch)
                yield from db.execute(
                    f"SELECT * FROM {messages} WHERE conversation_id=? AND id IN ({marks})",
                    (session, *batch),
                )

        yield scope, selected_rows()


def _saved_rows(connection, history, identities, accounts, *, publish):
    root = history.parents[2]
    path = history.parent / "browser_cache" / overlay.FILENAME
    candidates = defaultdict(set)
    primary = set()
    if connection.execute("SELECT 1 FROM main.sqlite_master WHERE name='contact_candidates'").fetchone():
        for identifier, session, base in connection.execute("SELECT * FROM main.contact_candidates"):
            if base and connection.execute("SELECT 1 FROM archive.messages WHERE id=?", (identifier,)).fetchone():
                primary.add(identifier)
            else:
                candidates[session].add(identifier)
    if primary:
        yield from _text_details(history, primary, accounts)
    if path.is_file():
        try:
            _directory_identity(path.parent)
            hints = _signed_candidates(path, _cache_file_state(path))
        except (OSError, ValueError, sqlite3.Error):
            # An untrusted optional cache has no authority to change a sender.
            hints = {}
        for username in identities:
            for identifier, _ in hints.get(username, ()):
                candidates[None].add(identifier)
    ipad = history.with_name(IPAD)
    ipad_ids = defaultdict(set)
    if ipad.is_file():
        hints = _ipad_candidates(ipad, tuple(sorted(_identity(ipad).items())))
        for username in identities:
            for identifier, session in hints.get(username, ()):
                candidates[session].add(identifier)
                ipad_ids[session].add(identifier)
    for identifiers in batched(sorted(candidates.pop(None, ())), 300):
        marks = ",".join("?" for _ in identifiers)
        rows = [dict(row) for row in connection.execute(
            f"SELECT * FROM archive.messages WHERE id IN ({marks})", identifiers
        )]
        for row in overlay.resolve_group_senders(root, [row for row in rows if overlay.eligible(row)]):
            if not row["sender_id"]:
                continue
            scope = connection.execute(
                "SELECT * FROM archive.conversations WHERE id=? AND kind='group'", (row["conversation_id"],)
            ).fetchone()
            if scope and scope["partition_id"] in accounts:
                projected = _source(row, accounts[scope["partition_id"]], scope,
                                    "Verified group sender", "sender-")
                if projected:
                    yield projected
    from .wechat_contact_receipts import ContactReceipts

    receipts = ContactReceipts(history, identities, candidates, ipad_ids, publish=publish)
    for session, ids in candidates.items():
        saved = receipts.lookup(connection, session)
        entries = []
        with _session_rows(history, session, ids, ipad_ids.get(session), saved) as (scope, rows):
            if not scope or scope["partition_id"] not in accounts:
                continue
            partition = accounts[scope["partition_id"]]
            for row in rows:
                proof = json.loads(row["provenance"])
                evidence = proof.get("ipad_supplement")
                if evidence:
                    if (evidence.get("peer_id") != scope["peer_id"]
                            or evidence.get("account_id") != partition["account_id"]):
                        continue
                    label, prefix = "iPad supplement", "ipad-"
                elif proof.get("secondary_resource_completion", {}).get("strategy") == "native_quote":
                    label, prefix = "Verified native reply", "completion-"
                elif proof.get("native_text_sender_details") or proof.get("native_fts_literal_details"):
                    label, prefix = "Verified native text", "detail-"
                else:
                    continue
                projected = _source(row, partition, scope, label, prefix)
                if projected:
                    if receipts.publish and saved is None:
                        entries.append((prefix, row["id"], details.row_sha256(row)))
                    yield projected
            # A displaced replacement can legitimately contribute no rows.
            # An unavailable optional iPad source must never prove absence.
            if saved is None and (entries or not ipad_ids.get(session)):
                receipts.record(scope, entries)
    receipts.finish()


def contact_rows(connection, history, contact, partitions, macos, *, include_live):
    """Read additions under the exact native identities of this person view."""
    identities = _identities(contact)
    if not identities:
        return
    accounts = {row["id"]: row for row in partitions}
    for row in _saved_rows(connection, history, identities, accounts, publish=include_live):
        yield row, identities
    if include_live:
        for row in _live_rows(connection, history, identities, accounts, macos):
            yield row, identities
