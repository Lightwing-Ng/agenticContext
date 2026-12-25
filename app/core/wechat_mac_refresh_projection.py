"""Project only an authenticated requested peer into the existing Mac bank contract.

Code version: v1.15.6-codex.0
"""

from __future__ import annotations

from collections import deque
from concurrent.futures import ProcessPoolExecutor, wait
from concurrent.futures.process import BrokenProcessPool
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from copy import deepcopy
from datetime import datetime
import hashlib
from itertools import chain
import json
from multiprocessing import get_context
import re
import sqlite3

from . import wechat_macos_recovery_bank as bank
from .compute_resources import discover_compute_resources
from .wechat_account_code_identity import account_code_identity
from .wechat_archive import WechatArchiveRepository, _file_identity, wechat_archive_path
from .wechat_group_membership import native_membership_fields
from .wechat_macos_recovery import has_authenticated_content_pages
from .wechat_mac_refresh_source import (
    MAX_NAMES,
    RefreshError,
    RefreshIssue,
    RefreshNotice,
    SourceAccountBindingUnavailable,
)
from .wechat_resource_index import (
    MAX_PACKED_MEDIA_BYTES,
    _APP_LABEL_FIELDS,
    _KINDS,
    _LABELS,
    _app_label,
    _app_metadata,
    packed_media_md5,
)
from .wechat_text import extract_wechat_text, is_native_pat_projection
from .wechat_wcdb import (
    MAX_TEXT_BYTES,
    ZSTD_FRAME_MAGIC,
    MissingDictionaryError,
    WCDBBackendUnavailableError,
    WCDBDecodeError,
    decode_wcdb_text,
    get_wcdb_frame_size,
    infer_wcdb_compression_marker,
)


_SESSION = re.compile(r"wechat:[0-9a-f]{64}")
_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_SOURCE_BINDING_FIELDS = (
    "source_id",
    "snapshot_id",
    "main_sha256",
    "wal_sha256",
    "database_relative_path",
)
MAX_ARCHIVE_ANCHOR_ROWS = 1_000_000
_ARCHIVE_CANCEL_ROWS = 32
MAX_NATIVE_TABLES = 10_000
MAX_LEARNED_WITNESSES = 32
LEGACY_WITNESS_FIELDS = frozenset(("peer_id", "direction", "table", "local_id", "archive_message_id"))
WITNESS_FIELDS = LEGACY_WITNESS_FIELDS | {"server_id"}
MAX_SPARSE_RETRY_IDS = 65_536
_SPARSE_QUERY_ROWS = 512
_MAX_STORED_WITNESS_PROOF_BYTES = 1024**2
_PROJECTION_BATCH_ROWS = 512
MIN_PARALLEL_PROJECTION_ROWS = 8 * _PROJECTION_BATCH_ROWS
_SCAN_PROGRESS_ROWS = 1024
_PROJECTION_BATCH_BYTES = 16 * 1024**2
_PROJECTION_IN_FLIGHT = 4
_MAX_NATIVE_PROJECTION_WORKERS = 16


class SparseComparisonUnavailable(RefreshError):
    """The saved coordinates cannot start a verified selective comparison."""


class _PacketBudgetExceeded(RefreshError):
    """One projected event cannot fit the unchanged serialized packet boundary."""


@dataclass
class _NativeWindow:
    after_local_id: int | None = None
    last_local_id: int | None = None
    byte_limited: bool = False
    selected_ids: tuple | None = None
    prefix_retry_ids: tuple = ()


@dataclass(frozen=True)
class ConversationScope:
    session_id: str
    account_id: str
    peer_id: str
    kind: str
    recovery_group: bool = False


class ConversationComparison:
    """Keep one read-only archive comparison for a single conversation refresh."""

    def __init__(self, history_path, scope, baseline):
        self._history_path = history_path.absolute()
        self._scope = scope
        self._frozen = baseline if isinstance(baseline, bank.FrozenMacBankInputs) else None
        self._baseline = None if self._frozen else deepcopy(baseline)
        self._overlay_inputs = None
        self._indexes = None

    def require_current(self, history_path, scope):
        if history_path.absolute() != self._history_path or scope != self._scope:
            raise RefreshError("The archive comparison belongs to another conversation.")
        if self._frozen:
            try:
                self._frozen.current(history_path, "conversation_comparison")
            except ValueError as error:
                raise RefreshNotice(RefreshIssue.ARCHIVE_CHANGED) from error
        elif bank._inputs(history_path) != self._baseline:
            raise RefreshNotice(RefreshIssue.ARCHIVE_CHANGED)
        overlay_inputs = _comparison_overlay_inputs(history_path)
        if self._overlay_inputs is None:
            self._overlay_inputs = overlay_inputs
        elif overlay_inputs != self._overlay_inputs:
            raise RefreshNotice(RefreshIssue.ARCHIVE_CHANGED)

    def indexes(self, local_store_root, history_path, history, scope, check_cancel):
        if self._indexes is None:
            indexes = _archive_comparison_indexes(
                local_store_root, history_path, history, scope, check_cancel
            )
            self.require_current(history_path, scope)
            self._indexes = indexes
        return self._indexes


@dataclass
class SourceProjectionContext:
    """Reuse metadata from one unchanged authenticated memory-only snapshot."""

    account_id: str
    database: object = field(repr=False)
    tables: frozenset = field(repr=False)
    names: dict = field(repr=False)
    peer_rows: dict = field(repr=False)
    source_digest: str = field(repr=False)
    total_changes: int = field(repr=False)
    schema_version: int = field(repr=False)
    bindings: dict = field(default_factory=dict, repr=False)
    learn_witnesses: bool = field(default=False, repr=False)
    learned_witnesses: dict = field(default_factory=dict, repr=False)

    def require_current(self, database, account_id):
        if (
            database is not self.database
            or account_id != self.account_id
            or bank._sha([database.source, database.account_directory])
            != self.source_digest
            or database.connection.total_changes != self.total_changes
            or database.connection.execute("PRAGMA schema_version").fetchone()[0]
            != self.schema_version
        ):
            raise RefreshError("The authenticated projection context changed.")

    def remember_witness(self, anchor):
        if not self.learn_witnesses:
            return
        key = (anchor["peer_id"], anchor["direction"])
        if key in self.learned_witnesses:
            previous = self.learned_witnesses[key]
            if "peer_proof" in anchor and "peer_proof" not in previous:
                self.learned_witnesses[key] = deepcopy(anchor)
            return
        if len(self.learned_witnesses) >= MAX_LEARNED_WITNESSES:
            if anchor["direction"] != "sent" or any(
                item["direction"] == "sent"
                for item in self.learned_witnesses.values()
            ):
                return
            self.learned_witnesses.pop(next(reversed(self.learned_witnesses)))
        self.learned_witnesses[key] = deepcopy(anchor)


