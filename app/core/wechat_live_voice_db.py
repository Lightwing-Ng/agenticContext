"""Read uniquely bound voice originals from configured Mac media snapshots.

Code version: v1.0.0-codex.0
"""

from __future__ import annotations

from contextlib import closing
import hashlib
from pathlib import Path
import sqlite3

from .wechat_live_voice import _MAX_VOICE, voice_suffix
from .wechat_mac_refresh_projection import is_native_server_id
from .wechat_mac_refresh_source import (
    _MEDIA_DATABASE, KeyRegistry, matches_native_account_directory, read_database_with_retry, verify_media_snapshot,
)
from .wechat_resource_index import _checksum


_MAX_REQUESTS = 256
_MAX_BATCH_BYTES = 32 * 1024**2


def _positive(value):
    return type(value) is int and 0 < value < 2**63


def _targets(owner, requests):
    targets = {}
    for event, ref in requests.items():
        if not isinstance(event, str) or not event or not isinstance(ref, dict):
            continue
        peer = ref.get("peer_id")
        server = ref.get("server_id")
        size = ref.get("byte_size")
        digest = ref.get("checksum_md5")
        if (
            ref.get("account_id", owner) != owner
            or ref.get("kind", "audio") != "audio" or ref.get("variant", "original") != "original"
            or ref.get("voice_lookup_blocked")
            or not isinstance(peer, str) or not 0 < len(peer) <= 256 or "\0" in peer
            or not is_native_server_id(server) or not _positive(ref.get("local_id"))
            or not _positive(ref.get("unix_timestamp"))
            or size is not None and (not _positive(size) or size > _MAX_VOICE)
            or digest not in (None, "") and not _checksum(digest)
        ):
            continue
        key = int(server)
        # Two Live events cannot independently claim one native message.
        targets[key] = (event, ref) if key not in targets else None
    return {key: value for key, value in targets.items() if value}


def _rows(connection, targets):
    connection.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, _MAX_VOICE + 4096)
    required = {"Name2Id", "VoiceInfo"}
    tables = connection.execute("PRAGMA main.table_list")
    if required.difference(row[1] for row in tables if row[2] == "table"):
        raise ValueError("Unsupported voice schema.")
    # Do not filter conflicting rows away. Even a malformed second row for
    # a server ID invalidates it. Limit the bytes crossing into Python.
    slots = ",".join("?" for _ in targets)
    return connection.execute(
        "SELECT v.svr_id,n.user_name,v.local_id,v.create_time,v.data_index,"
        "CASE WHEN typeof(v.voice_data)='blob' AND length(v.voice_data) BETWEEN 1 AND ? "
        "AND typeof(v.chat_name_id)='integer' AND v.chat_name_id>0 THEN v.voice_data END "
        "FROM main.VoiceInfo v LEFT JOIN main.Name2Id n ON n.rowid=v.chat_name_id "
        f"WHERE v.svr_id IN ({slots})",
        (_MAX_VOICE, *targets),
    )


def _matches(ref, peer, local_id, stamp, index, data):
    expected = ref.get("byte_size")
    digest = _checksum(ref.get("checksum_md5"))
    return (
        peer == ref["peer_id"] and _positive(local_id) and local_id == ref["local_id"]
        and _positive(stamp) and stamp == ref["unix_timestamp"]
        and (index is None or index == "0" or type(index) is int and index == 0)
        and isinstance(data, bytes) and (expected is None or len(data) == expected)
        and voice_suffix(data[:32], len(data))
        and (not digest or hashlib.md5(data, usedforsecurity=False).hexdigest() == digest)
    )


def load_voice_batch(owner, native, requests, stop) -> dict[str, bytes]:
    """Resolve verified Live rows only if every configured media shard authenticates."""
    def check_cancel():
        if stop is not None and stop.is_set():
            raise InterruptedError("Voice retention stopped.")

    if (
        not isinstance(native, Path) or not native.is_absolute()
        or not matches_native_account_directory(owner, native.name)
        or not isinstance(requests, dict) or not 0 < len(requests) <= _MAX_REQUESTS
        or not (targets := _targets(owner, requests))
    ):
        return {}
    try:
        check_cancel()
        registry = KeyRegistry()
        if native.parent != registry.native_root:
            return {}
        refs = registry.references(owner, account_directory=native.name, load_keys=True, media=True)
        paths = set()
        seen = set()
        result = {}
        remaining = _MAX_BATCH_BYTES
        for ref in refs:
            check_cancel()
            if (
                ref.account_id != owner or ref.account_directory != native.name
                or not _MEDIA_DATABASE.fullmatch(ref.relative_path)
                or ref.database_path != native / ref.relative_path or ref.database_path in paths
            ):
                return {}
            paths.add(ref.database_path)
            with closing(read_database_with_retry(ref, check_cancel=check_cancel)) as snapshot:
                verify_media_snapshot(snapshot, ref, "VoiceInfo")
                for server, peer, local_id, stamp, index, data in _rows(snapshot.connection, targets):
                    check_cancel()
                    if not _positive(server) or server not in targets:
                        return {}
                    event, request = targets[server]
                    if server in seen:
                        result.pop(event, None)
                        continue
                    seen.add(server)
                    if _matches(request, peer, local_id, stamp, index, data):
                        remaining -= len(data)
                        if remaining < 0:
                            return {}
                        result[event] = data
        check_cancel()
        return result
    except (OSError, ValueError, TypeError, sqlite3.Error):
        return {}
