"""Verify monotone signed conversation bounds and bounded local HTTP message readbacks.

Code version: v1.1.1-codex.0
"""

import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sys
import time
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, build_opener

if __name__ == "__main__" and sys.version_info[:2] < (3, 14):
    raise SystemExit("agenticContext requires Python 3.14 or newer.")

from bs4 import BeautifulSoup  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.storage import wechat_summary_read as summary
from app.core.wechat_archive import WechatArchiveRepository
from app.core.wechat_browser_snapshot import _read_signing_key, _valid_row
from app.core.wechat_ipad_supplement import FILENAME
from app.core.wechat_resources import _app_card_text, _card_label
from scripts.inspect_wechat_backup_increment import readonly, write_new

VERSION = "v1.1.1-codex.0"
ORIGIN = "http://localhost:8666"
FIELDS = ".wechat-message-text,.wechat-message-quote,.wechat-resource-label,.wechat-resource-status,.wechat-system-notice,.wechat-forwarded-caption"
RICH = ".wechat-message-quote,.wechat-payment,[data-wechat-forwarded],[data-wechat-resource-link=true],[data-wechat-resource-kind=file]"
MAX_HTML = 12 * 1024**2


class LocalRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        parsed = urlsplit(newurl)
        if (parsed.scheme, parsed.netloc, parsed.path) != (
            "http",
            "localhost:8666",
            "/browser",
        ):
            raise ValueError("An unexpected redirect left the local WeChat view.")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def fetch(path):
    if not path.startswith(
        ("/browser?", "/browser/wechat/messages/", "/api/browser/wechat/read/")
    ):
        raise ValueError(
            "Readbacks require a local message or scoped conversation path."
        )
    with build_opener(LocalRedirect()).open(ORIGIN + path, timeout=90) as response:
        raw = response.read(MAX_HTML + 1)
        if len(raw) > MAX_HTML:
            raise ValueError("A rendered response exceeded its readback budget.")
        return raw


def load_page(path):
    def page():
        return BeautifulSoup(fetch(path), "html.parser")

    doc = page()
    until = time.monotonic() + 15 * 60
    while (
        pending := doc.select_one("[data-wechat-read-pending]")
    ) is not None and time.monotonic() < until:
        state = json.loads(fetch(pending["data-status-url"]))["state"]
        if state == "succeeded":
            doc = page()
        elif state != "running":
            raise ValueError(f"The scoped browser read ended in {state}.")
        if doc.select_one("[data-wechat-read-pending]"):
            time.sleep(2)
    if doc.select_one(
        "[data-wechat-primary-archive-only],[data-wechat-read-preview],[data-wechat-read-pending]"
    ):
        raise ValueError(
            "The application has not returned the fully verified conversation."
        )
    return doc


def form(value):
    return " ".join(value.split())


def content(row):
    return [
        (
            element.name,
            tuple(sorted(element.get("class", []))),
            form(element.get_text(" ", strip=True)),
        )
        for element in row.select(FIELDS)
    ]


def signature(row):
    return hashlib.sha256(
        json.dumps(content(row), ensure_ascii=False).encode()
    ).hexdigest()


def session_path(account, session):
    return "/browser?" + urlencode(
        dict(
            view="text",
            source="wechat",
            account=account,
            chat_kind="all",
            session=session,
            sort="newest",
            page=1,
        )
    )


def rich_before(base, folder):
    chosen = []
    visited = 0
    with closing(readonly(folder / "resource_references.sqlite3")) as refs:
        for (
            account,
            session,
        ) in base.execute("""SELECT account_key,conversation_id FROM baseline_sessions
            WHERE message_count BETWEEN 20 AND 98 AND account_key IN (SELECT 'account:' || value
            FROM json_each((SELECT value FROM index_info WHERE key='accounts'))) ORDER BY message_count DESC,conversation_id"""):
            if not refs.execute(
                """SELECT id FROM messages WHERE conversation_id=? AND
                (json_extract(provenance,'$.resource_reference.safe_title')>'' OR
                json_extract(provenance,'$.resource_reference.filename')>'') LIMIT 1""",
                (session,),
            ).fetchone():
                continue
            path = session_path(account, session)
            doc = load_page(path)
            visited += 1
            for article in doc.select("article[data-chat-message-id]"):
                if not article.select_one(RICH):
                    continue
                labels = [
                    form(n.get_text()) for n in article.select(".wechat-resource-label")
                ]
                if labels and all(
                    s
                    in (
                        "File",
                        "App message",
                        "Image",
                        "Voice message",
                        "Sticker",
                        "Video",
                        "Other message",
                    )
                    for s in labels
                ):
                    continue
                chosen.append(
                    {
                        "id": article["data-chat-message-id"],
                        "session": session,
                        "account": account,
                        "body_sha256": signature(article),
                        "path": path,
                    }
                )
                break
            if len(chosen) >= 2 or visited >= 6:
                break
    if not chosen:
        raise ValueError("No retained readable rich message was captured.")
    return chosen