def prepare_source_context(account_id, database, *, _learn_witnesses=False):
    """Read bounded table and sender metadata once, retaining exact owner proof."""
    native = database.connection
    tables = frozenset(
        row[0]
        for row in native.execute("SELECT name FROM sqlite_master WHERE type='table'")
    )
    if len(tables) > MAX_NATIVE_TABLES:
        raise RefreshError("The native database exceeds its bounded table budget.")
    names, peer_rows = {}, {}
    for row in native.execute(
        "SELECT rowid,user_name,is_session FROM Name2Id LIMIT ?", (MAX_NAMES + 1,)
    ):
        if len(names) >= MAX_NAMES:
            raise RefreshError("The native name index exceeds its bounded row budget.")
        value = dict(row)
        names[value["rowid"]] = value
        peer_rows.setdefault(value["user_name"], value)
    _owner_row(names, account_id)
    context = SourceProjectionContext(
        account_id,
        database,
        tables,
        names,
        peer_rows,
        bank._sha([database.source, database.account_directory]),
        native.total_changes,
        native.execute("PRAGMA schema_version").fetchone()[0],
    )
    context.learn_witnesses = _learn_witnesses is True
    return context


def projection_exclusion_reason(error):
    """Classify failures without returning exception text or source content."""
    if isinstance(error, MissingDictionaryError):
        return "row_missing_zstd_dictionary"
    if isinstance(error, WCDBBackendUnavailableError):
        return "row_compressed_text_backend_unavailable"
    if isinstance(error, WCDBDecodeError):
        return "row_wcdb_decode_failure"
    return {
        "A native message body has an unsupported storage class.": "row_unsupported_storage_class",
        "A native event has no supported server identifier.": "row_unsupported_server_identifier",
        "A native app system notice conflicts with its typed source.": "row_app_system_type_conflict",
        "A native pat notice crosses its authenticated conversation.": "row_pat_scope_conflict",
        "A native message has no authenticated sender.": "row_missing_authenticated_sender",
        "The native text cannot be projected faithfully.": "row_unsupported_typed_projection",
    }.get(str(error), "row_projection_rejected")


def resolve_scope(local_store_root, session_id):
    if not isinstance(session_id, str) or _SESSION.fullmatch(session_id) is None:
        raise RefreshNotice(RefreshIssue.INVALID_CONVERSATION)
    path = wechat_archive_path(local_store_root)
    bank._identity(path)
    with closing(sqlite3.connect(
        path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True
    )) as history:
        history.row_factory = sqlite3.Row
        row = history.execute(
            "SELECT c.account_key,c.peer_id,c.kind,p.account_id,p.account_key,p.identity_status "
            "FROM conversations c LEFT JOIN partitions p ON p.id=c.partition_id WHERE c.id=?",
            (session_id,),
        ).fetchone()
        if row is not None and not bank._refresh_partition_allowed(
            history, row["account_key"], row["account_id"], row["identity_status"]
        ):
            raise RefreshNotice(RefreshIssue.INVALID_CONVERSATION)
        if row is None:
            try:
                group = bank.recovered_group_scope(history, path, session_id)
            except (OSError, ValueError, TypeError, KeyError, sqlite3.Error):
                raise RefreshNotice(RefreshIssue.INVALID_CONVERSATION) from None
            if group is not None:
                return ConversationScope(
                    session_id, group["account_key"].removeprefix("account:"),
                    group["peer_id"], "group", recovery_group=True,
                )
    if (
        row is None
        or row[2] not in {"direct", "group"}
        or not isinstance(row[1], str)
        or not row[1]
        or not isinstance(row[3], str)
        or row[0] != "account:" + row[3]
        or row[4] != row[0]
        or row[1].startswith("gh_")
        or (row[2] == "group") != row[1].endswith(("@chatroom", "@im.chatroom"))
    ):
        raise RefreshNotice(RefreshIssue.INVALID_CONVERSATION)
    return ConversationScope(session_id, row[3], row[1], row[2])


def _table(peer):
    return "Msg_" + hashlib.md5(peer.encode(), usedforsecurity=False).hexdigest()


def _name_proof(row):
    return {"row": row, "row_sha256": bank._sha(row)}


def _owner_row(names, owner):
    """Require one exact authenticated owner mapping without assuming its local ID."""
    matches = [row for row in names.values() if row["user_name"] == owner]
    if len(matches) != 1:
        raise RefreshError(
            "The authenticated native owner needs one unambiguous name row."
        )
    try:
        return bank._checked_name_row(matches[0], expected_user=owner)
    except ValueError:
        raise RefreshError(
            "The authenticated native owner mapping is invalid."
        ) from None


def _comparison_signature(row):
    proof = json.loads(row["provenance"])
    # A non-app event has no app subtype. Old source adapters may omit the
    # optional field while the current text parser explicitly returns None.
    if (
        proof.get("message_type") in {1, 10000, 10002}
        and proof.get("appmsg_subtype") is None
    ):
        proof.pop("appmsg_subtype", None)
    return bank._event_signature({**dict(row), "provenance": json.dumps(proof)})


def _comparison_overlay_inputs(history_path):
    from .wechat_archive_relocation import receipt_identity
    from .wechat_resource_details import detail_input_identities
    from .wechat_secondary_completions import completion_input_identities

    relocation = receipt_identity(history_path)
    signing_key = None
    if relocation and not relocation.get("unavailable"):
        key_path = history_path.parent / "browser_cache" / "signing.key"
        try:
            state = key_path.lstat()
        except FileNotFoundError:
            pass
        else:
            signing_key = (
                state.st_dev, state.st_ino, state.st_size, state.st_mtime_ns, state.st_ctime_ns
            )
    return (
        completion_input_identities(history_path),
        detail_input_identities(history_path),
        relocation,
        signing_key,
    )


def _archive_comparison_indexes(local_store_root, history_path, history, scope, check_cancel):
    check_cancel()
    history.execute("PRAGMA temp_store=MEMORY")
    repository = WechatArchiveRepository(local_store_root)
    _conversations, message_table, status = repository._timeline_tables(
        history,
        _file_identity(history_path),
        conversation_id=scope.session_id,
        strict=True,
        include_ipad=False,
    )
    if status not in {"ready", "absent"}:
        raise RefreshError("The existing conversation timeline is temporarily unavailable.")
    check_cancel()
    known = {}
    for index, existing in enumerate(history.execute(
        f"SELECT * FROM {message_table} WHERE conversation_id=?",
        (scope.session_id,),
    )):
        if index >= MAX_ARCHIVE_ANCHOR_ROWS:
            raise RefreshError("The existing conversation exceeds its bounded row budget.")
        proof = json.loads(existing["provenance"])
        known.setdefault(str(proof.get("server_id")), set()).add(
            _comparison_signature(existing)
        )
        if (index + 1) % _ARCHIVE_CANCEL_ROWS == 0:
            check_cancel()
    check_cancel()
    archive = {}
    for index, row in enumerate(history.execute(
        "SELECT id,sender_id,direction,text,timestamp_value,provenance"
        " FROM main.messages WHERE conversation_id=?",
        (scope.session_id,),
    )):
        if index >= MAX_ARCHIVE_ANCHOR_ROWS:
            raise RefreshError("The original conversation exceeds its bounded anchor budget.")
        proof = json.loads(row["provenance"])
        if proof.get("message_type") == 1:
            archive.setdefault(str(proof.get("server_id")), []).append(row)
        if (index + 1) % _ARCHIVE_CANCEL_ROWS == 0:
            check_cancel()
    check_cancel()
    return known, archive


