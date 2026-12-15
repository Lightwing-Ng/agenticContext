"""Replay authenticated Mac projections only over the exact unchanged archive placeholder.

Code version: v1.1.0-codex.0
"""

from contextlib import closing
import hmac
import json
import re
import sqlite3

from .wechat_archive import _identifier, wechat_archive_path
from .wechat_browser_snapshot import _cache_file_state, _directory_identity, _read_signing_key
from .wechat_mac_resources import _md5_identifier
from .wechat_resource_details import row_sha256


FILENAME = "mac-group-senders-v1.sqlite3"
MAX_BYTES = 2 * 1024**2


def matches_ipad_event(identifier, owner, peer, proof):
    """Validate the native iPad timeline ID independently of the extraction ID."""
    scope = proof.get("ipad_supplement")
    locator = proof.get("locator")
    if not isinstance(scope, dict) or not isinstance(locator, dict):
        return False
    metadata = locator.get("recorded_native_metadata")
    server = proof.get("server_id")
    return (
        isinstance(server, str) and scope.get("account_id") == owner and scope.get("peer_id") == peer
        and identifier == _identifier("native-ipad-supplement-v1", owner, peer, server)
        and isinstance(metadata, dict) and metadata.get("Des") == 1
        and metadata.get("Type") == proof["message_type"] and str(metadata.get("MesSvrID")) == server
        and metadata.get("CreateTime") == proof["unix_timestamp"]
        and locator.get("table") == "Chat_" + _md5_identifier(peer)
        and type(locator.get("local_id")) is int and locator["local_id"] > 0
        and metadata.get("MesLocalID") == locator["local_id"]
        and all(re.fullmatch("[0-9a-f]{64}", str(digest)) for digest in (
            locator.get("database_sha256"), locator.get("native_message_sha256"), scope.get("manifest_sha256"),
        ))
    )


def seal(secret, original, projection):
    return hmac.digest(secret, b"wechat-group-sender-v1\0" + row_sha256(original).encode() + projection, "sha256")


def eligible(row):
    return (
        not row.get("sender_id") and row.get("sender_label") == "Unknown sender"
        and row.get("direction") == "received" and not row.get("is_recalled")
        and not row.get("recalled_notice_ids")
    )


def resolve_group_senders(root, messages):
    """Preserve source rows, supplemental fields and recall state on every cache miss."""
    if not any(map(eligible, messages)):
        return messages
    directory = wechat_archive_path(root).parent / "browser_cache"
    path = directory / FILENAME
    result = list(messages)
    try:
        _directory_identity(directory)
        state = _cache_file_state(path)
        secret, _ = _read_signing_key(directory / "signing.key")
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
            db.execute("PRAGMA trusted_schema=OFF")
            for i, row in enumerate(messages):
                if not eligible(row):
                    continue
                found = db.execute(
                    "SELECT projection,proof FROM senders WHERE id=? AND length(projection)<=?",
                    (row["id"], MAX_BYTES),
                ).fetchone()
                if not found:
                    continue
                payload, proof = found
                if (isinstance(payload, bytes) and isinstance(proof, bytes)
                        and hmac.compare_digest(seal(secret, row, payload), proof)):
                    result[i] = {**row, **json.loads(payload)}
        return result if _cache_file_state(path) == state else messages
    except (OSError, ValueError, sqlite3.Error):
        return messages
