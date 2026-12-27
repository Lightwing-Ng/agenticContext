"""Persist authenticated conversation summaries after full timeline validation.

Code version: v1.2.13-codex.0
"""

from __future__ import annotations

from collections import OrderedDict
from concurrent.futures import Future
from contextlib import closing, contextmanager
import hashlib
import hmac
import json
import math
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat
import tempfile
from threading import RLock
from time import monotonic

from .owner_only_files import (
    ensure_owner_only,
    ensure_owner_only_directory,
    owner_only_directory_problem,
    owner_only_problem,
)
from .wechat_account_code_identity import MAX_CODE_BYTES, code_bytes_fingerprint, wechat_code_paths
from .windows_file_metadata import file_change_time


VERSION = "v1.0.0-codex.0"
MAX_ROWS = 100_000
MAX_SNAPSHOT_BYTES = 32 * 1024**2
MAX_MEMORY_SNAPSHOTS = 2
_BUILD_PIN_CHECK_SECONDS = 5.0
_BUILD_PIN_CHECK_OPCODES = 100_000
_TABLE = "browser_snapshot_conversations"
_COLUMNS = (
    "id", "partition_id", "account_key", "peer_id", "title", "kind",
    "message_count", "first_sort", "last_sort", "first_time", "last_time",
    "latest_text",
)
_SQL_TABLE = re.compile(r"(?:(?:main|temp)\.)?[A-Za-z_][A-Za-z0-9_]*")
_MAGIC = b"wechat-browser-snapshot-v1\n"
_LOCK = RLock()
_SNAPSHOTS = OrderedDict()
_PENDING = {}
_CODE_DIGEST = None


class _CacheUnavailable(ValueError):
    """An optional cache cannot be used under its private-file contract."""


def _json(value):
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")


def _state(value, *, change_field="ctime_ns"):
    return tuple(
        getattr(value, "st_" + name, 0)
        for name in ("dev", "ino", "mode", "nlink", "uid", "size",
                     "mtime_ns", change_field, "flags")
    )


def _owned(value):
    return os.name == "nt" or value.st_uid == os.getuid()


def _private_file(path, value):
    return (
        stat.S_ISREG(value.st_mode)
        and value.st_nlink == 1
        and _owned(value)
        and (
            not owner_only_problem(path)
            if os.name == "nt"
            else stat.S_IMODE(value.st_mode) == 0o600
        )
        and not getattr(value, "st_flags", 0) & 0x40000000
    )


def _cache_file_state(path, *, descriptor=None):
    value = path.lstat() if descriptor is None else os.fstat(descriptor)
    if not _private_file(path, value):
        raise _CacheUnavailable("The browser cache file must be owner-private.")
    if os.name != "nt":
        return _state(value)
    # Windows path stat and descriptor stat expose different ctime values.
    if not hasattr(value, "st_birthtime_ns"):
        raise _CacheUnavailable("Windows browser caches require creation metadata.")
    return (
        *_state(value, change_field="birthtime_ns"),
        file_change_time(path, descriptor=descriptor),
    )