def _native_rows(connection, table, *, local_id=None, window=None):
    layout = list(connection.execute('PRAGMA table_info("' + table + '")'))
    columns = [row[1] for row in layout]
    if (local_id is not None or window is not None) and not any(
        row[1] == "local_id"
        and row[5]
        and (window is None or row[2].upper() == "INTEGER")
        for row in layout
    ):
        raise RefreshError("A native witness requires an indexed local primary key.")
    required = {
        "local_id",
        "server_id",
        "local_type",
        "create_time",
        "real_sender_id",
        "message_content",
    }
    marker = next(
        (name for name in columns if name.casefold() == "wcdb_ct_message_content"), None
    )
    if (
        not required.issubset(columns)
        or marker is not None and _IDENTIFIER.fullmatch(marker) is None
    ):
        raise RefreshError("A native message table has an unsupported schema.")
    # Keep an invalid NULL value distinct from a column absent from the schema.
    marker_sql = f'COALESCE("{marker}", -1)' if marker is not None else "NULL"
    condition = " WHERE local_id=?" if local_id is not None else ""
    parameters = [local_id] if local_id is not None else []
    if window is not None and window.after_local_id is not None:
        condition = " WHERE local_id>?"
        parameters = [window.after_local_id]
    limit = " LIMIT ?" if window is not None else ""
    if window is not None:
        parameters.append(bank.MAX_PACKET_MESSAGES - len(window.prefix_retry_ids))
    packed_sql = "NULL"
    if "packed_info_data" in {name.lower() for name in columns}:
        packed_sql = (
            "CASE WHEN (local_type & 0xFFFFFFFF) IN (3, 43) "
            "AND typeof(packed_info_data)='blob' AND length(packed_info_data)<=? "
            "THEN packed_info_data END"
        )
        parameters.insert(0, MAX_PACKED_MEDIA_BYTES)
    select_row = (
        'SELECT local_id,server_id,local_type,create_time,real_sender_id,message_content,'
        + marker_sql + ' AS compression_marker,' + packed_sql
        + ' AS packed_info_data FROM "' + table + '"'
    )
    if window is not None and (window.selected_ids is not None or window.prefix_retry_ids):
        fixed_parameters = (MAX_PACKED_MEDIA_BYTES,) if packed_sql != "NULL" else ()
        if window.selected_ids is not None:
            return _indexed_local_rows(connection, select_row, window.selected_ids, fixed_parameters)
        prefix = _indexed_local_rows(connection, select_row, window.prefix_retry_ids, fixed_parameters)
        return chain(prefix, connection.execute(select_row + condition + " ORDER BY local_id" + limit, parameters))
    return connection.execute(select_row + condition + " ORDER BY local_id" + limit, parameters)


def _indexed_local_rows(connection, select_row, ids, fixed_parameters=()):
    """Read sorted coordinates in SQLite bind-parameter-sized batches."""
    bind_limit = connection.getlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER) - len(fixed_parameters)
    batch_size = min(_SPARSE_QUERY_ROWS, bind_limit)
    if batch_size < 1:
        raise SparseComparisonUnavailable("Indexed comparison exceeds the SQLite parameter budget.")
    for start in range(0, len(ids), batch_size):
        batch = ids[start:start + batch_size]
        placeholders = ",".join("?" for _ in batch)
        yield from connection.execute(
            select_row + " WHERE local_id IN (" + placeholders + ") ORDER BY local_id",
            (*fixed_parameters, *batch),
        )


def is_native_server_id(value):
    return (isinstance(value, str) and re.fullmatch(r"[1-9][0-9]{0,18}", value) is not None
            and int(value) <= 2**63 - 1)


def _server(value):
    value = str(value)
    if not is_native_server_id(value):
        raise RefreshError("A native event has no supported server identifier.")
    return value


def _project_message(row, owner, kind, names, *, peer_id=None, text_limit=MAX_TEXT_BYTES):
    typ = row["local_type"] & 0xFFFFFFFF
    sender_id = row["real_sender_id"]
    if type(sender_id) is not int or sender_id < 0:
        raise RefreshError("A native message has no authenticated sender.")
    sender_row = names.get(sender_id)
    name = sender_row["user_name"] if sender_row else None
    sender = name if isinstance(name, str) else ""
    raw = row["message_content"]
    if not isinstance(raw, (str, bytes)):
        raise RefreshError("A native message body has an unsupported storage class.")
    message = {
        "local_id": row["local_id"],
        "local_type": row["local_type"],
        "server_id": _server(row["server_id"]),
        "create_time": row["create_time"],
        "sender_id": sender,
        "sender_label": sender,
        "direction": "sent" if sender == owner else "received",
        "real_sender_id": sender_id,
        "content_sha256": hashlib.sha256(
            raw.encode() if isinstance(raw, str) else raw
        ).hexdigest(),
    }
    projection = None
    if typ in {1, 49, 10000, 10002}:
        marker = row["compression_marker"]
        if marker is None:
            marker = infer_wcdb_compression_marker(raw)
        decoded = decode_wcdb_text(raw, marker, limit=text_limit)
        if (kind == "group" and sender and sender != owner
                and not (typ in {10000, 10002} and sender.endswith(("@chatroom", "@im.chatroom")))):
            for prefix in (sender + ":\r\n", sender + ":\n"):
                if decoded.startswith(prefix):
                    decoded = decoded[len(prefix) :]
                    break
        projection = extract_wechat_text(typ, decoded, peer_id=peer_id or "")
        if (
            kind == "group"
            and peer_id
            and projection is not None
            and projection.get("system_message_subtype") == "sysmsgtemplate"
            and (membership := native_membership_fields(decoded, peer_id, typ)) is not None
        ):
            projection["system_membership"] = membership
    pat = is_native_pat_projection(projection, row["local_type"])
    if (
        typ == 49
        and projection is not None
        and projection.get("text_extraction_kind") == "system_text"
        and not pat
    ):
        raise RefreshError(
            "A native app system notice conflicts with its typed source."
        )
    if pat and not is_native_pat_projection(
        projection, row["local_type"], peer_id=peer_id
    ):
        raise RefreshError(
            "A native pat notice crosses its authenticated conversation."
        )
    if typ in {10000, 10002} or pat:
        # A pat's internal row sender is not its action participant. Keep the
        # original sender coordinate while presenting the typed notice neutrally.
        message.update(sender_id="", sender_label="System Message", direction="unknown")
    else:
        if (
            not sender
            or kind == "direct" and peer_id is not None and sender not in {owner, peer_id}
            or kind == "group" and sender.endswith(("@chatroom", "@im.chatroom"))
        ):
            raise RefreshError("A native message has no authenticated sender.")
        try:
            bank._checked_name_row(sender_row, expected_user=sender, expected_row=sender_id)
        except ValueError:
            raise RefreshError("A native message has no authenticated sender.") from None
        message["sender_proof"] = _name_proof(sender_row)
    if projection is not None:
        message.update(text=projection["text"], native_text=projection)
    else:
        if typ in {1, 10000, 10002}:
            raise RefreshError("The native text cannot be projected faithfully.")
        resource_kind = _KINDS.get(typ, "unknown")
        label = _LABELS[resource_kind]
        message.update(
            text=label,
            resource={
                "kind": resource_kind,
                "label": label,
                "native_time": row["create_time"],
            },
        )
        if typ in {3, 43} and "packed_info_data" in row.keys():
            checksum = packed_media_md5(typ, row["packed_info_data"])
            if checksum:
                message["resource"]["checksum_md5"] = checksum
        if typ == 49:
            subtype = str(row["local_type"] >> 32)
            message["resource"]["app_subtype"] = subtype
            metadata = _app_metadata(decoded, False, False)
            if metadata.get("app_subtype") == subtype:
                if subtype == "6" and (filename := _app_label(metadata.get("filename"))):
                    # Filenames are inert evidence, never filesystem paths or file receipts.
                    if not any(mark in filename for mark in ("/", "\\", "<", ">", "\r", "\n")):
                        metadata["safe_title"] = filename
                message["resource"].update({
                    key: metadata[key]
                    for key in (*_APP_LABEL_FIELDS, "app_metadata_version")
                    if key in metadata
                })
    return message


