"""Count account-scoped Live recall evidence without scanning the full archive.

Code version: v1.1.2-codex.0
"""

from contextlib import closing
import json
import sqlite3
from time import monotonic

from .wechat_archive import wechat_archive_path
from .wechat_live_media import _recalled_candidate, _reference
from .wechat_live_receipts import receipt_matches, retained_kind
from .wechat_live_store import _database_generation, _path, _reader_uri, media_event
from .wechat_recall_notices import recall_notice
from .wechat_recall_originals import _readable


_SUMMARY_BUDGET_SECONDS = 1.0


def _outcome(db, root, notice, has_media, *, owner):
    original = _recalled_candidate(db, notice, owner=owner)
    if original is None:
        return "unmatched"
    proof = json.loads(original["provenance"])
    peer = original["peer"]
    if has_media and retained_kind(proof):
        enriched = media_event(db, original)
        if enriched is None and proof["message_type"] != 49:
            return "placeholders"
        if enriched is not None and (ref := _reference(enriched)):
            receipt = db.execute(
                "SELECT * FROM retained_media WHERE event_id=? AND account=? AND peer=? AND kind=?",
                (original["id"], owner, peer, ref["kind"]),
            ).fetchone()
            if receipt and receipt_matches(root, receipt, ref, proof):
                return "native_files" if receipt["suffix"] == ".dat" else "original_files"
    if not _readable(original, proof, owner=owner, peer=peer):
        return "placeholders"
    return {1: "texts", 3: "image_references", 49: "cards"}[proof["message_type"]]


def live_recall_summary(local_store_root, account):
    """Report a complete snapshot or time out without publishing partial counts."""
    deadline = monotonic() + _SUMMARY_BUDGET_SECONDS

    def check_deadline():
        if monotonic() >= deadline:
            raise TimeoutError("Live recall statistics exceeded the request budget.")

    path = _path(wechat_archive_path(local_store_root))
    generation = _database_generation(path)
    uri = _reader_uri(path)
    if not uri:
        return None
    with closing(sqlite3.connect(uri, uri=True, timeout=0.5)) as db:
        # Aggregates and legacy scans can run for a long time before yielding a row.
        db.set_progress_handler(lambda: monotonic() >= deadline, 1_000)
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        checkpoint = db.execute(
            "SELECT MIN(json_extract(cursor,'$.started')),COUNT(*),account FROM checkpoints "
            "WHERE account=? GROUP BY account",
            (account,),
        ).fetchone()
        if not checkpoint:
            return None
        start, shards, owner = checkpoint
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "gap_history" in tables:
            gaps, affected, latest, legacy = db.execute(
                "SELECT COUNT(*),COUNT(DISTINCT shard),MAX(observed_at),COUNT(*)-COUNT(observed_at) "
                "FROM gap_history WHERE account=?", (account,),
            ).fetchone()
        else:
            gaps = affected = legacy = db.execute(
                "SELECT COUNT(*) FROM last_gaps WHERE account=?", (account,),
            ).fetchone()[0]
            latest = None
        counts = dict(texts=0, cards=0, original_files=0, native_files=0,
                      image_references=0, placeholders=0, unmatched=0)
        # A paused legacy account may not yet have been opened by the current writer.
        indexed = " INDEXED BY live_recall_notices" if db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='index' AND name='live_recall_notices'"
        ).fetchone() else ""
        for notice in db.execute(
            f"SELECT * FROM events{indexed} WHERE account=? AND ordinal % 2 = 1",
            (account,),
        ):
            check_deadline()
            try:
                evidence = json.loads(notice["provenance"])
            except (TypeError, ValueError):
                continue
            if recall_notice(notice["text"], evidence, peer_id=notice["peer"]):
                counts[_outcome(db, local_store_root, notice, "retained_media" in tables, owner=owner)] += 1
    if _database_generation(path) != generation:
        raise ValueError("The live capture database was replaced.")
    check_deadline()
    total = sum(counts.values())
    return dict(
        counts, notices=total, paired=total - counts["placeholders"] - counts["unmatched"],
        started_at=start if type(start) is int else None, shards=shards, gap_records=gaps,
        affected_shards=affected, last_gap_at=latest if type(latest) is int else None, undated_gaps=legacy,
    )
