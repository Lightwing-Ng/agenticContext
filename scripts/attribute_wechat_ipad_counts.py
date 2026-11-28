"""Attribute displayed WeChat count changes to published, independently measured inputs.

Code version: v1.0.0-codex.0
"""

from collections import Counter
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3

from app.core.wechat_archive import _file_identity
from scripts.inspect_wechat_backup_increment import readonly, write_new


def native_overlap_scopes(published, bank):
    """Use typed account/peer/server indexes and exact IDs to bound live duplicate checks."""
    with closing(readonly(published)) as catalog:
        catalog.execute(
            "ATTACH DATABASE ? AS bank", (bank.as_uri() + "?mode=ro&immutable=1",)
        )
        return {
            row[0]
            for row in catalog.execute(
                "SELECT DISTINCT m.conversation_id FROM messages m JOIN conversations c ON c.id=m.conversation_id "
                "WHERE EXISTS(SELECT 1 FROM bank.messages b WHERE b.id=m.id) OR EXISTS("
                "SELECT 1 FROM bank.event_keys k WHERE k.account_id=substr(c.account_key,9) "
                "AND k.peer_id=c.peer_id AND k.server_id=CAST(json_extract(m.provenance,'$.server_id') AS TEXT))"
            )
        }


def suppressions(repository, affected, ipad_count):
    """Count actual SQL exclusions only in sessions with physical Mac/iPad overlaps."""
    measures = {}
    identity = _file_identity(repository.path)
    for session in sorted(affected):
        with closing(
            sqlite3.connect(repository.path.as_uri() + "?mode=ro&immutable=1", uri=True)
        ) as db:
            db.row_factory = sqlite3.Row
            _conversations, messages, _status = repository._timeline_tables(
                db,
                identity,
                conversation_id=session,
                strict=True,
                include_resource_details=False,
            )
            if messages != "ipad_timeline_messages":
                raise ValueError(
                    "An overlapping iPad conversation did not expose its verified layer."
                )
            additions = db.execute(
                "SELECT count(*) FROM ipad_additions WHERE conversation_id=?",
                (session,),
            ).fetchone()[0]
            aliases = db.execute(
                "SELECT 1 FROM temp.sqlite_master WHERE type='table' AND name='ipad_card_aliases'"
            ).fetchone()
            hidden_mac = (
                db.execute(
                    "SELECT count(*) FROM ipad_card_aliases WHERE conversation_id=?",
                    (session,),
                ).fetchone()[0]
                if aliases
                else 0
            )
            suppressed = ipad_count[session] - additions
            if suppressed < 0 or hidden_mac > additions:
                raise ValueError(
                    "An iPad duplicate count exceeds its authenticated source rows."
                )
            measures[session] = (suppressed, hidden_mac)
    return measures


def attribute_session(
    *, old_display, new_display, old_raw, new_raw, mac_delta, ipad, suppressed, aliases
):
    old_deduction = old_raw - old_display
    new_deduction = new_raw - new_display
    if min(old_deduction, new_deduction, ipad, suppressed, aliases) < 0:
        raise ValueError("A source count adjustment is negative.")
    event_adjustment = old_deduction - new_deduction
    display_delta = new_display - old_display
    attributed = mac_delta + ipad - suppressed - aliases + event_adjustment
    return {
        "before": old_display,
        "after": new_display,
        "display_delta": display_delta,
        "mac_bank_delta": mac_delta,
        "ipad_rows": ipad,
        "suppressed_ipad_rows": suppressed,
        "confirmed_card_aliases": aliases,
        "before_event_deduction": old_deduction,
        "after_event_deduction": new_deduction,
        "event_adjustment": event_adjustment,
        "unexplained_delta": display_delta - attributed,
    }


def attribute_published_counts(
    repository, published, base, pin, raw_after, holders, expected, work
):
    old = json.loads((work / "signed-attribution-baseline.json").read_bytes())
    old_pin = json.loads(
        base.execute("SELECT value FROM index_info WHERE key='input_pin'").fetchone()[0]
    )
    old_digest = hashlib.sha256(json.dumps(old_pin, sort_keys=True).encode()).hexdigest()
    if old["old_manifest_sha256"] != old_digest:
        raise ValueError("Original raw display counts belong to a different signed manifest.")
    pin_digest = hashlib.sha256(json.dumps(pin, sort_keys=True).encode()).hexdigest()
    changed = {
        Path(key).name
        for key in old_pin["inputs"].keys() | pin["inputs"].keys()
        if old_pin["inputs"].get(key) != pin["inputs"].get(key)
    }
    bank = published.with_name("macos_recovery.sqlite3")
    if not changed <= {published.name, bank.name}:
        raise ValueError(
            "Additional archive inputs changed and require their own source attribution."
        )
    with closing(readonly(bank)) as catalog:
        current_mac = {
            session: (account, count)
            for session, account, count in catalog.execute(
                "SELECT id,account_key,message_count FROM conversations"
            )
        }
    source_rows = {session: n for (_account, session), n in expected.items()}
    overlaps = native_overlap_scopes(published, bank)
    reduced = suppressions(repository, overlaps, source_rows)
    old_display = {
        (acc, session): n
        for acc, session, n in base.execute(
            "SELECT account_key,conversation_id,message_count FROM baseline_sessions"
        )
    }
    mac_delta = Counter()
    for session in current_mac.keys() | old["before_mac_counts"].keys():
        account, new_count = current_mac.get(
            session, old["before_mac_counts"].get(session)
        )
        before_account, before_count = old["before_mac_counts"].get(
            session, (account, 0)
        )
        if before_account != account:
            raise ValueError("A Mac bank session changed owner during reconciliation.")
        if session not in current_mac:
            new_count = 0
        if new_count != before_count:
            mac_delta[account, session] = new_count - before_count
    totals = Counter()
    residual_sessions = 0
    results = {}
    for scope in sorted(
        holders.keys() | old_display.keys() | expected.keys() | mac_delta.keys()
    ):
        account, session = scope
        old_account, old_raw = old["signed_raw"].get(session, (account, 0))
        if old_account != account:
            raise ValueError("A signed conversation changed owner across publications.")
        suppressed, aliases = reduced.get(session, (0, 0))
        row = attribute_session(
            old_display=old_display.get(scope, 0),
            new_display=holders.get(scope, (0,))[0],
            old_raw=old_raw,
            new_raw=raw_after.get(scope, 0),
            mac_delta=mac_delta[scope],
            ipad=expected.get(scope, 0),
            suppressed=suppressed,
            aliases=aliases,
        )
        totals.update(row)
        residual_sessions += bool(row["unexplained_delta"])
        results.setdefault(account, {})[session] = row
    report = {
        "version": "v1.0.0-codex.0",
        "input_pin_sha256": pin_digest,
        "mac_conversations_with_negative_delta": sum(value < 0 for value in mac_delta.values()),
        "actual_overlap_sessions": len(overlaps),
        "first_independent_mac_refresh": old["first_source_added"],
        "sessions_with_unexplained_count_difference": residual_sessions,
        "totals": dict(totals),
    }
    return report, {**report, "sessions": results}


def write_attribution(work, report):
    target = work / ("readback-session-attribution-" + report["input_pin_sha256"] + ".json")
    if target.exists():
        if json.loads(target.read_bytes()) != report:
            raise ValueError(
                "A different publication already owns this count-reconciliation receipt."
            )
    else:
        write_new(target, report)
