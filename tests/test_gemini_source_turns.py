"""Offline Safari conversation transport, ancestry, and archive protection tests."""

# Code version: v1.1.0-codex.0

from contextlib import nullcontext
import hashlib
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.core import gemini_downloader as gemini
from app.core.chat_history_browser import query_chat_history
from app.core.config import CrawlConfig
from app.core.gemini_source_turns import (
    GeminiIncompleteSnapshotError,
    read_source_messages,
    source_additions,
)
from app.core.safari_automation import SafariPage
from app.core.state import TaskSnapshot, TaskState


LINK = gemini.GeminiConversationLink("test", "https://gemini.google.com/app/test", "Test")
CAPTURE = "2026-08-12T04:00:00Z"


def _turn(number, prompt="Question", answer="Answer"):
    parent = ["c_test", f"r_{number - 1}", f"rc_{number - 1}"] if number else ["c_test"]
    choice = f"rc_{number}"
    return [
        ["c_test", f"r_{number}"], parent, [[prompt]],
        [[["other", ["Alternative"]], [choice, [answer]]], None, None, choice],
        [1_780_555_237 + number, 123_000_000],
    ]


def _read(*pages):
    sequence = iter(pages)
    return read_source_messages(
        "test", lambda cursor: [next(sequence)], gemini._normalize_gemini_rpc_timestamp, lambda: False,
    )


