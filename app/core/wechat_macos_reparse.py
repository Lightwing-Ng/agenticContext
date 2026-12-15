"""Journal closed, monotone parser repairs of the same authenticated native row.

Code version: v1.3.3-codex.0
"""

from __future__ import annotations

from itertools import groupby
import json
import re

from . import wechat_text
from .wechat_reconcile import native_quote_card_metadata_extends


MAX_REVISIONS = 32
POLICY = "same-authenticated-native-row-v1"
METADATA_ORIGIN_FIELDS = {
    "app_card_metadata_completion": "app_card_metadata_origin",
    "quoted_card_metadata_completion": "quoted_app_card_metadata_origin",
}
SCHEMA = """
CREATE TABLE projection_revisions (
 message_id TEXT NOT NULL, sequence INTEGER NOT NULL,
 prior_row TEXT NOT NULL, prior_signature TEXT NOT NULL,
 next_row_sha256 TEXT NOT NULL, next_signature TEXT NOT NULL,
 native_identity_sha256 TEXT NOT NULL, source_key TEXT NOT NULL,
 parser_revision TEXT NOT NULL, reason TEXT NOT NULL,
 previous_digest TEXT NOT NULL, digest TEXT NOT NULL,
 PRIMARY KEY(message_id,sequence)
) WITHOUT ROWID;
"""
_RAW_FIELDS = (
    "account_id",
    "peer_id",
    "database_relative_path",
    "table",
    "local_id",
    "local_type",
    "server_id",
    "create_time",
    "content_sha256",
    "real_sender_id",
)
_STABLE_COLUMNS = (
    "id",
    "conversation_id",
    "ordinal",
    "time_sort",
    "timestamp_value",
    "timestamp_label",
    "time_basis",
)
_METADATA_SOURCE_FIELDS = (
    *_RAW_FIELDS,
    "source_id",
    "snapshot_id",
    "main_sha256",
    "wal_sha256",
)


def _bank():
    from . import wechat_macos_recovery_bank

    return wechat_macos_recovery_bank


def _has_table(connection, schema="main"):
    return (
        connection.execute(
            f"SELECT 1 FROM {schema}.sqlite_master WHERE type='table' AND name='projection_revisions'"
        ).fetchone()
        is not None
    )


def _identity(row):
    bank = _bank()
    native = json.loads(row["provenance"]).get("macos_recovery")
    if not isinstance(native, dict) or any(
        field not in native for field in _RAW_FIELDS
    ):
        raise ValueError("Parser repair needs exact authenticated native coordinates.")
    value = {field: native[field] for field in _RAW_FIELDS}
    if str(json.loads(row["provenance"]).get("server_id")) != str(
        value["server_id"]
    ) or row["conversation_id"] != native.get("session_id"):
        raise ValueError("Parser repair coordinates cross their canonical event.")
    return value, bank._sha(value)


def _projection(row):
    bank = _bank()
    proof = json.loads(row["provenance"])
    return {
        **{key: proof[key] for key in bank._SIGNATURE_FIELDS if key in proof},
        "text": row["text"],
        "text_extraction_kind": proof.get("text_extraction_kind"),
        "original_message_type": proof.get("message_type"),
        "flags": json.loads(row["quality_flags"]),
    }


def _components_preserved(old, new, depth=0):
    """Every old source path must retain its complete leaf and author metadata."""
    if depth > 8 or not isinstance(old, list) or not isinstance(new, list):
        return False
    selected = {}
    ordered = []
    for item in new:
        path = item.get("forwarded_item_path") if isinstance(item, dict) else None
        if (
            not isinstance(path, list)
            or not path
            or len(path) != depth + 1
            or any(type(x) is not int or x < 1 for x in path)
        ):
            return False
        key = tuple(path)
        if key in selected:
            return False
        selected[key] = item
        ordered.append(key)
    if ordered != sorted(ordered):
        return False
    prior_paths = [
        tuple(item.get("forwarded_item_path", ()))
        for item in old
        if isinstance(item, dict)
    ]
    if len(prior_paths) != len(set(prior_paths)):
        return False
    positions = [ordered.index(path) for path in prior_paths if path in selected]
    if positions != sorted(positions):
        return False
    for prior in old:
        if not isinstance(prior, dict):
            return False
        path = prior.get("forwarded_item_path")
        if not isinstance(path, list) or tuple(path) not in selected:
            return False
        current = selected[tuple(path)]
        if prior.get("kind") == "forwarded_group":
            if {k: v for k, v in prior.items() if k != "text_components"} != {
                k: v for k, v in current.items() if k != "text_components"
            } or not _components_preserved(
                prior.get("text_components"), current.get("text_components"), depth + 1
            ):
                return False
        elif prior != current:
            return False
    return True


