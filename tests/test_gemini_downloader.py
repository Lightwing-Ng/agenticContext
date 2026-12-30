"""Focused tests for Gemini session history SQLite persistence."""

# Code version: v1.14.2-codex.0

from __future__ import annotations

import json
import math
import re
from contextlib import nullcontext
from pathlib import Path
import time
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlencode

import pytest
from playwright.sync_api import Browser

from tests import test_sidebar_e2e

from app.core.browser_sessions import TRANSIENT_BROWSER_ERROR_MARKERS
from app.core.gemini_downloader import (
    GEMINI_TRANSIENT_NAVIGATION_MARKERS,
    GeminiConversationLink,
    GeminiHistoryStore,
    GeminiIncompleteSnapshotError,
    GeminiNoCacheableMessagesError,
    _build_gemini_history_rpc_page_request,
    _decode_gemini_history_rpc_payloads,
    _fetch_gemini_conversation_rpc_payloads,
    _gemini_message_timestamps_from_captured_responses,
    _gemini_message_timestamps_from_rpc_payloads,
    _gemini_links_and_cursor_from_rpc_payload,
    _open_gemini_sidebar,
    _prepare_gemini_page_for_rendering,
    _read_gemini_conversation_links,
    _scroll_gemini_conversation_navigation,
    _wait_for_gemini_ready,
    build_gemini_initial_snapshot,
    gemini_discovery_checkpoint_path,
    gemini_conversation_id,
    gemini_history_path,
    inspect_gemini_bot_check,
    inspect_gemini_session,
    is_gemini_conversation_url,
    normalize_gemini_conversation_url,
    load_gemini_discovery_checkpoint,
    save_gemini_discovery_checkpoint,
    sync_gemini_history,
    wait_for_gemini_bot_check_clear,
    collect_gemini_conversation_links,
)
from app.core.config import CrawlConfig
from app.core.state import TaskSnapshot, TaskState
from app.core.llm_sqlite import read_sqlite_schema
from app.core.resource_persistence import GEMINI_HISTORY_SCHEMA, read_resource_rows
from app.core.safari_automation import SafariPage


disposable_browser = test_sidebar_e2e.disposable_browser


def test_gemini_navigation_reuses_the_shared_transient_error_contract() -> None:
    assert GEMINI_TRANSIENT_NAVIGATION_MARKERS is TRANSIENT_BROWSER_ERROR_MARKERS
    assert "ERR_CONNECTION_TIMED_OUT" in GEMINI_TRANSIENT_NAVIGATION_MARKERS


def _messages(user_text: str = "Hello", assistant_text: str = "Hi there") -> list[dict[str, object]]:
    return [
        {
            "conversation_title": "Demo chat",
            "turn_index": 0,
            "message_index": 0,
            "role": "user",
            "author_label": "You",
            "content_text": user_text,
            "content_html": f"<p>{user_text}</p>",
            "source_links": [],
            "model_label": "",
        },
        {
            "conversation_title": "Demo chat",
            "turn_index": 0,
            "message_index": 1,
            "role": "assistant",
            "author_label": "Gemini",
            "content_text": assistant_text,
            "content_html": f"<p>{assistant_text}</p>",
            "source_links": ["https://example.com/source", "https://example.com/source"],
            "model_label": "Gemini Flash",
        },
    ]


def test_open_gemini_sidebar_expands_the_independent_recents_list() -> None:
    class Page:
        def __init__(self) -> None:
            self.scripts: list[str] = []
            self.waits: list[int] = []
            self.responses = [
                True,
                {"buttonFound": True, "expanded": False, "links": 0},
                {"buttonFound": True, "expanded": True, "links": 30},
            ]

        def evaluate(self, script):
            self.scripts.append(script)
            return self.responses.pop(0)

        def wait_for_timeout(self, milliseconds):
            self.waits.append(milliseconds)

    page = Page()

    _open_gemini_sidebar(page)

    assert len(page.scripts) == 3
    assert "open sidebar" in page.scripts[0]
    assert "chats-expandable-section" in page.scripts[1]
    assert "recentsButton" in page.scripts[2]
    assert page.waits == [1_000, 500]


def test_gemini_history_rpc_response_exposes_links_and_cursor() -> None:
    payload = [
        None,
        "next-page-token",
        [
            ["c_abc123", "First session"],
            ["c_def456", "Second session"],
        ],
    ]
    body = json.dumps([["wrb.fr", "MaZiqc", json.dumps(payload)]])

    decoded = _decode_gemini_history_rpc_payloads(body)
    links, cursor = _gemini_links_and_cursor_from_rpc_payload(decoded[0])

    assert cursor == "next-page-token"
    assert links == [
        GeminiConversationLink("abc123", "https://gemini.google.com/app/abc123", "First session"),
        GeminiConversationLink("def456", "https://gemini.google.com/app/def456", "Second session"),
    ]


