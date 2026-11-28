"""Recover exact iPad quote and video-share projections from registered Mac observations.

Code version: v1.3.1-codex.0
"""

import argparse
from collections import Counter, defaultdict
from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
import sqlite3
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core import wechat_ipad_supplement as supplement
from app.core.wechat_archive import wechat_archive_path
from app.core.wechat_history_browser import _native_quoted_reply_presentation
from app.core.wechat_global_guard import global_refresh_read_guard
from app.core.wechat_macos_recovery_bank import mac_recovery_publication_guard
from app.core.wechat_reconcile import native_text_metadata
from app.core.wechat_resources import present_resource
from scripts.apply_wechat_ipad_supplement import event_identity, upstream_inputs, _clonefile, _publish_with_guard
from scripts.inspect_wechat_backup_increment import digest, encoded, identity, write_new
from scripts.wechat_ipad_card_witness import collect
from scripts.witness_wechat_ipad_cards import collect_mac_witnesses

VERSION = "v1.3.1-codex.0"


def _extend_fields(old, new, path, conflicts):
    """Combine native fields, keeping an existing value and its alternative on disagreement."""
    result = dict(old)
    for name, value in new.items():
        if value in (None, "", [], {}):
            continue
        existing = result.get(name)
        if existing in (None, "", [], {}) or existing == value:
            result[name] = value
        elif isinstance(value, dict) and isinstance(existing, dict):
            result[name] = _extend_fields(existing, value, f"{path}.{name}", conflicts)
        else:
            variants = conflicts.setdefault(f"{path}.{name}", [existing])
            if value not in variants:
                variants.append(value)
    return result


def _quote_fields(old, projection, indexed, conflicts):
    from app.core.wechat_text import native_components_text

    fields = native_text_metadata(old, old.get("locator", {}))
    fresh = native_text_metadata(projection, {})
    existing = {p["kind"]: p for p in fields.pop("text_components", [])}
    if old.get("native_card_witness", {}).get("index_only_reply"):
        existing.pop("reply_text", None)
    for part in fresh.pop("text_components", []):
        role = part["kind"]
        if role not in {"reply_text", "quoted_text", "quoted_forwarded_text"}:
            continue
        existing[role] = _extend_fields(existing.get(role, {}), part, role, conflicts)
    # The search index is its own observed display field. The native envelope owns
    # explicit reply and quote roles if present.
    parts = [existing[k] for k in ("reply_text", "quoted_text", "quoted_forwarded_text") if k in existing]
    if not parts:
        if indexed:
            updated = dict(old)
            for name in ("resource_reference", "quoted_reference", "text_components"):
                updated.pop(name, None)
            updated.update(appmsg_subtype=57, text_extraction_kind="app_text")
            return updated, indexed
        return None
    fields = _extend_fields(fields, fresh, "quote", conflicts)
    fields.update(appmsg_subtype=57, text_components=parts)
    if not fields.get("quoted_reference") and len(parts) == 1 and parts[0]["kind"] == "reply_text":
        fields["quoted_reference"] = {"content_unavailable": True}
    else:
        if fields.get("quoted_reference", {}).get("content_unavailable") and any(p["kind"] != "reply_text" for p in parts):
            fields["quoted_reference"].pop("content_unavailable")
    updated = {**old, **fields, "text_extraction_kind": "quoted_reply"}
    updated.pop("resource_reference", None)
    presentation = _native_quoted_reply_presentation(updated)
    if not presentation:
        raise ValueError("The combined quote evidence cannot be rendered with native roles.")
    return updated, native_components_text(parts)