def _resource_upgrade(old_row, new_row):
    """Fill source-bound card labels while preserving every known label and role."""
    bank = _bank()
    old_proof, new_proof = (
        json.loads(row["provenance"]) for row in (old_row, new_row)
    )
    old, new = (
        proof.get("resource_reference") for proof in (old_proof, new_proof)
    )
    if (
        not isinstance(old, dict)
        or not isinstance(new, dict)
        or old.get("kind") != "app"
        or new.get("kind") != "app"
        or new.get("app_metadata_version") != "1"
        or old_row["text"] != new_row["text"]
        or old_row["text"] != "[App message]"
        or old_proof.get("text_extraction_kind") != "resource_placeholder"
        or new_proof.get("text_extraction_kind") != "resource_placeholder"
        or new_proof.get("app_card_metadata") != bank._app_card_metadata(new)
    ):
        return False
    labels = {*bank._APP_LABEL_FIELDS, "app_metadata_version"}
    if {key: value for key, value in old.items() if key not in labels} != {
        key: value for key, value in new.items() if key not in labels
    }:
        return False
    if any(
        not bank._empty_metadata(old.get(key)) and old[key] != new.get(key)
        for key in bank._APP_LABEL_FIELDS
    ):
        return False
    prior, current = _projection(old_row), _projection(new_row)
    return (
        prior.get("app_card_metadata") != current.get("app_card_metadata")
        and {key: value for key, value in prior.items() if key != "app_card_metadata"}
        == {key: value for key, value in current.items() if key != "app_card_metadata"}
    )


def _forwarded_references_preserved(old, new, depth=0):
    """Allow a flat reply to gain the quote carried in its original data item."""
    if depth > 8 or not isinstance(old, list) or not isinstance(new, list) or len(old) != len(new):
        return False
    for prior, current in zip(old, new, strict=True):
        if prior == current:
            continue
        if prior.get("kind") == current.get("kind") == "forwarded_group":
            fields = {"text", "text_components"}
            prior_children = prior.get("text_components")
            current_children = current.get("text_components")
            if (
                not _forwarded_references_preserved(prior_children, current_children, depth + 1)
                or prior["text"] != wechat_text.native_components_text(prior_children)
                or current["text"] != wechat_text.native_components_text(current_children)
                or {key: value for key, value in prior.items() if key not in fields}
                != {key: value for key, value in current.items() if key not in fields}
            ):
                return False
            continue
        if (
            prior.get("kind") != "forwarded_text"
            or current.get("kind") != "forwarded_quote"
            or current.get("appmsg_subtype") != 57
            or "forwarded_refermsgitem" not in current.get("flags", ())
        ):
            return False
        fields = {"appmsg_subtype", "flags", "text_components", "quoted_reference"}
        expected = {**prior, "kind": "forwarded_quote", "text": current["text"]}
        if {key: value for key, value in current.items() if key not in fields} != expected:
            return False
        reference = current.get("quoted_reference")
        parts = current.get("text_components")
        reply = {"kind": "reply_text", "text": prior["text"]}
        if not isinstance(reference, dict) or not isinstance(parts, list):
            return False
        reference_type = reference.get("original_message_type")
        if (
            reference_type not in (1, 3)
            or current["text"] != wechat_text.native_components_text(parts)
            or parts[:1] != [reply]
            or reference_type == 1 and (
                len(parts) != 2 or parts[1].get("kind") != "quoted_text"
            )
            or reference_type == 3 and len(parts) != 1
        ):
            return False
    return True