def test_gemini_conversation_rpc_response_exposes_source_turn_timestamps() -> None:
    payload = [
        [
            [
                ["c_conversation", "r_user"],
                ["c_conversation", "r_assistant"],
                [["Question", None, None, None, [[]]]],
                [["r_assistant", ["Answer"]]],
                [1_780_555_237, 509_580_00],
            ],
            [
                ["c_conversation", "r_user_2"],
                ["c_conversation", "r_assistant_2"],
                [["Question 2", None, None, None, [[]]]],
                [["r_assistant_2", ["Answer 2"]]],
                [1_780_554_365, 682_736_000],
            ],
        ],
        None,
        None,
        "continuation",
    ]

    timestamps = _gemini_message_timestamps_from_rpc_payloads([payload], "conversation")

    assert timestamps == {
        0: "2026-06-04T06:26:05.682736Z",
        1: "2026-06-04T06:40:37.050958Z",
    }


@pytest.mark.parametrize("missing_timestamp", ([], [None], [["invalid"]]))
def test_gemini_rpc_turn_order_keeps_missing_timestamp_positions(
    missing_timestamp: list,
) -> None:
    newest = [["c_conversation", "r_newest"], [], [], [], [1_780_555_237, 0]]
    missing = [["c_conversation", "r_missing"], [], [], [], *missing_timestamp]
    oldest = [["c_conversation", "r_oldest"], [], [], [], [1_780_554_365, 0]]
    foreign = [["c_other", "r_other"], [], [], [], [1_780_555_000, 0]]

    timestamps = _gemini_message_timestamps_from_rpc_payloads(
        [[[newest, missing, foreign, oldest]]], "conversation"
    )

    assert timestamps == {
        0: "2026-06-04T06:26:05Z",
        2: "2026-06-04T06:40:37Z",
    }


def test_captured_conversation_rpc_decodes_the_conversation_envelope() -> None:
    payload = [[[
        ["c_conversation", "r_user"],
        ["c_conversation", "r_assistant"],
        [["Question"]],
        [["r_assistant", ["Answer"]]],
        [1_780_555_237, 50_958_000],
    ]]]
    body = json.dumps([["wrb.fr", "hNvQHb", json.dumps(payload)]])
    response = SimpleNamespace(
        url="https://gemini.google.com/_/BardChatUi/data/batchexecute?rpcids=hNvQHb",
        text=lambda: body,
    )

    assert _gemini_message_timestamps_from_captured_responses(
        [response], "conversation"
    ) == {0: "2026-06-04T06:40:37.050958Z"}
    assert _decode_gemini_history_rpc_payloads(body) == []


def test_safari_conversation_rpc_decodes_its_chunked_response() -> None:
    payload = [[[
        ["c_conversation", "r_user"],
        ["c_conversation", "r_assistant"],
        [["Question"]],
        [["r_assistant", ["Answer"]]],
        [1_780_555_237, 50_958_000],
    ]]]
    body = json.dumps([["wrb.fr", "hNvQHb", json.dumps(payload)]])

    class Page(SafariPage):
        def __init__(self) -> None:
            self.chunk_reads = 0

        def evaluate(self, expression: str, argument=None):
            if isinstance(argument, dict) and "conversationId" in argument:
                return {"started": True}
            if "text.slice(start, start + length)" in expression:
                self.chunk_reads += 1
                return body[argument["start"]:argument["start"] + argument["length"]]
            return {"state": "done", "ok": True, "status": 200, "length": len(body)}

        def wait_for_timeout(self, _milliseconds: int) -> None:
            return None

    page = Page()
    conversation = GeminiConversationLink(
        "conversation", "https://gemini.google.com/app/conversation", "Conversation"
    )
    with patch("app.core.gemini_downloader.GEMINI_RPC_RESPONSE_SLICE_CHARS", 40):
        assert _fetch_gemini_conversation_rpc_payloads(page, conversation) == [payload]
    assert page.chunk_reads > 1


def test_safari_conversation_rpc_uses_current_google_token_and_target_source_path() -> None:
    class Page(SafariPage):
        def __init__(self) -> None:
            self.scripts: list[str] = []

        def evaluate(self, expression: str, argument=None):
            self.scripts.append(expression)
            if isinstance(argument, dict) and "conversationId" in argument:
                return {"started": True}
            return {"state": "done", "ok": True, "status": 200, "length": 0, "error": ""}

        def wait_for_timeout(self, _milliseconds: int) -> None:
            return None

    page = Page()
    conversation = GeminiConversationLink(
        "conversation-source-time",
        "https://gemini.google.com/app/conversation-source-time",
        "Source time",
    )

    assert _fetch_gemini_conversation_rpc_payloads(page, conversation) == []
    assert "window.WIZ_global_data?.SNlM0e" in page.scripts[0]
    assert "endpoint.searchParams.set('source-path', '/app/' + conversationId)" in page.scripts[0]


