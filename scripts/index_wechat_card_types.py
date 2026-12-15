"""Index native WeChat group card metadata from verified, resident Finder workstations.

Code version: v1.0.1-codex.0

Only the auxiliary index is replaced. No message bodies or participant names are read.
"""

import argparse
from collections import Counter, defaultdict
from contextlib import closing, ExitStack
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.owner_only_files import ensure_owner_only
from app.core.wechat_archive import wechat_archive_path
from app.core.wechat_browser_snapshot import _cache_storage
from app.core.wechat_mac_resources import _md5_identifier
from app.core.wechat_mac_refresh_projection import is_native_server_id
from app.core.wechat_resource_index import _identity, _readonly
from app.core.wechat_card_types import event_key, FILENAME, LABELS, signature


def _inputs(iphone, ipad):
    if iphone:
        report = json.loads((iphone / "evidence/all-chat-source-preservation-v1.0.0.json").read_bytes())
        if report["status"] != "all_selected_source_copies_sha256_verified_locally":
            raise ValueError("The iPhone preservation receipt is incomplete.")
        for account in report["owners"]:
            owner = account["source_account_id"]
            if account["owner_match_confirmed"] is not True or account["account_directory_md5"] != _md5_identifier(owner):
                raise ValueError("The iPhone account binding is invalid.")
            files = [
                (f["relative_path"], iphone / f["workstation_path"], f)
                for f in report["files"] if f["source_account_id"] == owner
            ]
            yield owner, "iPhone", iphone, files
    if ipad:
        receipt = json.loads((ipad / "observation-receipt.json").read_bytes())
        for account in json.loads((ipad / "sources.json").read_bytes()):
            owner = account["source_account_id"]
            if (
                receipt["state"] != "verified" or account["backup_snapshot_state"] != "finished"
                or account["account_hash_verified"] is not True or account["account_hash"] != _md5_identifier(owner)
                or account["snapshot_id"] != receipt["snapshot_id"]
                or account["backup_manifest_sha256"] != receipt["manifest_sha256"]
            ):
                raise ValueError("The iPad account or snapshot binding is invalid.")
            files = [
                (f.get("path") or f["database_relative_path"], ipad / "ipad-native" / f["file_id"], f)
                for f in account["input_databases"] + account["native_peer_evidence"]
            ]
            yield owner, "iPad", ipad, files


def _open(stack, owner, root, files, pins):
    prefix = f"Documents/{_md5_identifier(owner)}/DB/"
    sources = {}
    for relative, path, receipt in files:
        name = relative.removeprefix(prefix)
        if not re.fullmatch(r"MM\.sqlite|message_[0-9]+\.sqlite", name):
            continue
        if name in sources or not path.resolve().is_relative_to(root.resolve()):
            raise ValueError("Duplicate or out-of-scope database.")
        pins[path] = _identity(path)
        with path.open("rb") as stream:
            if pins[path]["size"] != receipt["bytes"] or hashlib.file_digest(stream, "sha256").hexdigest() != receipt["sha256"]:
                raise ValueError("A native database differs from its preservation receipt.")
        sources[name] = stack.enter_context(_readonly(path, root))
    if "MM.sqlite" not in sources or len(sources) < 2:
        raise ValueError("Missing native message or extension database.")
    return sources.pop("MM.sqlite"), list(sources.values())


def _events(mm, shards, peer):
    """A local ID is meaningful only in one room and one snapshot."""
    table = "Chat_" + _md5_identifier(peer)
    matches = [db for db in shards if db.execute(
        "SELECT 1 FROM sqlite_schema WHERE name=? AND type='table'", (table,)
    ).fetchone()]
    if len(matches) != 1:
        return
    extensions = {}
    for local, subtype in mm.execute(
        "SELECT msgLocalId,msgInnerType FROM MessageOfAppExtTable WHERE chatUsername=?", (peer,)
    ):
        extensions[local] = subtype if local not in extensions else None
    for local, server, epoch, direction in matches[0].execute(
        f'SELECT MesLocalID,MesSvrID,CreateTime,Des FROM "{table}" WHERE Type=49'
    ):
        if type(server) is int and is_native_server_id(str(server)):
            subtype = extensions.get(local)
            yield str(server), epoch if direction == 1 else None, subtype if type(subtype) is int else None


def _room(inputs, owner, peer, secret):
    agreed = {}
    for device, mm, shards in inputs:
        for server, epoch, subtype in _events(mm, shards, peer):
            if server not in agreed:
                agreed[server] = (epoch, subtype, device)
                continue
            previous, prior, source = agreed[server]
            if previous != epoch or prior is not None and subtype is not None and prior != subtype:
                agreed[server] = (None, None, None)
            elif subtype:
                agreed[server] = (epoch, subtype, "iPhone and iPad" if prior and source != device else device)
    for server, (epoch, subtype, source) in agreed.items():
        if type(epoch) is int and epoch > 0 and subtype in LABELS:
            key = event_key(owner, peer, server)
            yield key, subtype, source, signature(secret, key, epoch, subtype, source)


def build(root, iphone, ipad):
    directory, secret, _ = _cache_storage(wechat_archive_path(root).parent / "browser_cache")
    target = directory / FILENAME
    accounts = defaultdict(list)
    for owner, device, work, files in _inputs(iphone, ipad):
        accounts[owner].append((device, work, files))
    counts, pins = Counter(), {}
    fd, temporary = tempfile.mkstemp(dir=directory, suffix=".sqlite3")
    os.close(fd)
    path = Path(temporary)
    try:
        ensure_owner_only(path)
        with closing(sqlite3.connect(path)) as db:
            db.execute("CREATE TABLE cards(event BLOB PRIMARY KEY,subtype INTEGER,source TEXT,proof BLOB) WITHOUT ROWID")
            for owner, snapshots in accounts.items():
                with ExitStack() as stack:
                    inputs = [(device, *_open(stack, owner, work, files, pins)) for device, work, files in snapshots]
                    peers = {peer for _, mm, _ in inputs for peer, in mm.execute(
                        "SELECT DISTINCT chatUsername FROM MessageOfAppExtTable"
                    ) if isinstance(peer, str) and peer.endswith(("@chatroom", "@im.chatroom"))}
                    for peer in sorted(peers):
                        batch = list(_room(inputs, owner, peer, secret))
                        counts.update(row[1] for row in batch)
                        db.executemany("INSERT INTO cards VALUES(?,?,?,?)", batch)
                    db.commit()
            if not counts or db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise ValueError("The card type index is empty or incomplete.")
        if any(_identity(p) != pin for p, pin in pins.items()):
            raise ValueError("A source changed during indexing.")
        os.replace(path, target)
    finally:
        path.unlink(missing_ok=True)
    return {"accounts": len(accounts), "events": sum(counts.values()), "by_subtype": dict(counts)}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--local-store", required=True, type=Path)
    parser.add_argument("--iphone", type=Path)
    parser.add_argument("--ipad", type=Path)
    args = parser.parse_args()
    print(json.dumps(build(args.local_store, args.iphone, args.ipad)))