def _read_private(path, limit):
    flags = (
        os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    identity = _cache_file_state(path)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        before = os.fstat(stream.fileno())
        if (
            _cache_file_state(path, descriptor=stream.fileno()) != identity
            or _cache_file_state(path) != identity
            or before.st_size > limit
        ):
            raise _CacheUnavailable("The browser cache file is not private and bounded.")
        data = stream.read(limit + 1)
        if (
            len(data) != before.st_size
            or _cache_file_state(path, descriptor=stream.fileno()) != identity
            or _cache_file_state(path) != identity
        ):
            raise _CacheUnavailable("The browser cache changed during reading.")
    return data, identity


def _directory_identity(directory):
    value = directory.lstat()
    if (
        not stat.S_ISDIR(value.st_mode)
        or not _owned(value)
        or (
            owner_only_directory_problem(directory)
            if os.name == "nt"
            else stat.S_IMODE(value.st_mode) != 0o700
        )
    ):
        raise _CacheUnavailable("The browser cache directory must be owner-private.")
    return _state(value)


def _read_signing_key(path):
    key, identity = _read_private(path, 32)
    if len(key) != 32:
        raise _CacheUnavailable("The browser cache signing key has an invalid length.")
    return key, identity


def _storage(repository):
    return _cache_storage(repository.path.parent / "browser_cache")


def _cache_storage(directory):
    try:
        directory.mkdir(mode=0o700)
    except FileExistsError:
        pass
    else:
        if os.name == "nt":
            ensure_owner_only_directory(directory)
    _directory_identity(directory)
    path = directory / "signing.key"
    flags = (
        os.O_WRONLY | os.O_CREAT | os.O_EXCL
        | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    )
    try:
        descriptor = os.open(path, flags, 0o600)
    except FileExistsError:
        pass
    else:
        with os.fdopen(descriptor, "wb") as stream:
            if os.name == "nt":
                ensure_owner_only(path)
            stream.write(secrets.token_bytes(32))
            stream.flush()
            os.fsync(stream.fileno())
    key, identity = _read_signing_key(path)
    return directory, key, identity


def _code_files():
    writer_only = {
        "wechat_global_refresh.py", "wechat_macos_bank_merge.py",
        "wechat_macos_baseline_copy.py",
    }
    return [path for path in wechat_code_paths(Path(__file__).parent) if path.name not in writer_only]


def _code_state(path):
    identity = _state(path.lstat())
    if os.name == "nt":
        return (*identity, file_change_time(path))
    return identity


def _code_fingerprint():
    global _CODE_DIGEST
    paths = _code_files()
    identities = tuple((path.name, _code_state(path)) for path in paths)
    with _LOCK:
        if _CODE_DIGEST is not None and _CODE_DIGEST[0] == identities:
            return _CODE_DIGEST[1]
    try:
        value = code_bytes_fingerprint(paths, MAX_CODE_BYTES)
    except ValueError as error:
        raise _CacheUnavailable(str(error)) from error
    if tuple((path.name, _code_state(path)) for path in _code_files()) != identities:
        raise _CacheUnavailable("WeChat reader code changed during fingerprinting.")
    with _LOCK:
        _CODE_DIGEST = identities, value
    return value


def _pin(repository, history_identity):
    from .wechat_conversation_events import _inputs

    inputs = _inputs(repository, history_identity)
    if os.name == "nt":
        # Windows pathname ctime can be creation time. Pin native mutation
        # metadata as Unix nanoseconds so restored mtimes cannot mask edits.
        native = {
            name: {**identity, "ctime_ns": (file_change_time(Path(name)) - 116_444_736_000_000_000) * 100}
            for name, identity in inputs.items()
            if isinstance(identity, dict) and "ctime_ns" in identity
        }
        if _inputs(repository, history_identity) != inputs:
            raise _CacheUnavailable("Saved sources changed during snapshot identity collection.")
        inputs.update(native)
    return {
        "version": VERSION,
        "inputs": inputs,
        "code": _code_fingerprint(),
    }


def _valid_row(row):
    return (
        isinstance(row, list)
        and len(row) == len(_COLUMNS)
        and all(isinstance(row[index], str) for index in (0, 1, 2, 4, 5, 9, 10, 11))
        and (row[3] is None or isinstance(row[3], str))
        and type(row[6]) is int and 0 <= row[6] <= 2**63 - 1
        and all(
            type(row[index]) in (int, float) and math.isfinite(row[index])
            for index in (7, 8)
        )
    )


def _valid_group_names(names):
    return isinstance(names, dict) and len(names) <= MAX_ROWS and all(
        isinstance(value, list) and len(value) == 2 and all(isinstance(item, str) for item in value)
        for value in names.values()
    )


def _valid_payload(value, pin):
    if (
        not isinstance(value, dict)
        or set(value) - {"group_names"} != {"pin", "rows", "resource_status", "resource_index_accounts"}
        or not _valid_group_names(value.get("group_names", {}))
        or value["pin"] != pin
        or value["resource_status"] not in {"ready", "absent"}
        or not isinstance(value["rows"], list)
        or len(value["rows"]) > MAX_ROWS
    ):
        return False
    accounts = value["resource_index_accounts"]
    if accounts is not None and (
        not isinstance(accounts, list)
        or any(not isinstance(account, str) for account in accounts)
    ):
        return False
    seen = set()
    for row in value["rows"]:
        if not _valid_row(row) or row[0] in seen:
            return False
        seen.add(row[0])
    return True


def _unique(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise _CacheUnavailable("The browser snapshot has duplicate object fields.")
        value[key] = item
    return value


def _decode_snapshot(encoded, key):
    if not encoded.startswith(_MAGIC):
        return None
    signature, separator, payload = encoded[len(_MAGIC):].partition(b"\n")
    expected = hmac.new(key, payload, hashlib.sha256).hexdigest().encode("ascii")
    if not separator or not hmac.compare_digest(signature, expected):
        return None
    return json.loads(payload, object_pairs_hook=_unique)


def _read_snapshot(directory, key, pin):
    try:
        encoded, _identity = _read_private(directory / "conversations.snapshot", MAX_SNAPSHOT_BYTES)
    except FileNotFoundError:
        return None
    try:
        value = _decode_snapshot(encoded, key)
        return value if _valid_payload(value, pin) else None
    except (ValueError, TypeError, KeyError, RecursionError):
        return None


def _write_snapshot(directory, key, payload, unchanged):
    encoded = _json(payload)
    signature = hmac.new(key, encoded, hashlib.sha256).hexdigest().encode("ascii")
    encoded = _MAGIC + signature + b"\n" + encoded
    if len(encoded) > MAX_SNAPSHOT_BYTES:
        return False
    return _write_private_cache(
        directory / "conversations.snapshot", encoded, unchanged, prefix=".conversation-"
    )


def _write_private_cache(target, encoded, unchanged, *, prefix):
    try:
        _cache_file_state(target)
    except FileNotFoundError:
        pass
    descriptor, name = tempfile.mkstemp(prefix=prefix, suffix=".tmp", dir=target.parent)
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            if os.name == "nt":
                ensure_owner_only(temporary)
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        if not unchanged():
            return False
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)
    return True


@contextmanager
def _watch_build_inputs(connection, repository, identity, pin):
    """Stop a long overview query once its pinned sources or reader change."""
    next_check = monotonic() + _BUILD_PIN_CHECK_SECONDS
    stale = False

    def interrupted():
        nonlocal next_check, stale
        now = monotonic()
        if not stale and now >= next_check:
            next_check = now + _BUILD_PIN_CHECK_SECONDS
            try:
                stale = _pin(repository, identity) != pin
            except (OSError, ValueError, TypeError):
                stale = True
        return int(stale)

    connection.set_progress_handler(interrupted, _BUILD_PIN_CHECK_OPCODES)
    try:
        yield
    finally:
        connection.set_progress_handler(None, 0)
        if stale:
            # Invalidate only this private build. Other readers keep their last
            # signed navigation snapshot until the worker publishes its successor.
            raise _CacheUnavailable("The WeChat overview inputs changed during preparation.")


def _build(repository, history_identity, pin):
    from .wechat_archive import WechatTimelineProjectionError
    from .wechat_group_names import saved_group_names

    with closing(sqlite3.connect(
        repository.path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True
    )) as connection, _watch_build_inputs(connection, repository, history_identity, pin):
        connection.row_factory = sqlite3.Row
        try:
            table, messages, status = repository._timeline_tables(
                connection, history_identity, strict=True, include_resource_details=False,
            )
        except WechatTimelineProjectionError:
            return None
        if status not in {"ready", "absent"} or not _SQL_TABLE.fullmatch(table):
            return None
        columns = ",".join('"' + column + '"' for column in _COLUMNS)
        rows, groups, byte_count = [], [], 0
        for row in connection.execute(
            "SELECT " + columns + " FROM " + table + " LIMIT ?", (MAX_ROWS + 1,)
        ):
            if row["kind"] == "group":
                groups.append(row)
            row = list(row)
            if not _valid_row(row):
                return None
            byte_count += len(_json(row))
            if len(rows) >= MAX_ROWS or byte_count > MAX_SNAPSHOT_BYTES:
                return None
            rows.append(row)
        names = saved_group_names(connection, messages, groups)
        accounts = repository._resource_index_accounts(connection) if status == "ready" else None
    payload = {
        "pin": pin,
        "rows": rows,
        "group_names": names,
        "resource_status": status,
        "resource_index_accounts": list(accounts) if accounts is not None else None,
    }
    if not _valid_payload(payload, pin) or len(_json(payload)) + len(_MAGIC) + 65 > MAX_SNAPSHOT_BYTES:
        return None
    return payload


def _unchanged(repository, history_identity, pin, directory, key_identity):
    try:
        return (
            _pin(repository, history_identity) == pin
            and _cache_file_state(directory / "signing.key") == key_identity
        )
    except (OSError, ValueError, TypeError):
        return False


def _named_rows(history, rows, names, *, account=""):
    """Project names on a copy so a Live change never mutates a signed snapshot."""
    from .wechat_group_names import resolved_group_titles

    groups = {
        row[0]: (row[2], row[3]) for row in rows
        if row[5] == "group" and (not account or row[2] == account)
    }
    titles = resolved_group_titles(history, groups, names)
    if not titles:
        return rows
    return [row[:4] + [titles[row[0]]] + row[5:] if row[0] in titles else row for row in rows]


def _install(connection, payload):
    connection.execute("DROP TABLE IF EXISTS temp." + _TABLE)
    connection.execute(
        "CREATE TEMP TABLE " + _TABLE + " AS SELECT * FROM main.conversations WHERE 0"
    )
    columns = ",".join('"' + column + '"' for column in _COLUMNS)
    connection.executemany(
        "INSERT INTO temp." + _TABLE + "(" + columns + ") VALUES("
        + ",".join("?" for _ in _COLUMNS) + ")",
        payload["rows"],
    )
    connection.execute("CREATE UNIQUE INDEX temp.browser_snapshot_id ON " + _TABLE + "(id)")
    accounts = payload["resource_index_accounts"]
    return _TABLE, payload["resource_status"], tuple(accounts) if accounts is not None else None


def _cache_key(repository, pin, key):
    return str(repository.path.resolve()), _json(pin), hashlib.sha256(key).digest()


def publication_snapshot(repository, pin, directory, key, unchanged):
    """Repair a missed overview write before publishing account summaries."""
    overview = _read_snapshot(directory, key, pin)
    if overview is not None:
        return overview
    # A successful strict read can outlive a failed cache write. Only restore
    # that exact verified generation and require an authenticated disk read.
    cache_key = _cache_key(repository, pin, key)
    with _LOCK:
        payload = _SNAPSHOTS.get(cache_key)
    if payload is None or not _write_snapshot(directory, key, payload, unchanged):
        return None
    return _read_snapshot(directory, key, pin)


def load_conversation_snapshot(repository, connection, history_identity, *, live_account=None):
    """Reuse authenticated summaries; an unavailable optional cache is a miss."""
    try:
        pin = _pin(repository, history_identity)
        directory, key, key_identity = _storage(repository)
        cache_key = _cache_key(repository, pin, key)
    except (OSError, ValueError, TypeError):
        return None
    with _LOCK:
        payload = _SNAPSHOTS.get(cache_key)
        if payload is not None:
            _SNAPSHOTS.move_to_end(cache_key)
        pending = _PENDING.get(cache_key)
        owner = payload is None and pending is None
        if owner:
            pending = Future()
            _PENDING[cache_key] = pending
    if payload is None and not owner:
        payload = pending.result()
    if owner:
        try:
            try:
                payload = _read_snapshot(directory, key, pin)
            except (OSError, _CacheUnavailable):
                payload = None
            if payload is None:
                payload = _build(repository, history_identity, pin)
                if payload is not None and _unchanged(
                    repository, history_identity, pin, directory, key_identity
                ):
                    try:
                        _write_snapshot(
                            directory, key, payload,
                            lambda: _unchanged(
                                repository, history_identity, pin, directory,
                                key_identity,
                            ),
                        )
                    except (OSError, _CacheUnavailable):
                        pass
            if payload is not None and not _unchanged(
                repository, history_identity, pin, directory, key_identity
            ):
                payload = None
            if payload is not None:
                with _LOCK:
                    _SNAPSHOTS[cache_key] = payload
                    _SNAPSHOTS.move_to_end(cache_key)
                    while len(_SNAPSHOTS) > MAX_MEMORY_SNAPSHOTS:
                        _SNAPSHOTS.popitem(last=False)
            pending.set_result(payload)
        except (OSError, _CacheUnavailable):
            pending.set_result(None)
            payload = None
        except BaseException as error:
            pending.set_exception(error)
            raise
        finally:
            with _LOCK:
                _PENDING.pop(cache_key, None)
    try:
        if payload is None or not _unchanged(
            repository, history_identity, pin, directory, key_identity
        ):
            return None
    except (OSError, ValueError, TypeError):
        return None
    rows = _named_rows(
        repository.path if live_account is not None else None,
        payload["rows"], payload.get("group_names", {}), account=live_account,
    )
    result = _install(connection, {**payload, "rows": rows})
    try:
        if not _unchanged(repository, history_identity, pin, directory, key_identity):
            connection.execute("DROP TABLE temp." + _TABLE)
            return None
    except (OSError, ValueError, TypeError):
        connection.execute("DROP TABLE temp." + _TABLE)
        return None
    return result


def _resident_identity(value, *, inode_key):
    return (
        isinstance(value, dict)
        and value.keys() == {"dev", inode_key, "size", "mtime_ns", "ctime_ns"}
        and all(type(field) is int for field in value.values())
        and value["size"] > 0
    )


def _resident_detail_identity(value):
    if isinstance(value, dict) and "sha256" in value:
        digest = value["sha256"]
        if not isinstance(digest, str) or re.fullmatch(r"[a-f0-9]{64}", digest) is None:
            return False
        value = {key: field for key, field in value.items() if key != "sha256"}
    return _resident_identity(value, inode_key="inode")


def _ipad_preview_successor(path, previous, current):
    """An existing signed navigation snapshot may span a private additive publication."""
    from .wechat_conversation_events import _identity

    if not _resident_identity(current, inode_key="inode") or (
        previous is not None and not _resident_identity(previous, inode_key="inode")
    ):
        return False

    def matches():
        identity = _identity(path)
        if os.name == "nt":
            identity["ctime_ns"] = (file_change_time(path) - 116_444_736_000_000_000) * 100
        return identity == current and _private_file(path, path.lstat())

    try:
        if not matches():
            return False
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as source:
            source.execute("PRAGMA trusted_schema=OFF")
            if source.execute(
                "SELECT type FROM sqlite_master WHERE name='archive_info' AND upper(sql) NOT LIKE '%VIRTUAL%'"
            ).fetchone() != ("table",):
                return False
            header = dict(source.execute(
                "SELECT key,value FROM archive_info WHERE key IN ('format','preview_parent','baseline_sha256',"
                "'history_partitions_sha256') AND length(value)<=1024"
            ))
        return (
            header.get("format") == "1" and "preview_parent" in header
            and json.loads(header["preview_parent"]) == previous
            and all(re.fullmatch(r"[0-9a-f]{64}", header.get(field, "")) for field in (
                "baseline_sha256", "history_partitions_sha256",
            ))
            and matches()
        )
    except (OSError, sqlite3.DatabaseError, TypeError, ValueError):
        return False


def _preview_pin_matches(previous, current, completion_path, bank_path):
    from .wechat_resource_detail_index import FILENAME as INDEX_FILENAME, MAX_BYTES as MAX_INDEX_BYTES
    from .wechat_resource_details import FILENAME, MAX_BYTES

    if (
        not isinstance(previous, dict)
        or previous.keys() != current.keys()
        or previous["version"] != current["version"]
        or not isinstance(previous["code"], str)
        or not previous["code"]
    ):
        return False
    old_inputs = previous["inputs"]
    new_inputs = current["inputs"]
    if old_inputs == new_inputs:
        return previous["code"] != current["code"]
    if not isinstance(old_inputs, dict):
        return False
    changed = {
        path for path in old_inputs.keys() | new_inputs.keys()
        if path not in old_inputs or path not in new_inputs or old_inputs[path] != new_inputs[path]
    }
    details_path = str(Path(bank_path).with_name(FILENAME))
    detail_index_path = str(Path(bank_path).with_name(INDEX_FILENAME))
    from .wechat_ipad_supplement import FILENAME as ipad_filename

    ipad_path = str(Path(bank_path).with_name(ipad_filename))
    if ipad_path in changed:
        if changed - {ipad_path, bank_path} or not _ipad_preview_successor(
            Path(ipad_path), old_inputs.get(ipad_path), new_inputs.get(ipad_path),
        ):
            return False
        # The authenticated, body-free navigation can also span a replacement
        # of the existing Mac overlay. Neither new layer supplies preview rows.
        changed.remove(ipad_path)
    if changed - {completion_path, bank_path, details_path, detail_index_path}:
        return False
    # These overlays keep the conversation scope intact. The navigation
    # preview labels counts as historical and hides message bodies.
    completion_safe = (
        completion_path not in changed
        or _resident_identity(new_inputs.get(completion_path), inode_key="ino") and (
            completion_path not in old_inputs
            or _resident_identity(old_inputs[completion_path], inode_key="ino")
        )
    )
    bank_safe = (
        bank_path not in changed
        or _resident_identity(old_inputs.get(bank_path), inode_key="inode")
        and _resident_identity(new_inputs.get(bank_path), inode_key="inode")
        and (old_inputs.get(ipad_path) == new_inputs.get(ipad_path)
             or _private_file(Path(bank_path), Path(bank_path).lstat()))
    )
    old_details = old_inputs.get(details_path)
    new_details = new_inputs.get(details_path)
    details_safe = (
        details_path not in changed
        or _resident_detail_identity(new_details)
        and new_details["size"] <= MAX_BYTES
        and (
            old_details is None
            or _resident_detail_identity(old_details)
            and old_details["size"] <= MAX_BYTES
        )
    )
    old_index = old_inputs.get(detail_index_path)
    new_index = new_inputs.get(detail_index_path)
    detail_index_safe = (
        detail_index_path not in changed
        or _resident_identity(new_index, inode_key="inode")
        and new_index["size"] <= MAX_INDEX_BYTES
        and (
            old_index is None
            or _resident_identity(old_index, inode_key="inode") and old_index["size"] <= MAX_INDEX_BYTES
        )
    )
    return completion_safe and bank_safe and details_safe and detail_index_safe


def load_previous_conversation_snapshot(repository, connection, history_identity):
    """Install an authenticated navigation preview while an eligible input is checked."""
    from .wechat_archive_relocation import rebase_navigation_inputs
    from .wechat_secondary_completions import FILENAME

    directory = repository.path.parent / "browser_cache"
    key_path = directory / "signing.key"
    snapshot_path = directory / "conversations.snapshot"
    completion_path = str(repository.path.with_name(FILENAME).absolute())
    try:
        bank_path = str(repository.path.parent.resolve() / "macos_recovery.sqlite3")
        pin = _pin(repository, history_identity)
        directory_identity = _directory_identity(directory)
        key, key_identity = _read_signing_key(key_path)
        encoded, snapshot_identity = _read_private(snapshot_path, MAX_SNAPSHOT_BYTES)
        payload = _decode_snapshot(encoded, key)
        previous = payload.get("pin") if isinstance(payload, dict) else None
        if not isinstance(previous, dict) or not _valid_payload(payload, previous):
            return None
        comparison = previous
        rebased = None
        if not _preview_pin_matches(previous, pin, completion_path, bank_path):
            rebased = rebase_navigation_inputs(
                repository.path, previous["inputs"], pin["inputs"], encoded, key,
            )
            comparison = {**previous, "inputs": rebased}
        if not _preview_pin_matches(comparison, pin, completion_path, bank_path):
            return None
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        return None

    def unchanged():
        try:
            return (
                _pin(repository, history_identity) == pin
                and _directory_identity(directory) == directory_identity
                and _cache_file_state(key_path) == key_identity
                and _cache_file_state(snapshot_path) == snapshot_identity
                and (rebased is None or rebase_navigation_inputs(
                    repository.path, previous["inputs"], pin["inputs"], encoded, key,
                ) == rebased)
            )
        except (OSError, ValueError, TypeError):
            return False

    if not unchanged():
        return None
    rows = _named_rows(None, payload["rows"], payload.get("group_names", {}))
    result = _install(connection, {**payload, "rows": rows})
    if not unchanged():
        connection.execute("DROP TABLE temp." + _TABLE)
        return None
    return result