def test_gemini_history_rpc_next_page_preserves_auth_fields() -> None:
    batch = [[["MaZiqc", "[39,null,[0,null,1]]", None, "generic"]]]
    request = SimpleNamespace(
        url=(
            "https://gemini.google.com/_/BardChatUi/data/batchexecute"
            "?rpcids=MaZiqc&_reqid=123"
        ),
        post_data=urlencode({"f.req": json.dumps(batch), "at": "csrf-token"}),
    )

    url, body = _build_gemini_history_rpc_page_request(request, "cursor-value")
    fields = parse_qs(body)
    updated_batch = json.loads(fields["f.req"][0])

    assert "rpcids=MaZiqc" in url
    assert "_reqid=123" in url
    assert fields["at"] == ["csrf-token"]
    assert json.loads(updated_batch[0][0][1]) == [1_000, "cursor-value", [0, None, 1]]


def test_gemini_discovery_checkpoint_round_trips_and_rejects_stale_data(
    tmp_path: Path,
) -> None:
    links = [
        GeminiConversationLink(
            "abc123",
            "https://gemini.google.com/app/abc123",
            "First session",
        ),
        GeminiConversationLink(
            "def456",
            "https://gemini.google.com/app/def456",
            "Second session",
        ),
    ]

    checkpoint_path = save_gemini_discovery_checkpoint(links, tmp_path)

    assert checkpoint_path == gemini_discovery_checkpoint_path(tmp_path)
    assert load_gemini_discovery_checkpoint(tmp_path) == links
    with patch(
        "app.core.gemini_downloader.time.time",
        return_value=checkpoint_path.stat().st_mtime + 86_401,
    ):
        assert load_gemini_discovery_checkpoint(tmp_path) == []


def test_gemini_discovery_checkpoint_ignores_unreadable_data(tmp_path: Path) -> None:
    checkpoint_path = gemini_discovery_checkpoint_path(tmp_path)
    checkpoint_path.parent.mkdir(parents=True)
    checkpoint_path.write_text("not json", encoding="utf-8")

    assert load_gemini_discovery_checkpoint(tmp_path) == []



def test_gemini_conversation_urls_are_canonical_and_host_scoped() -> None:
    source = "https://gemini.google.com/app/abc_123?utm_source=test#fragment"

    assert normalize_gemini_conversation_url(source) == "https://gemini.google.com/app/abc_123"
    assert gemini_conversation_id(source) == "abc_123"
    assert is_gemini_conversation_url(source)
    assert not is_gemini_conversation_url("https://example.com/app/abc_123")
    assert not is_gemini_conversation_url("https://gemini.google.com/app")


def test_gemini_history_store_atomically_merges_and_replaces_conversations(tmp_path: Path) -> None:
    path = gemini_history_path(tmp_path)
    first = GeminiConversationLink("conversation-a", "https://gemini.google.com/app/conversation-a", "Demo chat")
    second = GeminiConversationLink("conversation-b", "https://gemini.google.com/app/conversation-b", "Second chat")
    store = GeminiHistoryStore(path)

    added, unchanged = store.replace_conversation(first, _messages(), "2026-08-12T05:00:00Z")
    assert added == 2
    assert not unchanged
    store.save()

    rows = read_resource_rows(path)
    assert read_sqlite_schema(path).equals(GEMINI_HISTORY_SCHEMA)
    assert len(rows) == 2
    assert rows[1]["source_links"] == ["https://example.com/source"]

    reloaded = GeminiHistoryStore(path)
    added, unchanged = reloaded.replace_conversation(first, _messages(), "2026-08-12T06:00:00Z")
    assert added == 0
    assert unchanged
    reloaded.replace_conversation(second, _messages("Question", "Answer"), "2026-08-12T06:00:00Z")
    reloaded.save()

    final_store = GeminiHistoryStore(path)
    assert final_store.cached_conversations == 2
    assert final_store.cached_messages == 4
    assert final_store.cached_conversation_ids == {"conversation-a", "conversation-b"}
    first_rows = [row for row in final_store.rows if row["conversation_id"] == "conversation-a"]
    assert {row["first_seen_at"] for row in first_rows} == {"2026-08-12T05:00:00Z"}
    assert {row["last_seen_at"] for row in first_rows} == {"2026-08-12T05:00:00Z"}

    added, unchanged = final_store.replace_conversation(
        first,
        [_messages("Edited question", "unused")[0]],
        "2026-08-12T07:00:00Z",
    )
    final_store.save()
    assert added == 1
    assert not unchanged
    assert final_store.cached_conversations == 2
    assert final_store.cached_messages == 3