def _project_native_row(row, names, scope, *, text_limit=MAX_TEXT_BYTES):
    try:
        return _project_message(
            row, scope.account_id, scope.kind, names, peer_id=scope.peer_id, text_limit=text_limit,
        ), None
    except (WCDBDecodeError, WCDBBackendUnavailableError, RefreshError) as error:
        return None, projection_exclusion_reason(error)


def _native_comparison_signature(packet, message):
    projected = bank._row(packet, message)
    return _comparison_signature({
        "sender_id": projected[3],
        "direction": projected[5],
        "text": projected[6],
        "timestamp_value": projected[8],
        "provenance": projected[11],
    })


def _project_native_batch(rows, limits, names, scope, packet):
    result = []
    for row, limit in zip(rows, limits, strict=True):
        message, reason = _project_native_row(row, names, scope, text_limit=limit)
        signature = _native_comparison_signature(packet, message) if reason is None else None
        result.append((message, reason, signature))
    return result


def _projectable_rows(rows, check_cancel):
    for index, row in enumerate(rows):
        check_cancel()
        if index >= bank.MAX_PACKET_MESSAGES:
            raise RefreshError("This conversation exceeds its bounded native refresh budget.")
        yield row


def _projection_row_cost(row, names):
    server = row["server_id"]
    sender_id = row["real_sender_id"]
    marker = row["compression_marker"]
    if (
        not (type(server) is int or isinstance(server, str) and len(server) <= 19)
        or any(type(row[field]) is not int for field in ("local_id", "local_type", "create_time"))
        or sender_id is not None and type(sender_id) is not int
        or marker is not None and type(marker) is not int
    ):
        return None
    sender = names.get(sender_id)
    name_bytes = 0
    if sender is not None:
        name = sender["user_name"]
        if not isinstance(name, str) or type(sender["is_session"]) not in (int, type(None)):
            return None
        name_bytes = 4 * len(name)
    value = row["message_content"]
    size = 4 * len(value) if isinstance(value, (str, bytes)) else 0
    limit = MAX_TEXT_BYTES
    if (
        isinstance(value, bytes)
        and row["local_type"] & 0xFFFFFFFF in {1, 49, 10000, 10002}
        and (marker in (2, 3, 4, 5) or marker is None and value.startswith(ZSTD_FRAME_MAGIC))
    ):
        try:
            declared = get_wcdb_frame_size(value)
        except (WCDBDecodeError, WCDBBackendUnavailableError):
            return None
        if declared is None or declared > MAX_TEXT_BYTES:
            return None
        # Enforce the declared size during decoding, not only during scheduling.
        limit = declared
        size = max(size, 4 * limit)
    if "packed_info_data" in row.keys() and isinstance(row["packed_info_data"], bytes):
        size += len(row["packed_info_data"])
    return 1024 + size + name_bytes, limit


def _projection_batches(rows, names):
    batch, limits, cost = [], [], 0
    for row in rows:
        budget = _projection_row_cost(row, names)
        if batch and (budget is None or cost + budget[0] > _PROJECTION_BATCH_BYTES):
            yield batch, limits
            batch, limits, cost = [], [], 0
        if budget is None or budget[0] > _PROJECTION_BATCH_BYTES:
            # Unusual or oversized SQLite fields stay in the owning process.
            yield [row], None
            continue
        size, limit = budget
        batch.append(row)
        limits.append(limit)
        cost += size
        if len(batch) == _PROJECTION_BATCH_ROWS:
            yield batch, limits
            batch, limits, cost = [], [], 0
    if batch:
        yield batch, limits


def _require_projection_generation(expected):
    if account_code_identity() != expected:
        raise ValueError("The native projection worker uses another comparison generation.")