def signed_parity(root, base, published, work=None):
    repository = WechatArchiveRepository(root)
    directory = repository.path.parent / "browser_cache"
    key, _ = _read_signing_key(directory / "signing.key")
    manifest = summary._read(directory, summary.MANIFEST, key)
    pin = manifest["pin"]
    if (
        pin != summary.account_summary_pin(root)
        or not pin["inputs"].get(str(published))
        or manifest["resource_status"] != "ready"
    ):
        raise ValueError(
            "The new fully verified account summaries have not been published."
        )
    holders = {}
    raw_after = {}
    for account in manifest["accounts"]:
        shard = summary._read(directory, summary._account_filename(account), key)
        if (
            shard["pin"] != pin
            or shard["account"] != account
            or not all(_valid_row(r) and r[2] == account for r in shard["rows"])
        ):
            raise ValueError(
                "An account shard disagrees with the signed current manifest."
            )
        deltas = summary._count_deltas(repository, shard["rows"])
        for r in shard["rows"]:
            raw_after[account, r[0]] = r[6]
            holders[account, r[0]] = (r[6] - deltas.get(r[0], 0), r[7], r[8])
    with closing(readonly(published)) as catalog:
        expected = {
            (account, session): n
            for account, session, n in catalog.execute(
                "SELECT c.account_key,m.conversation_id,count(*) FROM messages m JOIN conversations c "
                "ON c.id=m.conversation_id GROUP BY c.account_key,m.conversation_id"
            )
        }
    old_total = before_sessions = 0
    old_counts = {}
    regressions = {}
    stats = {}
    for acc, session, count, first, last in base.execute(
        "SELECT * FROM baseline_sessions"
    ):
        new = holders.get((acc, session))
        if (
            new is None
            or new[0] < count
            or first
            and (not new[1] or new[1] > first)
            or last
            and new[2] < last
        ):
            regressions.setdefault(acc, {})[session] = {
                "before": [count, first, last], "after": list(new) if new is not None else None,
            }
        old_counts[acc, session] = count
        old_total += count
        before_sessions += 1
        stats[acc] = stats.get(acc, 0) + count
    if (
        not set(stats) <= set(manifest["accounts"])
        or summary.account_summary_pin(root) != pin
    ):
        raise ValueError(
            "An account or source changed while reviewing signed summaries."
        )
    differences = [
        key
        for key in holders.keys() | expected.keys()
        if holders.get(key, (0,))[0] - old_counts.get(key, 0) != expected.get(key, 0)
    ]
    attribution = {}
    if work and (work / "signed-attribution-baseline.json").is_file():
        from scripts.attribute_wechat_ipad_counts import attribute_published_counts, write_attribution

        measures, detailed = attribute_published_counts(
            repository, published, base, pin, raw_after, holders, expected, work,
        )
        if summary.account_summary_pin(root) != pin:
            raise ValueError("The archive changed while attributing its signed count differences.")
        detailed["count_or_time_regressions"] = regressions
        write_attribution(work, detailed)
        attribution = {
            "sessions_with_unexplained_count_difference": measures["sessions_with_unexplained_count_difference"],
            "attribution": measures["totals"],
            "physical_overlap_sessions": measures["actual_overlap_sessions"],
            "input_pin_sha256": measures["input_pin_sha256"],
            "mac_conversations_with_negative_delta": measures["mac_conversations_with_negative_delta"],
        }
    if regressions:
        count = sum(len(sessions) for sessions in regressions.values())
        raise ValueError(f"Signed counts or time bounds regressed in {count} existing conversations.")
    return dict(
        sessions_differing_from_ipad_only=len(differences),
        **attribution,
        staged_new_messages=sum(expected.values()),
        before_sessions=before_sessions,
        after_sessions=len(holders),
        before_messages=old_total,
        after_messages=sum(n[0] for n in holders.values()),
        accounts_before=len(stats),
        accounts_after=len(manifest["accounts"]),
    )


def read_unchanged(witnesses):
    for old in witnesses:
        page = load_page(old["path"])
        row = page.find(id="wechat_message_" + old["id"])
        if row is None:
            page = load_page("/browser/wechat/messages/" + old["id"])
            row = page.find(id="wechat_message_" + old["id"])
        if row is None or signature(row) != old["body_sha256"]:
            raise ValueError("A retained rich message changed its rendered content.")