def test_gemini_history_store_prefers_source_timestamp_over_capture_time(tmp_path: Path) -> None:
    store = GeminiHistoryStore(gemini_history_path(tmp_path))
    conversation = GeminiConversationLink(
        "conversation-source-time",
        "https://gemini.google.com/app/conversation-source-time",
        "Source time",
    )
    messages = _messages()
    messages[0]["message_timestamp"] = "2026-06-04T06:40:37.050958Z"
    messages[1]["message_timestamp"] = "2026-06-04T06:40:37.050958Z"

    store.replace_conversation(conversation, messages, "2026-08-15T17:38:42Z")

    assert {row["last_seen_at"] for row in store.rows} == {"2026-06-04T06:40:37.050958Z"}


def _browser_snapshot(*turns: tuple[str, str]) -> list[dict[str, object]]:
    messages = []
    for turn, (question, answer) in enumerate(turns):
        for message in _messages(question, answer):
            message.update(
                turn_index=turn,
                message_index=len(messages),
                message_timestamp=f"2026-06-04T06:40:{10 + turn:02d}Z",
            )
            messages.append(message)
    return messages


@pytest.mark.parametrize("kind", ("short_prefix", "same_length_conflict", "reordered", "shifted_repeat"))
def test_gemini_browser_snapshot_preserves_conflicting_cached_rows(tmp_path: Path, kind: str) -> None:
    path = gemini_history_path(tmp_path)
    conversation = GeminiConversationLink("protected", "https://gemini.google.com/app/protected", "Protected")
    store = GeminiHistoryStore(path)
    baseline = _browser_snapshot(("Repeated prompt", "Same answer"), ("Repeated prompt", "Same answer"))
    store.replace_conversation(conversation, baseline, "2026-08-12T05:00:00Z")
    other = GeminiConversationLink("other", "https://gemini.google.com/app/other", "Other")
    store.replace_conversation(other, _messages(), "2026-08-12T05:00:00Z")
    store.save()
    before = path.read_bytes()
    rows = store.rows
    incoming = [dict(message) for message in baseline]
    if kind == "short_prefix":
        incoming = incoming[:2]
    elif kind == "same_length_conflict":
        incoming[0]["content_text"] = "Edited question"
    elif kind == "reordered":
        incoming[0], incoming[1] = incoming[1], incoming[0]
        for index, message in enumerate(incoming):
            message["message_index"] = index
    else:
        for message in incoming:
            message["message_timestamp"] = "2026-06-04T06:41:00Z"
    reloaded = GeminiHistoryStore(path)
    with pytest.raises(GeminiIncompleteSnapshotError):
        reloaded.cache_browser_snapshot(conversation, incoming, "2026-08-12T06:00:00Z")
    assert reloaded.rows == rows
    assert path.read_bytes() == before


def test_gemini_browser_snapshot_appends_without_rewriting_old_fields(tmp_path: Path) -> None:
    path = gemini_history_path(tmp_path)
    conversation = GeminiConversationLink("append", "https://gemini.google.com/app/append", "Original title")
    store = GeminiHistoryStore(path)
    original = _browser_snapshot(("Repeated prompt", "Same answer"), ("Repeated prompt", "Same answer"))
    store.replace_conversation(conversation, original, "2026-08-12T05:00:00Z")
    store.save()
    before = store.rows
    incoming = _browser_snapshot(
        ("Repeated prompt", "Same answer"), ("Repeated prompt", "Same answer"), ("New question", "New answer"),
    )
    for message in incoming:
        message.update(conversation_title="New title", content_html="<div>Changed rendering</div>")
    reloaded = GeminiHistoryStore(path)
    assert reloaded.cache_browser_snapshot(conversation, incoming, "2026-08-12T06:00:00Z") == (2, False)
    reloaded.save()
    persisted = GeminiHistoryStore(path).rows
    assert persisted[:len(before)] == before
    assert [row["content_text"] for row in persisted[-2:]] == ["New question", "New answer"]
    assert len(persisted) == 6
    assert reloaded.cache_browser_snapshot(conversation, incoming, "2026-08-12T07:00:00Z") == (0, True)
    assert reloaded.rows == persisted


@pytest.mark.parametrize("kind", ("old_missing", "new_missing", "capture_fallback", "same_second_turn"))
def test_gemini_browser_extension_requires_trustworthy_timestamps(tmp_path: Path, kind: str) -> None:
    path = gemini_history_path(tmp_path)
    conversation = GeminiConversationLink("time", "https://gemini.google.com/app/time", "Time")
    original = _browser_snapshot(("Question", "Answer"))
    if kind == "capture_fallback":
        for message in original:
            message.pop("message_timestamp")
    store = GeminiHistoryStore(path)
    store.replace_conversation(conversation, original, "2026-08-12T05:00:00Z")
    before = store.rows
    incoming = _browser_snapshot(("Question", "Answer"), ("New question", "New answer"))
    if kind == "old_missing":
        incoming[0].pop("message_timestamp")
    elif kind == "new_missing":
        incoming[-1].pop("message_timestamp")
    elif kind == "capture_fallback":
        for message in incoming[:2]:
            message["message_timestamp"] = "2026-08-12T05:00:00Z"
    else:
        for message in incoming[2:]:
            message["message_timestamp"] = incoming[0]["message_timestamp"]
    with pytest.raises(GeminiIncompleteSnapshotError):
        store.cache_browser_snapshot(conversation, incoming, "2026-08-12T06:00:00Z")
    assert store.rows == before