@contextmanager
def native_projection_executor(*, reserve_for_archive_reads=False):
    """Scale this bounded CPU stage independently of the general worker pool."""
    resources = discover_compute_resources()
    cores = resources.physical_cpu_count or resources.logical_cpu_count
    cpu_limit = _MAX_NATIVE_PROJECTION_WORKERS
    if reserve_for_archive_reads:
        # Account refresh can run while the archive builds a verified view.
        cpu_limit = min(resources.cpu_process_workers, max(1, (cores - 2) // 2))
    workers = max(1, min(
        cpu_limit, cores - 2,
        resources.max_in_flight_bytes // _PROJECTION_BATCH_BYTES,
    ))
    if workers == 1 or not hasattr(ProcessPoolExecutor, "terminate_workers"):
        yield None, 1
        return
    try:
        options = {}
        if reserve_for_archive_reads:
            options = {"initializer": _require_projection_generation, "initargs": (account_code_identity(),)}
        executor = ProcessPoolExecutor(max_workers=workers, mp_context=get_context("spawn"), **options)
    except (OSError, ValueError):
        yield None, 1
        return
    try:
        yield executor, workers
    except BaseException:
        executor.terminate_workers()
        raise
    else:
        executor.shutdown()


def _ordered_native_projection(
    rows, names, scope, executor, check_cancel, *, packet, in_flight=_PROJECTION_IN_FLIGHT,
):
    """Decode bounded batches in a process pool and consume them in native order."""
    rows = _projectable_rows(rows, check_cancel)
    header = {key: value for key, value in packet.items() if key != "messages"}
    if executor is None or len(bank._json(header).encode()) > 64 * 1024:
        for row in rows:
            yield row, *_project_native_row(row, names, scope), None
        return

    batches = _projection_batches(rows, names)
    first, second = next(batches, None), next(batches, None)
    if second is None:
        for row in first[0] if first else ():
            yield row, *_project_native_row(row, names, scope), None
        return
    pending = deque()
    in_flight = max(1, min(in_flight, _MAX_NATIVE_PROJECTION_WORKERS))

    def submit(batch, limits):
        nonlocal executor
        if limits is None or executor is None or len(batch) < max(1, _PROJECTION_BATCH_ROWS // 8):
            return batch, None
        selected_names = {
            identifier: names[identifier] for row in batch
            if (identifier := row["real_sender_id"]) in names
        }
        try:
            future = executor.submit(
                _project_native_batch, [dict(row) for row in batch], limits, selected_names, scope, header,
            )
        except BrokenProcessPool:
            executor = None
            future = None
        return batch, future

    def consume(batch, future):
        nonlocal executor
        if future is not None:
            while not future.done():
                check_cancel()
                wait((future,), timeout=0.1)
            check_cancel()
            try:
                output = future.result()
            except BrokenProcessPool:
                executor = None
            else:
                for index, (row, result) in enumerate(zip(batch, output, strict=True)):
                    if index % 64 == 0:
                        check_cancel()
                    yield row, *result
                return
        for row in batch:
            check_cancel()
            yield row, *_project_native_row(row, names, scope), None

    try:
        for batch, limits in chain((first, second), batches):
            pending.append(submit(batch, limits))
            if len(pending) == in_flight:
                yield from consume(*pending[0])
                pending.popleft()
        while pending:
            yield from consume(*pending[0])
            pending.popleft()
    finally:
        # A byte-limited caller will retry from its last consumed row. Retire
        # every speculative batch before the next window can submit more work.
        running = {
            future for _, future in pending
            if future is not None and not future.cancel() and not future.done()
        }
        while running:
            check_cancel()
            _, running = wait(running, timeout=0.1)


def _archive_anchor(archived, row, message, peer, peer_row):
    proof = json.loads(archived["provenance"])
    try:
        stamp = datetime.fromisoformat(archived["timestamp_value"])
    except (ValueError, TypeError):
        return None
    if (
        row["local_type"] != 1
        or proof.get("message_type") != 1
        or str(proof.get("server_id")) != message["server_id"]
        or proof.get("unix_timestamp") != row["create_time"]
        or archived["text"] != message["text"]
        or archived["sender_id"] != message["sender_id"]
        or archived["direction"] != message["direction"]
        or stamp.tzinfo is None
        or stamp.timestamp() != row["create_time"]
    ):
        return None
    return {
        "archive_message_id": archived["id"],
        "peer_id": peer,
        "peer_proof": _name_proof(peer_row),
        "server_id": message["server_id"],
        "message_type": 1,
        "create_time": row["create_time"],
        "direction": message["direction"],
        "sender_id": message["sender_id"],
        "text_sha256": hashlib.sha256(message["text"].encode()).hexdigest(),
        "table": _table(peer),
        "local_id": row["local_id"],
        "content_sha256": message["content_sha256"],
        "real_sender_id": row["real_sender_id"],
        "sender_proof": message["sender_proof"],
    }


def _stored_witnesses(local_store_root, scope, source, directory, check_cancel):
    """Reuse at most 32 known coordinates; never search unrelated chat bodies."""
    path = bank.mac_recovery_bank_path(local_store_root)
    if not path.exists():
        return []
    identity = bank._identity(path)
    selected = {}
    with sqlite3.connect(
        path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True
    ) as stored:
        operations = 0

        def bounded_query():
            nonlocal operations
            check_cancel()
            operations += 1
            return int(operations > 100)

        stored.set_progress_handler(bounded_query, 1_000)
        # Reject other shards before extracting account metadata. SQLite can
        # short-circuit WHEN conditions, keeping sparse shards within the scan budget.
        matching_proof = (
            "CASE WHEN length(CAST(proof AS BLOB)) <= ? THEN "
            "CASE WHEN json_valid(proof) THEN CASE WHEN "
            "json_extract(proof,'$.source.database_relative_path')=? AND "
            "json_extract(proof,'$.account_binding.account_directory')=? AND "
            "json_extract(proof,'$.account_id')=? THEN 1 END END END"
        )
        source_parameters = (
            _MAX_STORED_WITNESS_PROOF_BYTES, source["database_relative_path"],
            directory, scope.account_id,
        )
        queries = (
            (
                "SELECT proof FROM conversation_proofs WHERE conversation_id=? AND "
                + matching_proof + " ORDER BY source_id LIMIT 16",
                (scope.session_id, *source_parameters),
            ),
            (
                "SELECT proof FROM sources WHERE account_id=? AND "
                + matching_proof + " ORDER BY id LIMIT 32",
                (scope.account_id, *source_parameters),
            ),
        )
        for query, parameters in queries:
            for (encoded,) in stored.execute(query, parameters):
                check_cancel()
                if (
                    not isinstance(encoded, str)
                    or len(encoded.encode()) > _MAX_STORED_WITNESS_PROOF_BYTES
                ):
                    raise RefreshError(
                        "A stored account proof exceeds its bounded metadata budget."
                    )
                packet = json.loads(encoded)
                binding = packet.get("account_binding")
                if (
                    packet.get("account_id") != scope.account_id
                    or not isinstance(binding, dict)
                    or binding.get("account_directory") != directory
                    or packet.get("source", {}).get("database_relative_path")
                    != source["database_relative_path"]
                ):
                    continue
                bank._account_binding_shape(packet)
                for anchor in binding["anchors"]:
                    selected.setdefault(
                        (
                            anchor["table"],
                            anchor["local_id"],
                            anchor["archive_message_id"],
                        ),
                        anchor,
                    )
                    if len(selected) >= 32:
                        break
                if len(selected) >= 32:
                    break
            if len(selected) >= 32:
                break
    if bank._identity(path) != identity:
        raise RefreshError("The stored account proof changed during verification.")
    return list(selected.values())


def valid_witness_coordinate(item, *, compact=False):
    if not isinstance(item, dict):
        return False
    fields = item.keys()
    if fields != LEGACY_WITNESS_FIELDS and (
        not WITNESS_FIELDS.issubset(fields) or compact and fields != WITNESS_FIELDS
        or not is_native_server_id(item["server_id"])
    ):
        return False
    return (
        isinstance(item["peer_id"], str) and item["table"] == _table(item["peer_id"])
        and item["direction"] in ("sent", "received")
        and type(item["local_id"]) is int and 0 < item["local_id"] < 2**63
        and isinstance(item["archive_message_id"], str)
        and re.fullmatch(r"[a-f0-9]{64}", item["archive_message_id"]) is not None
    )


def _verified_witness_anchor(native, history, owner, names, peer_rows, tables, coordinate, owner_row):
    if not valid_witness_coordinate(coordinate):
        return None
    peer, table = coordinate["peer_id"], coordinate["table"]
    if table not in tables or peer not in peer_rows:
        return None
    archived = history.execute(
        "SELECT m.*,c.peer_id,c.partition_id,p.account_id,p.identity_status "
        "FROM messages m JOIN conversations c ON c.id=m.conversation_id "
        "JOIN partitions p ON p.id=c.partition_id WHERE m.id=?",
        (coordinate["archive_message_id"],),
    ).fetchone()
    partition = "ios-" + hashlib.md5(owner.encode(), usedforsecurity=False).hexdigest()
    if (archived is None or archived["peer_id"] != peer or archived["account_id"] != owner
            or archived["partition_id"] != partition or archived["identity_status"] != "Verified archive ID"):
        return None
    rows = _native_rows(native, table, local_id=coordinate["local_id"])
    row = rows.fetchone()
    if row is None or row["local_type"] != 1 or rows.fetchone() is not None:
        return None
    try:
        bank._checked_name_row(peer_rows[peer], expected_user=peer)
        message = _project_message(
            row, owner, "group" if peer.endswith(("@chatroom", "@im.chatroom")) else "direct",
            names, peer_id=peer,
        )
    except (ValueError, WCDBBackendUnavailableError):
        return None
    if (message["direction"] != coordinate["direction"]
            or "server_id" in coordinate and coordinate["server_id"] != message["server_id"]):
        return None
    if message["direction"] == "sent" and (
        row["real_sender_id"] != owner_row["rowid"] or message["sender_proof"] != _name_proof(owner_row)
    ):
        return None
    # The archive ID and native primary key must independently reproduce the same
    # server ID, time, sender, direction and text, including for legacy coordinates.
    return _archive_anchor(archived, row, message, peer, peer_rows[peer])


def restore_legacy_witnesses(local_store_root, scope, database, context, witnesses, check_cancel):
    """Upgrade five-field coordinates only after replaying their native and archive evidence."""
    context.require_current(database, scope.account_id)
    owner_row = _owner_row(context.names, scope.account_id)
    uri = wechat_archive_path(local_store_root).resolve().as_uri() + "?mode=ro&immutable=1"
    upgraded = []
    with closing(sqlite3.connect(uri, uri=True)) as history:
        history.row_factory = sqlite3.Row
        for coordinate in witnesses:
            check_cancel()
            if "server_id" in coordinate:
                upgraded.append(coordinate)
                continue
            anchor = _verified_witness_anchor(
                database.connection, history, scope.account_id, context.names,
                context.peer_rows, context.tables, coordinate, owner_row,
            )
            if anchor is None:
                return None
            upgraded.append({**coordinate, "server_id": anchor["server_id"]})
    context.require_current(database, scope.account_id)
    return upgraded


def _global_binding(
    local_store_root,
    native,
    history,
    scope,
    source,
    directory,
    names,
    peer_rows,
    tables,
    check_cancel,
    *,
    learned_witnesses=(),
):
    owner_row = _owner_row(names, scope.account_id)
    owner_proof = _name_proof(owner_row)
    selected = []
    coordinates = _stored_witnesses(
        local_store_root, scope, source, directory, check_cancel
    )
    if learned_witnesses:
        if (
            not isinstance(learned_witnesses, (tuple, list))
            or len(learned_witnesses) > MAX_LEARNED_WITNESSES
        ):
            raise RefreshError("The learned source witness pool exceeds its budget.")
        positions = {}
        for coordinate in (*learned_witnesses, *coordinates):
            if not valid_witness_coordinate(coordinate):
                continue
            key = (coordinate["table"], coordinate["local_id"], coordinate["archive_message_id"])
            previous = positions.get(key)
            # Native/bank anchors carry a peer proof. Receipts carry only coordinates.
            if (previous is None or "peer_proof" in coordinate and "peer_proof" not in previous
                    or "server_id" in coordinate and "server_id" not in previous):
                positions[key] = coordinate
        coordinates = sorted(positions.values(), key=lambda value: value["direction"] != "sent")
        coordinates = coordinates[:MAX_LEARNED_WITNESSES]
    for coordinate in coordinates:
        check_cancel()
        anchor = _verified_witness_anchor(
            native, history, scope.account_id, names, peer_rows, tables, coordinate, owner_row,
        )
        if anchor is None:
            continue
        if not any(item["peer_id"] == anchor["peer_id"] and item["direction"] == anchor["direction"]
                   for item in selected):
            selected.append(anchor)
        if len({item["peer_id"] for item in selected}) >= 2 and any(
            item["direction"] == "sent" for item in selected
        ):
            sent = next(item for item in selected if item["direction"] == "sent")
            other = next(
                item for item in selected if item["peer_id"] != sent["peer_id"]
            )
            return {
                "schema_version": 2,
                "account_id": scope.account_id,
                "account_directory": directory,
                "owner_proof": owner_proof,
                "source": {field: source[field] for field in _SOURCE_BINDING_FIELDS},
                "anchors": [sent, other],
            }
    raise SourceAccountBindingUnavailable(
        "This database has insufficient independently revalidated account evidence."
    )


def prepare_packet(
    local_store_root,
    scope,
    database,
    *,
    check_cancel=None,
    context=None,
    on_excluded=None,
    on_counts=None,
    on_scan_started=None,
    on_rows_scanned=None,
    comparison=None,
    projection_executor=None,
    projection_in_flight=_PROJECTION_IN_FLIGHT,
    new_group_proof=None,
    _window=None,
    _local_anchor_pool=None,
):
    """Return changed events and optionally report rows consumed by this packet."""
    check_cancel = check_cancel if check_cancel is not None else lambda: None
    check_cancel()
    native = database.connection
    context = context or prepare_source_context(scope.account_id, database)
    context.require_current(database, scope.account_id)
    tables, names, peer_rows = context.tables, context.names, context.peer_rows
    table = _table(scope.peer_id)
    if table not in tables:
        return None, {"total": 0, "existing": 0, "excluded": 0}
    try:
        peer_row = bank._checked_name_row(peer_rows.get(scope.peer_id), expected_user=scope.peer_id)
    except ValueError:
        raise SourceAccountBindingUnavailable(
            "This database has no exact authenticated peer mapping for this conversation."
        ) from None
    source = dict(database.source, table=table)
    packet = {
        "schema_version": 2,
        "receipt_id": "refresh-" + source["snapshot_id"],
        "account_id": scope.account_id,
        "session_id": scope.session_id,
        "peer_id": scope.peer_id,
        "conversation_kind": scope.kind,
        "peer_proof": _name_proof(peer_row),
        "source": source,
        "anchors": [],
        "messages": [],
    }
    if new_group_proof is not None:
        owner_hash = hashlib.md5(scope.account_id.encode(), usedforsecurity=False).hexdigest()
        packet["new_conversation"] = {
            "schema_version": 1,
            "partition_id": "ios-" + owner_hash,
            "discovery": deepcopy(new_group_proof),
        }
    history_path = wechat_archive_path(local_store_root)
    if comparison is not None:
        comparison.require_current(history_path, scope)
    history = sqlite3.connect(
        history_path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True
    )
    history.row_factory = sqlite3.Row
    projected_rows = None
    try:
        if comparison is None:
            known, archive = _archive_comparison_indexes(
                local_store_root, history_path, history, scope, check_cancel
            )
        else:
            known, archive = comparison.indexes(
                local_store_root, history_path, history, scope, check_cancel
            )
        if on_scan_started is not None:
            on_scan_started()
        local_anchors = {} if _local_anchor_pool is None else _local_anchor_pool
        counts = {"total": 0, "existing": 0, "excluded": 0}
        reported = 0
        message_bytes = 0
        header_bytes = len(bank._json(packet).encode())
        header_reserve = min(64 * 1024, max(1024, bank.MAX_PACKET_BYTES // 16))
        def record_exclusion(row, reason):
            counts["excluded"] += 1
            if on_excluded is not None:
                try:
                    server = _server(row["server_id"])
                except RefreshError:
                    server = None
                on_excluded({
                    "server_id": server,
                    "unix_timestamp": row["create_time"] if type(row["create_time"]) is int else None,
                    "native_type": row["local_type"] if type(row["local_type"]) is int else None,
                    "source_complete": not database.partial and source.get("integrity_check") == "ok",
                    "source_authenticated": (
                        source.get("integrity_check") == "ok"
                        and has_authenticated_content_pages(source)
                    ),
                    "source_proof": source,
                    "main_sha256": source.get("main_sha256"),
                    "wal_sha256": source.get("wal_sha256"),
                    "reason": reason,
                    "account_id": scope.account_id,
                    "session_id": scope.session_id,
                    "source_id": source["source_id"],
                    "snapshot_id": source["snapshot_id"],
                    "database_relative_path": source["database_relative_path"],
                    "table": table,
                    "local_id": row["local_id"] if type(row["local_id"]) is int else None,
                    "message_type": row["local_type"] & 0xFFFFFFFF if type(row["local_type"]) is int else None,
                })

        projected_rows = _ordered_native_projection(
            _native_rows(native, table, window=_window), names, scope,
            projection_executor, check_cancel, packet=packet,
            in_flight=projection_in_flight,
        )
        for row, message, reason, signature in projected_rows:
            if on_rows_scanned is not None and counts["total"] - reported >= _SCAN_PROGRESS_ROWS:
                # The current row may cross the byte limit. The preceding rows cannot be rewound.
                reported = counts["total"]
                on_rows_scanned(reported)
            counts["total"] += 1
            previous_local_id = _window.last_local_id if _window is not None else None
            if _window is not None:
                _window.last_local_id = row["local_id"]
            if reason is not None:
                record_exclusion(row, reason)
                continue
            try:
                for original in archive.get(message["server_id"], ()):
                    anchor = _archive_anchor(
                        original, row, message, scope.peer_id, peer_row
                    )
                    if anchor:
                        if len(local_anchors) < 2 or _local_anchor_pool is None:
                            local_anchors[message["server_id"]] = anchor
                        context.remember_witness(anchor)
                if signature is None:
                    signature = _native_comparison_signature(packet, message)
                if signature in known.get(message["server_id"], ()):
                    counts["existing"] += 1
                    continue
                if _window is not None:
                    encoded_bytes = len(bank._json(message).encode()) + 1
                    if (
                        header_bytes + header_reserve + message_bytes + encoded_bytes
                        > bank.MAX_PACKET_BYTES
                    ):
                        if not packet["messages"]:
                            raise _PacketBudgetExceeded(
                                "A native projection exceeds its packet byte budget."
                            )
                        counts["total"] -= 1
                        _window.last_local_id = previous_local_id
                        _window.byte_limited = True
                        break
                    message_bytes += encoded_bytes
                # Validate every candidate with the established packet validator below.
                packet["messages"].append(message)
            except _PacketBudgetExceeded:
                raise
            except (WCDBDecodeError, WCDBBackendUnavailableError, RefreshError) as error:
                record_exclusion(row, projection_exclusion_reason(error))
        context.require_current(database, scope.account_id)
        if on_rows_scanned is not None and counts["total"] > reported:
            on_rows_scanned(counts["total"])
        if on_counts is not None:
            on_counts(dict(counts))
        if not packet["messages"]:
            if comparison is not None:
                comparison.require_current(history_path, scope)
            return None, counts
        if scope.recovery_group and new_group_proof is None:
            raise SourceAccountBindingUnavailable(
                "The recovery-only group needs current native session and contact proof."
            )
        if len(local_anchors) >= 2 and new_group_proof is None:
            packet["anchors"] = [
                {
                    field: anchor[field]
                    for field in ("server_id", "archive_message_id", "text_sha256")
                }
                for anchor in list(local_anchors.values())[:2]
            ]
        else:
            source["account_directory"] = database.account_directory
            binding_key = (
                str(history_path.resolve()),
                tuple(_file_identity(history_path).items()),
            )
            if binding_key not in context.bindings:
                context.bindings[binding_key] = _global_binding(
                    local_store_root,
                    native,
                    history,
                    scope,
                    source,
                    database.account_directory,
                    names,
                    peer_rows,
                    tables,
                    check_cancel,
                    learned_witnesses=tuple(context.learned_witnesses.values()),
                )
            packet["account_binding"] = deepcopy(context.bindings[binding_key])
        bank._validate_packet(packet, (scope.account_id,))
        bank._binding(history, packet)
        if comparison is not None:
            comparison.require_current(history_path, scope)
        return packet, counts
    finally:
        try:
            if projected_rows is not None:
                projected_rows.close()
        finally:
            history.close()


def count_native_scope_rows(scope, database):
    """Count one peer's rows in the same authenticated snapshot used for projection."""
    native = database.connection
    table = _table(scope.peer_id)
    if native.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone() is None:
        return 0
    return native.execute('SELECT COUNT(*) FROM "' + table + '"').fetchone()[0]


def _has_indexed_local_id(connection, table):
    primary = [(row[1], row[2].upper()) for row in connection.execute(
        'PRAGMA table_info("' + table + '")'
    ) if row[5]]
    return primary == [("local_id", "INTEGER")]


def _verify_sparse_coordinates(
    local_store_root, scope, database, context, comparison, history_path,
    total, retry_ids, anchor_ids, check_cancel, *, resume=None,
):
    """Validate the entire selection and its original anchors before reporting any work."""
    if (not isinstance(retry_ids, tuple) or len(retry_ids) > min(total, MAX_SPARSE_RETRY_IDS)
            or not retry_ids and resume is None
            or not isinstance(anchor_ids, tuple) or len(anchor_ids) > 2
            or any(type(value) is not int or not 0 < value < 2**63 for value in chain(retry_ids, anchor_ids))
            or any(a >= b for a, b in zip(retry_ids, retry_ids[1:]))
            or len(set(anchor_ids)) != len(anchor_ids)):
        raise SparseComparisonUnavailable("Invalid indexed comparison coordinates.")
    connection = database.connection
    table = _table(scope.peer_id)
    if not _has_indexed_local_id(connection, table):
        raise SparseComparisonUnavailable("The native table has no unique indexed local ID.")
    comparison.require_current(history_path, scope)
    if resume is not None:
        covered, endpoint = connection.execute(
            'SELECT COUNT(*), MAX(local_id) FROM "' + table + '" WHERE local_id<=?',
            (resume.after_local_id,),
        ).fetchone()
        if ((covered, endpoint) != (resume.covered_rows, resume.after_local_id)
                or not 0 < covered <= total
                or any(value > endpoint for value in chain(retry_ids, anchor_ids))):
            raise SparseComparisonUnavailable("The saved prefix no longer matches the native table.")
    selected = _indexed_local_rows(connection, 'SELECT local_id FROM "' + table + '"', retry_ids)
    seen = 0
    for index, row in enumerate(selected):
        if index >= len(retry_ids) or row[0] != retry_ids[index]:
            raise SparseComparisonUnavailable("A stored local coordinate is unavailable.")
        if index % _SPARSE_QUERY_ROWS == 0:
            check_cancel()
        seen = index + 1
    if seen != len(retry_ids):
        raise SparseComparisonUnavailable("A stored local coordinate is unavailable.")
    anchors = {}
    if anchor_ids:
        try:
            peer_row = bank._checked_name_row(context.peer_rows.get(scope.peer_id), expected_user=scope.peer_id)
        except ValueError:
            raise SparseComparisonUnavailable("A stored native anchor lost its peer mapping.") from None
        archive_uri = history_path.resolve().as_uri() + "?mode=ro&immutable=1"
        with closing(sqlite3.connect(archive_uri, uri=True)) as archive_db:
            archive_db.row_factory = sqlite3.Row
            _, archive = comparison.indexes(local_store_root, history_path, archive_db, scope, check_cancel)
        for local_id in anchor_ids:
            check_cancel()
            row = _native_rows(connection, table, local_id=local_id).fetchone()
            if row is None or row["local_type"] != 1:
                raise SparseComparisonUnavailable("A stored native anchor is unavailable.")
            message, reason = _project_native_row(row, context.names, scope)
            if reason is not None:
                raise SparseComparisonUnavailable("A stored native anchor is unreadable.")
            for index, original in enumerate(archive.get(message["server_id"], ())):
                if index % _ARCHIVE_CANCEL_ROWS == 0:
                    check_cancel()
                anchor = _archive_anchor(original, row, message, scope.peer_id, peer_row)
                if anchor and anchor["server_id"] not in anchors:
                    anchors[anchor["server_id"]] = anchor
                    break
            else:
                raise SparseComparisonUnavailable("A stored native anchor does not match the original archive.")
    context.require_current(database, scope.account_id)
    comparison.require_current(history_path, scope)
    for anchor in anchors.values():
        context.remember_witness(anchor)
    return anchors


def iter_prepare_packets(
    local_store_root,
    scope,
    database,
    *,
    context=None,
    check_cancel=None,
    on_excluded=None,
    on_counts=None,
    on_scan_started=None,
    on_rows_scanned=None,
    comparison=None,
    projection_executor=None,
    projection_in_flight=_PROJECTION_IN_FLIGHT,
    new_group_proof=None,
    _native_count=None,
    _selected_local_ids=None,
    _anchor_local_ids=(),
    _resume=None,
    on_window_complete=None,
    on_scope_anchors=None,
):
    """Split one pinned scope into bounded packets without weakening any proof.

    Every window examines at most the existing packet row limit. The full scope
    retains the existing one-million-row anchor boundary, and serialized packets
    retain their existing byte boundary. The original prepare_packet API remains
    a single-packet operation with its original physical-row limit.
    Row progress is cumulative across windows of the same source.
    The window callback receives the verified prefix size, its last local ID,
    retained anchor IDs, and candidate IDs that still need publication.
    """
    check_cancel = check_cancel if check_cancel is not None else lambda: None
    context = context or prepare_source_context(scope.account_id, database)
    context.require_current(database, scope.account_id)
    table = _table(scope.peer_id)
    if table not in context.tables:
        if _selected_local_ids is not None or _resume is not None:
            raise SparseComparisonUnavailable("The stored comparison table is unavailable.")
        return
    # Global refresh already counted the table on this read-only snapshot.
    total = _native_count
    if total is None:
        total = count_native_scope_rows(scope, database)
    if type(total) is not int or not 0 <= total <= MAX_ARCHIVE_ANCHOR_ROWS:
        raise RefreshError("The native scope exceeds its bounded global row budget.")
    history = wechat_archive_path(local_store_root)
    if comparison is None:
        comparison = ConversationComparison(history, scope, bank._inputs(history))
    anchors = {}
    prefix_rows, prefix_retries = 0, ()
    if _resume is not None:
        if _selected_local_ids is not None or _anchor_local_ids:
            raise SparseComparisonUnavailable("A saved prefix requires a native table scan.")
        prefix_rows, prefix_retries = _resume.covered_rows, _resume.retry_ids
        anchors = _verify_sparse_coordinates(
            local_store_root, scope, database, context, comparison, history,
            total, prefix_retries, _resume.anchor_ids, check_cancel, resume=_resume,
        )
        total += len(prefix_retries) - prefix_rows
    elif _selected_local_ids is not None:
        anchors = _verify_sparse_coordinates(
            local_store_root, scope, database, context, comparison, history,
            total, _selected_local_ids, _anchor_local_ids, check_cancel,
        )
        total = len(_selected_local_ids)
    elif _anchor_local_ids:
        raise SparseComparisonUnavailable("Stored anchors require an indexed comparison.")
    elif on_window_complete is not None and not _has_indexed_local_id(database.connection, table):
        # A full scan can compare some schemas that cannot safely replay indexed coordinates.
        on_window_complete = None
    if total < MIN_PARALLEL_PROJECTION_ROWS:
        projection_executor = None
    scanned, after_local_id = 0, None

    def report_window_rows(rows):
        on_rows_scanned(scanned + rows)

    while scanned < total:
        check_cancel()
        context.require_current(database, scope.account_id)
        window = _NativeWindow(after_local_id=after_local_id)
        if _selected_local_ids is not None:
            window.selected_ids = _selected_local_ids[scanned:scanned + bank.MAX_PACKET_MESSAGES]
        if _resume is not None:
            # Retry unresolved prefix rows in order, then continue above the saved cursor.
            window.after_local_id = max(_resume.after_local_id, after_local_id or 0)
            window.prefix_retry_ids = prefix_retries[scanned:scanned + bank.MAX_PACKET_MESSAGES]
        packet, counts = prepare_packet(
            local_store_root,
            scope,
            database,
            context=context,
            check_cancel=check_cancel,
            on_excluded=on_excluded,
            on_counts=on_counts,
            on_scan_started=on_scan_started,
            on_rows_scanned=report_window_rows if on_rows_scanned is not None else None,
            comparison=comparison,
            projection_executor=projection_executor,
            projection_in_flight=projection_in_flight,
            new_group_proof=new_group_proof,
            _window=window,
            _local_anchor_pool=anchors,
        )
        if (
            not counts["total"]
            or type(window.last_local_id) is not int
            or after_local_id is not None
            and window.last_local_id <= after_local_id
        ):
            raise RefreshError("Native packet windows did not make bounded progress.")
        scanned += counts["total"]
        after_local_id = window.last_local_id
        if scanned > total:
            raise RefreshError("The native scope changed between packet windows.")
        if (on_window_complete is not None and _selected_local_ids is None
                and scanned > len(prefix_retries)):
            check_cancel()
            context.require_current(database, scope.account_id)
            comparison.require_current(history, scope)
            on_window_complete(
                prefix_rows + scanned - len(prefix_retries),
                after_local_id,
                tuple(anchor["local_id"] for anchor in anchors.values()
                      if anchor["local_id"] <= after_local_id),
                () if packet is None else tuple(message["local_id"] for message in packet["messages"]),
            )
        if packet is not None:
            yield packet
    if on_scope_anchors is not None:
        check_cancel()
        context.require_current(database, scope.account_id)
        comparison.require_current(history, scope)
        on_scope_anchors(tuple(anchor["local_id"] for anchor in anchors.values()))
