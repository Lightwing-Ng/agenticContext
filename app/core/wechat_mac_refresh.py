"""Run explicit, bounded Mac WeChat refreshes in background workers.

Code version: v1.19.2-codex.0
"""

from __future__ import annotations

from collections import Counter
from contextlib import closing
from copy import deepcopy
from dataclasses import dataclass
from itertools import chain
import logging
import os
from pathlib import Path
import platform
import secrets
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
from threading import Event, RLock, Thread
from traceback import walk_tb

from . import wechat_macos_recovery_bank as bank
from .owner_only_files import ensure_owner_only_directory, owner_only_directory_problem
from .wechat_archive import (
    WechatArchiveRepository,
    WechatTimelineProjectionError,
    wechat_archive_path,
)
from .wechat_global_guard import GlobalRefreshBusy, global_refresh_busy
from .wechat_group_rosters import WechatGroupRosterRepository
from .wechat_mac_refresh_projection import (
    ConversationComparison,
    MAX_ARCHIVE_ANCHOR_ROWS,
    count_native_scope_rows,
    iter_prepare_packets,
    native_projection_executor,
    prepare_packet,
    prepare_source_context,
    resolve_scope,
)
from .wechat_mac_refresh_status import (
    ACCOUNT_TIMEOUT_MESSAGE,
    FAILED_MESSAGE,
    MAX_COUNTER,
    ROW_EXCLUSION_REASONS,
    SCOPE_ISSUES,
    publication_failure_message,
    safe_progress,
)
from .wechat_mac_refresh_source import (
    KeyRegistry,
    RefreshError,
    RefreshIssue,
    RefreshNotice,
    SourceAccountBindingUnavailable,
    read_database,
    read_database_with_retry,
)
from .wechat_refresh_receipts import (
    MAX_REFRESH_TASKS as MAX_TASKS,
    WechatRefreshReceipts,
    interrupted_status,
)
from .wechat_wcdb import zstd_available


MAX_PACKET_BYTES = 128 * 1024**2
FREE_SPACE_RESERVE = 512 * 1024**2
RECEIPT_CHECKPOINT_INTERVAL = 10
_MAX_CONVERSATION_ROW_PROGRESS = 96
_LOGGER = logging.getLogger(__name__)
_REFRESH_DIAGNOSTIC_MODULES = {
    __name__,
    "app.core.wechat_completion_clone",
    "app.core.wechat_global_refresh",
    "app.core.wechat_mac_refresh_projection",
    "app.core.wechat_mac_refresh_worker",
    "app.core.wechat_mac_refresh_source",
    "app.core.wechat_mac_refresh_cipher",
    "app.core.wechat_macos_bank_validation_cache",
    "app.core.wechat_macos_bank_v4_reader",
    "app.core.wechat_macos_recovery_bank",
    "app.core.wechat_macos_reparse",
}


def _verified_refresh_inputs(history, baseline, phase):
    if isinstance(baseline, bank.FrozenMacBankInputs):
        try:
            return baseline.current(history, phase)
        except ValueError as error:
            raise RefreshNotice(RefreshIssue.ARCHIVE_CHANGED) from error
    if bank._inputs(history) != baseline:
        raise RefreshNotice(RefreshIssue.ARCHIVE_CHANGED)
    return baseline


def _conversation_part_packets(root, scope, database, native_count, counts, **options):
    """Use bounded packet windows when one authenticated source exceeds a packet."""
    if native_count > bank.MAX_PACKET_MESSAGES:
        yield from iter_prepare_packets(
            root, scope, database, _native_count=native_count, on_counts=counts.update, **options,
        )
    else:
        packet, examined = prepare_packet(root, scope, database, **options)
        counts.update(examined)
        if packet is not None:
            yield packet


def _observe_compared_video_source(history, database, scope, *, context, check_cancel):
    """Keep optional video evidence independent of the archive publication."""
    from .wechat_global_refresh import GlobalRefreshCancelled, GlobalRefreshInputChanged

    try:
        from .wechat_video_sender_cache import observe_video_source

        observe_video_source(history, database, scope, context=context, check_cancel=check_cancel)
    except (GlobalRefreshBusy, RefreshNotice, GlobalRefreshCancelled, GlobalRefreshInputChanged):
        raise
    except Exception as error:
        check_cancel()
        _LOGGER.warning("Optional group video evidence could not be updated (%s).", type(error).__name__)