def test_gemini_browser_identical_snapshot_without_time_is_a_noop(tmp_path: Path) -> None:
    path = gemini_history_path(tmp_path)
    conversation = GeminiConversationLink("unchanged", "https://gemini.google.com/app/unchanged", "Unchanged")
    store = GeminiHistoryStore(path)
    store.replace_conversation(conversation, _messages(), "2026-08-12T05:00:00Z")
    before = store.rows
    assert store.cache_browser_snapshot(conversation, _messages(), "2026-08-12T06:00:00Z") == (0, True)
    assert store.rows == before


def test_gemini_browser_new_session_can_be_cached_without_timestamps(tmp_path: Path) -> None:
    conversation = GeminiConversationLink("new", "https://gemini.google.com/app/new", "New")
    store = GeminiHistoryStore(gemini_history_path(tmp_path))
    assert store.cache_browser_snapshot(conversation, _messages(), "2026-08-12T05:00:00Z") == (2, False)
    assert store.cached_messages == 2


def test_gemini_sync_reports_preserved_snapshot_as_incomplete(tmp_path: Path) -> None:
    path = gemini_history_path(tmp_path)
    conversation = GeminiConversationLink("long", "https://gemini.google.com/app/long", "Long")
    store = GeminiHistoryStore(path)
    messages = _browser_snapshot(("Old question", "Old answer"), ("New question", "New answer"))
    store.replace_conversation(conversation, messages, "2026-08-12T05:00:00Z")
    store.save()
    before = path.read_bytes()
    page = SimpleNamespace(wait_for_timeout=lambda _milliseconds: None)
    state = TaskState("test")
    with patch.multiple(
        "app.core.gemini_downloader",
        launch_gemini_browser_context=Mock(return_value=nullcontext((
            SimpleNamespace(pages=[page]), SimpleNamespace(label="Synthetic browser"),
        ))),
        collect_gemini_conversation_links=Mock(return_value=[conversation]),
        _attach_gemini_conversation_rpc_capture=Mock(return_value=[]),
        goto_with_retry=Mock(),
        _prepare_gemini_page_for_rendering=Mock(),
        wait_for_gemini_bot_check_clear=Mock(return_value=True),
        _wait_for_gemini_ready=Mock(),
        _gemini_message_timestamps_from_captured_responses=Mock(return_value={"known": "time"}),
        extract_gemini_conversation_messages=Mock(return_value=messages[:2]),
    ), patch.object(GeminiHistoryStore, "save") as save:
        result = sync_gemini_history(state, CrawlConfig(), lambda: False, tmp_path)
    assert result.failed_conversations == 1
    assert result.new_messages == 0
    assert result.unchanged_conversations == 0
    assert result.cached_messages == 4
    assert result.discovered_messages == 2
    assert path.read_bytes() == before
    save.assert_not_called()
    events = state.snapshot()["recent_events"]
    assert any("Preserved cached Gemini session" in event for event in events)
    assert not any("Cached Gemini session" in event for event in events)


def test_gemini_history_store_preserves_source_timestamp_when_refresh_omits_it(
    tmp_path: Path,
) -> None:
    history_path = gemini_history_path(tmp_path)
    conversation = GeminiConversationLink(
        "conversation-source-time",
        "https://gemini.google.com/app/conversation-source-time",
        "Source time",
    )
    timestamped_messages = _messages()
    timestamped_messages[0]["message_timestamp"] = "2026-06-04T06:40:37.050958Z"
    timestamped_messages[1]["message_timestamp"] = "2026-06-04T06:40:37.050958Z"
    store = GeminiHistoryStore(history_path)
    store.replace_conversation(conversation, timestamped_messages, "2026-08-15T17:38:42Z")
    store.save()

    refreshed_store = GeminiHistoryStore(history_path)
    refreshed_store.replace_conversation(
        conversation,
        _messages(),
        "2026-08-28T03:20:00Z",
    )

    assert {row["last_seen_at"] for row in refreshed_store.rows} == {
        "2026-06-04T06:40:37.050958Z"
    }


def test_gemini_history_store_rejects_sessions_without_text_rows(tmp_path: Path) -> None:
    store = GeminiHistoryStore(gemini_history_path(tmp_path))
    conversation = GeminiConversationLink(
        "conversation-empty",
        "https://gemini.google.com/app/conversation-empty",
        "Media only",
    )

    with pytest.raises(GeminiNoCacheableMessagesError, match="no cacheable text"):
        store.replace_conversation(conversation, [], "2026-08-14T08:00:00Z")

    assert store.cached_conversations == 0