def _reason(old_row, new_row):
    old, new = _projection(old_row), _projection(new_row)
    if any(
        "text_components" in projection
        and wechat_text.native_components_text(projection["text_components"])
        != projection["text"]
        for projection in (old, new)
    ):
        return None
    raw, _digest = _identity(old_row)
    if raw["local_type"] & 0xFFFFFFFF != 49:
        return None
    if _resource_upgrade(old_row, new_row):
        return "app_card_metadata_completion"
    if (
        old["text_extraction_kind"] == new["text_extraction_kind"]
        and old["text_extraction_kind"] in {"quoted_reply", "forwarded_text"}
        and native_quote_card_metadata_extends(old, new)
    ):
        return "quoted_card_metadata_completion"
    if (
        old["text_extraction_kind"] == new["text_extraction_kind"] == "forwarded_text"
        and old.get("appmsg_subtype") == new.get("appmsg_subtype") == 19
        and old.get("text_components") != new.get("text_components")
        and {key: value for key, value in old.items() if key not in {"text", "text_components"}}
        == {key: value for key, value in new.items() if key not in {"text", "text_components"}}
        and _forwarded_references_preserved(old.get("text_components"), new.get("text_components"))
    ):
        return "forwarded_native_reference_completion"
    if (
        old["text_extraction_kind"] == new["text_extraction_kind"] == "forwarded_text"
        and old.get("appmsg_subtype") == new.get("appmsg_subtype") == 19
        and type(old.get("omitted_forwarded_items")) is int
        and type(new.get("omitted_forwarded_items")) is int
        and 0 <= new["omitted_forwarded_items"] < old["omitted_forwarded_items"]
        and old.get("forwarded_record_title") == new.get("forwarded_record_title")
        and _components_preserved(
            old.get("text_components"), new.get("text_components")
        )
        and {
            k: v
            for k, v in old.items()
            if k not in {"text", "flags", "text_components", "omitted_forwarded_items"}
        }
        == {
            k: v
            for k, v in new.items()
            if k not in {"text", "flags", "text_components", "omitted_forwarded_items"}
        }
        and set(old["flags"])
        - {
            "forwarded_non_text_or_unreadable_items_omitted",
            "forwarded_record_partially_unreadable",
        }
        <= set(new["flags"])
        and set(new["flags"])
        <= {
            "forwarded_text_only",
            "forwarded_resource_metadata_only",
            "forwarded_non_text_or_unreadable_items_omitted",
            "forwarded_record_partially_unreadable",
        }
    ):
        return "forwarded_completion"
    reference = old.get("quoted_reference")
    prior_components, current_components = (
        old.get("text_components"),
        new.get("text_components"),
    )
    if (
        old["text_extraction_kind"] == new["text_extraction_kind"] == "quoted_reply"
        and old.get("appmsg_subtype") == new.get("appmsg_subtype") == 57
        and isinstance(reference, dict)
        and reference == new.get("quoted_reference")
        and isinstance(prior_components, list)
        and isinstance(current_components, list)
        and all(item.get("kind") == "reply_text" for item in prior_components)
        and current_components[: len(prior_components)] == prior_components
        and len(current_components) == len(prior_components) + 1
        and set(old["flags"])
        & {"quoted_text_unavailable", "quoted_non_text_content_omitted"}
        and set(new["flags"]) == {"quoted_reply_envelope", "quoted_native_reply_body"}
    ):
        quote = current_components[-1]
        if (
            set(quote)
            == {
                "kind",
                "text",
                "appmsg_subtype",
                "text_extraction_kind",
                "flags",
                *reference,
            }
            and quote.get("kind") == "quoted_text"
            and isinstance(quote.get("text"), str)
            and quote["text"].strip()
            and quote.get("appmsg_subtype") == 57
            and quote.get("text_extraction_kind") == "quoted_reply"
            and quote.get("flags") == ["quoted_native_reply_body"]
            and all(quote[key] == value for key, value in reference.items())
            and reference.get("original_message_type") == 49
        ):
            return "quoted_reply_completion"
    old_proof = json.loads(old_row["provenance"])
    resource = old_proof.get("resource_reference", {})
    if (
        old["text_extraction_kind"] == "resource_placeholder"
        and old_row["text"] == "[App message]"
        and resource.get("kind") == "app"
        and not resource.get("safe_title")
        and not old.get("text_components")
        and wechat_text.is_native_pat_projection(
            new, raw["local_type"], peer_id=raw["peer_id"]
        )
    ):
        return "native_pat_projection"
    return None