def repair(row, ipad, mac=None, *, withheld=None):
    """Fill individually verified fields while retaining the iPad event and its original locator."""
    original = json.loads(row["provenance"])
    scope, locator = original["ipad_supplement"], original["locator"]
    previous = original.get("native_card_witness", {})
    expected = (row["id"], scope["account_id"], scope["peer_id"], str(original["server_id"]),
                original["unix_timestamp"], row["direction"], locator["local_id"],
                locator["native_message_sha256"], scope["manifest_sha256"])
    actual = tuple(ipad[field] for field in (
        "message_id", "account_id", "peer_id", "server_id", "epoch", "direction",
        "local_id", "raw_sha256", "manifest_sha256",
    ))
    if expected != actual or original["message_type"] != 49 or ipad["message_type"] != 49:
        raise ValueError("The iPad event coordinates disagree.")
    if not previous and (original["text_extraction_kind"] != "resource_placeholder"
                         or original.get("resource_reference", {}).get("kind") != "app"
                         or row["text"] != "[App message]"):
        return None
    sender = mac.get("sender_id") if mac else None
    if mac and (ipad["app_subtype"] != mac["subtype"]
                or (sender and (sender == scope["account_id"]) != (row["direction"] == "sent"))
                or (sender and row["sender_id"] and row["sender_id"] != sender)):
        raise ValueError("The Mac event conflicts with the bound iPad event.")
    projected = mac["projection"] if mac else {}
    flags = json.loads(row["quality_flags"])
    conflicts = dict(previous.get("field_conflicts", {}))
    ipad_fields = _extend_fields(
        {k: previous.get(k) for k in ("ipad", "indexed_display_text", "thumbnail")},
        {"ipad": ipad["sources"], "indexed_display_text": ipad["indexed_display_text"],
         "thumbnail": ipad["thumbnail"]}, "ipad_card", conflicts,
    )
    indexed = ipad_fields["indexed_display_text"]
    search = [indexed] if indexed else []
    if ipad["app_subtype"] == 57:
        if projected and projected.get("kind") != "quoted_reply":
            raise ValueError("The native card roles conflict.")
        changed = _quote_fields(original, projected, indexed, conflicts)
        if changed is None:
            incoming = dict(original)
            reference = dict(incoming["resource_reference"])
            reference.update(app_subtype="57", availability="metadata_only")
            incoming["resource_reference"] = reference
            text = row["text"]
        else:
            incoming, text = changed
            flags = [f for f in flags if f not in {"resource_placeholder", "media_payload_not_read"}]
    elif ipad["app_subtype"] == 4:
        prior = original["resource_reference"]
        detail = projected.get("resource_reference", {})
        if projected and (projected.get("kind") != "resource" or detail.get("app_subtype") != "4"):
            raise ValueError("The native video share roles conflict.")
        reference = _extend_fields(prior, detail, "resource", conflicts)
        reference.update(app_subtype="4", availability="metadata_only")
        if detail.get("safe_title") and mac and any(
            witness.get("public_share_target") for witness in mac["proof"]["source_witnesses"]
        ):
            reference["public_video_share"] = "bilibili"
        if not reference.get("safe_title"):
            reference.update(kind="video", label="[Video]")
        elif previous and prior.get("kind") == "video" and detail.get("kind") == "app":
            reference.update(kind="app", label="[App message]")
            conflicts.pop("resource.kind", None)
            conflicts.pop("resource.label", None)
        incoming = {**original, "resource_reference": reference}
        text = reference["label"]
        view = present_resource(reference, None)
        search.extend((view["label"], view.get("publisher_name", "")))
    else:
        return None
    observations = dict(previous.get("mac_observations", {}))
    source_proof = mac["proof"] if mac else withheld or {}
    witness_keys = []
    if source_proof:
        for witness in source_proof["source_witnesses"]:
            # Store each projection proof on its original account and physical snapshot.
            key = encoded([witness["account_id"], witness["source_id"], witness["snapshot_id"],
                           witness["table"], witness["local_id"]])
            observations[key] = _extend_fields(observations.get(key, {}), witness, key, conflicts)
            witness_keys.append(key)
    has_native_reply = any(p.get("kind") == "reply_text" for p in projected.get("text_components", []))
    previous_native_reply = previous and not previous.get("index_only_reply") and any(
        p.get("kind") == "reply_text" for p in original.get("text_components", [])
    )
    evidence = {
        **previous, "version": VERSION,
        "original_row_sha256": previous.get("original_row_sha256") or supplement.row_sha256(row),
        "original_resource_reference": previous.get("original_resource_reference") or original.get("resource_reference"),
        **ipad_fields,
        "index_only_reply": bool(indexed and ipad["app_subtype"] == 57
                                 and not has_native_reply and not previous_native_reply),
        "mac_observations": observations, "field_conflicts": conflicts,
    }
    if source_proof.get("field_conflicts"):
        by_field = dict(previous.get("mac_field_conflicts", {}))
        for name, variants in source_proof["field_conflicts"].items():
            by_value = dict(by_field.get(name, {}))
            for value, indices in variants.items():
                by_value[value] = sorted(set(by_value.get(value, ())) | {witness_keys[i] for i in indices})
            by_field[name] = by_value
        evidence["mac_field_conflicts"] = by_field
    if source_proof.get("display_alternatives"):
        alternatives = dict(previous.get("display_alternatives", {}))
        for name, variants in source_proof["display_alternatives"].items():
            merged = {record["value_sha256"]: dict(record) for record in alternatives.get(name, [])}
            for variant in variants:
                record = merged.setdefault(variant["value_sha256"], {
                    "text": variant["text"], "value_sha256": variant["value_sha256"],
                })
                record["sources"] = sorted(set(record.get("sources", [])) |
                                           {witness_keys[i] for i in variant["source_indices"]})
            alternatives[name] = list(merged.values())
        evidence["display_alternatives"] = alternatives
    if binding := source_proof.get("sender_binding"):
        prior_binding = dict(previous.get("sender_binding", {}))
        matches = list(prior_binding.pop("matches", ()))
        for match in binding["matches"]:
            stable = {k: v for k, v in match.items() if k != "source_index"}
            stable["source"] = witness_keys[match["source_index"]]
            if stable not in matches:
                matches.append(stable)
        evidence["sender_binding"] = _extend_fields(
            prior_binding, {k: v for k, v in binding.items() if k != "matches"},
            "sender_binding", conflicts,
        )
        evidence["sender_binding"]["matches"] = matches
    incoming["native_card_witness"] = evidence
    sender_id = row["sender_id"] or sender
    sender_label = row["sender_label"] if row["sender_id"] or not sender else sender
    search.extend((text, sender_id or ""))
    search_text = row["search_text"]
    for value in search:
        if value and value.casefold() not in search_text:
            search_text += "\n" + value.casefold()
    if "verified_native_card_projection" not in flags:
        flags.append("verified_native_card_projection")
    update = dict(text=text, provenance=encoded(incoming), quality_flags=encoded(flags),
                  sender_id=sender_id, sender_label=sender_label, search_text=search_text)
    return update if any(row[key] != value for key, value in update.items()) else None