def test_gemini_initial_snapshot_counts_cached_rows(tmp_path: Path) -> None:
    path = gemini_history_path(tmp_path)
    store = GeminiHistoryStore(path)
    store.replace_conversation(
        GeminiConversationLink("conversation-a", "https://gemini.google.com/app/conversation-a", "Demo"),
        _messages(),
        "2026-08-12T05:00:00Z",
    )
    store.save()

    snapshot = build_gemini_initial_snapshot("v-test", tmp_path)

    assert snapshot.downloaded_posts == 1
    assert snapshot.discovered_tweets == 1
    assert snapshot.downloaded_tweets == 2
    assert snapshot.output_dir == str(path.parent)
    assert "1 session, 2 messages" in snapshot.message


def test_gemini_history_store_rejects_an_unreadable_existing_store(tmp_path: Path) -> None:
    path = gemini_history_path(tmp_path)
    path.parent.mkdir(parents=True)
    path.write_text("not a database", encoding="utf-8")

    with pytest.raises(RuntimeError, match="store is unreadable"):
        GeminiHistoryStore(path)


def test_rendered_gemini_links_are_deduplicated_and_normalized() -> None:
    class Page:
        def evaluate(self, _script):
            return [
                {
                    "conversationId": "abc",
                    "url": "https://gemini.google.com/app/abc?query=1",
                    "title": "First",
                },
                {
                    "conversationId": "abc",
                    "url": "https://gemini.google.com/app/abc",
                    "title": "Duplicate",
                },
                {
                    "conversationId": "foreign",
                    "url": "https://example.com/app/foreign",
                    "title": "Foreign",
                },
                {
                    "conversationId": "download",
                    "url": "https://gemini.google.com/app/download/?source=nav",
                    "title": "Get app",
                },
            ]

    assert _read_gemini_conversation_links(Page()) == [
        GeminiConversationLink("abc", "https://gemini.google.com/app/abc", "First")
    ]


def test_gemini_scroll_dispatches_for_a_virtualized_conversation_list() -> None:
    class Page:
        def evaluate(self, script):
            self.script = script
            return {
                "moved": False,
                "eventDispatched": True,
                "top": 0,
                "height": 0,
                "viewport": 0,
            }

    page = Page()
    state = _scroll_gemini_conversation_navigation(page)

    assert state["eventDispatched"] is True
    assert "closest('infinite-scroller')" in page.script
    assert "dispatchEvent(new Event('scroll'" in page.script


def test_gemini_keeps_safari_render_active_in_background() -> None:
    class Page:
        def __init__(self) -> None:
            self.background_render_calls = 0
            self.background_calls = 0
            self.waits: list[int] = []

        def keep_rendering_in_background(self) -> None:
            self.background_render_calls += 1

        def keep_background(self) -> None:
            self.background_calls += 1

        def wait_for_timeout(self, milliseconds: int) -> None:
            self.waits.append(milliseconds)

    page = Page()
    _prepare_gemini_page_for_rendering(page)

    assert page.background_render_calls == 1
    assert page.background_calls == 0
    assert page.waits == [1_000]


def test_gemini_bot_check_pauses_until_user_clears_google_verification() -> None:
    class Page:
        def __init__(self) -> None:
            self.checks = [
                {"detected": True, "reason": "captcha"},
                {"detected": False},
            ]
            self.front_calls = 0
            self.waits = 0

        def evaluate(self, _script, _markers):
            return self.checks.pop(0)

        def bring_to_front(self):
            self.front_calls += 1

        def wait_for_timeout(self, milliseconds):
            assert milliseconds == 1_000
            self.waits += 1

    page = Page()
    state = TaskState("v-test", snapshot_factory=lambda version: TaskSnapshot(version=version))

    assert wait_for_gemini_bot_check_clear(page, state, lambda: False, "collecting")

    snapshot = state.snapshot()
    assert page.front_calls == 1
    assert page.waits == 1
    assert snapshot["phase"] == "collecting"
    assert any("human verification" in event for event in snapshot["recent_events"])
    assert any("verification cleared" in event for event in snapshot["recent_events"])


def test_gemini_bot_check_inspection_uses_page_markers_and_challenge_selectors() -> None:
    class Page:
        def evaluate(self, script, markers):
            assert "challengeElement" in script
            assert "unusual traffic" in markers
            assert "[data-sitekey], [id*=" in script
            assert " + '[class*=\"captcha\"]" in script
            return {"detected": True, "reason": "challenge element"}

    assert inspect_gemini_bot_check(Page())["detected"]


