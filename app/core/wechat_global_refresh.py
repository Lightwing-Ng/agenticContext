"""Prepare bounded global Mac refresh packets without publishing or reading new keys.

Code version: v1.11.1-codex.0

Inventory reads canonical scope metadata and the existing verified-key registry. The
iterator decrypts one configured shard at a time and retains the existing per-scope
comparison, packet validation, and account binding. It never publishes, writes a
plaintext snapshot, discovers credentials, or substitutes an inferred sender.
"""

from __future__ import annotations

from collections import Counter
from contextlib import closing, nullcontext
from dataclasses import dataclass, field, replace
import hashlib
from pathlib import Path
import sqlite3
from time import sleep

from . import wechat_macos_recovery_bank as bank
from .wechat_archive import WechatTimelineProjectionError, _identifier, wechat_archive_path
from .wechat_mac_refresh_projection import (
    ConversationScope,
    MAX_ARCHIVE_ANCHOR_ROWS,
    MIN_PARALLEL_PROJECTION_ROWS,
    SparseComparisonUnavailable,
    _SESSION,
    _table,
    iter_prepare_packets,
    native_projection_executor,
    prepare_source_context,
    restore_legacy_witnesses,
)
from .wechat_mac_refresh_source import (
    KeyRegistry,
    RefreshError,
    SourceAccountBindingUnavailable,
    SourceSnapshotChanged,
    _DIRECTORY,
    read_database,
    read_database_with_retry,
)


MAX_GLOBAL_SCOPES = 100_000


class GlobalRefreshCancelled(RefreshError):
    """The caller cancelled preparation; never reinterpret it as a skipped source."""


class GlobalRefreshInputChanged(RefreshError):
    """The pinned canonical archive changed during read-only preparation."""


@dataclass(frozen=True)
class GlobalRefreshInventory:
    """Private scope/reference metadata plus a content-free count summary.

    ``account_ids`` contains only canonical owners with accepted references and is
    the publisher's explicit account allowlist. ``summary`` contains
    total_archived_accounts, accounts_total, accounts_with_keys,
    accounts_without_keys, eligible_scopes, configured_sources,
    configured_source_bytes, unavailable_sources, and unavailable_accounts.
    Source bytes describe encrypted main files. An unfiltered inventory counts
    resident unconfigured shards in recognized account directories, including
    directories with no configured source references.
    """

    account_ids: tuple[str, ...]
    scopes: tuple[ConversationScope, ...] = field(repr=False)
    references: tuple = field(repr=False)
    history_path: Path = field(repr=False)
    history_identity: dict = field(repr=False)
    summary: dict


def _read_source_snapshot(reference, check_cancel):
    """Retry only live identity changes before using any authenticated rows."""
    return read_database_with_retry(reference, check_cancel=check_cancel, reader=read_database, wait=sleep)


def _reference_identity(reference):
    return (
        reference.account_id,
        reference.account_directory,
        reference.relative_path,
        str(reference.database_path),
    )


def _has_verified_native_partition(source, account_key, account_id):
    partitions = source.execute(
        "SELECT id,account_id FROM partitions WHERE account_key=? AND account_id=? "
        "AND identity_status='Verified archive ID'",
        (account_key, account_id),
    )
    # The native iOS archive format names partitions using the stored owner's
    # legacy directory coordinate. The query matches the raw account separately.
    return any(
        partition == "ios-" + hashlib.md5(archived_owner.encode(), usedforsecurity=False).hexdigest()
        for partition, archived_owner in partitions
    )