def _log_refresh_failure(error, phase):
    """Record a bounded code location while keeping source exception text private."""
    category, code = "unexpected", None
    if isinstance(error, sqlite3.Error):
        category, code = "sqlite", getattr(error, "sqlite_errorcode", None)
    elif isinstance(error, OSError):
        category, code = "filesystem", error.errno
    elif isinstance(error, GlobalRefreshBusy):
        category = "publication_busy"
    elif isinstance(error, RefreshError):
        category = "projection"
    elif isinstance(error, ValueError):
        category = "validation"
    location = __name__
    for frame, line in walk_tb(error.__traceback__):
        module = frame.f_globals.get("__name__")
        if module in _REFRESH_DIAGNOSTIC_MODULES:
            location = f"{module}:{line}"
    _LOGGER.warning(
        "WeChat refresh failed during %s (%s, code=%s, step=%s).",
        phase,
        category,
        code if type(code) is int else None,
        location,
    )


@dataclass(frozen=True)
class _AccountScope:
    account_id: str


def _refresh_staging_parent(archive_directory):
    if platform.system() != "Darwin":
        # The refresh is Mac-only. Keep in-process synthetic tests portable.
        return archive_directory
    configured = Path(subprocess.check_output(
        ["/usr/bin/getconf", "DARWIN_USER_TEMP_DIR"], text=True, timeout=5,
    ).strip())
    if not configured.is_absolute():
        raise RefreshError("The Mac user temporary directory is unavailable.")
    staging = configured.resolve(strict=True)
    archive = archive_directory.resolve(strict=True)
    info = staging.stat()
    if os.name == "nt":
        private = not owner_only_directory_problem(staging)
    else:
        private = info.st_uid == os.getuid() and not stat.S_IMODE(info.st_mode) & 0o077
    if (
        not stat.S_ISDIR(info.st_mode)
        or not private
        or getattr(info, "st_flags", 0) & 0x40000000
        or info.st_dev != archive.stat().st_dev
        or staging.is_relative_to(archive)
    ):
        raise RefreshError("A private temporary directory on the archive volume is required.")
    return staging