@pytest.mark.parametrize(("document", "detected"), [
    (
        '<title>CAPTCHA security check - Google Gemini</title>'
        '<user-query>Explain CAPTCHA and a security check.</user-query>'
        '<model-response><p>Verify you are human means solving a CAPTCHA.</p>'
        '<div class="captcha">An example widget</div></model-response>',
        False,
    ),
    ('<main>Gemini is ready.</main><div hidden class="captcha">Verify you are human</div>', False),
    ('<section data-test-id="user-query"><div><div><p>Explain reCAPTCHA</p></div></div></section>', False),
    ('<section data-test-id="user-query"><p>CAPTCHA</p><div data-sitekey="test">Check</div></section>', True),
    ('<section data-test-id="user-query"><dialog open><p>Verify you are human</p></dialog></section>', True),
    ('<section data-test-id="user-query"><form><p>Security check</p></form></section>', True),
    ('<section data-test-id="user-query"><p><a href="/challenge">Verify it’s you</a></p></section>', True),
    ('<section data-test-id="user-query"><p>CAPTCHA</p></section><main>Verify you are human</main>', True),
    ('<main><h1>Verify you are human</h1></main>', True),
    ('<main><div class="captcha">Continue</div></main>', True),
    (
        '<base href="https://gemini.google.com/app">'
        '<nav><a href="/app/session-one"><span>CAPTCHA security check</span></a></nav>'
        '<main>Welcome to Gemini</main>',
        False,
    ),
    (
        '<nav><a href="https://gemini.google.com/app/session-two">Security check</a></nav>'
        '<main><a href="https://accounts.google.com/challenge">Verify you are human</a></main>',
        True,
    ),
    (
        '<user-query>What is a CAPTCHA?</user-query>'
        '<model-response>It is a security check.</model-response>'
        '<dialog open><p>Verify you are human</p></dialog>',
        True,
    ),
])
@pytest.mark.parametrize("compact_for_safari", (False, True))
def test_gemini_bot_check_distinguishes_chat_text_from_visible_challenges(
    disposable_browser: Browser,
    document: str,
    detected: bool,
    compact_for_safari: bool,
) -> None:
    context = disposable_browser.new_context()
    context.route("**/*", lambda route: route.abort())
    page = context.new_page()
    try:
        page.set_content(document)
        class RenderedPage:
            def evaluate(self, script, markers):
                if compact_for_safari:
                    script = re.sub(r"\s+", " ", script.strip())
                return page.evaluate(script, markers)

        assert inspect_gemini_bot_check(RenderedPage())["detected"] is detected
    finally:
        context.close()


def test_gemini_collection_keeps_virtualized_loading_after_a_scroll_without_pixel_motion() -> None:
    class Page:
        def __init__(self) -> None:
            self.scroll_round = 0

        def goto(self, *_args, **_kwargs):
            return None

        def evaluate(self, script, *_args):
            if "dispatchEvent(new Event('scroll'" in script:
                self.scroll_round += 1
                return {"moved": False, "eventDispatched": True}
            if "document.querySelectorAll('a[href]')" in script:
                count = min(2 + max(0, self.scroll_round - 1) * 2, 6)
                return [
                    {
                        "conversationId": f"conversation-{index}",
                        "url": f"https://gemini.google.com/app/conversation-{index}",
                        "title": f"Conversation {index}",
                    }
                    for index in range(count)
                ]
            raise AssertionError(f"Unexpected page script: {script[:80]}")

        def wait_for_timeout(self, _milliseconds):
            return None

    page = Page()
    config = CrawlConfig(
        gemini_max_conversations=6,
        max_scroll_rounds=5,
        gemini_stale_round_limit=1,
        gemini_scroll_pause_seconds=0.1,
    )
    with patch("app.core.gemini_downloader.inspect_gemini_bot_check", return_value={"detected": False}), patch(
        "app.core.gemini_downloader._wait_for_gemini_ready"
    ), patch("app.core.gemini_downloader._open_gemini_sidebar"), patch(
        "app.core.gemini_downloader._prepare_gemini_page_for_rendering"
    ):
        links = collect_gemini_conversation_links(page, config, lambda: False)

    assert len(links) == 6


def test_gemini_collection_reuses_a_ready_page_without_repeating_navigation() -> None:
    class Page:
        def evaluate(self, script, *_args):
            if "document.querySelectorAll('a[href]')" in script:
                return [{
                    "conversationId": "conversation-1",
                    "url": "https://gemini.google.com/app/conversation-1",
                    "title": "Conversation 1",
                }]
            raise AssertionError(f"Unexpected page script: {script[:80]}")

        def wait_for_timeout(self, _milliseconds):
            return None

    deadline = time.monotonic() + 5
    with patch(
        "app.core.gemini_downloader.goto_with_retry"
    ) as navigate, patch(
        "app.core.gemini_downloader.inspect_gemini_bot_check",
        return_value={"detected": False},
    ), patch(
        "app.core.gemini_downloader._wait_for_gemini_ready"
    ) as ready, patch(
        "app.core.gemini_downloader._open_gemini_sidebar"
    ), patch(
        "app.core.gemini_downloader._prepare_gemini_page_for_rendering"
    ):
        links = collect_gemini_conversation_links(
            Page(),
            CrawlConfig(gemini_max_conversations=1),
            lambda: False,
            navigate=False,
            wait_for_ready=False,
            deadline=deadline,
        )

    assert [link.conversation_id for link in links] == ["conversation-1"]
    navigate.assert_not_called()
    ready.assert_not_called()