def _same_event(old, new, *, allow_pat=False):
    old_native, old_digest = _identity(old)
    new_native, new_digest = _identity(new)
    if old_native != new_native or old_digest != new_digest:
        return False
    if any(old[field] != new[field] for field in _STABLE_COLUMNS):
        return False
    if allow_pat:
        return (new["sender_id"], new["sender_label"], new["direction"]) == (
            "",
            "System Message",
            "unknown",
        )
    return all(
        old[field] == new[field] for field in ("sender_id", "sender_label", "direction")
    )


def _row_for_candidate(old, projected, *, metadata_only=False):
    bank = _bank()
    value = dict(zip(old.keys(), projected, strict=True))
    reason = _reason(old, value)
    if metadata_only and reason not in METADATA_ORIGIN_FIELDS:
        return None
    metadata_origin = None
    if reason in METADATA_ORIGIN_FIELDS:
        # Validate each original row before retaining canonical display columns.
        old_native, old_digest = _identity(old)
        incoming_native, incoming_digest = _identity(value)
        if (
            old_native != incoming_native
            or old_digest != incoming_digest
            or any(
                old[field] != value[field]
                for field in ("sender_id", "sender_label", "direction")
            )
        ):
            raise ValueError("Metadata enrichment crosses its exact native event.")
        incoming_proof = json.loads(value["provenance"])
        metadata_origin = {
            field: incoming_proof["macos_recovery"][field]
            for field in _METADATA_SOURCE_FIELDS
        }
    for field in _STABLE_COLUMNS:
        value[field] = old[field]
    proof = json.loads(value["provenance"])
    prior = json.loads(old["provenance"])
    if "macos_stub_upgrade" in prior:
        proof["macos_stub_upgrade"] = prior["macos_stub_upgrade"]
    for field in METADATA_ORIGIN_FIELDS.values():
        if field in prior:
            proof[field] = prior[field]
    if metadata_origin is not None:
        # Only approved metadata enrichment may retain an earlier archive scope.
        proof[METADATA_ORIGIN_FIELDS[reason]] = metadata_origin
        proof["macos_recovery"] = prior["macos_recovery"]
    value["provenance"] = bank._json(proof)
    if metadata_origin is not None and not _same_event(old, value):
        raise ValueError("Metadata enrichment differs from its canonical native event.")
    return value