class _OfflineSafari(SafariPage):
    """Transport with no navigation, DOM messages, credentials, or real browser."""

    def __init__(self, pages):
        self.pages = pages
        self.calls = []
        self.sizes = []
        self.waits = []

    def wait_for_timeout(self, milliseconds):
        self.waits.append(milliseconds)

    def evaluate(self, expression, argument=None):
        if isinstance(argument, dict) and "conversationId" in argument:
            self.calls.append((argument["conversationId"], argument["cursor"]))
            self.sizes.append(argument["pageSize"])
            page = self.pages[argument["cursor"]]
            response = [["wrb.fr", "hNvQHb", json.dumps(page, ensure_ascii=False)]]
            self.body = json.dumps(response, ensure_ascii=False).encode("utf-16-le")
            return {"started": True}
        if isinstance(argument, dict) and "start" in argument:
            start = argument["start"] * 2
            return self.body[start:start + argument["length"] * 2].decode(
                "utf-16-le", errors="surrogatepass",
            )
        return {"state": "done", "ok": True, "length": len(self.body) // 2}


def _run(monkeypatch, tmp_path, page, should_stop=lambda: False, *, links=(LINK,), recheck=None):
    context = SimpleNamespace(pages=[page])

    def launch(config):
        return nullcontext((context, SimpleNamespace(label="Safari")))

    monkeypatch.setattr(gemini, "launch_gemini_browser_context", launch)
    monkeypatch.setattr(gemini, "collect_gemini_conversation_links", lambda *args: list(links))
    monkeypatch.setattr(gemini, "inspect_gemini_bot_check", lambda page: {"detected": False})
    monkeypatch.setattr(gemini, "_prepare_gemini_page_for_rendering", lambda page: None)
    monkeypatch.setattr(gemini, "_wait_for_gemini_ready", lambda page: {})
    monkeypatch.setattr(gemini, "goto_with_retry", Mock(side_effect=AssertionError("Unexpected navigation")))
    return gemini.sync_gemini_history(
        TaskState("test", TaskSnapshot), CrawlConfig(gemini_browser="safari"),
        should_stop, tmp_path, recheck_checkpoint_sha256=recheck,
    )


def test_safari_reads_both_pages_without_rendered_messages(monkeypatch, tmp_path):
    first = _turn(0, "Question\u2028with a line break", "Selected \U0001f680")
    second = _turn(1, "Follow-up", "Reply")
    page = _OfflineSafari({None: [[second], "older"], "older": [[first], None]})
    monkeypatch.setattr(gemini, "GEMINI_RPC_RESPONSE_SLICE_CHARS", 1)
    result = _run(monkeypatch, tmp_path, page)
    assert page.calls == [("test", None), ("test", "older")]
    assert sum(page.waits) >= 2 * CrawlConfig().gemini_scroll_pause_seconds * 1_000
    assert result.new_messages == 4 and result.failed_conversations == 0
    path = gemini.gemini_history_path(tmp_path)
    rows = gemini.GeminiHistoryStore(path).rows
    assert [r["content_text"] for r in rows] == [
        "Question\u2028with a line break", "Selected \U0001f680", "Follow-up", "Reply",
    ]
    assert [r["turn_index"] for r in rows] == [0, 0, 1, 1]
    assert rows[0]["last_seen_at"] == "2026-06-04T06:40:37.123000Z"
    before = path.read_bytes()
    again = _run(monkeypatch, tmp_path, page)
    assert again.new_messages == 0 and again.unchanged_conversations == 1
    assert path.read_bytes() == before


@pytest.mark.parametrize("problem", [
    "foreign", "foreign_parent", "wrong_parent", "other_branch", "duplicate_choice",
    "missing_choice", "invalid_timestamp", "reversed", "truncated", "repeated",
    "repeated_cursor", "empty_continuation", "invalid_cursor", "unexpected_parts",
])
def test_ambiguous_or_partial_source_cannot_be_committed(problem):
    newest, oldest = _turn(1), _turn(0)
    pages = [[[newest], "older"], [[oldest], None]]
    if problem == "foreign":
        oldest[0][0] = "c_foreign"
    elif problem == "foreign_parent":
        newest[1][0] = "c_foreign"
    elif problem == "wrong_parent":
        newest[1][1] = "missing"
    elif problem == "other_branch":
        newest[1][2] = "other"
    elif problem == "duplicate_choice":
        oldest[3][0].append(oldest[3][0][1])
    elif problem == "missing_choice":
        oldest[3][3] = "unknown"
    elif problem == "invalid_timestamp":
        newest[4] = None
    elif problem == "reversed":
        oldest[4] = newest[4]
    elif problem == "truncated":
        pages[0][1] = None
    elif problem == "repeated":
        pages[1][0] = [newest]
    elif problem == "repeated_cursor":
        pages[1][1] = "older"
    elif problem == "empty_continuation":
        pages[1][0] = []
    elif problem == "invalid_cursor":
        pages[1][1] = 42
    else:
        oldest[3][0][1][1].append("Another body")
    with pytest.raises(GeminiIncompleteSnapshotError):
        _read(*pages)


def test_stop_after_first_page_does_not_publish_or_advance(monkeypatch, tmp_path):
    page = _OfflineSafari({None: [[_turn(1)], "older"]})
    result = _run(monkeypatch, tmp_path, page, should_stop=lambda: bool(page.calls))
    assert result.stopped and result.processed_conversations == 0
    assert not gemini.gemini_history_path(tmp_path).exists()


def test_manifest_recheck_reads_cached_conversations_and_rejects_changed_lists(monkeypatch, tmp_path):
    page = _OfflineSafari({None: [[_turn(0)], None]})
    assert _run(monkeypatch, tmp_path, page).new_messages == 2
    checkpoint = gemini.gemini_discovery_checkpoint_path(tmp_path)
    digest = hashlib.sha256(checkpoint.read_bytes()).hexdigest()
    page = _OfflineSafari({None: [[_turn(1), _turn(0)], None]})
    result = _run(monkeypatch, tmp_path, page, links=(), recheck=digest)
    assert result.processed_conversations == 1 and result.new_messages == 2
    assert page.calls == [("test", None)]
    assert hashlib.sha256(checkpoint.read_bytes()).hexdigest() == digest
    gemini.save_gemini_discovery_checkpoint([LINK, LINK], tmp_path)
    for rejected in (digest, hashlib.sha256(checkpoint.read_bytes()).hexdigest(), ""):
        with pytest.raises(RuntimeError, match="discovery checkpoint"):
            _run(monkeypatch, tmp_path, page, recheck=rejected)
    assert page.calls == [("test", None)]


def test_unreadable_reply_fails_instead_of_becoming_an_empty_success(monkeypatch, tmp_path):
    page = _OfflineSafari({None: None})
    result = _run(monkeypatch, tmp_path, page)
    assert result.failed_conversations == 1
    assert result.new_messages == 0 and not gemini.gemini_history_path(tmp_path).exists()


def test_three_empty_pages_stop_before_a_fourth_read(monkeypatch, tmp_path):
    page = _OfflineSafari({None: [[], None]})
    links = [
        gemini.GeminiConversationLink(str(i), f"https://gemini.google.com/app/{i}", "Test")
        for i in range(4)
    ]
    with pytest.raises(RuntimeError, match="Three consecutive Gemini reads failed"):
        _run(monkeypatch, tmp_path, page, links=links)
    assert page.calls == [("0", None), ("1", None), ("2", None)]
    assert not gemini.gemini_history_path(tmp_path).exists()


@pytest.mark.parametrize("mode", ["retained", "new_text", "no_prefix", "changed_recheck", "no_cache"])
def test_terminal_suffix_is_always_read_only(monkeypatch, tmp_path, mode):
    store = gemini.GeminiHistoryStore(gemini.gemini_history_path(tmp_path))
    source = _read([[_turn(2), _turn(1), _turn(0)]])
    if mode != "no_cache":
        if mode == "no_prefix":
            source = [{**row, "message_index": i} for i, row in enumerate(source[2:])]
        if mode == "new_text":
            source = source[:-2]
        store.replace_conversation(LINK, source, CAPTURE)
        store.save()
    old = store.path.read_bytes() if store.path.exists() else None

    class TwoReads(_OfflineSafari):
        def evaluate(self, expression, argument=None):
            if isinstance(argument, dict) and argument.get("pageSize") == 30 and mode == "changed_recheck":
                self.pages[None] = [[_turn(2, answer="Changed during pagination")], "older"]
            return super().evaluate(expression, argument)

    page = TwoReads({None: [[_turn(2)], "older"], "older": [[_turn(1)], None]})
    result = _run(monkeypatch, tmp_path, page)
    assert page.sizes == [50, 50, 30, 30]
    assert result.new_messages == result.unchanged_conversations == 0
    assert result.retained_prefixes == int(mode == "retained")
    assert result.failed_conversations == int(mode != "retained")
    assert (store.path.read_bytes() if store.path.exists() else None) == old


def test_text_excludes_media_placeholders_and_preserves_partial_turn_positions():
    media = "https://googleusercontent.com/image_generation_content/0"
    assert _read([[_turn(0, "", media)]]) == []
    with pytest.raises(GeminiIncompleteSnapshotError):
        _read([[_turn(0, "", "")]])
    messages = _read([[_turn(1, "", "Caption"), _turn(0, "Draw", media)]])
    assert [(m["turn_index"], m["content_text"]) for m in messages] == [(0, "Draw"), (1, "Caption")]


@pytest.mark.parametrize("rendered", ["Question\n\nQuestion", "Ques… Question"])
def test_append_after_legacy_rendering_and_takeout_variants(tmp_path, rendered):
    store = gemini.GeminiHistoryStore(gemini.gemini_history_path(tmp_path))
    original = _read([[_turn(0, rendered, "Rendered answer")]])
    original.append({
        **original[1], "message_index": 2, "author_label": "Gemini (Takeout variant)",
        "content_text": "Takeout answer", "message_timestamp": "2026-06-04T06:40:37Z",
    })
    store.replace_conversation(LINK, original, CAPTURE)
    before = store.rows
    incoming = _read([[_turn(1, "New", "New answer"), _turn(0)]])
    assert store.commit_snapshot(LINK, incoming, CAPTURE, source_verified=True) == (2, False)
    persisted = gemini.GeminiHistoryStore(store.path).rows
    assert persisted[:3] == before
    assert [m["content_text"] for m in persisted[3:]] == ["New", "New answer"]
    assert source_additions(persisted, incoming, CAPTURE) == []
    with pytest.raises(GeminiIncompleteSnapshotError):
        source_additions(persisted, _read([[_turn(0)]]), CAPTURE)
    with pytest.raises(GeminiIncompleteSnapshotError):
        source_additions(before, _read([[_turn(0, "Changed prompt")]]), CAPTURE)
    with pytest.raises(GeminiIncompleteSnapshotError):
        conflict = [{**before[0], "content_text": "Different… Question"}, *before[1:]]
        source_additions(conflict, incoming, CAPTURE)


def test_verified_gap_keeps_old_keys_and_both_occurrences_of_a_prompt(tmp_path):
    store = gemini.GeminiHistoryStore(gemini.gemini_history_path(tmp_path))
    complete = _read([[
        _turn(2, "Repeated", "Later"), _turn(1, "Repeated", "Earlier"), _turn(0),
    ]])
    partial = [
        {**m, "message_index": index}
        for index, m in enumerate(complete[:2] + complete[-2:])
    ]
    store.replace_conversation(LINK, partial, CAPTURE)
    before = store.rows
    assert store.commit_snapshot(LINK, complete, CAPTURE, source_verified=True) == (2, False)
    assert store.rows[:4] == before
    assert store.commit_snapshot(LINK, complete, CAPTURE, source_verified=True) == (0, True)
    detail = query_chat_history(tmp_path, source="gemini", session="gemini:test")
    assert [m.message_index for m in detail.items] == [0, 1, 4, 5, 2, 3]
    search = query_chat_history(tmp_path, source="gemini", session="gemini:test", query="Repeated")
    assert [m.message_index for m in search.items] == [4, 2]
    with pytest.raises(GeminiIncompleteSnapshotError):
        source_additions(before, complete[:-2], CAPTURE)


def test_commit_failure_cannot_count_a_retry_as_cached(tmp_path, monkeypatch):
    store = gemini.GeminiHistoryStore(gemini.gemini_history_path(tmp_path))
    incoming = _read([[_turn(0)]])
    with monkeypatch.context() as context:
        context.setattr(store, "save", Mock(side_effect=OSError("disk full")))
        with pytest.raises(OSError):
            store.commit_snapshot(LINK, incoming, CAPTURE, source_verified=True)
    assert not store.rows and not store.path.exists()
    assert store.commit_snapshot(LINK, incoming, CAPTURE, source_verified=True) == (2, False)
    assert gemini.GeminiHistoryStore(store.path).rows == store.rows


def test_legacy_undated_turns_need_distinct_ordered_prompts_and_preserve_unknowns(tmp_path):
    store = gemini.GeminiHistoryStore(gemini.gemini_history_path(tmp_path))
    source = _read([[_turn(1, "Second"), _turn(0, "First")]])
    rendered = [{**m, "message_timestamp": "", "content_html": "<p>Rendered</p>"} for m in source]
    store.replace_conversation(LINK, rendered, CAPTURE)
    before = store.rows
    assert store.commit_snapshot(LINK, source, CAPTURE, source_verified=True) == (0, True)
    assert all(m["last_seen_at"] == CAPTURE for m in store.rows)
    for bad in (
        _read([[_turn(1, "First"), _turn(0, "Second")]]),
        _read([[_turn(1, "First"), _turn(0, "First")]]),
        _read([[_turn(2, "Second"), _turn(1, "Unanchored"), _turn(0, "First")]]),
    ):
        with pytest.raises(GeminiIncompleteSnapshotError):
            store.commit_snapshot(LINK, bad, CAPTURE, source_verified=True)
    assert store.rows == before
    with_variant = [*before, {
        **before[-1], "author_label": "Gemini (Takeout variant)",
        "message_index": 4, "last_seen_at": source[-1]["message_timestamp"],
    }]
    assert source_additions(with_variant, source, CAPTURE) == []


def test_descending_legacy_times_require_prompt_proof_and_preserve_original_rows(tmp_path):
    store = gemini.GeminiHistoryStore(gemini.gemini_history_path(tmp_path))
    source = _read([[_turn(2, "Last"), _turn(1, "First"), _turn(0, "First")]])
    old = [
        {**m, "message_index": i, "content_html": "<p>Rendered</p>",
         "message_timestamp": source[-1 if i < 2 else 0]["message_timestamp"]}
        for i, m in enumerate(source[:2] + source[-2:])
    ]
    store.replace_conversation(LINK, old, CAPTURE)
    before = store.rows
    with pytest.raises(GeminiIncompleteSnapshotError):
        source_additions(before, _read([[_turn(2, "Last"), _turn(1), _turn(0, "Other")]]), CAPTURE)
    assert store.commit_snapshot(LINK, source, CAPTURE, source_verified=True) == (2, False)
    assert store.rows[:4] == before
    assert store.commit_snapshot(LINK, source, CAPTURE, source_verified=True) == (0, True)
    detail = query_chat_history(tmp_path, source="gemini", session="gemini:test")
    assert [m.message_index for m in detail.items] == [0, 1, 4, 5, 2, 3]
