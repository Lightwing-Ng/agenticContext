"""Keep bounded, private native row coordinates for a verified account refresh.

Code version: v1.1.0-codex.0
"""

from __future__ import annotations

from collections import Counter
import hashlib
import hmac
import sqlite3

from . import wechat_account_checkpoints as checkpoints
from . import wechat_browser_snapshot as cache
from . import wechat_macos_recovery_bank as bank
from .wechat_mac_refresh_projection import _table
from .wechat_mac_refresh_source import RefreshNotice
from .wechat_mac_refresh_status import ROW_EXCLUSION_REASONS
from .wechat_macos_recovery import _validate_source
from .wechat_refresh_receipts import WechatRefreshReceipts


_SCHEMA = "wechat-account-excluded-coordinates-v1"
MAX_ROWS = 65_536
MAX_GROUPS = 8_192
MAX_RETRY_SCOPES = 128


def _digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def _authenticated_source(event):
    """Verify the committed row proof independently of source-tail coverage."""
    if event.get("source_authenticated") is not True:
        return False
    source = event.get("source_proof")
    try:
        _validate_source(source)
    except (TypeError, ValueError):
        return False
    return all(source[field] == event.get(field) for field in (
        "source_id", "snapshot_id", "main_sha256", "wal_sha256",
        "database_relative_path", "table",
    ))