def apply(connection, canonical_id, projected, source_key, *, metadata_only=False):
    """Return repaired, historical replay, or ineligible without changing old observations."""
    bank = _bank()
    old = connection.execute(
        "SELECT * FROM messages WHERE id=?", (canonical_id,)
    ).fetchone()
    if old is None:
        return None
    old = dict(old)
    current = _row_for_candidate(old, projected, metadata_only=metadata_only)
    if current is None:
        return None
    signature = bank._event_signature(current)
    if signature == bank._event_signature(old) and _same_event(old, current):
        return "current"
    if _has_table(connection):
        historical = connection.execute(
            "SELECT prior_row FROM projection_revisions WHERE message_id=? AND prior_signature=?",
            (canonical_id, signature),
        ).fetchall()
        for row in historical:
            prior = json.loads(row[0])
            if (
                _same_event(prior, current)
                and bank._event_signature(prior) == signature
            ):
                return "historical"
    reason = _reason(old, current)
    if reason is None or not _same_event(
        old, current, allow_pat=reason == "native_pat_projection"
    ):
        return None
    if not _has_table(connection):
        connection.execute(SCHEMA)
    previous = connection.execute(
        "SELECT sequence,digest FROM projection_revisions WHERE message_id=? ORDER BY sequence DESC LIMIT 1",
        (canonical_id,),
    ).fetchone()
    sequence = previous[0] + 1 if previous else 1
    if sequence > MAX_REVISIONS:
        raise ValueError(
            "A native semantic repair exceeds its bounded revision history."
        )
    proof = json.loads(current["provenance"])
    proof["macos_semantic_reparse"] = {
        "policy": POLICY,
        "sequence": sequence,
        "prior_row_sha256": bank._sha(old),
        "previous_digest": previous[1] if previous else "",
    }
    current["provenance"] = bank._json(proof)
    body = {
        "message_id": canonical_id,
        "sequence": sequence,
        "prior_row": bank._json(old),
        "prior_signature": bank._event_signature(old),
        "next_row_sha256": bank._sha(current),
        "next_signature": signature,
        "native_identity_sha256": _identity(current)[1],
        "source_key": source_key,
        "parser_revision": (
            bank.CODE_VERSION
            if reason == "app_card_metadata_completion"
            else wechat_text.PARSER_VERSION
        ),
        "reason": reason,
        "previous_digest": previous[1] if previous else "",
    }
    connection.execute(
        "INSERT INTO projection_revisions VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        (*body.values(), bank._sha({"policy": POLICY, **body})),
    )
    columns = list(current)
    connection.execute(
        "UPDATE messages SET "
        + ",".join(name + "=?" for name in columns[1:])
        + " WHERE id=?",
        (*[current[name] for name in columns[1:]], canonical_id),
    )
    connection.execute(
        "UPDATE event_keys SET signature=? WHERE message_id=?",
        (signature, canonical_id),
    )
    return "reparsed"


