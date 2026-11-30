"""Bind readable Finder brand timelines to independently verified native brand events.

Code version: v1.0.0-codex.0
"""

from __future__ import annotations

import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import sys
from xml.etree import ElementTree

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.wechat_text import _Budget, _parse_xml, project_news_digest_text
from scripts.inspect_wechat_backup_increment import DOMAIN, digest, readonly, reject_manifest_sidecars, write_new


def prepare(work):
    from scripts.stage_wechat_ipad_observations import _preserve

    work = work.absolute()
    target = work / "brand-witness"
    target.mkdir(mode=0o700)
    sealed = json.loads((work / "observation-receipt.json").read_bytes())
    manifest = work / "ipad-native/Manifest.db"
    if sealed["state"] != "verified" or digest(manifest) != sealed["manifest_sha256"]:
        raise ValueError("The source workstation manifest is not sealed.")
    sources = json.loads((work / "sources.json").read_bytes())
    if not sources:
        raise ValueError("No staged sources are available.")
    backups = {Path(source["source_backup"]) for source in sources}
    if len(backups) != 1:
        raise ValueError("Brand witnesses must belong to the same source snapshot.")
    backup = next(iter(backups))
    if digest(backup / manifest.name) != sealed["manifest_sha256"]:
        raise ValueError("The original manifest differs from the preserved checkpoint.")
    entries = []
    with closing(readonly(manifest)) as db:
        with closing(readonly(work / "observations.sqlite3")) as catalog:
            scopes = [
                (owner, json.loads(entry)) for owner, entry in catalog.execute("SELECT owner,entry_json FROM shards")
                if json.loads(entry)["path"].endswith("/Brand/BrandMsg.db")
            ]
        for owner, brand in scopes:
            account = hashlib.md5(owner.encode(), usedforsecurity=False).hexdigest()
            relative = f"Documents/{account}/brandTimelineMsg/message.db"
            reject_manifest_sidecars(db, [relative])
            ids = db.execute("SELECT fileID FROM Files WHERE flags=1 AND domain=? AND relativePath=?",
                             (DOMAIN, relative)).fetchall()
            if not ids:
                continue
            fid = hashlib.sha1((DOMAIN + "-" + relative).encode(), usedforsecurity=False).hexdigest()
            if ids != [(fid,)]:
                raise ValueError("Ambiguous native timeline path.")
            sha = _preserve(backup / fid[:2] / fid, target / fid)
            entries.append({"account_id": owner, "brand_sha256": brand["sha256"], "file_id": fid,
                            "path": relative, "sha256": sha, "snapshot_id": sealed["snapshot_id"]})
    if digest(backup / manifest.name) != sealed["manifest_sha256"]:
        raise ValueError("Finder backup changed during preservation.")
    write_new(target / "receipt.json", {"state": "verified", "manifest_sha256": sealed["manifest_sha256"],
                                      "snapshot_id": sealed["snapshot_id"], "databases": entries})


def open_witnesses(work, sealed, stack):
    receipt = work / "brand-witness/receipt.json"
    if not receipt.exists():
        return {}
    header = json.loads(receipt.read_bytes())
    if (header["state"] != "verified" or header["snapshot_id"] != sealed["snapshot_id"]
            or header["manifest_sha256"] != sealed["manifest_sha256"]):
        raise ValueError("The auxiliary witness receipt belongs to a different native checkpoint.")
    result = {}
    for db in header["databases"]:
        owner = db["account_id"]
        account = hashlib.md5(owner.encode(), usedforsecurity=False).hexdigest()
        relative = f"Documents/{account}/brandTimelineMsg/message.db"
        fid = hashlib.sha1((DOMAIN + "-" + relative).encode(), usedforsecurity=False).hexdigest()
        path = receipt.parent / fid
        if (db["snapshot_id"] != sealed["snapshot_id"] or db["path"] != relative
                or db["file_id"] != fid or digest(path) != db["sha256"]):
            raise ValueError("An auxiliary native database lost its full source binding.")
        source = stack.enter_context(closing(readonly(path)))
        # Keep only compact coordinates in memory. Fetch XML only for a requested exact event.
        witnesses = {}
        for rowid, peer, server, epoch, mtype, local in source.execute(
            "SELECT rowid,userName,msgServerId,createTime,type,msgLocalId FROM BrandTimeline"
        ):
            key = peer, server, epoch, mtype, local
            witnesses[key] = None if key in witnesses else rowid
        result[owner, db["brand_sha256"]] = (source, db, witnesses)
    return result


def augment(witnesses, brand_sha, record):
    if (record["conversation_kind"] != "direct" or record["direction"] != "received"
            or record["text_extraction_kind"] != "native_resource_metadata" or record["message_type"] != 49):
        return record
    if record["source_locator"].get("native_payload_decode_gap", {}).get("reason") != "missing_compression_dictionary":
        return record
    bundle = witnesses.get((record["source_account_id"], brand_sha))
    if not bundle or not re.fullmatch(r"[1-9][0-9]*", record["server_id"] or ""):
        return record
    db, proof, entries = bundle
    key = (record["conversation_id"], int(record["server_id"]), record["unix_timestamp"], 49,
           record["source_locator"]["local_id"])
    rowid = entries.get(key)
    if rowid is None:
        return record
    (raw,) = db.execute("SELECT message FROM BrandTimeline WHERE rowid=?", (rowid,)).fetchone()
    if not isinstance(raw, str):
        return record
    doc = _parse_xml(raw, _Budget())
    apps = doc.findall("appmsg") if doc is not None and doc.tag == "msg" else []
    if len(apps) != 1 or len(apps[0].findall("type")) != 1 or apps[0].findtext("type") != "5":
        return record
    readers = apps[0].findall("mmreader")
    if len(readers) != 1:
        return record
    display = project_news_digest_text(ElementTree.tostring(readers[0], encoding="unicode"))
    if not display:
        return record
    receipt = {"database_relative_path": proof["path"], "database_sha256": proof["sha256"],
               "file_id": proof["file_id"], "table": "BrandTimeline", "row_id": rowid,
               "native_message_sha256": hashlib.sha256(raw.encode()).hexdigest(),
               "match_basis": "same_snapshot_owner_peer_server_epoch_type_local_id_received"}
    updated = dict(record)
    updated.pop("resource_reference")
    updated.update(text=display, text_extraction_kind="app_text", original_message_type=49, appmsg_subtype=5,
                   flags=["native_ipad_checkpointed_main", "native_brand_timeline_digest"],
                   source_locator={**record["source_locator"], "brand_timeline_witness": receipt,
                                   "text_origin": "native_brand_timeline_digest", "appmsg_subtype": 5})
    return updated


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workstation", type=Path, required=True)
    args = parser.parse_args()
    os.umask(0o077)
    prepare(args.workstation)
