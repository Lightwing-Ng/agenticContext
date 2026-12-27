"""Build exact, source-pinned browser pages outside document requests.

Code version: v1.12.0-codex.0
"""

from collections import OrderedDict, deque
from contextlib import closing
from dataclasses import dataclass, fields, is_dataclass, replace
import json
from itertools import islice
import logging
from pathlib import Path
import secrets
import sqlite3
import stat
import sys
from threading import Condition, Event, Lock, Thread
import time

from .wechat_archive import WechatResourceTimelineProjectionError, WechatSearchCountChanged, WechatTimelineProjectionError
from .wechat_live_store import LiveReadSourceChanged, LiveSessionPin, session_read_pin


MAX_TASKS = 16
MAX_RESULT_BYTES = 64 * 1024**2
MAX_PIN_FILES = 8192
READY_GRACE_SECONDS = 0.05
RESULT_SECONDS = 300
_GENERATED = {"browser_cache", "conversation_events", "__pycache__"}
_RESOURCE_INDEX_WARNING = "Media and file references need refreshing after the archive changed."


class _UnverifiedResourceIndex(ValueError):
    """Identify an explicitly rejected resource index without exposing source details."""


class WechatReadSourceChanged(ValueError):
    """The read observed two different complete source pins."""


@dataclass(frozen=True)
class _ArchivePin:
    inputs: str
    roster: tuple | None
    publications: tuple


@dataclass(frozen=True)
class _ConversationPin:
    archive: _ArchivePin
    live: LiveSessionPin

    def can_follow(self, previous):
        return (
            isinstance(previous, _ConversationPin)
            and self.archive == previous.archive
            and self.live.database == previous.live.database
            and self.live.sequence > previous.live.sequence
            and self.live.rows > previous.live.rows
        )


def _state(path):
    try:
        value = path.lstat()
    except FileNotFoundError:
        return None
    return tuple(getattr(value, "st_" + key, 0) for key in (
        "dev", "ino", "mode", "size", "mtime_ns", "ctime_ns", "flags"
    ))


def _result_size(value):
    pending, seen, total = [value], set(), 0
    while pending:
        item = pending.pop()
        if id(item) in seen:
            continue
        seen.add(id(item))
        total += sys.getsizeof(item)
        if total > MAX_RESULT_BYTES or len(seen) > 500_000:
            raise ValueError("The saved view exceeds its bounded presentation size.")
        if is_dataclass(item) and not isinstance(item, type):
            pending.extend(getattr(item, field.name) for field in fields(item))
        elif isinstance(item, dict):
            pending.extend(item.keys())
            pending.extend(item.values())
        elif isinstance(item, (tuple, list, set, frozenset)):
            pending.extend(item)
    return total