def stage(root, backup, output, *, accounts, ids=(), session=None, source_names=None):
    history = wechat_archive_path(root)
    catalog = history.with_name(supplement.FILENAME)
    before = identity(catalog, database=True)
    inputs = upstream_inputs(history)
    pin = supplement.baseline_sha256(history)
    if output.exists() or output.is_symlink():
        raise ValueError("Select a new card repair staging directory.")
    output.mkdir(mode=0o700, parents=True)
    candidate = output / catalog.name
    _clonefile(catalog, candidate)
    totals = defaultdict(Counter)
    with closing(sqlite3.connect(candidate)) as db:
        db.row_factory = sqlite3.Row
        sql = ("SELECT m.* FROM messages m JOIN conversations c ON c.id=m.conversation_id "
               "WHERE (m.text='[App message]' OR json_type(m.provenance,'$.native_card_witness')='object') AND c.account_key IN ("
               + ",".join("?" for _ in accounts) + ")")
        params = ["account:" + owner for owner in accounts]
        if session:
            sql += " AND c.id=?"
            params.append(session)
        if ids:
            sql += " AND m.id IN (" + ",".join("?" for _ in ids) + ")"
            params.extend(ids)
        targets = {}
        for r in db.execute(sql, params):
            proof = json.loads(r["provenance"])
            if (proof["locator"]["database"].startswith("message_") and
                    (proof.get("native_card_witness") or not proof["resource_reference"].get("safe_title"))):
                targets[r["id"]] = dict(r)
        manifests = {json.loads(r["provenance"])["ipad_supplement"]["manifest_sha256"] for r in targets.values()}
        manifest_sha = digest(backup / "Manifest.db")
        current = {mid: r for mid, r in targets.items() if
                   json.loads(r["provenance"])["ipad_supplement"]["manifest_sha256"] == manifest_sha}
        if ids and current.keys() != set(ids):
            raise ValueError("An explicitly selected event is not a generic app card from this backup.")
        if not current:
            return {}
        ipads = collect(backup, current, expected_manifest_sha256=manifest_sha, allow_unmatched=True)
        mac_targets = {
            mid: dict(account_id=i["account_id"], peer_id=i["peer_id"], server_id=i["server_id"],
                      unix_timestamp=i["epoch"], direction=i["direction"], message_type=i["message_type"],
                      local_id=i["local_id"], expected_sender_id=current[mid]["sender_id"] or None)
            for mid, i in ipads.items()
        }
        diagnostics, withheld = {}, {}
        macs = collect_mac_witnesses(
            root, mac_targets, source_names=source_names, corroborating_accounts=accounts,
            diagnostics=diagnostics, withheld=withheld, ipad_backup=backup,
        ) if mac_targets else {}
        clock_evidence = diagnostics.get("source_clock_or_type_observations")
        if clock_evidence:
            clock_report = output / "source-clock-or-type-observations.json"
            write_new(clock_report, clock_evidence)
        db.execute("BEGIN")
        db.execute("ATTACH DATABASE ? AS old", (catalog.resolve().as_uri() + "?mode=ro&immutable=1",))
        db.execute("CREATE TEMP TABLE edited(id TEXT PRIMARY KEY)")
        for mid, ipad in ipads.items():
            update = repair(current[mid], ipad, macs.get(mid), withheld=withheld.get(mid))
            if update:
                fields = ",".join(k + "=?" for k in update)
                db.execute("UPDATE messages SET " + fields + " WHERE id=?", (*update.values(), mid))
                db.execute("INSERT INTO edited VALUES(?)", (mid,))
                totals[ipads[mid]["account_id"]]["repairs"] += 1
            elif ids and current[mid].get("provenance"):
                if not json.loads(current[mid]["provenance"]).get("native_card_witness"):
                    raise ValueError("A selected card has no individually verified display fields.")
        if ids and not set(ids) <= ipads.keys():
            raise ValueError("A selected card has no verified source identity.")
        if not totals:
            return {}
        for table in ("messages", "repairs", "repair_targets", "conversations"):
            predicate = " WHERE id NOT IN (SELECT id FROM edited)" if table == "messages" else ""
            for first, second in (("main", "old"), ("old", "main")):
                if db.execute(
                    f"SELECT * FROM {first}.{table}{predicate} EXCEPT SELECT * FROM {second}.{table}{predicate} LIMIT 1"
                ).fetchone():
                    raise ValueError("An existing iPad archive row outside the repair set changed.")
        parent = event_identity(catalog)
        from app.core.storage import wechat_summary_read as summary
        from app.core import wechat_browser_snapshot as snapshot

        directory = history.parent / "browser_cache"
        try:
            key, _ = snapshot._read_signing_key(directory / "signing.key")
            signed = summary._read(directory, summary.MANIFEST, key)
            displayed = signed["pin"]["inputs"].get(str(catalog.resolve()))
            if displayed != parent and snapshot._ipad_preview_successor(catalog, displayed, parent):
                parent = displayed
        except (OSError, KeyError, ValueError, TypeError):
            pass
        db.execute("UPDATE archive_info SET value=? WHERE key='preview_parent'", (encoded(parent),))
        db.commit()
        if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise ValueError("The card candidate failed SQLite integrity verification.")
    if (identity(catalog, database=True) != before or upstream_inputs(history) != inputs
            or supplement.baseline_sha256(history) != pin):
        raise ValueError("The archive changed while preparing card repairs.")
    report = {
        "version": VERSION, "candidate_sha256": digest(candidate), "baseline_sha256": pin,
        "upstream_inputs": inputs, "prior_target": before, "accounts": dict(totals),
        "mac_coverage": {k: v for k, v in diagnostics.items() if type(v) is int},
        **({"clock_observations_sha256": digest(clock_report)} if clock_evidence else {}),
        "counts": {"selected": len(current), "other_backup_generations": len(manifests - {manifest_sha}),
                   "verified_ipad_cards": len(ipads), "verified_mac_cards": len(macs),
                   "repairs": sum(v["repairs"] for v in totals.values())},
    }
    write_new(output / "staged.json", report)
    return report["counts"]