def _archived_scopes(local_store_root, account_id=None):
    if account_id is not None and (
        not isinstance(account_id, str) or _DIRECTORY.fullmatch(account_id) is None
    ):
        raise RefreshError("Select an existing verified WeChat account.")
    history = wechat_archive_path(local_store_root).resolve()
    identity = bank._identity(history)
    scopes = []
    clause = (
        "WHERE c.account_key=? AND p.account_id=? "
        "AND p.identity_status IN ('Verified archive ID','Corroborated export ID') "
        if account_id is not None else ""
    )
    args = ("account:" + account_id, account_id) if account_id is not None else ()
    with closing(sqlite3.connect(history.as_uri() + "?mode=ro&immutable=1", uri=True)) as source:
        if account_id is not None and not _has_verified_native_partition(source, *args):
            if bank._identity(history) != identity:
                raise GlobalRefreshInputChanged("The canonical archive changed during inventory.")
            return history, identity, scopes, 0
        rows = source.execute(
            "SELECT c.id,c.account_key,c.peer_id,c.kind,p.account_id,p.account_key "
            "FROM conversations c JOIN partitions p ON p.id=c.partition_id "
            + clause +
            # The bank keeps one owner/peer/server event across source copies.
            # Offer the native archive first when both copies can prove the event.
            "ORDER BY p.account_id,(p.identity_status='Verified archive ID') DESC,c.id LIMIT ?",
            (*args, MAX_GLOBAL_SCOPES + 1),
        ).fetchall()
        if len(rows) > MAX_GLOBAL_SCOPES:
            raise RefreshError("The global archive exceeds its bounded scope budget.")
        total_archived_accounts = (
            source.execute(
                "SELECT COUNT(DISTINCT account_id) FROM partitions "
                "WHERE account_id IS NOT NULL AND account_id<>''"
            ).fetchone()[0]
            if account_id is None else int(bool(rows))
        )
    for session, account_key, peer, kind, owner, partition_key in rows:
        # These are the same eligibility boundaries enforced by resolve_scope.
        if (
            not isinstance(session, str)
            or _SESSION.fullmatch(session) is None
            or kind not in {"direct", "group"}
            or not isinstance(peer, str)
            or not peer
            or not isinstance(owner, str)
            or not owner
            or account_key != "account:" + owner
            or partition_key != account_key
            or peer.startswith("gh_")
            or (kind == "group") != peer.endswith(("@chatroom", "@im.chatroom"))
        ):
            continue
        scopes.append(ConversationScope(session, owner, peer, kind))
    if bank._identity(history) != identity:
        raise GlobalRefreshInputChanged("The canonical archive changed during inventory.")
    return history, identity, scopes, total_archived_accounts


def archived_account_refresh_available(local_store_root, account_id):
    """Check canonical conversation metadata without opening native sources."""
    return account_id is not None and bool(_archived_scopes(local_store_root, account_id)[2])


def inventory_global_refresh(local_store_root, registry=None, *, account_id=None):
    """Inventory archived scopes, optionally only one account, without decryption."""
    registry = registry if registry is not None else KeyRegistry()
    history, identity, scopes, total_archived_accounts = _archived_scopes(
        local_store_root, account_id
    )
    owners = sorted({scope.account_id for scope in scopes})
    references, configured, inspected = [], set(), set()
    unavailable = unavailable_accounts = 0
    for owner in owners:
        try:
            accepted = registry.references(owner)
            if any(reference.account_id != owner for reference in accepted):
                raise RefreshError("A configured source belongs to another account.")
            missing = registry.missing_database_count(accepted) if accepted else 0
            if type(missing) is not int or missing < 0:
                raise RefreshError("The key coverage inventory is invalid.")
        except (OSError, ValueError, TypeError, sqlite3.Error):
            unavailable_accounts += 1
            continue
        inspected.add(owner)
        if accepted:
            configured.add(owner)
            references.extend(accepted)
        unavailable += missing
    if account_id is None and inspected:
        unavailable += registry.unconfigured_directory_database_count(inspected, references)
    paths = [str(reference.database_path) for reference in references]
    if len(paths) != len(set(paths)):
        raise RefreshError("A global source has ambiguous configured account ownership.")
    source_bytes = sum(reference.database_path.stat().st_size for reference in references)
    if bank._identity(history) != identity:
        raise GlobalRefreshInputChanged("The canonical archive changed during inventory.")
    return GlobalRefreshInventory(
        tuple(sorted(configured)),
        tuple(scopes),
        tuple(sorted(references, key=_reference_identity)),
        history,
        identity,
        {
            "total_archived_accounts": total_archived_accounts,
            "accounts_total": len(owners),
            "accounts_with_keys": len(configured),
            "accounts_without_keys": len(set(owners) - configured),
            "eligible_scopes": len(scopes),
            "configured_sources": len(references),
            "configured_source_bytes": source_bytes,
            "unavailable_sources": unavailable,
            "unavailable_accounts": unavailable_accounts,
        },
    )