def test_gemini_collection_stops_before_navigation_after_absolute_deadline() -> None:
    with patch(
        "app.core.gemini_downloader.time.monotonic",
        return_value=100.0,
    ), patch(
        "app.core.gemini_downloader.goto_with_retry"
    ) as navigate:
        links = collect_gemini_conversation_links(
            object(),
            CrawlConfig(),
            lambda: False,
            deadline=99.0,
        )

    assert links == []
    navigate.assert_not_called()


def test_gemini_ready_gate_honors_an_expired_absolute_deadline() -> None:
    with patch(
        "app.core.gemini_downloader.time.monotonic",
        return_value=100.0,
    ), patch(
        "app.core.gemini_downloader.inspect_gemini_session"
    ) as inspect_session:
        with pytest.raises(RuntimeError, match="startup timeout"):
            _wait_for_gemini_ready(object(), deadline=99.0)

    inspect_session.assert_not_called()


def test_gemini_ready_gate_rejects_an_authenticated_region_unavailable_page() -> None:
    class Page:
        def wait_for_timeout(self, _milliseconds: int) -> None:
            raise AssertionError("Region unavailability must fail without another readiness wait.")

    with patch(
        "app.core.gemini_downloader.inspect_gemini_session",
        return_value={
            "href": "https://gemini.google.com/",
            "accountLabel": "Google Account: Demo",
            "conversationLinks": 0,
            "hasComposer": False,
            "signedOut": False,
            "unsupportedRegion": True,
        },
    ):
        with pytest.raises(RuntimeError, match="not available.*current region"):
            _wait_for_gemini_ready(Page(), timeout_seconds=1)


@pytest.mark.parametrize(("path", "unavailable"), [
    ("/unavailable", True),
    ("/app/conversation", False),
])
def test_gemini_session_recognizes_the_unavailable_route(
    disposable_browser: Browser,
    path: str,
    unavailable: bool,
) -> None:
    context = disposable_browser.new_context()
    context.route("**/*", lambda route: route.fulfill(
        content_type="text/html",
        body='<button aria-label="Google Account: Demo">Account</button>'
        '<main>Gemini is currently on a break.</main>',
    ))
    page = context.new_page()
    try:
        page.goto(f"https://gemini.google.com{path}")
        snapshot = inspect_gemini_session(page)
        assert snapshot["serviceUnavailable"] is unavailable
        if unavailable:
            with pytest.raises(RuntimeError, match="Gemini is currently unavailable"):
                _wait_for_gemini_ready(page, timeout_seconds=1)
    finally:
        context.close()


@pytest.fixture
def gemini_readiness_clock(monkeypatch):
    waits: list[int] = []
    # Crossing this clock boundary can round a one-second deadline down by one ULP.
    started_at = math.nextafter(511.0, math.inf)
    monkeypatch.setattr(
        "app.core.gemini_downloader.time",
        SimpleNamespace(monotonic=lambda: started_at + sum(waits) / 1_000),
    )
    return SimpleNamespace(wait_for_timeout=waits.append), waits


def test_gemini_ready_gate_tolerates_one_signed_out_hydration_frame(gemini_readiness_clock) -> None:
    page, waits = gemini_readiness_clock

    with patch(
        "app.core.gemini_downloader.inspect_gemini_session",
        side_effect=(
            {
                "href": "https://gemini.google.com/app",
                "accountLabel": "",
                "conversationLinks": 0,
                "hasComposer": True,
                "signedOut": True,
                "unsupportedRegion": False,
            },
            {
                "href": "https://gemini.google.com/app",
                "accountLabel": "Google Account: Demo",
                "conversationLinks": 1,
                "hasComposer": True,
                "signedOut": False,
                "unsupportedRegion": False,
            },
        ),
    ):
        snapshot = _wait_for_gemini_ready(page, timeout_seconds=1)

    assert snapshot["accountLabel"] == "Google Account: Demo"
    assert waits == [500]


def test_gemini_ready_gate_requires_two_signed_out_frames(gemini_readiness_clock) -> None:
    page, waits = gemini_readiness_clock

    signed_out_snapshot = {
        "href": "https://gemini.google.com/app",
        "accountLabel": "",
        "conversationLinks": 1,
        "hasComposer": True,
        "signedOut": True,
        "unsupportedRegion": False,
    }
    with patch(
        "app.core.gemini_downloader.inspect_gemini_session",
        side_effect=(signed_out_snapshot, signed_out_snapshot),
    ):
        with pytest.raises(RuntimeError, match="not signed in to Gemini"):
            _wait_for_gemini_ready(page, timeout_seconds=1)

    assert waits == [500]