class WechatBrowserReadService:
    """Keep bounded verified pages in memory; status never opens a database or waits."""

    def __init__(self, root, *, loader=None, pin=None, validator=None, query_history=None, source_change_verified=None):
        self.root = Path(root)
        base = self.root / "messaging" / "wechat"
        self._history_required = any((base / name).exists() for name in (
            "history.sqlite3", "contacts.sqlite3", "resource_references.sqlite3",
            "resource_revalidated.sqlite3", "macos_recovery.sqlite3",
        ))
        self._query_history = query_history
        self.loader = self._load if loader is None else loader
        self._pin_override = pin
        self.validator = validator or self._validate
        self._source_change_verified = source_change_verified
        self._condition = Condition()
        self._tasks = OrderedDict()
        self._keys = {}
        self._queues = {"list": deque(), "conversation": deque()}
        self._threads = {}
        self._closing = False
        self._result_bytes = 0
        self._contact_lock = Lock()
        self._verified_contacts = None

    def _pin(self):
        if self._pin_override is not None:
            return self._pin_override()
        from .wechat_archive import WechatArchiveRepository
        from .wechat_archive_relocation import FILENAME, receipt_identity
        from .wechat_browser_snapshot import _code_fingerprint
        from .wechat_conversation_events import _inputs
        from .wechat_sender_overlay import FILENAME as sender_filename

        repository = WechatArchiveRepository(self.root)
        if repository.path.exists():
            self._history_required = True
        elif self._history_required:
            raise ValueError("The saved archive is unavailable.")
        base = repository.path.parent
        relocation_path = base / FILENAME
        signing_path = base / "browser_cache" / "signing.key"

        def authority_inputs():
            try:
                inputs = _inputs(repository) if repository.path.exists() else {}
            except FileNotFoundError as error:
                contacts = repository.path.with_name("contacts.sqlite3")
                if error.filename is None or Path(error.filename).absolute() != contacts.absolute():
                    raise
                if contacts.is_symlink():
                    raise ValueError("The saved identity context cannot be a symbolic link.") from None
                from .wechat_reviewed_quote_events import reviewed_quotes_digest

                # Missing optional identity context never creates inferred identities.
                inputs = {str(contacts): None, "reviewed_quotes": reviewed_quotes_digest(self.root)}
                relocation = receipt_identity(repository.path)
                if relocation is not None:
                    inputs[str(relocation_path)] = relocation
            sender_path = signing_path.with_name(sender_filename)
            sender_state = _state(sender_path)
            if sender_state:
                inputs[str(sender_path)] = sender_state
            if sender_state or str(relocation_path) in inputs or str(base.resolve() / FILENAME) in inputs:
                inputs[str(signing_path)] = _state(signing_path)
            return inputs

        inputs = authority_inputs()
        managed = []
        entries_seen = 0

        def inventory(directory):
            nonlocal entries_seen
            before = _state(directory)
            for path in sorted(islice(directory.iterdir(), MAX_PIN_FILES + 1)):
                entries_seen += 1
                if entries_seen > MAX_PIN_FILES:
                    raise ValueError("The saved view exceeds its bounded input inventory.")
                if path.name.startswith(".") or path.name in _GENERATED:
                    continue
                state = _state(path)
                if state is None:
                    raise ValueError("Saved-view inputs changed during inventory.")
                if stat.S_ISDIR(state[2]):
                    # Only the refresh worker consumes account comparison checkpoints.
                    if directory == base and path.name == "account_refresh_checkpoints":
                        continue
                    inventory(path)
                else:
                    managed.append((str(path.relative_to(base)), state))
                    if len(managed) > MAX_PIN_FILES:
                        raise ValueError("The saved view exceeds its bounded input inventory.")
            # Directory metadata checks collection coherence, not cross-query freshness.
            if _state(directory) != before:
                raise ValueError("Saved-view input membership changed during inventory.")

        if repository.path.exists() and base.exists():
            inventory(base)
        # Presentation registries and their managed evidence stay source-pinned too.
        extra_code = (
            Path(__file__).with_name("chat_history_browser.py"),
            Path(__file__).parents[1] / "web" / "presentation.py",
        )
        code = [(str(path), _state(path)) for path in extra_code]
        fingerprint = _code_fingerprint()
        if authority_inputs() != inputs or any(_state(base / name) != state for name, state in managed):
            raise ValueError("Saved-view inputs changed during identity collection.")
        files = dict(managed)
        roster = files.pop("group_rosters.sqlite3", None)
        # Only stable, local database identities can prove an atomic replacement.
        directory = base.resolve()
        publications = tuple(
            (name, (identity["dev"], identity["inode"]))
            for name in ("history.sqlite3", "macos_recovery.sqlite3")
            if (identity := inputs.get(str(directory / name)))
            and not identity.get("unavailable") and identity["size"] > 0
        )
        return _ArchivePin(json.dumps((inputs, files, fingerprint, code), sort_keys=True), roster, publications)

    def _request_pin(self, parameters):
        pin = self._pin()
        if not parameters.get("session") and parameters.get("account") and parameters.get("query"):
            from .wechat_archive import wechat_archive_path
            from .wechat_live_store import live_account_revision

            revision = live_account_revision(wechat_archive_path(self.root), parameters["account"])
            return (pin, revision) if revision else pin
        if not parameters.get("session") and parameters.get("chat_kind", "all") in {"all", "group"}:
            from .wechat_archive import wechat_archive_path
            from .wechat_live_store import live_group_rename_revision

            revision = live_group_rename_revision(wechat_archive_path(self.root), parameters.get("account", ""))
            return (pin, revision) if revision else pin
        if self._pin_override is not None or not parameters.get("session"):
            return pin
        return _ConversationPin(pin, self._live_pin(parameters["session"]))

    def _live_pin(self, session, *, through=None):
        from .wechat_archive import wechat_archive_path

        return session_read_pin(wechat_archive_path(self.root), session, through=through)

    def _pin_matches(self, expected, current, parameters):
        if current == expected:
            return True
        if not isinstance(current, _ConversationPin) or not current.can_follow(expected):
            return False
        # Routing an older unfiled event into this session changes the prefix,
        # even if its highest sequence has already been surpassed.
        return self._live_pin(parameters["session"], through=expected.live.sequence) == expected.live

    def _proofs(self):
        if self._pin_override is not None:
            return ()
        from .wechat_archive import WechatArchiveRepository
        directory = WechatArchiveRepository(self.root).path.with_name("conversation_events")
        before = _state(directory)
        if before is None:
            return ()
        if not stat.S_ISDIR(before[2]) or directory.is_symlink():
            raise ValueError("Saved-view proofs must remain a local directory.")
        files = []
        for path in directory.glob("*.json"):
            if len(files) >= MAX_PIN_FILES:
                raise ValueError("The saved view exceeds its bounded proof inventory.")
            files.append((path.name, _state(path)))
        if _state(directory) != before:
            raise ValueError("Saved-view proofs changed during checking.")
        return before, tuple(sorted(files))

    def _view_proofs(self, parameters, counts=None):
        if counts is not None:
            from .wechat_archive import WechatArchiveRepository
            from .wechat_conversation_events import search_count_fingerprint

            return search_count_fingerprint(WechatArchiveRepository(self.root), counts["sessions"])
        session = parameters.get("session")
        if not session or self._pin_override is not None:
            return self._proofs()
        from .wechat_archive import WechatArchiveRepository
        from .wechat_conversation_events import _cache_path

        try:
            path = _cache_path(WechatArchiveRepository(self.root), session)
        except ValueError:
            return self._proofs()
        # A detail reads only its own event projection. Other conversations
        # may publish new files while the user is opening this page.
        parent = _state(path.parent)
        if parent is None:
            return None, None
        if not stat.S_ISDIR(parent[2]) or path.is_symlink():
            raise ValueError("Saved-view proofs must remain local.")
        member = _state(path)
        after = _state(path.parent)
        if after is None or parent[:3] != after[:3]:
            raise ValueError("The saved-view proof directory changed during checking.")
        return parent[:3], member

    def _video_evidence_pin(self):
        from .wechat_archive import wechat_archive_path
        from .wechat_video_sender_cache import video_sender_cache_path

        path = video_sender_cache_path(wechat_archive_path(self.root))
        try:
            return _state(path), _state(path.with_name(path.name + "-wal"))
        except OSError:
            return None

    @staticmethod
    def _uses_video_evidence(page):
        session = getattr(page, "current_session", None)
        return session is not None and (session.messaging or {}).get("kind") == "group"

    def _refresh_video_hints(self, page, previous_pin):
        if not self._uses_video_evidence(page):
            return page, None
        current = self._video_evidence_pin()
        if current is not None and current == previous_pin:
            return page, current
        from .wechat_history_browser import refresh_video_sender_hints

        if current is not None:
            updated = refresh_video_sender_hints(self.root, page)
            if current == self._video_evidence_pin():
                return updated, current
        # A moving or inaccessible sidecar cannot vouch for any previous hint.
        return refresh_video_sender_hints(self.root, page, available=False), None

    def _validate(self, parameters):
        from .wechat_archive import WechatArchiveRepository, _file_identity

        repository = WechatArchiveRepository(self.root)
        if not repository.path.exists():
            return
        with closing(sqlite3.connect(
            repository.path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True
        )) as connection:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA temp_store=MEMORY")
            identity = _file_identity(repository.path)
            summaries = None
            if not parameters.get("session") and not str(parameters.get("query", "")).strip():
                from .wechat_browser_snapshot import load_conversation_snapshot

                summaries = load_conversation_snapshot(repository, connection, identity)
            if summaries is None:
                repository._timeline_tables(
                    connection, identity,
                    conversation_id=parameters.get("session") or None, strict=True,
                )
        self._validate_contacts(repository.path.with_name("contacts.sqlite3"))

    def _load(self, parameters, *, strict_timeline=False, primary_archive_only=False):
        query_history = self._query_history
        if query_history is None:
            from .chat_history_browser import query_chat_history

            query_history = query_chat_history
        if primary_archive_only:
            parameters = {**parameters, "primary_wechat_archive": True}
        return query_history(
            self.root, source="wechat", strict_wechat_timeline=strict_timeline, **parameters,
        )

    def verified_account_page(self, parameters):
        """Read the selected account independently of a pending global publication."""
        if not parameters.get("account") or parameters.get("session") or parameters.get("query"):
            raise ValueError("An unfiltered WeChat account list is required.")
        self._validate_contacts(self.root / "messaging" / "wechat" / "contacts.sqlite3")
        return self._load(parameters, strict_timeline=True)

    def _archive_replaced(self, pin):
        if not isinstance(pin, _ConversationPin) or not isinstance(pin.archive, _ArchivePin):
            return False
        try:
            current = self._pin()
        except (OSError, ValueError, RuntimeError, sqlite3.Error):
            return False
        if not isinstance(current, _ArchivePin):
            return False
        previous = dict(pin.archive.publications)
        return any(name in previous and previous[name] != identity for name, identity in current.publications)

    def _load_conversation(self, parameters, pin):
        if isinstance(pin, _ConversationPin):
            parameters = {**parameters, "wechat_live_read_pin": pin.live}
        try:
            return self._load(parameters, strict_timeline=True)
        except WechatTimelineProjectionError as error:
            # A publication can invalidate an attachment before the final pin check.
            if (
                type(error) is WechatTimelineProjectionError and error.status in {"invalid", "stale"}
                and self._archive_replaced(pin)
            ):
                raise WechatReadSourceChanged from error
            if error.status != "stale":
                raise
            page = self._load(parameters, primary_archive_only=True)
            if (
                page is None or not page.session_detail or page.current_session is None
                or page.current_session.stable_id != parameters["session"]
                or not (page.messaging or {}).get("primary_archive_only")
            ):
                raise
            return page

    def _validate_list(self, parameters, loader):
        try:
            self.validator(parameters)
        except WechatTimelineProjectionError as error:
            if (
                error.status != "stale" or loader != self._load or self.validator != self._validate
                or parameters.get("session") or str(parameters.get("query") or "").strip()
            ):
                raise
            from .storage.wechat_primary_overview import read_primary_overview
            from .storage.wechat_summary_read import read_primary_account_summary

            options = {
                "sort": parameters.get("sort", "newest"), "page": parameters.get("page", 1),
                "chat_kind": parameters.get("chat_kind", "all"),
            }
            account = parameters.get("account")
            page = (
                read_primary_account_summary(self.root, account=account, **options)
                if account else read_primary_overview(self.root, **options)
            )
            if page is None or not (page.messaging or {}).get("primary_archive_only"):
                raise
            return page
        return None

    @staticmethod
    def _contacts_identity(path):
        identity = _state(path)
        if identity is not None and (
            not stat.S_ISREG(identity[2])
            or identity[-1] & 0x40000000
            or any(_state(path.with_name(path.name + suffix)) is not None
                   for suffix in ("-wal", "-shm", "-journal"))
        ):
            raise ValueError("The saved identity context must be a published local file.")
        if _state(path) != identity:
            raise ValueError("The saved identity context changed during validation.")
        return identity

    def _validate_contacts(self, path):
        """Share one successful integrity check while its exact registry remains unchanged."""
        with self._contact_lock:
            identity = self._contacts_identity(path)
            if identity == self._verified_contacts:
                return
            self._verified_contacts = None
            if identity is None:
                return
            with closing(sqlite3.connect(
                path.absolute().as_uri() + "?mode=ro&immutable=1", uri=True
            )) as connection:
                connection.execute("PRAGMA query_only=ON")
                if connection.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                    raise ValueError("The saved identity context is not verified.")
                schema = connection.execute(
                    "SELECT value FROM contact_registry_info WHERE key='schema_version'"
                ).fetchone()
                if schema is None or schema[0] not in {"1", "2"}:
                    raise ValueError("The saved identity context has an unsupported schema.")
            if self._contacts_identity(path) != identity:
                raise ValueError("The saved identity context changed during validation.")
            self._verified_contacts = identity

    @staticmethod
    def _public(task):
        public = {key: task[key] for key in ("task_id", "generation", "state", "message")}
        if task.get("reason"):
            public["reason"] = task["reason"]
        return public

    def _remove_key(self, task):
        if self._keys.get(task["key"]) == task["task_id"]:
            self._keys.pop(task["key"], None)

    def _may_follow_source(self, parameters):
        if self._source_change_verified is None:
            return True
        try:
            return self._source_change_verified(parameters)
        except (OSError, ValueError, RuntimeError):
            return False

    def _expire_result(self, task, message):
        self._discard(task)
        self._remove_key(task)
        task.update(state="failed", message=message)

    @staticmethod
    def _result_expired(task):
        return (
            task.get("result") is not None
            and not task.get("retained")
            and time.monotonic() - task["finished"] > RESULT_SECONDS
        )

    def live_updates(self, token, account):
        """Compare a displayed conversation with its own capture, outside the task lock."""
        with self._condition:
            task = self._tasks.get(token)
            if not task or not isinstance(task["pin"], _ConversationPin):
                return None
            page = task.get("result")
            current = page.current_session if page is not None else None
            if not current or (current.messaging or {}).get("account_id") != account:
                return None
            previous = task["pin"].live
        try:
            latest = self._live_pin(current.stable_id)
        except (OSError, ValueError, sqlite3.Error):
            return None
        return latest != previous and bool(latest.rows)

    def _last_page_task(self, pin, parameters):
        """Match a verified last page to the live-follow request for the same source."""
        session = parameters.get("session")
        number = parameters.get("page")
        if not isinstance(pin, _ConversationPin) or not session or type(number) is not int:
            return None
        for task in reversed(self._tasks.values()):
            if task["state"] != "succeeded" or task["pin"] != pin:
                continue
            page = task.get("result")
            if (
                page is None or not page.session_detail or page.session_id != session
                or page.current_session.stable_id != session
                or (page.messaging or {}).get("primary_archive_only")
                or not 0 < page.current_page == page.total_pages < sys.maxsize
                or number not in (page.total_pages, sys.maxsize)
            ):
                continue
            other = page.total_pages if number == sys.maxsize else sys.maxsize
            if task["key"][1] == json.dumps({**parameters, "page": other}, sort_keys=True):
                return task
        return None

    def _roster_page(self, task, video_pin):
        """Reuse only the verified messages when a new member snapshot changed the pin."""
        from .wechat_history_browser import refresh_group_roster

        pin, request = task["key"]
        parameters = task["parameters"]
        if (not isinstance(pin, _ConversationPin) or not isinstance(pin.archive, _ArchivePin)
                or not pin.archive.roster or video_pin is None):
            return None
        with self._condition:
            for old in reversed(self._tasks.values()):
                previous = old["pin"]
                page = old.get("result")
                if (
                    old["state"] == "succeeded" and old.get("strict") and page is not None
                    and isinstance(previous, _ConversationPin) and isinstance(previous.archive, _ArchivePin)
                    and previous.live == pin.live and previous.archive.inputs == pin.archive.inputs
                    and previous.archive.roster and previous.archive.roster != pin.archive.roster
                    and time.monotonic() - old["finished"] <= RESULT_SECONDS
                    and old["video_pin"] == video_pin and self._uses_video_evidence(page)
                    and page.session_id == parameters["session"] == page.current_session.stable_id
                    and not page.sessions
                    and not (page.messaging or {}).get("primary_archive_only")
                    and (old["key"][1] == request or self._last_page_task(previous, parameters) is old)
                ):
                    proofs = old["proofs"]
                    break
            else:
                return None
        if self._view_proofs(parameters) != proofs:
            return None
        projected = refresh_group_roster(self.root, page)
        if projected is None or self._view_proofs(parameters) != proofs or self._video_evidence_pin() != video_pin:
            return None
        return projected, proofs, video_pin

    def _append_tasks(self, key, after_view):
        pin, request = key
        running = ready = None
        if not isinstance(pin, _ConversationPin):
            return running, ready
        displayed = self._tasks.get(after_view)
        for task in self._tasks.values():
            previous, previous_request = task["key"]
            if previous_request != request or not pin.can_follow(previous):
                continue
            if (
                displayed and displayed["parameters"].get("session") == task["parameters"]["session"]
                and isinstance(displayed["pin"], _ConversationPin)
                and previous.live.database == displayed["pin"].live.database
                and previous.live.sequence <= displayed["pin"].live.sequence
                and previous.live.rows <= displayed["pin"].live.rows
            ):
                continue
            if task["state"] == "running":
                running = task
            elif (
                task.get("result") is not None
                and not (task["result"].messaging or {}).get("primary_archive_only")
                and time.monotonic() - task["finished"] <= RESULT_SECONDS
                and (ready is None or previous.live.sequence > ready["pin"].live.sequence)
            ):
                ready = task
        return running, ready

    def acquire(self, parameters, *, wait=True, after_view="", _restart=True, _consume=True):
        """Return a verified view or a bounded nonblocking job handle."""
        parameters = dict(parameters)
        pin = self._request_pin(parameters)
        key = (pin, json.dumps(parameters, sort_keys=True))
        with self._condition:
            if self._closing:
                raise RuntimeError("The saved-view reader is shutting down.")
            token = self._keys.get(key)
            task = self._tasks.get(token)
            if task is None:
                task = self._last_page_task(pin, parameters)
            if task is not None and task["state"] == "succeeded" and task.get("result") is None:
                self._remove_key(task)
                task = None
            if task is not None and self._result_expired(task):
                self._expire_result(task, "This saved view expired. Try loading it again.")
                task = None
            fallback = None
            if task is None or task.get("result") is None:
                running, ready = self._append_tasks(key, after_view)
                if task is None:
                    task = running
                if _consume:
                    fallback = ready
            if task is None:
                for previous, value in list(self._tasks.items()):
                    if len(self._tasks) < MAX_TASKS:
                        break
                    if value["state"] != "running" and value is not fallback:
                        self._discard(value)
                        self._tasks.pop(previous)
                        self._remove_key(value)
                if len(self._tasks) >= MAX_TASKS:
                    if fallback is None:
                        raise RuntimeError("Several saved views are being checked. Try again shortly.")
                    task = fallback
                else:
                    task = self._enqueue(parameters, key)
        if wait and fallback is None:
            task["done"].wait(READY_GRACE_SECONDS)
        if not _consume:
            with self._condition:
                return None, self._public(task)
        with self._condition:
            if task.get("result") is None and fallback is not None and fallback.get("result") is not None:
                task = fallback
            candidate = task.get("result")
            previous_video_pin = task.get("video_pin")
            search_counts = task.get("search_counts")
        projected, video_pin = self._refresh_video_hints(candidate, previous_video_pin)
        projected_size = None
        if projected is not candidate:
            try:
                projected_size = _result_size(projected)
            except ValueError:
                from .wechat_history_browser import refresh_video_sender_hints

                projected = refresh_video_sender_hints(self.root, candidate, available=False)
                video_pin = None
        current_proofs = self._view_proofs(parameters, search_counts) if candidate is not None else None
        current_pin = self._request_pin(parameters) if candidate is not None else None
        pin_matches = candidate is not None and self._pin_matches(task["pin"], current_pin, parameters)
        may_follow = candidate is not None and not pin_matches and self._may_follow_source(parameters)
        drift = competing_video_update = False
        with self._condition:
            result = task.get("result")
            if candidate is None:
                result = None
            elif result is None:
                # A newer job can evict this result while the document rechecks it.
                drift = True
            if result is not None:
                append_expired = (
                    current_pin != task["pin"] and time.monotonic() - task["finished"] > RESULT_SECONDS
                )
                if append_expired or not pin_matches or current_proofs != task["proofs"]:
                    self._discard(task)
                    task.update(state="failed", message="Saved records changed. Try loading this view again.")
                    if may_follow:
                        task["reason"] = "source_generation_changed"
                    self._remove_key(task)
                    result = None
                    drift = True
                else:
                    if result is candidate and task.get("video_pin") == previous_video_pin:
                        if projected is candidate:
                            task["video_pin"] = video_pin
                        elif projected_size is not None:
                            difference = projected_size - task["size"]
                            if self._result_bytes + difference <= MAX_RESULT_BYTES:
                                self._result_bytes += difference
                                task.update(result=projected, size=projected_size, video_pin=video_pin)
                        result = projected
                    elif task["video_pin"] != video_pin:
                        competing_video_update = True
                    ready_public = self._public(task)
                    if parameters.get("session") or (
                        parameters.get("account") and str(parameters.get("query") or "").strip()
                    ):
                        # Every open rechecks the source and count proofs. Keep costly
                        # verified searches and details within the same LRU and byte limits.
                        task["retained"] = True
                        self._tasks.move_to_end(task["task_id"])
                    else:
                        self._expire_result(task, "This saved view has already been opened. Try loading it again.")
            public = self._public(task)
            if result is not None:
                public = ready_public
        if drift and _restart:
            return self.acquire(parameters, wait=False, after_view=after_view, _restart=False, _consume=_consume)
        if competing_video_update:
            from .wechat_history_browser import refresh_video_sender_hints

            result = refresh_video_sender_hints(self.root, result, available=False)
        return result, public

    def _enqueue(self, parameters, key):
        token = secrets.token_urlsafe(24)
        task = {
            "task_id": token, "generation": 1, "state": "running",
            "message": "Checking saved records before displaying this view.",
            "parameters": parameters, "pin": key[0], "key": key,
            "done": Event(), "result": None, "size": 0,
        }
        self._tasks[token] = task
        self._keys[key] = token
        lane = "conversation" if parameters.get("session") else "list"
        queue = self._queues[lane]
        queue.append(token)
        thread = self._threads.get(lane)
        if thread is None or not thread.is_alive():
            thread = Thread(
                target=self._run, args=(queue,), daemon=True,
                name=f"wechat-browser-read-{lane}",
            )
            self._threads[lane] = thread
            thread.start()
        self._condition.notify_all()
        return task

    def status(self, token):
        with self._condition:
            task = self._tasks.get(token)
            if task is not None and self._result_expired(task):
                self._expire_result(task, "This saved view expired. Try loading it again.")
            return self._public(task) if task is not None else None

    def retry(self, token):
        with self._condition:
            task = self._tasks.get(token)
            if task is None:
                raise LookupError("This saved-view task has expired.")
            if task["state"] == "running":
                return self._public(task)
            parameters = dict(task["parameters"])
            self._discard(task)
            self._remove_key(task)
        _page, public = self.acquire(parameters, wait=False, _consume=False)
        return public

    def _discard(self, task):
        self._result_bytes -= task.get("size", 0)
        task["result"], task["size"] = None, 0
        task.pop("search_counts", None)

    def _run(self, queue):
        while True:
            with self._condition:
                while not queue and not self._closing:
                    self._condition.wait()
                if self._closing:
                    return
                task = self._tasks[queue.popleft()]
            try:
                parameters = task["parameters"]
                pin = task["pin"]
                current_pin = self._request_pin(parameters)
                if not self._pin_matches(pin, current_pin, parameters):
                    raise WechatReadSourceChanged
                loader = self._load if self.loader is None else self.loader
                account_search = bool(
                    parameters.get("account") and str(parameters.get("query") or "").strip()
                    and not parameters.get("session")
                )
                strict_timeline = (
                    (parameters.get("session") or account_search)
                    and loader == self._load and self.validator == self._validate
                )
                page = None
                if strict_timeline:
                    self._validate_contacts(self.root / "messaging" / "wechat" / "contacts.sqlite3")
                else:
                    page = self._validate_list(parameters, loader)
                with self._condition:
                    if self._closing:
                        raise RuntimeError("The saved-view reader is shutting down.")
                # A conversation read may publish counts while a list page is built.
                scoped_counts = account_search and strict_timeline and self._history_required
                list_proofs = self._proofs() if not parameters.get("session") and not scoped_counts else None
                video_pin = (
                    self._video_evidence_pin() if parameters.get("session")
                    and parameters.get("chat_kind") != "direct" else None
                )
                reuse = None
                # Reuse the loader's strict connection instead of building and discarding its timeline.
                if page is None:
                    if strict_timeline and account_search:
                        page = self._load(parameters, strict_timeline=True)
                    elif strict_timeline:
                        if pin == current_pin:
                            reuse = self._roster_page(task, video_pin)
                        page = reuse[0] if reuse else self._load_conversation(parameters, pin)
                    else:
                        page = loader(parameters)
                metadata = page.messaging or {}
                if metadata.get("resource_index_status") in {"stale", "invalid"}:
                    raise _UnverifiedResourceIndex
                if metadata.get("resource_index_status") not in {"ready", "absent"}:
                    raise ValueError("The saved timeline is not verified.")
                projection = metadata.get("event_projection", {})
                if projection.get("status") in {"invalid", "stale"}:
                    raise ValueError("The saved message projection is not verified.")
                page, video_pin = self._refresh_video_hints(page, video_pin)
                size = _result_size(page)
                counts = getattr(page, "_wechat_search_counts", None)
                proofs = self._view_proofs(parameters, counts)
                if scoped_counts:
                    if counts is None or counts["fingerprint"] != proofs:
                        raise WechatReadSourceChanged
                elif list_proofs is not None and list_proofs != proofs:
                    raise ValueError("Conversation counts changed while building the saved list.")
                final_pin = self._request_pin(parameters)
                if reuse and (
                    pin != final_pin or proofs != reuse[1]
                    or video_pin != reuse[2] or video_pin != self._video_evidence_pin()
                ):
                    raise WechatReadSourceChanged
                if not self._pin_matches(pin, final_pin, parameters):
                    raise WechatReadSourceChanged
                with self._condition:
                    if self._closing:
                        raise RuntimeError("The saved-view reader is shutting down.")
                    for previous in self._tasks.values():
                        if self._result_bytes + size <= MAX_RESULT_BYTES:
                            break
                        if previous is not task and previous.get("result") is not None:
                            self._expire_result(previous, "This saved view expired. Try loading it again.")
                    self._result_bytes += size
                    if counts is not None:
                        task["search_counts"] = counts
                        page = replace(page, _wechat_search_counts=None)
                    task.update(result=page, size=size, proofs=proofs, video_pin=video_pin, strict=strict_timeline,
                                finished=time.monotonic(),
                                state="succeeded", message="Saved records are ready.")
            except (LiveReadSourceChanged, WechatReadSourceChanged, WechatSearchCountChanged):
                may_follow = self._may_follow_source(task["parameters"])
                with self._condition:
                    task.update(state="failed", message="Saved records changed while this view was being checked.")
                    if may_follow:
                        task["reason"] = "source_generation_changed"
            except (_UnverifiedResourceIndex, WechatResourceTimelineProjectionError):
                with self._condition:
                    task.update(state="failed", message=_RESOURCE_INDEX_WARNING)
            except Exception as error:
                # Log the failing code location without recording the query or archive contents.
                trace = error.__traceback__
                while trace.tb_next is not None:
                    trace = trace.tb_next
                logging.getLogger(__name__).warning(
                    "Saved-view read failed at %s.%s:%d (%s).",
                    trace.tb_frame.f_globals.get("__name__"), trace.tb_frame.f_code.co_name,
                    trace.tb_lineno, getattr(error, "sqlite_errorname", type(error).__name__),
                )
                with self._condition:
                    task.update(state="failed", message="Saved records could not be checked. Try loading this view again.")
            finally:
                task["done"].set()

    def shutdown(self, *, wait=True, timeout=0.5):
        with self._condition:
            self._closing = True
            for queue in self._queues.values():
                while queue:
                    task = self._tasks[queue.popleft()]
                    task.update(state="failed", message="The saved-view reader is shutting down.")
                    task["done"].set()
            self._condition.notify_all()
            threads = tuple(self._threads.values())
        if wait:
            deadline = time.monotonic() + min(0.5, max(0, timeout))
            for thread in threads:
                thread.join(max(0, deadline - time.monotonic()))