def iter_global_refresh_packets(
    local_store_root,
    *,
    registry=None,
    inventory=None,
    check_cancel=None,
    on_progress=None,
    on_excluded=None,
    on_compared_group=None,
    scope_sources=None,
    checkpoints=None,
    discover_groups=False,
):
    """Yield validated candidate packets while keeping one decrypted shard resident.

    The live service may observe a successfully compared or reused group before
    closing its source. Read-only preparation leaves this callback unset.

    Progress exposes checked, candidates, excluded, processed_scopes,
    processed_scope_sources, skipped_scopes, skipped_sources, completed_sources,
    unavailable_sources, oversized_scopes, and reason_codes. ``processed_scopes``
    counts distinct successfully compared canonical conversations;
    ``processed_scope_sources`` and ``skipped_scopes`` count source/scope pairs.
    ``reason_codes`` uses row_, scope_, source_, and account_ prefixes to retain
    the counting unit. Counts describe preparation, never committed changes.
    Current-source totals cover the rows scheduled on the pinned shard. A signed
    comparison can reuse a verified prefix or scope while retrying every saved
    candidate and exclusion. Only prior archive matches are credited as reused.
    Rejected rows count as processed, and binding retries do not repeat that
    credit. Sources without a row plan report zero for both counters.

    ``on_excluded`` is a private-report callback for stable source coordinates and
    safe reason codes. It receives no plaintext body, credential, or exception text.
    A scope retains the one-million-row anchor limit while packet windows retain
    the existing row and byte limits. Counts include actual retry examinations.
    ``scope_sources`` optionally restricts work to an exact frozenset of
    (account_id, database_relative_path, session_id) tuples validated against the
    full inventory. Unselected sources are never decrypted. The consumer must
    close this generator if staging stops early so its memory snapshot is closed.
    A live single-account refresh can also discover current groups using verified
    session, contact and numbered message sources. Discovery keeps restricted
    retry inventories and ordinary offline preparation unchanged.
    """
    registry = registry if registry is not None else KeyRegistry()
    inventory = inventory or inventory_global_refresh(local_store_root, registry)
    if discover_groups and (scope_sources is not None or len(inventory.account_ids) != 1):
        raise RefreshError("Group discovery requires one unrestricted account refresh.")
    history = wechat_archive_path(local_store_root).resolve()
    if history != inventory.history_path:
        raise GlobalRefreshInputChanged("The inventory belongs to another archive.")
    if scope_sources is not None:
        sources = {
            (reference.account_id, reference.relative_path)
            for reference in inventory.references
        }
        scopes = {(scope.account_id, scope.session_id) for scope in inventory.scopes}
        if (
            not isinstance(scope_sources, frozenset)
            or len(scope_sources) > MAX_GLOBAL_SCOPES
            or any(
                not isinstance(value, tuple)
                or len(value) != 3
                or any(not isinstance(part, str) for part in value)
                or value[:2] not in sources
                or (value[0], value[2]) not in scopes
                for value in scope_sources
            )
        ):
            raise RefreshError("The selected global scopes do not match the inventory.")
    selected_references = [
        reference
        for reference in inventory.references
        if scope_sources is None
        or any(value[:2] == (reference.account_id, reference.relative_path) for value in scope_sources)
    ]
    reasons = Counter()
    processed = set()
    reused = set()
    status = {
        "checked": 0,
        "reused_rows": 0,
        "reused_scopes": 0,
        "reused_scope_sources": 0,
        "candidates": 0,
        "excluded": 0,
        "processed_scopes": 0,
        "processed_scope_sources": 0,
        "skipped_scopes": 0,
        "skipped_sources": 0,
        "completed_sources": 0,
        "unavailable_sources": inventory.summary["unavailable_sources"],
        "oversized_scopes": 0,
        "selected_sources": len(selected_references),
        "selected_scope_sources": len(scope_sources) if scope_sources is not None else sum(
            sum(scope.account_id == reference.account_id for scope in inventory.scopes)
            for reference in inventory.references
        ),
        "deferred_scope_sources": 0,
        "retried_scope_sources": 0,
        "recovered_scope_sources": 0,
        "part_rows_total": 0,
        "part_rows_processed": 0,
    }

    def running(*, check_inputs=False):
        if check_cancel is not None:
            try:
                check_cancel()
            except Exception:
                raise GlobalRefreshCancelled("Global preparation was cancelled.") from None
        if check_inputs and bank._identity(history) != inventory.history_identity:
            raise GlobalRefreshInputChanged("The canonical archive changed during preparation.")

    def progress(phase):
        if on_progress is not None:
            on_progress({"phase": phase, **status, "reason_codes": dict(reasons)})

    def scheduled_rows(native_count, prior, resume):
        if prior is not None:
            return len(prior.retry_ids)
        if resume is not None:
            return native_count - resume.covered_rows + len(resume.retry_ids)
        return native_count

    def excluded(reason, reference, scope=None, **values):
        if on_excluded is not None:
            on_excluded(
                {
                    "reason": reason,
                    "account_id": reference.account_id,
                    "database_relative_path": reference.relative_path,
                    **({"session_id": scope.session_id} if scope is not None else {}),
                    **values,
                }
            )

    running(check_inputs=True)
    progress("preparing")
    for owner in inventory.account_ids:
        expected = [value for value in inventory.references if value.account_id == owner]
        selected = [value for value in selected_references if value.account_id == owner]
        if not selected:
            continue
        running(check_inputs=True)
        try:
            loaded = {
                _reference_identity(value): value
                for value in registry.references(owner, load_keys=True)
            }
            if set(loaded) != {_reference_identity(value) for value in expected}:
                raise RefreshError("The configured source inventory changed.")
        except (OSError, ValueError, TypeError, sqlite3.Error):
            reasons["account_key_registry_unavailable"] += 1
            status["skipped_sources"] += len(selected)
            progress("comparing")
            continue
        archived_for_owner = [scope for scope in inventory.scopes if scope.account_id == owner]
        partition = "ios-" + hashlib.md5(owner.encode(), usedforsecurity=False).hexdigest()
        new_groups = {}
        if discover_groups:
            from .wechat_mac_group_discovery import authenticate_group, discover_mac_groups

            try:
                new_groups = discover_mac_groups(
                    owner, registry, known_peers={scope.peer_id for scope in archived_for_owner},
                    check_cancel=running,
                )
            except (GlobalRefreshCancelled, GlobalRefreshInputChanged):
                raise
            except (OSError, ValueError, TypeError, sqlite3.Error):
                reasons["account_group_directory_unavailable"] += 1
        discovered_peers = set()
        for reference in selected:
            running(check_inputs=True)
            database = None
            try:
                progress("reading")
                database = _read_source_snapshot(
                    loaded[_reference_identity(reference)], running,
                )
                context = prepare_source_context(owner, database, _learn_witnesses=True)
            except (GlobalRefreshCancelled, GlobalRefreshInputChanged):
                if database is not None:
                    database.close()
                raise
            except (OSError, ValueError, TypeError, RuntimeError, sqlite3.Error) as error:
                if database is not None:
                    database.close()
                reason = (
                    "source_snapshot_changed" if isinstance(error, SourceSnapshotChanged)
                    else "source_read_or_metadata_failed"
                )
                reasons[reason] += 1
                status["skipped_sources"] += 1
                excluded(reason, reference)
                progress("comparing")
                continue
            try:
                if database.partial:
                    reasons["source_incomplete_wal_coverage"] += 1

                source_key = checkpoints.source_key(reference, database) if checkpoints else None
                if checkpoints and database.partial and source_key is None:
                    # The same authenticated observed prefix can reuse positive matches.
                    # The source's missing coverage remains reported on every run.
                    source_key = checkpoints.observed_source_key(reference, database)
                if source_key:
                    checkpoints.select_progress_source(reference, source_key)
                scope_plan = []
                new_proofs = {}
                shard_scopes = list(archived_for_owner)
                for peer, candidate in new_groups.items():
                    table = _table(peer)
                    if table not in context.tables:
                        continue
                    running()
                    try:
                        proof = authenticate_group(candidate, database, context=context)
                        if proof is None:
                            continue
                    except (GlobalRefreshCancelled, GlobalRefreshInputChanged):
                        raise
                    except (OSError, ValueError, TypeError, sqlite3.Error):
                        reasons["scope_projection_failed"] += 1
                        status["skipped_scopes"] += 1
                        continue
                    session = "wechat:" + _identifier(partition, peer)
                    scope = ConversationScope(session, owner, peer, "group", recovery_group=True)
                    discovered_peers.add(peer)
                    new_proofs[session] = proof
                    shard_scopes.append(scope)
                    status["selected_scope_sources"] += 1
                for scope in shard_scopes:
                    table = _table(scope.peer_id)
                    if table not in context.tables or (
                        scope_sources is not None
                        and (owner, reference.relative_path, scope.session_id) not in scope_sources
                    ):
                        continue
                    running()
                    try:
                        native_count = database.connection.execute(
                            'SELECT COUNT(*) FROM "' + table + '"'
                        ).fetchone()[0]
                    except sqlite3.Error:
                        native_count = None
                    prior = checkpoints.lookup(source_key, scope, native_count) if checkpoints else None
                    if prior is not None and any("server_id" not in item for item in prior.witnesses):
                        try:
                            upgraded = restore_legacy_witnesses(
                                local_store_root, scope, database, context, prior.witnesses, running,
                            )
                        except (GlobalRefreshCancelled, GlobalRefreshInputChanged):
                            raise
                        except (OSError, ValueError, TypeError, sqlite3.Error):
                            upgraded = None
                        if upgraded is None:
                            checkpoints.rechecks["scope_not_previously_complete"] += 1
                            prior = None
                        else:
                            prior = replace(prior, witnesses=upgraded)
                    resume = None
                    if checkpoints and (prior is None or prior.retry_ids):
                        saved = checkpoints.lookup_progress(source_key, scope, native_count)
                        if saved is not None and (
                            prior is None or scheduled_rows(native_count, None, saved) < len(prior.retry_ids)
                        ):
                            resume, prior = saved, None
                    scope_plan.append((scope, native_count, prior, resume))
                    if native_count is not None and native_count <= MAX_ARCHIVE_ANCHOR_ROWS:
                        status["part_rows_total"] += scheduled_rows(native_count, prior, resume)
                progress("comparing")
                credited_rows = {}
                credited_exclusions = {}

                def finish_scope(scope):
                    if on_compared_group is not None and scope.kind == "group":
                        on_compared_group(history, database, scope, context=context, check_cancel=running)
                    status["processed_scope_sources"] += 1
                    processed.add(scope.session_id)
                    status["processed_scopes"] = len(processed)

                def process_scope(
                    scope, native_count, prior=None, resume=None, *, retry=False, reported_sparse_ids=None,
                ):
                    running(check_inputs=True)
                    if native_count is None:
                        reason = "scope_native_table_unavailable"
                        reasons[reason] += 1
                        status["skipped_scopes"] += 1
                        excluded(reason, reference, scope)
                        progress("comparing")
                        return False
                    if native_count > MAX_ARCHIVE_ANCHOR_ROWS:
                        reason = "scope_native_row_budget_exceeded"
                        reasons[reason] += 1
                        status["skipped_scopes"] += 1
                        status["oversized_scopes"] += 1
                        excluded(reason, reference, scope, native_rows=native_count)
                        progress("comparing")
                        return False
                    row_reasons = Counter()
                    window_exclusions = []
                    attempt_rows = 0
                    attempt_exclusions = 0
                    seen_exclusions = 0
                    already_reported = (
                        credited_exclusions.get(scope.session_id, 0) if reported_sparse_ids is None else 0
                    )
                    selective = prior is not None or resume is not None
                    sparse_exclusions = set() if selective else None
                    matched_rows = 0
                    candidate_rows = 0
                    expected_rows = scheduled_rows(native_count, prior, resume)
                    retry_ids = [] if source_key else None
                    anchors = []
                    previous_witnesses = set(context.learned_witnesses)

                    def witnesses():
                        saved = prior if prior is not None else resume
                        coordinates = list(saved.witnesses) if saved is not None else []
                        coordinates.extend(
                            item for key, item in context.learned_witnesses.items()
                            if key not in previous_witnesses
                        )
                        return coordinates

                    def persist_window(covered_rows, after_local_id, anchor_ids, candidate_ids):
                        if (retry_ids is None or covered_rows != attempt_rows + native_count - expected_rows
                                or len(retry_ids) + len(candidate_ids) != attempt_rows - matched_rows):
                            return
                        checkpoints.checkpoint_progress(
                            source_key, scope, native_count, covered_rows=covered_rows,
                            after_local_id=after_local_id, retry_ids=[*retry_ids, *candidate_ids],
                            anchor_ids=anchor_ids,
                            witnesses=witnesses(), check_cancel=running,
                        )

                    def note_retry(local_id):
                        nonlocal retry_ids
                        if retry_ids is None:
                            return
                        if (type(local_id) is not int or not 0 < local_id < 2**63
                                or len(retry_ids) >= checkpoints.MAX_RETRY_IDS):
                            retry_ids = None
                            return
                        retry_ids.append(local_id)

                    def row_excluded(value):
                        nonlocal seen_exclusions
                        local_id = value.get("local_id")
                        note_retry(local_id)
                        seen_exclusions += 1
                        if sparse_exclusions is not None:
                            sparse_exclusions.add(local_id)
                        # A same-plan retry preserves order. A full fallback can use a
                        # different order, so match its already reported sparse coordinates.
                        if seen_exclusions <= already_reported or (
                            reported_sparse_ids is not None and local_id in reported_sparse_ids
                        ):
                            return
                        row_reasons[value["reason"]] += 1
                        if on_excluded is not None:
                            window_exclusions.append(value)

                    def credit_rows(value):
                        nonlocal attempt_rows, attempt_exclusions, matched_rows
                        window_rows = value["total"]
                        attempt_rows += window_rows
                        matched_rows += value.get("existing", 0)
                        attempt_exclusions += value.get("excluded", 0)
                        status["checked"] += window_rows
                        previous_exclusions = credited_exclusions.get(scope.session_id, 0)
                        if attempt_exclusions > previous_exclusions:
                            credited_exclusions[scope.session_id] = attempt_exclusions
                        status["excluded"] += row_reasons.total()
                        reasons.update(row_reasons)
                        row_reasons.clear()
                        for event in window_exclusions:
                            on_excluded(event)
                        window_exclusions.clear()
                        previous = credited_rows.get(scope.session_id, 0)
                        credited = min(attempt_rows, expected_rows)
                        if credited > previous:
                            status["part_rows_processed"] += credited - previous
                            credited_rows[scope.session_id] = credited
                        progress("comparing")

                    emitted = False
                    try:
                        packets = iter_prepare_packets(
                            local_store_root,
                            scope,
                            database,
                            context=context,
                            check_cancel=running,
                            on_excluded=row_excluded,
                            on_counts=credit_rows,
                            projection_executor=projection_executor,
                            projection_in_flight=projection_in_flight,
                            _native_count=native_count,
                            **({"new_group_proof": new_proofs[scope.session_id]}
                               if scope.session_id in new_proofs else {}),
                            **({"on_scope_anchors": anchors.extend} if source_key else {}),
                            **({"_selected_local_ids": prior.retry_ids, "_anchor_local_ids": prior.anchor_ids}
                               if prior is not None else {}),
                            **({"_resume": resume} if resume is not None else {}),
                            **({"on_window_complete": persist_window} if source_key and prior is None else {}),
                        )
                        for packet in packets:
                            running(check_inputs=True)
                            if retry_ids is not None:
                                for message in packet["messages"]:
                                    note_retry(message.get("local_id"))
                            candidate_rows += len(packet["messages"])
                            status["candidates"] += len(packet["messages"])
                            progress("comparing")
                            emitted = True
                            yield packet
                    except (GlobalRefreshCancelled, GlobalRefreshInputChanged):
                        raise
                    except SparseComparisonUnavailable:
                        if not selective or emitted or attempt_rows:
                            raise GlobalRefreshInputChanged("Invalid sparse comparison after projection began.")
                        if resume is not None:
                            checkpoints.discard_progress(source_key, scope)
                            checkpoints.rechecks["scope_not_previously_complete"] += 1
                        # Revalidate the whole table before granting positive-match credit.
                        status["part_rows_total"] += native_count - expected_rows
                        progress("comparing")
                        return (yield from process_scope(scope, native_count, retry=retry))
                    except SourceAccountBindingUnavailable:
                        if not retry and not emitted:
                            status["deferred_scope_sources"] += 1
                            progress("comparing")
                            return scope, native_count, prior, resume
                        if selective and not emitted:
                            if resume is not None:
                                checkpoints.discard_progress(source_key, scope)
                            # Reopen positively matched rows as possible binding witnesses.
                            status["part_rows_total"] += native_count - expected_rows
                            progress("comparing")
                            return (yield from process_scope(
                                scope, native_count, retry=True, reported_sparse_ids=sparse_exclusions,
                            ))
                        reason = "scope_account_binding_unavailable"
                        reasons[reason] += 1
                        status["skipped_scopes"] += 1
                        excluded(reason, reference, scope)
                        progress("comparing")
                        return False
                    except (OSError, ValueError, TypeError, RuntimeError, sqlite3.Error) as error:
                        reason = (
                            "scope_archive_timeline_unverified"
                            if isinstance(error, WechatTimelineProjectionError)
                            else "scope_projection_failed"
                        )
                        reasons[reason] += 1
                        status["skipped_scopes"] += 1
                        excluded(reason, reference, scope)
                        progress("comparing")
                        return False
                    running(check_inputs=True)
                    comparison_complete = (
                        attempt_rows == expected_rows
                        and attempt_rows == matched_rows + candidate_rows + attempt_exclusions
                    )
                    if selective:
                        if not comparison_complete:
                            raise GlobalRefreshInputChanged("The sparse comparison did not account for every record.")
                        reused_count = native_count - expected_rows
                        checkpoints.reused(scope, reused_count, complete=expected_rows == 0)
                        status["reused_rows"] += reused_count
                        if expected_rows == 0:
                            reused.add(scope.session_id)
                            status["reused_scopes"] = len(reused)
                            status["reused_scope_sources"] += 1
                    if source_key and comparison_complete:
                        if retry_ids is None or len(retry_ids) != candidate_rows + attempt_exclusions:
                            retry_ids = ()
                        checkpoints.remember(
                            source_key, scope, native_count, witnesses(), retry_ids=retry_ids,
                            anchor_ids=anchors, excluded=bool(attempt_exclusions),
                            has_candidates=bool(candidate_rows),
                        )
                    finish_scope(scope)
                    if retry:
                        status["recovered_scope_sources"] += 1
                    progress("comparing")
                    return False

                parallel = any(
                    count is not None and count <= MAX_ARCHIVE_ANCHOR_ROWS
                    and scheduled_rows(count, prior, resume) >= MIN_PARALLEL_PROJECTION_ROWS
                    for _, count, prior, resume in scope_plan
                )
                execution = (
                    native_projection_executor(reserve_for_archive_reads=True)
                    if parallel else nullcontext((None, 1))
                )
                with execution as (projection_executor, projection_in_flight):
                    pending = []
                    for scope, native_count, prior, resume in scope_plan:
                        saved = prior if prior is not None else resume
                        if saved is not None:
                            running(check_inputs=True)
                            context.require_current(database, owner)
                            # Relearn only coordinates. Any later account binding verifies them
                            # against the authenticated native row and canonical archive again.
                            for witness in saved.witnesses:
                                context.remember_witness(witness)
                        if prior is not None and not prior.retry_ids:
                            checkpoints.reused(scope, native_count, complete=True)
                            checkpoints.remember(source_key, scope, native_count, prior.witnesses)
                            reused.add(scope.session_id)
                            status["reused_scopes"] = len(reused)
                            status["reused_scope_sources"] += 1
                            status["reused_rows"] += native_count
                            finish_scope(scope)
                            continue
                        deferred = yield from process_scope(scope, native_count, prior, resume)
                        if deferred:
                            pending.append(deferred)
                    for scope, native_count, prior, resume in pending:
                        status["retried_scope_sources"] += 1
                        yield from process_scope(scope, native_count, prior, resume, retry=True)
                if checkpoints:
                    checkpoints.flush_progress(running)
                status["completed_sources"] += 1
            finally:
                database.close()
            status["part_rows_total"] = status["part_rows_processed"] = 0
            progress("comparing")
        if discover_groups:
            status["discovered_scopes"] = len(discovered_peers)
        if new_groups.keys() - discovered_peers:
            reasons["account_group_messages_unavailable"] += len(new_groups.keys() - discovered_peers)
    running(check_inputs=True)
    progress("complete")