class AccountExclusionCoordinates:
    """Combine observations by immutable input, conversation, and native local ID."""

    def __init__(self, checkpoint, inventory, run_id):
        self.checkpoint = checkpoint
        self.owner = checkpoint.owner
        if not checkpoints._SHA.fullmatch(run_id):
            raise ValueError("Invalid private account receipt identifier.")
        self.run_id = run_id
        self.path = checkpoint.directory / ("account-excluded-" + bank._sha(self.owner) + ".snapshot")
        self.tables = {s.session_id: _table(s.peer_id) for s in inventory.scopes if s.account_id == self.owner}
        self.sources = {
            r.relative_path: "macos-refresh-" + _digest(self.owner + "\0" + r.relative_path)[:32]
            for r in inventory.references if r.account_id == self.owner
        }
        self.observed = Counter()
        self.groups = {}
        self.rows = 0
        self.unlocated = 0

    def record(self, event):
        reason = event["reason"]
        if reason not in ROW_EXCLUSION_REASONS:
            return
        self.observed[reason] += 1
        path = event.get("database_relative_path")
        session = event.get("session_id")
        main = event.get("main_sha256")
        wal = event.get("wal_sha256")
        local = event.get("local_id")
        server = event.get("server_id")
        clock = event.get("unix_timestamp")
        typ = event.get("native_type")
        if (event.get("account_id") != self.owner
                or path not in self.sources or self.sources[path] != event.get("source_id")
                or session not in self.tables or self.tables[session] != event.get("table")
                or any(not isinstance(x, str) or not checkpoints._SHA.fullmatch(x) for x in (main, wal))
                or event.get("snapshot_id") != "committed-" + _digest(main + wal)
                or type(local) is not int or not 0 < local < 2**63
                or (server is not None and (
                    not isinstance(server, str) or not 1 <= len(server) <= 19
                    or not server.isascii() or not server.isdecimal()
                    or not 0 < int(server) < 2**63 or server.startswith("0")))
                or any(value is not None and (type(value) is not int or not -2**63 <= value < 2**63)
                       for value in (clock, typ))
                or not _authenticated_source(event)):
            self.unlocated += 1
            return
        # A missing or unsupported server ID is represented by null. A local ID
        # has meaning only inside the exact native database and table above.
        proof = [path, event["source_id"], event["snapshot_id"], main, wal, session, self.tables[session]]
        group_key = bank._sha(proof)
        group = self.groups.get(group_key)
        if group is None:
            if len(self.groups) >= MAX_GROUPS or self.rows >= MAX_ROWS:
                self.unlocated += 1
                return
            group = self.groups[group_key] = {"proof": proof, "rows": {}}
        key = str(local)
        if key not in group["rows"]:
            if self.rows >= MAX_ROWS:
                self.unlocated += 1
                return
            self.rows += 1
        group["rows"][key] = [reason, server, clock, typ]

    def _read(self):
        try:
            data, identity = cache._read_private(self.path, cache.MAX_SNAPSHOT_BYTES)
        except FileNotFoundError:
            return {"schema": _SCHEMA, "owner": self.owner, "generation": 0, "groups": {}}, None
        saved = cache._decode_snapshot(data, self.checkpoint.key)
        if not isinstance(saved, dict) or saved.get("schema") != _SCHEMA or saved.get("owner") != self.owner:
            raise ValueError("Unverified account exclusion coordinates.")
        return saved, identity

    def commit(self, published_identity, coverage, check_cancel):
        """Persist a diagnostic only after the caller's canonical readback."""
        check_cancel()
        if coverage.get("phase") != "complete":
            return False
        checkpoint = self.checkpoint
        actual = checkpoint.bank if published_identity is None else published_identity
        try:
            with bank._publication_scope(checkpoint.history):
                saved, prior = self._read()
                sequence = saved["generation"] + 1
                groups = saved["groups"]
                retained = sum(len(group["rows"]) for group in groups.values())
                dropped = self.unlocated
                # Preserve previously witnessed coordinates when another source
                # becomes unavailable. Only the generation below is current.
                for key, current in self.groups.items():
                    previous = groups.get(key)
                    if previous is None:
                        if len(groups) >= MAX_GROUPS or retained >= MAX_ROWS:
                            dropped += len(current["rows"])
                            continue
                        previous = groups[key] = {"proof": current["proof"], "rows": {}}
                    for local, event in current["rows"].items():
                        if local not in previous["rows"]:
                            if retained >= MAX_ROWS:
                                dropped += 1
                                continue
                            retained += 1
                        previous["rows"][local] = [sequence, *event]
                saved.update(
                    generation=sequence, run_id=self.run_id, archive_pin=checkpoint._pin(actual),
                    checked=coverage["checked"], excluded=coverage["excluded"],
                    observed_by_reason=dict(self.observed), unlocated=dropped,
                    complete_coordinates=(not dropped and dict(self.observed) == {
                        k: v for k, v in coverage["reason_codes"].items() if k in ROW_EXCLUSION_REASONS
                    } and sum(self.observed.values()) == coverage["excluded"]),
                )
                payload = cache._json(saved)
                signature = hmac.new(checkpoint.key, payload, hashlib.sha256).hexdigest().encode("ascii")
                encoded = cache._MAGIC + signature + b"\n" + payload
                if len(encoded) > cache.MAX_SNAPSHOT_BYTES:
                    return False

                def unchanged():
                    check_cancel()
                    try:
                        identity = cache._cache_file_state(self.path)
                    except FileNotFoundError:
                        identity = None
                    return (identity == prior
                            and checkpoints._inputs(checkpoint.history) == (checkpoint.dependencies, actual)
                            and cache._read_signing_key(checkpoint.directory / "signing.key")[1] == checkpoint.key_identity)

                return cache._write_private_cache(self.path, encoded, unchanged, prefix=".account-excluded-")
        except RefreshNotice:
            raise
        except (OSError, ValueError, KeyError, TypeError, sqlite3.Error):
            return False

    def retry_scope_sources(self, token, *, reason, session_id):
        """Select explicit, bounded scopes for normal authenticated comparison."""
        if reason not in ROW_EXCLUSION_REASONS or session_id not in self.tables:
            raise ValueError("Select a registered conversation and exclusion reason.")
        saved, _ = self._read()
        receipts = WechatRefreshReceipts(self.checkpoint.history.parent / "browser_cache" / "refresh_receipts")
        state = receipts.read(token)
        if (not state or state["state"] != "succeeded" or state["phase"] != "complete"
                or saved.get("run_id") != WechatRefreshReceipts._key(token)
                or saved.get("checked") != state["checked"] or saved.get("excluded") != state["excluded"]):
            raise ValueError("This run has no matching successful account receipt.")
        selected = set()
        for group in saved["groups"].values():
            path, source_id, _, _, _, session, table = group["proof"]
            if (session != session_id or self.tables[session] != table
                    or self.sources.get(path) != source_id):
                continue
            if any(row[0] == saved["generation"] and row[1] == reason for row in group["rows"].values()):
                selected.add((self.owner, path, session))
                if len(selected) > MAX_RETRY_SCOPES:
                    raise ValueError("The selected retry exceeds the source limit.")
        if not selected and not saved.get("complete_coordinates"):
            raise ValueError("Current exclusions have incomplete coordinates for targeted replay.")
        return frozenset(selected)