def validate(connection):
    """Require a complete, bounded chain from every preserved projection to today's row."""
    bank = _bank()
    if not _has_table(connection):
        return
    if (
        connection.execute("SELECT 1 FROM projection_revisions LIMIT 1").fetchone()
        is None
    ):
        raise ValueError("A semantic-revision bank cannot lose its entire history.")
    if connection.execute(
        "SELECT 1 FROM messages m WHERE CASE WHEN instr(m.provenance,'\"macos_semantic_reparse\"')>0 "
        "THEN json_type(m.provenance,'$.macos_semantic_reparse') END IS NOT NULL "
        "AND NOT EXISTS(SELECT 1 FROM projection_revisions p WHERE p.message_id=m.id) LIMIT 1"
    ).fetchone():
        raise ValueError("A repaired canonical row lost its revision history.")
    cursor = connection.execute(
        "SELECT * FROM projection_revisions ORDER BY message_id,sequence"
    )
    columns = [item[0] for item in cursor.description]
    for identifier, group in groupby(cursor, key=lambda row: row[0]):
        chain = [dict(zip(columns, row, strict=True)) for row in group]
        if not 1 <= len(chain) <= MAX_REVISIONS:
            raise ValueError("A native repair has invalid revision coverage.")
        latest = connection.execute(
            "SELECT * FROM messages WHERE id=?", (identifier,)
        ).fetchone()
        message_columns = [
            item[1] for item in connection.execute("PRAGMA table_info(messages)")
        ]
        if latest is None:
            raise ValueError("A native revision lost its canonical message.")
        latest = dict(zip(message_columns, latest, strict=True))
        previous_digest, signatures = "", set()
        for index, record in enumerate(chain):
            prior = json.loads(record["prior_row"])
            following = (
                json.loads(chain[index + 1]["prior_row"])
                if index + 1 < len(chain)
                else latest
            )
            body = {key: value for key, value in record.items() if key != "digest"}
            if (
                record["sequence"] != index + 1
                or record["previous_digest"] != previous_digest
                or record["digest"] != bank._sha({"policy": POLICY, **body})
                or set(prior) != set(message_columns)
                or set(following) != set(message_columns)
                or prior["id"] != identifier
                or following["id"] != identifier
                or bank._event_signature(prior) != record["prior_signature"]
                or bank._event_signature(following) != record["next_signature"]
                or bank._sha(following) != record["next_row_sha256"]
                or json.loads(following["provenance"]).get("macos_semantic_reparse")
                != {
                    "policy": POLICY,
                    "sequence": index + 1,
                    "prior_row_sha256": bank._sha(prior),
                    "previous_digest": previous_digest,
                }
                or _identity(prior)[1] != record["native_identity_sha256"]
                or _identity(following)[1] != record["native_identity_sha256"]
                or record["prior_signature"] in signatures
                or record["next_signature"] in signatures | {record["prior_signature"]}
                or _reason(prior, following) != record["reason"]
                or not _same_event(
                    prior,
                    following,
                    allow_pat=record["reason"] == "native_pat_projection",
                )
                or not isinstance(record["parser_revision"], str)
                or re.fullmatch(
                    r"v[0-9]+\.[0-9]+\.[0-9]+-codex\.[0-9]+", record["parser_revision"]
                )
                is None
            ):
                raise ValueError(
                    "A native semantic repair revision chain is inconsistent."
                )
            source = connection.execute(
                "SELECT proof FROM sources WHERE id=?", (record["source_key"],)
            ).fetchone()
            if source is None:
                raise ValueError(
                    "A native semantic repair lost its authenticated source proof."
                )
            packet = json.loads(source[0])
            proof = json.loads(following["provenance"])
            native = proof["macos_recovery"]
            source_native = native
            if record["reason"] in METADATA_ORIGIN_FIELDS:
                source_native = proof.get(METADATA_ORIGIN_FIELDS[record["reason"]])
                if (
                    not isinstance(source_native, dict)
                    or set(source_native) != set(_METADATA_SOURCE_FIELDS)
                    or native != json.loads(prior["provenance"])["macos_recovery"]
                    or any(source_native[field] != native[field] for field in _RAW_FIELDS)
                ):
                    raise ValueError(
                        "App card enrichment lost its original receipt or exact metadata source."
                    )
            if (
                bank._sha(packet) != record["source_key"]
                or packet["account_id"] != source_native["account_id"]
                or packet["peer_id"] != source_native["peer_id"]
                or any(
                    packet["source"][key] != source_native[key]
                    for key in (
                        "source_id",
                        "snapshot_id",
                        "main_sha256",
                        "wal_sha256",
                        "database_relative_path",
                        "table",
                    )
                )
            ):
                raise ValueError(
                    "A repaired projection differs from its retained source proof."
                )
            previous_digest = record["digest"]
            signatures.add(record["prior_signature"])
        key = connection.execute(
            "SELECT signature FROM event_keys WHERE message_id=?", (identifier,)
        ).fetchone()
        if key is None or key[0] != bank._event_signature(latest):
            raise ValueError(
                "A repaired event key differs from its current projection."
            )
    rows = connection.execute(
        "SELECT o.* FROM occurrences o WHERE canonical_id IN (SELECT message_id FROM projection_revisions)"
    )
    fields = [item[0] for item in rows.description]
    for row in rows:
        occurrence = dict(zip(fields, row, strict=True))
        current_signature = connection.execute(
            "SELECT signature FROM event_keys WHERE message_id=?",
            (occurrence["canonical_id"],),
        ).fetchone()[0]
        if occurrence["signature"] != current_signature and not historical_occurrence(
            connection, occurrence
        ):
            raise ValueError(
                "A preserved occurrence has no sealed projection in its revision history."
            )