@contextmanager
def _card_publication_guard(store):
    # The Mac scanner explicitly excludes ipad_supplement in both projection paths.
    # Serialize its final bank write and the independent catalog's input check.
    with global_refresh_read_guard(store), mac_recovery_publication_guard(store):
        yield


def _retains(prior, current):
    """Allow enrichment of an observed field and preserve its previous populated values."""
    if prior in (None, "", [], {}):
        return True
    if isinstance(prior, dict):
        return isinstance(current, dict) and all(_retains(v, current.get(k)) for k, v in prior.items())
    if isinstance(prior, list):
        return isinstance(current, list) and all(any(_retains(old, new) for new in current) for old in prior)
    return type(prior) is type(current) and prior == current


def _retains_card(old, new, old_text, new_text):
    previous = old.get("native_card_witness", {})
    witness = new.get("native_card_witness", {})
    keys = ("original_row_sha256", "original_resource_reference", "ipad", "indexed_display_text",
            "thumbnail", "mac_observations", "field_conflicts", "mac_field_conflicts",
            "sender_binding", "display_alternatives")
    if not all(_retains(previous.get(k), witness.get(k)) for k in keys):
        return False
    reference = {k: v for k, v in old.get("quoted_reference", {}).items() if k != "content_unavailable"}
    if not _retains(reference, new.get("quoted_reference")):
        return False
    roles = {item["kind"]: item for item in new.get("text_components", ())}
    for item in old.get("text_components", ()):
        if item["kind"] == "reply_text" and previous.get("index_only_reply"):
            if item["text"] != witness.get("indexed_display_text"):
                return False
        elif not _retains(item, roles.get(item["kind"])):
            return False
    if old.get("text_extraction_kind") == "app_text" and old_text != new_text:
        if old_text != witness.get("indexed_display_text"):
            return False
    resource = old.get("resource_reference", {})
    current = new.get("resource_reference", {})
    for k in ("safe_title", "app_name", "publisher_name", "public_video_share"):
        if not _retains(resource.get(k), current.get(k)):
            return False
    return True