class WechatMacRefreshService:
    """Expose metadata availability and explicit account or conversation refreshes."""

    def __init__(self, local_store_root, *, key_registry=None, platform=None, durable_status=False,
                 account_receipt_id=None, live_capture=None):
        self.root = Path(local_store_root)
        self.registry = key_registry if key_registry is not None else KeyRegistry()
        self.platform = sys.platform if platform is None else platform
        self._account_receipt_id = account_receipt_id
        self._live_capture = live_capture
        self._guard = RLock()
        self._tasks = {}
        self._active = None
        self._shutdown = Event()
        self._receipts = WechatRefreshReceipts(
            wechat_archive_path(self.root).parent / "browser_cache" / "refresh_receipts"
        ) if durable_status else None

    def available(self, account_id, peer_id, kind, session_id):
        """Check the selected archive scope and key metadata without opening a native source."""
        if self.platform != "darwin":
            return False
        try:
            scope = resolve_scope(self.root, session_id)
        except (OSError, ValueError, TypeError, sqlite3.Error):
            return False
        return (
            (scope.account_id, scope.peer_id, scope.kind) == (account_id, peer_id, kind)
            and self._source_available(scope)
        )

    def _source_available(self, scope):
        try:
            if self.registry.references(scope.account_id):
                return True
        except (OSError, ValueError, TypeError):
            pass
        if scope.kind != "group":
            return False
        from .wechat_group_roster_source import roster_source_available

        return roster_source_available(scope.account_id, registry=self.registry)

    def start(self, session_id):
        """Drain committed changes and reserve a separate, durable reconciliation."""
        self._check_running()
        scope = resolve_scope(self.root, session_id)
        if self.platform != "darwin":
            raise RefreshNotice(RefreshIssue.UNSUPPORTED_HOST)
        if not self._source_available(scope):
            raise RefreshNotice(RefreshIssue.CONFIGURATION_UNAVAILABLE)
        if self._live_capture is None or scope.recovery_group:
            return self._start_scope(scope)

        # The listener alone owns the WAL cursor. Even a repeated click during
        # a long verification must cross a fresh boundary in every shard.
        synced = self._live_capture.sync_conversation(scope, check_cancel=self._check_running)
        self._check_running()
        if synced is not True:
            return self._start_scope(scope)
        if resolve_scope(self.root, session_id) != scope:
            raise RefreshNotice(RefreshIssue.ARCHIVE_CHANGED)
        started = self._start_scope(scope, incremental=True)
        token = started["task_id"]
        # Give the serialized worker a short chance to include a fresh roster
        # in this view. A queued job still owns its snapshot and final receipt.
        if scope.kind == "group" and started["phase"] != "queued":
            with self._guard:
                task = self._tasks.get(token)
            if task is not None:
                task["members_done"].wait(1.0)
        self._check_running()
        current = self.status(token)
        if not current or current["state"] != "running":
            return started
        return {
            "state": "succeeded", "incremental": True, "task_id": token,
            **({"member_snapshot": current["member_snapshot"]} if "member_snapshot" in current else {}),
        }

    def account_available(self, account_id):
        """Require a canonical archive scope and configured metadata for this Mac."""
        from .wechat_global_refresh import archived_account_refresh_available

        if self.platform != "darwin":
            return False
        try:
            return bool(
                archived_account_refresh_available(self.root, account_id)
                and self.registry.references(account_id)
            )
        except (OSError, ValueError, TypeError, sqlite3.Error):
            return False

    def start_account(self, account_id):
        """Refresh one canonical account and discover its authenticated groups."""
        self._check_running()
        if not self.account_available(account_id):
            raise RefreshNotice(RefreshIssue.ACCOUNT_UNAVAILABLE)
        return self._start_scope(_AccountScope(account_id))

    def _start_scope(self, scope, *, incremental=False):
        with self._guard:
            if self._shutdown.is_set():
                raise RefreshNotice(RefreshIssue.INTERRUPTED)
            active = self._tasks.get(self._active)
            live = {
                token: task["slot"] for token, task in self._tasks.items()
                if token == self._active or task["public"]["state"] == "running"
            }
            for token in live:
                task = self._tasks[token]
                if task["scope"] == scope and task["public"]["state"] == "running":
                    return deepcopy(task["public"])
            if len(live) >= MAX_TASKS:
                raise RefreshNotice(RefreshIssue.BUSY)
            if len(self._tasks) >= MAX_TASKS:
                self._tasks.pop(next(token for token in self._tasks if token not in live))
            token = secrets.token_urlsafe(24)
            public = {
                "task_id": token,
                "state": "running",
                "message": "Refreshing chat history.",
                "added": 0,
                "total": 0,
                "partial": False,
                "checked": 0,
                "phase": "queued" if active else "preparing",
                "parts_total": 0,
                "parts_completed": 0,
                "part_current": 0,
                "candidates": 0,
                "skipped_parts": 0,
                "unavailable_parts": 0,
                "excluded": 0,
                "upgraded": 0,
                "reparsed": 0,
                "conflicts": 0,
                "known_conflicts": 0,
            }
            if isinstance(scope, _AccountScope):
                public.update(part_rows_total=0, part_rows_processed=0)
            thread = Thread(
                target=self._run,
                args=(token, scope),
                daemon=True,
                name="wechat-refresh",
            )
            lease = active["lease"] if active else None
            slot = 0
            if self._receipts is not None:
                if active:
                    slot = self._receipts.reserve_queued(lease, token, live)
                else:
                    lease = self._receipts.claim(token)
                    if lease is None:
                        raise RefreshNotice(RefreshIssue.BUSY)
                try:
                    self._receipts.write(token, public, publication_possible=False)
                except BaseException:
                    if active:
                        self._receipts.set_slot(lease, slot)
                    else:
                        lease.close()
                    raise
            self._tasks[token] = {
                "scope": scope, "public": public, "thread": thread, "lease": lease, "slot": slot,
                "incremental": incremental, "members_done": Event(),
                "publication_possible": False, "checkpoint_at": time.monotonic(),
            }
            if active:
                return dict(public)
            self._active = token
            try:
                thread.start()
            except Exception:
                self._tasks.pop(token, None)
                self._active = None
                if lease is not None:
                    lease.close()
                raise RefreshNotice(RefreshIssue.WORKER_START_FAILED) from None
            return dict(public)

    def status(self, token):
        if not isinstance(token, str):
            return None
        with self._guard:
            task = self._tasks.get(token)
            if task is not None:
                return deepcopy(task["public"])
        return self._receipts.read(token) if self._receipts is not None else None

    def shutdown(self, *, wait=True, timeout=5.0):
        """Stop accepting work; workers check cancellation before publication."""
        with self._guard:
            self._shutdown.set()
            active = self._tasks.get(self._active)
            for token, task in self._tasks.items():
                if task["public"]["state"] == "running" and task["public"]["phase"] == "queued":
                    self._update(
                        token, state="interrupted", partial=True, message=RefreshIssue.INTERRUPTED.value,
                    )
                    self._release_slot(task)
        if wait and active is not None:
            active["thread"].join(max(0, float(timeout)))

    def _update(self, token, *, publication_possible=False, **values):
        with self._guard:
            task = self._tasks[token]
            previous = task["public"]
            state = {**previous, **values}
            state.update(safe_progress(state))
            if any(
                type(state[field]) is not int or not 0 <= state[field] <= MAX_COUNTER
                for field in ("added", "total")
            ):
                raise RefreshError("Refresh status has an invalid message count.")
            if self._receipts is not None:
                require_publication_checkpoint = publication_possible or state["phase"] == "saving"
                publication_possible = require_publication_checkpoint or task["publication_possible"]
                first_publication_checkpoint = publication_possible and not task["publication_possible"]
                if state["state"] == "interrupted":
                    state = interrupted_status(state, publication_possible=publication_possible)
                now = time.monotonic()
                phase_changed = previous["phase"] != state["phase"]
                if (
                    first_publication_checkpoint
                    or state["state"] != "running"
                    or phase_changed and previous["phase"] == "queued"
                    or phase_changed and (
                        state["phase"] in {"saving", "verifying"}
                        or now - task["checkpoint_at"] >= RECEIPT_CHECKPOINT_INTERVAL
                    )
                ):
                    try:
                        self._receipts.write(token, state, publication_possible=publication_possible)
                    except OSError:
                        if first_publication_checkpoint and require_publication_checkpoint:
                            # Publication can start only after the uncertainty checkpoint is durable.
                            raise
                    else:
                        task["checkpoint_at"] = now
                        task["publication_possible"] = publication_possible
            task["public"] = state
            if "member_snapshot" in state or state["state"] != "running":
                task["members_done"].set()

    def _check_running(self):
        if self._shutdown.is_set():
            raise RefreshNotice(RefreshIssue.INTERRUPTED)
        if global_refresh_busy(self.root):
            raise GlobalRefreshBusy()

    def _publish(self, packets, owner, baseline, *, progress=None):
        history = wechat_archive_path(self.root)
        target = bank.mac_recovery_bank_path(self.root)
        bank_bytes = target.stat().st_size if target.exists() else 0
        packet_bytes = sum(len(bank._json(packet).encode()) for packet in packets)
        if packet_bytes > MAX_PACKET_BYTES:
            raise RefreshNotice(RefreshIssue.MESSAGE_BUDGET)
        staging_parent = _refresh_staging_parent(history.parent)
        # Filesystems without clone support may need a full copy of the existing bank.
        # SQLite pages stay on disk; reserve candidate capacity independently of packets.
        if (
            shutil.disk_usage(staging_parent).free
            < bank_bytes + packet_bytes * 3 + FREE_SPACE_RESERVE
        ):
            raise RefreshNotice(RefreshIssue.DISK_SPACE)
        return self._stage_and_publish(
            packets, owner, baseline, staging_parent=staging_parent,
            conversation_id=packets[0]["session_id"], progress=progress,
        )

    def _stage_and_publish(
        self, packets, owner, baseline, *, staging_parent, conversation_id=None, progress=None,
        checkpoints=None,
    ):
        history = wechat_archive_path(self.root)
        self._check_running()
        _verified_refresh_inputs(history, baseline, "before_staging")
        frozen = isinstance(baseline, bank.FrozenMacBankInputs)
        # Only an owned runtime candidate is created; encrypted sources and plaintext
        # remain memory-only. Canonical stage/publish retain their cross-process CAS.
        with tempfile.TemporaryDirectory(
            prefix=".mac-refresh-", dir=staging_parent
        ) as directory:
            workspace = Path(directory)
            ensure_owner_only_directory(workspace)
            # A ctime-only recheck requires two private owned parent directories.
            staged = workspace / "staged"
            staged.mkdir(mode=0o700)
            ensure_owner_only_directory(staged)
            candidate = staged / "candidate.sqlite3"

            def staged_packet(report):
                self._check_running()
                if checkpoints is not None:
                    checkpoints.staged(report)

            def before_replace():
                self._check_running()
                if checkpoints is not None:
                    checkpoints.require_current()

            receipt = bank.stage_mac_recovery_bank(
                self.root,
                packets,
                candidate,
                account_ids=[owner],
                conversation_id=conversation_id,
                progress=staged_packet,
                # Recalculate only packet scopes. Sealing and publication still verify the whole bank.
                scope_comparison=True,
                clone_baseline=True,
                check_cancel=self._check_running,
                **({"frozen_inputs": baseline} if frozen else {}),
            )
            self._check_running()
            if receipt["input_identities"] != (baseline.inputs if frozen else baseline):
                raise RefreshNotice(RefreshIssue.ARCHIVE_CHANGED)
            if progress is not None:
                progress(phase="saving")
            return bank.publish_mac_recovery_bank(
                self.root, candidate, receipt, before_replace=before_replace,
                reuse_validation=True,
                check_cancel=self._check_running,
                **({"frozen_inputs": baseline} if frozen else {}),
            )

    def _capture_member_snapshot(self, token, scope):
        from .wechat_group_roster_source import capture_group_roster, roster_source_available

        self._check_running()
        if not roster_source_available(scope.account_id, registry=self.registry):
            self._update(token, member_snapshot="unavailable")
            return
        self._update(token, phase="members")
        try:
            snapshot = capture_group_roster(
                scope.account_id, scope.peer_id, registry=self.registry,
                check_cancel=self._check_running,
            )
            self._check_running()
            if (
                resolve_scope(self.root, scope.session_id) != scope
                or not isinstance(snapshot, dict)
                or snapshot.get("account_id") != scope.account_id
                or snapshot.get("peer_id") != scope.peer_id
            ):
                raise RefreshError("The member snapshot crossed its selected scope.")
            self._update(token, publication_possible=True)
            self._check_running()
            WechatGroupRosterRepository(self.root).save(snapshot)
        except (OSError, ValueError, RuntimeError, sqlite3.DatabaseError):
            self._check_running()
            self._update(token, member_snapshot="failed")
        else:
            self._update(token, member_snapshot="saved")

    def _capture_account_member_snapshots(self, token, owner, inventory):
        from .wechat_group_roster_source import iter_account_group_rosters, roster_source_available

        self._check_running()
        peers = {scope.peer_id for scope in inventory.scopes if scope.kind == "group"}
        saved = failed = 0
        try:
            if any(scope.account_id != owner for scope in inventory.scopes):
                raise RefreshError("The member snapshot crossed its selected account.")
            if not peers or not roster_source_available(owner, registry=self.registry):
                self._update(token, member_snapshot="unavailable")
                return
            self._update(token, phase="members")
            repository = WechatGroupRosterRepository(self.root)
            seen = set()
            with closing(iter_account_group_rosters(
                owner, peers, registry=self.registry, check_cancel=self._check_running,
            )) as snapshots:
                for peer, snapshot in snapshots:
                    self._check_running()
                    if bank._identity(inventory.history_path) != inventory.history_identity:
                        raise RefreshError("The member snapshot archive scope changed.")
                    if (
                        peer not in peers or peer in seen or not isinstance(snapshot, dict)
                        or snapshot.get("account_id") != owner or snapshot.get("peer_id") != peer
                    ):
                        failed += 1
                        continue
                    seen.add(peer)
                    try:
                        self._update(token, publication_possible=True)
                        self._check_running()
                        repository.save(snapshot)
                    except (OSError, ValueError, RuntimeError, sqlite3.DatabaseError):
                        self._check_running()
                        failed += 1
                    else:
                        saved += 1
        except (OSError, ValueError, RuntimeError, sqlite3.DatabaseError):
            self._check_running()
            failed += 1
        if failed:
            status = "partial" if saved else "failed"
        else:
            status = "saved" if saved else "unavailable"
        self._update(token, member_snapshot=status)

    def _run(self, token, scope):
        try:
            if not zstd_available():
                from .wechat_mac_refresh_worker import run_compatible_worker

                if self._receipts is not None:
                    # The child can publish between its periodic progress frames.
                    self._update(token, publication_possible=True)
                result = run_compatible_worker(
                    self.root,
                    scope.account_id if isinstance(scope, _AccountScope) else scope.session_id,
                    self._shutdown,
                    on_progress=lambda values: self._update(
                        token, **safe_progress(values)
                    ),
                    **({"account": True} if isinstance(scope, _AccountScope) else {}),
                    **({"account_receipt_id": self._receipts._key(token)}
                       if isinstance(scope, _AccountScope) and self._receipts is not None else {}),
                )
                self._check_running()
                self._update(token, **result)
                return
            if isinstance(scope, _AccountScope):
                self._run_account(token, scope.account_id)
                return
            if resolve_scope(self.root, scope.session_id) != scope:
                raise RefreshNotice(RefreshIssue.ARCHIVE_CHANGED)
            early_roster = scope.kind == "group" and self._tasks[token]["incremental"]
            if early_roster:
                self._capture_member_snapshot(token, scope)
                self._update(token, phase="preparing")
            history = wechat_archive_path(self.root)
            baseline = bank.FrozenMacBankInputs(history, self._check_running)
            group_candidate = None
            if scope.recovery_group:
                from .wechat_mac_group_discovery import authenticate_group, discover_mac_groups

                group_candidate = discover_mac_groups(
                    scope.account_id, self.registry, only_peers={scope.peer_id},
                    check_cancel=self._check_running,
                ).get(scope.peer_id)
                if group_candidate is None:
                    raise RefreshNotice(RefreshIssue.CONFIGURATION_UNAVAILABLE)
            if scope.kind == "group" and not early_roster:
                self._capture_member_snapshot(token, scope)
            references = self.registry.references(scope.account_id, load_keys=True)
            if not references:
                raise RefreshNotice(RefreshIssue.CONFIGURATION_UNAVAILABLE)
            unavailable = self.registry.missing_database_count(references)
            partial = bool(unavailable)
            packets = []
            checked = candidates = skipped = excluded = packet_bytes = 0
            exclusion_reasons = Counter()
            self._update(
                token,
                parts_total=len(references),
                unavailable_parts=unavailable,
                partial=partial,
            )
            comparison = ConversationComparison(history, scope, baseline)
            row_updates_per_source = max(1, _MAX_CONVERSATION_ROW_PROGRESS // len(references))
            with native_projection_executor() as (executor, in_flight):
                for ordinal, reference in enumerate(references, 1):
                    self._check_running()
                    self._update(
                        token, phase="reading", part_current=ordinal, part_rows_total=0, part_rows_processed=0,
                    )
                    database = read_database_with_retry(
                        reference,
                        check_cancel=self._check_running,
                        reader=read_database,
                        wait=self._shutdown.wait,
                    )
                    part_exclusions = Counter()

                    def count_exclusion(row):
                        reason = row["reason"]
                        if reason not in ROW_EXCLUSION_REASONS:
                            reason = "row_projection_rejected"
                        part_exclusions[reason] += 1

                    try:
                        native_count = count_native_scope_rows(scope, database)
                        if native_count > MAX_ARCHIVE_ANCHOR_ROWS:
                            raise RefreshNotice(RefreshIssue.MESSAGE_BUDGET)
                        if native_count:
                            self._update(token, phase="archive", part_rows_total=native_count)
                        step = max(1, (native_count + row_updates_per_source - 1) // row_updates_per_source)
                        reported = 0

                        def scan_started():
                            self._update(token, phase="comparing")

                        def rows_scanned(rows):
                            nonlocal reported
                            if reported + step <= rows < native_count:
                                self._update(token, part_rows_processed=rows)
                                reported = rows

                        part_counts = Counter()
                        part_packets, part_bytes = [], 0
                        try:
                            context = (
                                prepare_source_context(scope.account_id, database)
                                if scope.kind == "group" else None
                            )
                            group_options = {}
                            if group_candidate is not None and native_count:
                                new_group_proof = authenticate_group(
                                    group_candidate, database, context=context,
                                )
                                if new_group_proof is None:
                                    raise SourceAccountBindingUnavailable(
                                        "The source has no current authenticated recovery-only group mapping."
                                    )
                                group_options["new_group_proof"] = new_group_proof
                            source_packets = _conversation_part_packets(
                                self.root, scope, database, native_count, part_counts,
                                context=context, check_cancel=self._check_running,
                                comparison=comparison, projection_executor=executor,
                                projection_in_flight=in_flight,
                                on_excluded=count_exclusion,
                                on_scan_started=scan_started, on_rows_scanned=rows_scanned,
                                **group_options,
                            )
                            with closing(source_packets):
                                for packet in source_packets:
                                    part_bytes += len(bank._json(packet).encode())
                                    if packet_bytes + part_bytes > MAX_PACKET_BYTES:
                                        raise RefreshNotice(RefreshIssue.MESSAGE_BUDGET)
                                    part_packets.append(packet)
                        except WechatTimelineProjectionError:
                            raise RefreshNotice(RefreshIssue.ARCHIVE_VERIFICATION_REQUIRED) from None
                        except SourceAccountBindingUnavailable:
                            partial = True
                            skipped += 1
                            self._update(
                                token,
                                checked=checked,
                                partial=True,
                                skipped_parts=skipped,
                                parts_completed=ordinal,
                                part_rows_total=0,
                                part_rows_processed=0,
                            )
                            continue
                        if context is not None:
                            _observe_compared_video_source(
                                history, database, scope, context=context, check_cancel=self._check_running,
                            )
                        checked += part_counts["total"]
                        excluded += part_counts["excluded"]
                        exclusion_reasons.update(part_exclusions)
                        partial = partial or database.partial or bool(part_counts["excluded"])
                        packet_bytes += part_bytes
                        packets.extend(part_packets)
                        candidates += sum(len(packet["messages"]) for packet in part_packets)
                    finally:
                        database.close()
                    self._update(
                        token,
                        checked=checked,
                        partial=partial,
                        candidates=candidates,
                        excluded=excluded,
                        parts_completed=ordinal,
                        part_rows_total=0,
                        part_rows_processed=0,
                        **({"excluded_reasons": dict(exclusion_reasons)} if exclusion_reasons else {}),
                    )
            del comparison
            self._check_running()
            _verified_refresh_inputs(history, baseline, "conversation_scan_complete")
            added = 0
            if packets:
                self._update(token, phase="checking")
                receipt = self._publish(
                    packets,
                    scope.account_id,
                    baseline,
                    progress=lambda **values: self._update(token, **values),
                )
                added = receipt["added"]
                partial = partial or bool(receipt["conflicts"] or receipt["variants"])
                self._update(
                    token,
                    added=added,
                    upgraded=receipt["upgraded"],
                    reparsed=receipt.get("reparsed", 0),
                    conflicts=receipt["conflicts"],
                    known_conflicts=receipt["known_conflicts"],
                )
            self._check_running()
            self._update(token, phase="verifying")
            repository = WechatArchiveRepository(self.root)
            selection = dict(
                account="account:" + scope.account_id,
                kind=scope.kind,
                session=scope.session_id,
                page_size=1,
            )
            try:
                current = repository.query(
                    **selection, persist_event_cache=bool(packets), strict_timeline=bool(packets),
                )
            except WechatTimelineProjectionError:
                current = repository.query(**selection, persist_event_cache=False)
            if current["current"] is None or (
                packets and current["resource_index_status"] not in {"ready", "absent"}
            ):
                raise RefreshNotice(RefreshIssue.VIEW_UNAVAILABLE)
            self._update(
                token,
                state="succeeded",
                phase="complete",
                added=added,
                total=current["count"],
                partial=partial,
                message=(
                    "Available chat history refreshed; some sources or messages remain unavailable."
                    if partial
                    else "Chat history refreshed."
                ),
            )
        except RefreshNotice as exc:
            state = "interrupted" if exc.issue is RefreshIssue.INTERRUPTED and self._receipts else "failed"
            self._update(token, state=state, partial=True, message=exc.issue.value)
        except Exception as error:
            from .wechat_mac_refresh_worker import AccountRefreshDeadlineExceeded

            # Source errors may contain native paths or SQLite cell values. Keep them
            # out of browser responses and logs, including chained exception text.
            phase = self.status(token)["phase"]
            message = FAILED_MESSAGE
            if isinstance(error, AccountRefreshDeadlineExceeded):
                message = ACCOUNT_TIMEOUT_MESSAGE
            else:
                _log_refresh_failure(error, phase)
                if phase == "saving":
                    message = publication_failure_message(error)
            self._update(
                token,
                state="failed",
                partial=True,
                message=message,
            )
        finally:
            self._dispatch_next(token)

    def _release_slot(self, task):
        if task["lease"] is not None:
            try:
                self._receipts.set_slot(task["lease"], task["slot"])
            except OSError as error:
                # The terminal receipt already determines the result. Cleanup must
                # still release the dispatcher or run its remaining accepted jobs.
                _LOGGER.warning("Could not clear a refresh lease marker (code=%s).", error.errno)

    def _dispatch_next(self, completed):
        """Finish the current scope's readback before capturing the next baseline."""
        with self._guard:
            task = self._tasks[completed]
            lease = task["lease"]
            self._release_slot(task)
            for token, task in self._tasks.items():
                state = task["public"]
                if state["state"] != "running" or state["phase"] != "queued":
                    continue
                self._active = token
                self._update(token, phase="preparing")
                try:
                    task["thread"].start()
                except Exception:
                    self._update(
                        token, state="failed", partial=True, message=RefreshIssue.WORKER_START_FAILED.value,
                    )
                    self._release_slot(task)
                    continue
                return
            self._active = None
            if lease is not None:
                lease.close()

    def _run_account(self, token, owner):
        from .wechat_account_checkpoints import AccountCheckpoints
        from .wechat_account_exclusions import AccountExclusionCoordinates
        from .wechat_global_refresh import inventory_global_refresh, iter_global_refresh_packets

        history = wechat_archive_path(self.root)
        baseline = bank.FrozenMacBankInputs(history, self._check_running)
        inventory = inventory_global_refresh(self.root, self.registry, account_id=owner)
        if inventory.account_ids != (owner,):
            raise RefreshError("The configured account sources are no longer available.")

        checkpoints = AccountCheckpoints.open(inventory, owner, frozen_inputs=baseline)
        run_id = self._account_receipt_id or WechatRefreshReceipts._key(token)
        exclusions = AccountExclusionCoordinates(checkpoints, inventory, run_id) if checkpoints else None
        coverage = {}

        def update_coverage(values):
            coverage.update(values)
            partial = bool(
                values["unavailable_sources"] or values["skipped_sources"]
                or values["skipped_scopes"] or values["excluded"]
                or values["reason_codes"].get("source_incomplete_wal_coverage")
                or values["reason_codes"].get("account_group_directory_unavailable")
                or values["reason_codes"].get("account_group_messages_unavailable")
            )
            total = values["selected_sources"]
            completed = values["completed_sources"]
            skipped = values["skipped_sources"]
            row_reasons = {
                reason: count for reason, count in values["reason_codes"].items()
                if reason in ROW_EXCLUSION_REASONS
            }
            other_rows = values["excluded"] - sum(row_reasons.values())
            if other_rows > 0:
                fallback = "row_projection_rejected"
                row_reasons[fallback] = row_reasons.get(fallback, 0) + other_rows
            self._update(
                token,
                phase="checking" if values["phase"] == "complete" else values["phase"],
                parts_total=total,
                part_current=min(total, completed + skipped + 1),
                parts_completed=completed,
                part_rows_total=values["part_rows_total"],
                part_rows_processed=values["part_rows_processed"],
                checked=values["checked"],
                reused_rows=values.get("reused_rows", 0),
                reused_scopes=values.get("reused_scopes", 0),
                reused_scope_sources=values.get("reused_scope_sources", 0),
                skipped_scope_sources=values["skipped_scopes"],
                scope_issue_reasons={
                    reason: count for reason, count in values["reason_codes"].items() if reason in SCOPE_ISSUES
                },
                scope_recheck_reasons=dict(checkpoints.rechecks) if checkpoints else {},
                repair_dependent_scopes=len(checkpoints.repaired_or_conflicted) if checkpoints else 0,
                candidates=values["candidates"],
                skipped_parts=skipped,
                unavailable_parts=values["unavailable_sources"],
                excluded=values["excluded"],
                partial=partial,
                **({"excluded_reasons": row_reasons} if row_reasons else {}),
            )

        def checked_packets(packets, staging_parent):
            for packet in packets:
                self._check_running()
                if not isinstance(packet, dict) or packet.get("account_id") != owner:
                    raise RefreshError("A refresh packet belongs to another account.")
                packet_bytes = len(bank._json(packet).encode())
                if packet_bytes > MAX_PACKET_BYTES:
                    raise RefreshError("An account refresh packet exceeds its bounded message budget.")
                if shutil.disk_usage(staging_parent).free < packet_bytes * 3 + FREE_SPACE_RESERVE:
                    raise RefreshNotice(RefreshIssue.DISK_SPACE)
                yield packet

        receipt = {}
        with closing(iter_global_refresh_packets(
            self.root, registry=self.registry, inventory=inventory,
            check_cancel=self._check_running, on_progress=update_coverage,
            checkpoints=checkpoints, discover_groups=True,
            on_excluded=exclusions.record if exclusions else None,
            on_compared_group=_observe_compared_video_source,
        )) as packets:
            first = next(packets, None)
            if first is not None:
                staging_parent = _refresh_staging_parent(history.parent)
                target = bank.mac_recovery_bank_path(self.root)
                bank_bytes = target.stat().st_size if target.exists() else 0
                # Keep space for a full candidate and SQLite's on-disk work.
                if shutil.disk_usage(staging_parent).free < 2 * bank_bytes + FREE_SPACE_RESERVE:
                    raise RefreshNotice(RefreshIssue.DISK_SPACE)
                self._update(token, phase="checking")
                receipt = self._stage_and_publish(
                    checked_packets(chain((first,), packets), staging_parent), owner, baseline,
                    staging_parent=staging_parent,
                    checkpoints=checkpoints,
                    progress=lambda **values: self._update(token, **values),
                )
        self._check_running()
        if not receipt:
            _verified_refresh_inputs(history, baseline, "account_scan_complete")
        if (
            not receipt and not coverage.get("processed_scopes")
            and coverage.get("reason_codes", {}).get("scope_archive_timeline_unverified")
        ):
            raise RefreshNotice(RefreshIssue.ARCHIVE_VERIFICATION_REQUIRED)
        skipped = coverage.get("skipped_sources", 0)
        if skipped and not coverage.get("completed_sources"):
            changed = coverage["reason_codes"].get("source_snapshot_changed", 0)
            raise RefreshNotice(
                RefreshIssue.ACCOUNT_SOURCE_CHANGED if changed == skipped
                else RefreshIssue.ACCOUNT_SOURCES_SKIPPED
            )
        self._update(token, phase="verifying")
        published_identity = None
        if receipt:
            published_identity = bank.verify_published_account_refresh(self.root, owner, receipt)
        if checkpoints is not None:
            checkpoints.require_current(published_identity)
            checkpoints.commit(
                published_identity, self._check_running, published_sha256=receipt.get("candidate_sha256"),
            )
            exclusions.commit(published_identity, coverage, self._check_running)
        self._capture_account_member_snapshots(token, owner, inventory)
        partial = bool(
            self.status(token)["partial"] or receipt.get("conflicts")
            or receipt.get("variants")
            or coverage.get("processed_scopes", 0) < len(inventory.scopes) + coverage.get("discovered_scopes", 0)
        )
        self._update(
            token,
            state="succeeded",
            phase="complete",
            added=receipt.get("added", 0),
            upgraded=receipt.get("upgraded", 0),
            reparsed=receipt.get("reparsed", 0),
            conflicts=receipt.get("conflicts", 0),
            known_conflicts=receipt.get("known_conflicts", 0),
            # The transport reserves total for conversation history results.
            total=0,
            partial=partial,
            message=(
                "Available chat history refreshed; some sources or messages remain unavailable."
                if partial else "Chat history refreshed."
            ),
        )
