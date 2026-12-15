"""Read verified native card types without inferring people or message bodies.

Code version: v1.1.0-codex.0
"""

from contextlib import closing
import hashlib
import hmac
import json
import sqlite3

from app.core.wechat_archive import wechat_archive_path
from app.core.wechat_browser_snapshot import _cache_file_state, _directory_identity, _read_signing_key
from app.core.wechat_mac_refresh_projection import is_native_server_id
from app.core.wechat_sender_overlay import matches_ipad_event


FILENAME = "native-card-types-v1.sqlite3"
LABELS = {
    4: "Shared video", 5: "Shared link", 6: "File", 19: "Forwarded chat history",
    51: "WeChat Channels", 57: "Reply", 62: "Tickle",
}


def event_key(owner, peer, server):
    encoded = json.dumps([owner, peer, server], separators=(",", ":")).encode()
    return hashlib.sha256(encoded).digest()


def signature(secret, key, epoch, subtype, source):
    body = json.dumps([epoch, subtype, source], separators=(",", ":")).encode()
    return hmac.digest(secret, b"wechat-card-type-v1\0" + key + body, "sha256")


def _target(item):
    ctx = getattr(item, "messaging", None)
    if not isinstance(ctx, dict):
        return None
    proof = ctx.get("provenance") or {}
    if not isinstance(proof, dict):
        return None
    ref = proof.get("resource_reference") or {}
    card = ctx.get("resource") or {}
    contact = ctx.get("contact") or {}
    if not isinstance(card, dict) or not isinstance(contact, dict):
        return None
    owner, peer = ctx.get("account_id"), ctx.get("peer_id")
    server, epoch = proof.get("server_id"), proof.get("unix_timestamp")
    if (
        ctx.get("kind") != "group" or ctx.get("direction") != "received"
        or ctx.get("sender_identifier_namespace") != "native_user_name"
        or ctx.get("sender_id") or ctx.get("viewer_display_name") not in (None, "", "Unknown sender")
        or item.author_label not in ("", "Unknown sender")
        or contact.get("identity_status") == "verified"
        or ctx.get("forwarded_record") or ctx.get("quoted_reply") or ctx.get("payment")
        or ctx.get("is_system_notice") or ctx.get("is_recalled") or ctx.get("recalled_notice_ids")
        or not isinstance(owner, str) or not owner or not isinstance(peer, str) or not peer
        or proof.get("message_type") != 49 or proof.get("text_extraction_kind") != "resource_placeholder"
        or not isinstance(ref, dict) or ref.get("kind") != "app" or ref.get("app_subtype")
        or ref.get("account_id") != owner or ref.get("peer_id") != peer
        or type(epoch) is not int or epoch <= 0 or ref.get("unix_timestamp") != epoch
        or not is_native_server_id(server)
        or card.get("kind") != "app" or card.get("label") != "App message"
        or card.get("publisher_name") or card.get("description") or card.get("is_link")
    ):
        return None
    if "ipad_supplement" in proof:
        if not matches_ipad_event(item.stable_id, owner, peer, proof):
            return None
    elif proof.get("record_id") != item.stable_id:
        return None
    return event_key(owner, peer, str(server)), epoch


def card_type_hints(root, items):
    """Do one indexed lookup per unresolved native card on this page only."""
    if not isinstance(items, (list, tuple)):
        return {}
    targets = {item.stable_id: target for item in items if (target := _target(item))}
    if not targets:
        return {}
    directory = wechat_archive_path(root).parent / "browser_cache"
    path = directory / FILENAME
    result = {}
    try:
        _directory_identity(directory)
        before = _cache_file_state(path)
        secret, _ = _read_signing_key(directory / "signing.key")
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
            db.execute("PRAGMA trusted_schema=OFF")
            for stable_id, (key, epoch) in targets.items():
                row = db.execute("SELECT subtype,source,proof FROM cards WHERE event=?", (key,)).fetchone()
                if not row:
                    continue
                subtype, source, proof = row
                if (
                    subtype in LABELS and source in ("iPhone", "iPad", "iPhone and iPad")
                    and isinstance(proof, bytes)
                    and hmac.compare_digest(proof, signature(secret, key, epoch, subtype, source))
                ):
                    result[stable_id] = {"label": LABELS[subtype], "subtype": subtype, "source": source}
        return result if before == _cache_file_state(path) else {}
    except (OSError, ValueError, sqlite3.Error):
        return {}
