"""Bind retained files to the pinned, typed Live event behind a transcript row.

Code version: v1.1.0-codex.0
"""

from pathlib import Path

from .wechat_live_attachments import _safe_name, attachment_suffix
from .wechat_live_media import _KINDS, _reference, retained_file_exists
from .wechat_live_store import live_event_source, media_event


def retained_kind(proof):
    """Only a type 6 file card can bridge Live's app kind to a file receipt."""
    typ = proof.get("message_type")
    if type(typ) is not int:
        return None
    saved = proof.get("resource_reference", {})
    if not isinstance(saved, dict):
        return None
    if typ in (34, 49) and proof.get("text_extraction_kind") != "resource_placeholder":
        return None
    if typ == 34:
        return "audio" if saved.get("kind") == "audio" else None
    if typ == 49:
        kinds = ("app",) if "live_capture" in proof else ("app", "file")
        return "file" if saved.get("kind") in kinds and saved.get("app_subtype") == "6" else None
    kind = _KINDS.get(typ)
    return kind if saved.get("kind", kind) == kind else None


def receipt_matches(root, receipt, ref, proof):
    """Keep summary counts and pinned transcript actions on the same evidence."""
    saved = proof.get("resource_reference", {})
    if (not ref or ref["kind"] != receipt["kind"] or retained_kind(proof) != ref["kind"]
            or saved.get("account_id", receipt["account"]) != receipt["account"]
            or saved.get("peer_id", receipt["peer"]) != receipt["peer"]
            or str(saved.get("checksum_md5") or "").lower() not in ("", ref["checksum_md5"])):
        return False
    if ref["kind"] in ("file", "audio"):
        for source in (saved, ref):
            size = source.get("byte_size")
            if (source.get("variant", "original") != "original"
                    or size is not None and (type(size) is not int or size != receipt["byte_size"])):
                return False
    if ref["kind"] == "file":
        names = [source.get(key) for source in (ref, saved) for key in ("filename", "safe_title")]
        if (receipt["suffix"] != attachment_suffix(ref)
                or any(name and not _safe_name(name) for name in names)
                or len({name for name in names if name}) > 1):
            return False
    return retained_file_exists(root, receipt)


def retained_card(connection, row, proof, owner, peer):
    """Never use a location, a thumbnail or a matching filename as evidence."""
    if connection is None or not retained_kind(proof):
        return None
    live = next((path for _, name, path in connection.execute("PRAGMA database_list")
                 if name == "live_capture"), None)
    if not live or not connection.execute(
        "SELECT 1 FROM temp.sqlite_master WHERE name='live_scope'"
    ).fetchone():
        return None
    scope = connection.execute("SELECT * FROM temp.live_scope").fetchone()
    if (not scope or "media_revision" not in scope.keys() or not scope["media_revision"]
            or (owner, peer) != (scope["owner"], scope["peer"])):
        return None
    # Archive publication can replace an event's display ID. Match the exact
    # same typed payload used by live_timeline for overlap, within this session.
    if "live_capture" in proof:
        criterion = "e.id=?"
        args = (row["id"],)
    elif "time_sort" in row.keys():
        criterion = "e.time_sort=? AND e.text=? AND json_extract(e.provenance,'$.message_type')=?"
        args = (row["time_sort"], row["text"], proof["message_type"])
    else:
        return None
    matches = connection.execute(
        "SELECT r.*,e.id,e.text,e.provenance FROM " + live_event_source(connection) + " e "
        "JOIN live_capture.retained_media r ON r.event_id=e.id AND r.account=e.account AND r.peer=e.peer "
        "WHERE e.account=? AND e.peer=? AND e.conversation_id=? AND e.sequence<=? "
        "AND r.rowid<=? AND e.server=? AND e.ordinal%2=0 AND " + criterion + " LIMIT 2",
        (owner, peer, scope["session"], scope["revision"], scope["media_revision"],
         str(proof.get("server_id")), *args),
    ).fetchall()
    if len(matches) != 1:
        return None
    receipt = media_event(connection, matches[0], schema="live_capture")
    if receipt is None:
        return None
    ref = _reference(receipt)
    if not receipt_matches(Path(live).parents[2], receipt, ref, proof):
        return None
    card = {"id": receipt["event_id"], "kind": ref["kind"], "opaque": receipt["suffix"] == ".dat"}
    if ref["kind"] == "file":
        saved = proof["resource_reference"]
        card["filename"] = (ref.get("filename") or ref.get("safe_title")
                            or saved.get("filename") or saved.get("safe_title"))
    return card