def publish_cards(root, output):
    history = wechat_archive_path(root)
    catalog = history.with_name(supplement.FILENAME)
    candidate = output / catalog.name
    report = json.loads((output / "staged.json").read_bytes())
    if identity(catalog, database=True) != report["prior_target"]:
        raise ValueError("The iPad catalog changed since the card comparison.")
    with closing(sqlite3.connect(candidate.resolve().as_uri()+"?mode=ro&immutable=1", uri=True)) as db:
        db.execute("ATTACH DATABASE ? AS old", (catalog.resolve().as_uri() + "?mode=ro&immutable=1",))
        for table in ("repairs", "repair_targets", "conversations"):
            for first, second in (("old", "main"), ("main", "old")):
                if db.execute(f"SELECT * FROM {first}.{table} EXCEPT SELECT * FROM {second}.{table} LIMIT 1").fetchone():
                    raise ValueError("A card candidate changed the inventory.")
        fixed = ("id", "conversation_id", "ordinal", "direction", "time_sort", "timestamp_label",
                 "timestamp_value", "time_basis")
        columns = ",".join(fixed)
        for first, second in (("old", "main"), ("main", "old")):
            if db.execute(f"SELECT {columns} FROM {first}.messages EXCEPT SELECT {columns} FROM {second}.messages LIMIT 1").fetchone():
                raise ValueError("A card candidate changed a message identity or clock.")
        if db.execute(
            "SELECT 1 FROM old.messages o JOIN main.messages n USING(id) WHERE "
            "substr(n.search_text,1,length(o.search_text)) IS NOT o.search_text OR "
            "(o.sender_id IS NOT NULL AND o.sender_id<>'' AND n.sender_id IS NOT o.sender_id) OR "
            "(o.provenance IS NOT n.provenance AND (json_type(n.provenance,'$.native_card_witness') IS NOT 'object' "
            "OR json_extract(n.provenance,'$.locator') IS NOT json_extract(o.provenance,'$.locator'))) LIMIT 1"
        ).fetchone():
            raise ValueError("A card candidate lost its native coordinates.")
        for old, new, old_text, new_text in db.execute(
            "SELECT o.provenance,n.provenance,o.text,n.text FROM old.messages o JOIN main.messages n USING(id) "
            "WHERE o.provenance IS NOT n.provenance OR o.text IS NOT n.text"
        ):
            if not _retains_card(json.loads(old), json.loads(new), old_text, new_text):
                raise ValueError("A card candidate lost an existing display field or its source evidence.")
    _publish_with_guard(history, output, _card_publication_guard)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("stage", "publish"))
    parser.add_argument("--local-store", type=Path, required=True)
    parser.add_argument("--backup", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--account", action="append")
    parser.add_argument("--message-id", action="append", default=[])
    parser.add_argument("--session")
    args = parser.parse_args()
    if args.command == "publish":
        publish_cards(args.local_store.resolve(), args.output.absolute())
        return
    if not args.backup or not args.account:
        parser.error("Staging requires --backup and at least one --account.")
    print(encoded(stage(args.local_store.resolve(), args.backup.resolve(), args.output.absolute(),
                        accounts=args.account, ids=args.message_id, session=args.session)))


if __name__ == "__main__":
    os.umask(0o077)
    main()