def candidate_rows(data, table, *, baseline=False):
    preferred = []
    categories = {
        "named_resource": """(COALESCE(json_extract(m.provenance,'$.resource_reference.safe_title'),'')!='' OR
             COALESCE(json_extract(m.provenance,'$.resource_reference.filename'),'')!='' OR
             COALESCE(json_extract(m.provenance,'$.resource_reference.channels_description'),'')!='' OR
             COALESCE(json_extract(m.provenance,'$.resource_reference.publisher_name'),'')!='')""",
        "app_text": "json_extract(m.provenance,'$.text_extraction_kind') IN ('app_text','text_appmsg')",
        "text": "json_extract(m.provenance,'$.text_extraction_kind')='plain_text'",
    }
    join = (
        "LEFT JOIN old.baseline_sessions b ON c.id=b.conversation_id AND c.account_key=b.account_key"
        if baseline
        else ""
    )
    size = (
        "c.message_count + COALESCE(b.message_count,0)"
        if baseline
        else "c.message_count"
    )
    for kind, predicate in categories.items():
        rows = data.execute(
            f"""SELECT m.id,m.text,m.provenance FROM {table} m JOIN conversations c ON c.id=m.conversation_id {join}
            WHERE {predicate} ORDER BY {size},c.id,m.time_sort LIMIT 24"""
        )
        for mid, body, raw in rows:
            proof = json.loads(raw)
            if kind == "named_resource":
                reference = proof["resource_reference"]
                if reference.get("kind") == "file":
                    label = _card_label(reference.get("filename"))
                else:
                    title, publisher = _app_card_text(reference)
                    label = publisher or (
                        title if title not in {"App message", "Chat history"} else ""
                    )
            else:
                label = body
            if label:
                preferred.append(
                    (mid, form(label), kind, proof["ipad_supplement"]["source_file"])
                )
                break

    return preferred


def changed_readback(published, previous):
    result = []
    with closing(readonly(published)) as data:
        data.execute(
            "ATTACH DATABASE ? AS old", (previous.as_uri() + "?mode=ro&immutable=1",)
        )
        for table in ("messages", "repairs"):
            sampled = candidate_rows(data, table, baseline=True)
            count = data.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
            if count and not sampled:
                raise ValueError(
                    f"The {table} scope has no supported readable HTTP sample."
                )
            for mid, expected, kind, source_file in sampled:
                account, session = data.execute(
                    f"SELECT c.account_key,c.id FROM {table} m JOIN conversations c ON c.id=m.conversation_id WHERE m.id=?",
                    (mid,),
                ).fetchone()
                page = load_page(session_path(account, session))
                row = page.find(id="wechat_message_" + mid)
                if row is None:
                    page = load_page("/browser/wechat/messages/" + mid)
                    row = page.find(id="wechat_message_" + mid)
                if row is None:
                    raise ValueError(
                        f"An iPad {table} sample is missing from its resolved page."
                    )
                visible = " ".join(s for _, _, s in content(row))
                archive_field = row.find("dt", string="Archive")
                archive_value = (
                    archive_field.find_next_sibling("dd") if archive_field else None
                )
                if archive_value is None or form(archive_value.get_text()) != form(
                    source_file
                ):
                    raise ValueError(
                        "The live message lost its iPad archive attribution."
                    )
                if expected not in visible:
                    raise ValueError(
                        f"An iPad {table} {kind} sample lost the expected visible text."
                    )
                result.append({"table": table, "kind": kind})
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("before", "after", "summary", "rendered"))
    parser.add_argument("--workstation", required=True, type=Path)
    parser.add_argument("--local-store", required=True, type=Path)
    args = parser.parse_args()
    work, root = args.workstation.resolve(), args.local_store.resolve()
    path = root / "messaging/wechat"
    published = path / FILENAME
    old = work / "http-rich-before.json"
    with closing(readonly(work / "existing-events.sqlite3")) as base:
        if args.mode == "before":
            if published.exists():
                raise ValueError(
                    "A pre-publication sample requires the original live view."
                )
            captures = rich_before(base, path)
            write_new(old, {"version": VERSION, "witnesses": captures})
            print(
                f"Captured {len(captures)} retained rich messages through the local application."
            )
            return
        report = {"version": VERSION}
        if args.mode in {"after", "summary"}:
            report["summary"] = signed_parity(root, base, published, work)
        if args.mode in {"after", "rendered"}:
            preserved = json.loads(old.read_bytes())["witnesses"]
            read_unchanged(preserved)
            report["unchanged_rich_witnesses"] = len(preserved)
            report["changed_witnesses"] = changed_readback(
                published, work / "existing-events.sqlite3"
            )
        target = work / ("readback-" + args.mode + ".json")
        if args.mode == "summary" and target.exists() and "input_pin_sha256" in report["summary"]:
            target = work / ("readback-summary-" + report["summary"]["input_pin_sha256"] + ".json")
        if not target.exists() or json.loads(target.read_bytes()) != report:
            write_new(target, report)
        print(
            json.dumps(
                {
                    **report,
                    "changed_witnesses": len(report.get("changed_witnesses", ())),
                },
                sort_keys=True,
            )
        )


if __name__ == "__main__":
    os.umask(0o077)
    main()