def matches_legacy_card_occurrence(projected, prior, packet, occurrence):
    """Reproduce a sealed card signature made before the derived label field."""
    bank = _bank()
    prior_proof = json.loads(prior["provenance"])
    current_proof = json.loads(projected["provenance"])
    reference = current_proof.get("resource_reference")
    if (
        "app_card_metadata" in prior_proof
        or not isinstance(current_proof.get("app_card_metadata"), dict)
        or not isinstance(reference, dict)
        or reference.get("kind") != "app"
        or reference != prior_proof.get("resource_reference")
        or bank._sha(packet) != occurrence["source_id"]
        or _identity(prior) != _identity(projected)
    ):
        return False
    old_source = prior_proof["macos_recovery"]
    new_source = current_proof["macos_recovery"]
    if any(old_source[key] != new_source[key] for key in (
        "source_id", "snapshot_id", "main_sha256", "wal_sha256",
    )):
        return False
    del current_proof["app_card_metadata"]
    historical = {**projected, "provenance": bank._json(current_proof)}
    return bank._event_signature(historical) == occurrence["signature"]


def historical_occurrence(connection, occurrence, *, schema="main", metadata_only=False):
    """Accept an unchanged occurrence only through a sealed prior projection of its row."""
    bank = _bank()
    if not _has_table(connection, schema):
        return False
    source = connection.execute(
        f"SELECT proof FROM {schema}.sources WHERE id=?", (occurrence["source_id"],)
    ).fetchone()
    if source is None:
        return False
    packet = json.loads(source[0])
    message = json.loads(occurrence["proof"])
    if (
        message.get("content_sha256") != occurrence["content_sha256"]
        or message.get("local_id") != occurrence["local_id"]
        or message.get("server_id") != occurrence["server_id"]
        or packet.get("session_id") != occurrence["conversation_id"]
    ):
        return False
    bank._validate_packet({**packet, "messages": [message]}, (packet["account_id"],))
    columns = [
        item[1] for item in connection.execute(f"PRAGMA {schema}.table_info(messages)")
    ]
    projected = dict(zip(columns, bank._row(packet, message), strict=True))
    signature = bank._event_signature(projected)
    rows = connection.execute(
        f"SELECT prior_row,reason FROM {schema}.projection_revisions "
        "WHERE message_id=? AND prior_signature=?",
        (occurrence["canonical_id"], occurrence["signature"]),
    )
    for prior_row, reason in rows:
        if metadata_only and reason not in METADATA_ORIGIN_FIELDS:
            continue
        prior = json.loads(prior_row)
        raw, _digest = _identity(prior)
        if (
            packet["account_id"] == raw["account_id"]
            and packet["peer_id"] == raw["peer_id"]
            and message["server_id"] == raw["server_id"]
            and bank._event_signature(prior) == occurrence["signature"]
            and (
                signature == occurrence["signature"]
                or reason == "app_card_metadata_completion"
                and matches_legacy_card_occurrence(projected, prior, packet, occurrence)
            )
        ):
            return True
    return False


def current_projection_replay(connection, occurrence, packet, message, signature, *, metadata_only=False):
    """Recognize another source's unchanged bytes without rewriting the canonical row."""
    key = connection.execute(
        "SELECT signature FROM event_keys WHERE message_id=?",
        (occurrence["canonical_id"],),
    ).fetchone()
    if (
        key is None
        or key[0] != signature
        or not historical_occurrence(connection, occurrence, metadata_only=metadata_only)
    ):
        return False
    source = connection.execute(
        "SELECT proof FROM sources WHERE id=?", (occurrence["source_id"],)
    ).fetchone()
    if source is None:
        return False
    prior_packet = json.loads(source[0])
    prior_message = json.loads(occurrence["proof"])
    before = {
        **prior_packet["source"],
        **prior_message,
        "account_id": prior_packet["account_id"],
        "peer_id": prior_packet["peer_id"],
    }
    after = {
        **packet["source"],
        **message,
        "account_id": packet["account_id"],
        "peer_id": packet["peer_id"],
    }
    if any(before.get(field) != after.get(field) for field in _RAW_FIELDS):
        return False
    pat = wechat_text.is_native_pat_projection(
        message.get("native_text"), message["local_type"], peer_id=packet["peer_id"]
    )
    if pat:
        return (
            message["sender_id"],
            message.get("sender_label"),
            message["direction"],
        ) == ("", "System Message", "unknown")
    return all(
        prior_message.get(field) == message.get(field)
        for field in ("sender_id", "sender_label", "direction")
    )
