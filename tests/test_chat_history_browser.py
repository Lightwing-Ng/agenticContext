"""Focused tests for the local text-history browser."""

# Code version: v1.11.2-codex.0

from contextlib import closing
from datetime import datetime
import hashlib
from pathlib import Path
import sqlite3
from zoneinfo import ZoneInfo

import pyarrow as pa
import pytest

from app.core.chat_history_browser import (
    _provider_revision_timestamp,
    attach_media_references,
    build_chat_history_markdown,
    chat_history_path,
    format_chat_message_timestamp_label,
    load_chat_history_messages,
    query_chat_history,
)
from app.core.local_media_browser import LocalMediaItem
from app.core.resource_persistence import (
    CHATGPT_HISTORY_SCHEMA,
    CLAUDE_HISTORY_SCHEMA,
    GEMINI_HISTORY_SCHEMA,
    ResourceReadError,
    ZHIHU_HISTORY_SCHEMA,
    write_parquet_rows_atomic,
)
from app.core.x_text_history import XTextHistoryStore, XTextPost, x_text_history_path


def _history_row(
    conversation_id: str,
    message_key: str,
    content_text: str,
    *,
    role: str = "user",
    conversation_title: str = "Demo conversation",
    first_seen_at: str = "2026-08-15T09:38:00Z",
    last_seen_at: str = "2026-08-12T05:00:00Z",
    message_index: int = 0,
) -> dict[str, object]:
    return {
        "schema_version": 1,
        "platform": "gemini",
        "conversation_id": conversation_id,
        "conversation_url": f"https://gemini.google.com/app/{conversation_id}",
        "conversation_title": conversation_title,
        "message_key": message_key,
        "turn_index": 0,
        "message_index": message_index,
        "role": role,
        "author_label": "You" if role == "user" else "Gemini",
        "content_text": content_text,
        "content_html": "",
        "content_sha256": "hash",
        "source_links": [],
        "model_label": "",
        "first_seen_at": first_seen_at,
        "last_seen_at": last_seen_at,
    }


def test_history_falls_back_only_for_missing_sqlite(tmp_path: Path) -> None:
    path = chat_history_path(tmp_path, "gemini")
    assert load_chat_history_messages(tmp_path) == ()
    write_parquet_rows_atomic(
        path.with_suffix(".parquet"), [_history_row("old", "key", "Legacy")], GEMINI_HISTORY_SCHEMA,
    )
    assert [row.content_text for row in load_chat_history_messages(tmp_path)] == ["Legacy"]
    path.write_bytes(b"invalid SQLite")
    for source in ("gemini", "all"):
        with pytest.raises(ResourceReadError):
            load_chat_history_messages(tmp_path, source)


@pytest.mark.parametrize("damage", ["dangling", "corrupt", "unknown", "missing-columns"])
def test_indexed_history_rejects_unreadable_canonical_data(tmp_path: Path, damage: str) -> None:
    path = chat_history_path(tmp_path, "gemini")
    path.parent.mkdir(parents=True)
    if damage == "dangling":
        path.symlink_to(tmp_path / "unavailable.sqlite3")
    elif damage == "corrupt":
        path.write_bytes(b"corrupt")
    elif damage == "unknown":
        with closing(sqlite3.connect(path)) as connection, connection:
            connection.execute("CREATE TABLE row_groups(summary BLOB, first_ordinal INTEGER)")
    else:
        write_parquet_rows_atomic(path, [], GEMINI_HISTORY_SCHEMA)
        with closing(sqlite3.connect(path)) as connection, connection:
            connection.execute("DELETE FROM store_info WHERE key='columns'")
    with pytest.raises(ResourceReadError):
        query_chat_history(tmp_path, source="gemini", session_view=True)


@pytest.mark.parametrize("encoded", [b"{}", b"[{}]"])
def test_indexed_history_rejects_malformed_summaries(tmp_path: Path, encoded: bytes) -> None:
    path = chat_history_path(tmp_path, "gemini")
    write_parquet_rows_atomic(path, [_history_row("id", "key", "Saved")], GEMINI_HISTORY_SCHEMA)
    payload = len(encoded).to_bytes(8, "big") + pa.compress(encoded, codec="zstd").to_pybytes()
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("UPDATE row_groups SET summary=?", (payload,))
    with pytest.raises(ResourceReadError):
        query_chat_history(tmp_path, source="gemini", session_view=True)


def test_query_x_text_posts_without_media(tmp_path: Path) -> None:
    store = XTextHistoryStore(x_text_history_path(tmp_path))
    store.upsert([
        XTextPost(
            url="https://x.com/example/status/123",
            content_text="A text-only liked post",
            author_handle="example",
            created_at="2026-09-25T00:00:00Z",
        )
    ])

    page = query_chat_history(tmp_path, source="x", session_view=True)

    assert page.total_count == 1
    assert page.conversation_count == 1
    assert page.sessions[0].conversation_url == "https://x.com/example/status/123"
    assert page.sessions[0].latest_message == "A text-only liked post"


def _zhihu_history_row(
    answer_id: str,
    question_title: str,
    answerer: str,
    content_text: str,
    *,
    profile_slug: str,
    last_seen_at: str,
) -> dict[str, object]:
    answer_url = f"https://www.zhihu.com/question/495309288/answer/{answer_id}"
    return {
        **_history_row(
            answer_id,
            f"answer:{answer_id}",
            content_text,
            role="answer",
            conversation_title=question_title,
            last_seen_at=last_seen_at,
        ),
        "platform": "zhihu",
        "conversation_url": answer_url,
        "author_label": answerer,
        "source_links": [answer_url, f"https://www.zhihu.com/people/{profile_slug}"],
    }


def test_query_zhihu_history_groups_answerers_and_opens_all_their_answers(
    tmp_path: Path,
) -> None:
    history_path = tmp_path / "llm" / "zhihu" / "history.parquet"
    write_parquet_rows_atomic(
        history_path,
        [
            _zhihu_history_row(
                "3", "Newest question", "肥肥猫", "Newest answer",
                profile_slug="feifeimao", last_seen_at="2026-08-12T08:00:00Z",
            ),
            _zhihu_history_row(
                "2", "Older question", "肥肥猫", "Older answer",
                profile_slug="feifeimao", last_seen_at="2026-08-11T08:00:00Z",
            ),
            _zhihu_history_row(
                "1", "Other question", "Other Author", "Other answer",
                profile_slug="other-author", last_seen_at="2026-08-10T08:00:00Z",
            ),
        ],
        ZHIHU_HISTORY_SCHEMA,
    )

    index_page = query_chat_history(tmp_path, source="zhihu", session_view=True)

    assert index_page.pagination_unit == "answerer"
    assert index_page.total_count == 3
    assert index_page.conversation_count == 2
    assert index_page.project_count == 0
    assert [(item.conversation_title, item.message_count) for item in index_page.sessions] == [
        ("肥肥猫", 2),
        ("Other Author", 1),
    ]
    assert index_page.sessions[0].conversation_url == "https://www.zhihu.com/people/feifeimao"

    detail_page = query_chat_history(
        tmp_path,
        source="zhihu",
        session=index_page.sessions[0].stable_id,
        session_view=True,
    )

    assert detail_page.session_detail
    assert detail_page.pagination_unit == "answer"
    assert detail_page.selected_answerer == "肥肥猫"
    assert detail_page.current_session is not None
    assert detail_page.current_session.conversation_title == "肥肥猫"
    assert detail_page.current_session.message_count == 2
    assert [item.conversation_title for item in detail_page.items] == [
        "Newest question",
        "Older question",
    ]
    legacy_answer_session_id = "session-" + hashlib.sha256(b"zhihu:3").hexdigest()[:24]
    legacy_detail_page = query_chat_history(
        tmp_path,
        source="zhihu",
        session=legacy_answer_session_id,
        session_view=True,
    )
    assert legacy_detail_page.current_session == detail_page.current_session

    filtered_page = query_chat_history(
        tmp_path, source="zhihu", session_view=True, answerer="Other Author",
    )
    assert [item.conversation_title for item in filtered_page.sessions] == ["Other Author"]
    assert filtered_page.total_count == 1

    markdown = build_chat_history_markdown(detail_page)
    assert markdown.startswith("# 肥肥猫\n")
    assert "- Answers: 2" in markdown
    assert "## Answers" in markdown
    assert "Newest question" in markdown


def test_zhihu_markdown_export_rebuilds_structure_from_legacy_rich_html(
    tmp_path: Path,
) -> None:
    history_path = tmp_path / "llm" / "zhihu" / "history.parquet"
    row = _zhihu_history_row(
        "9",
        "Structured question",
        "Fixture Author",
        "Flattened legacy text",
        profile_slug="fixture-author",
        last_seen_at="2026-08-12T08:00:00Z",
    )
    row["content_html"] = (
        '<div class="RichContent-inner"><span id="content">'
        '<span class="RichText ztext" itemprop="text">'
        '<h2>Section</h2><p>Paragraph with <b>emphasis</b> and '
        '<a href="/question/9">one link</a>.</p>'
        '<ul><li>First point</li><li>Second point</li></ul><hr>'
        '<figure><noscript><img data-original-token="same" '
        'data-original="https://pic1.zhimg.com/one.jpg"></noscript>'
        '<div><img data-original-token="same" '
        'data-original="https://pic1.zhimg.com/one.jpg"></div>'
        '<figcaption>One caption</figcaption></figure>'
        '</span></span></div><div class="Reward">Reward leak</div>'
    )
    write_parquet_rows_atomic(history_path, [row], ZHIHU_HISTORY_SCHEMA)
    index_page = query_chat_history(tmp_path, source="zhihu", session_view=True)
    detail_page = query_chat_history(
        tmp_path,
        source="zhihu",
        session_view=True,
        session=index_page.sessions[0].stable_id,
    )

    markdown = build_chat_history_markdown(detail_page)

    assert "## Section" in markdown
    assert "Paragraph with **emphasis** and " in markdown
    assert "[one link](<https://www.zhihu.com/question/9>)" in markdown
    assert "- First point\n- Second point" in markdown
    assert "\n---\n" in markdown
    assert markdown.count("Image omitted from cached Zhihu answer") == 1
    assert "*One caption*" in markdown
    assert "Flattened legacy text" not in markdown
    assert "Reward leak" not in markdown


def test_query_chat_history_reads_and_filters_typed_messages(tmp_path: Path) -> None:
    history_path = tmp_path / "llm" / "gemini" / "history.parquet"
    write_parquet_rows_atomic(
        history_path,
        [
            _history_row("new", "new:0:user", "Keep this message", last_seen_at="2026-08-12T06:00:00Z"),
            _history_row("old", "old:0:user", "Findable older message", last_seen_at="2026-08-11T06:00:00Z"),
        ],
        GEMINI_HISTORY_SCHEMA,
    )

    page = query_chat_history(tmp_path, query="findable")
    spaced_page = query_chat_history(tmp_path, query="findable older")

    assert page.total_count == 1
    assert page.conversation_count == 1
    assert page.items[0].conversation_id == "old"
    assert page.items[0].content_text == "Findable older message"
    assert [item.conversation_id for item in spaced_page.items] == ["old"]


def test_query_chat_history_can_paginate_one_row_per_session(tmp_path: Path) -> None:
    history_path = tmp_path / "llm" / "gemini" / "history.parquet"
    write_parquet_rows_atomic(
        history_path,
        [
            _history_row("new", "new:0:user", "First", last_seen_at="2026-08-12T06:00:00Z"),
            _history_row("new", "new:1:assistant", "Latest", role="assistant", last_seen_at="2026-08-12T07:00:00Z"),
            _history_row("old", "old:0:user", "Older", last_seen_at="2026-08-11T06:00:00Z"),
        ],
        GEMINI_HISTORY_SCHEMA,
    )

    page = query_chat_history(tmp_path, session_view=True, page_size=1)

    assert page.session_view
    assert page.total_count == 3
    assert page.conversation_count == 2
    assert page.total_pages == 2
    assert len(page.sessions) == 1
    assert page.sessions[0].conversation_id == "new"
    assert page.sessions[0].message_count == 2
    assert page.sessions[0].latest_message == "Latest"
    assert {message.message_key for message in page.items} == {"new:0:user", "new:1:assistant"}


def test_gemini_capture_fallback_is_unknown_and_sorts_after_source_time(tmp_path: Path) -> None:
    history_path = tmp_path / "llm" / "gemini" / "history.parquet"
    write_parquet_rows_atomic(
        history_path,
        [
            _history_row(
                "trusted",
                "trusted:0:user",
                "Trusted source time",
                first_seen_at="2026-08-15T09:38:00Z",
                last_seen_at="2026-06-04T06:40:37Z",
            ),
            _history_row(
                "fallback",
                "fallback:0:user",
                "Capture fallback",
                first_seen_at="2026-08-15T09:37:00Z",
                last_seen_at="2026-08-15T09:37:00Z",
            ),
            _history_row(
                "regressed",
                "regressed:0:user",
                "Later refresh fallback",
                first_seen_at="2026-08-13T09:31:25Z",
                last_seen_at="2026-08-15T09:38:36Z",
            ),
        ],
        GEMINI_HISTORY_SCHEMA,
    )

    newest_page = query_chat_history(tmp_path, source="gemini", session_view=True, sort="newest")
    oldest_page = query_chat_history(tmp_path, source="gemini", session_view=True, sort="oldest")

    assert [session.conversation_id for session in newest_page.sessions] == [
        "trusted",
        "fallback",
        "regressed",
    ]
    assert [session.conversation_id for session in oldest_page.sessions] == [
        "trusted",
        "fallback",
        "regressed",
    ]
    assert newest_page.sessions[0].last_seen_at == "2026-06-04T06:40:37Z"
    assert newest_page.sessions[1].last_seen_at == ""
    assert newest_page.sessions[2].last_seen_at == ""
    assert format_chat_message_timestamp_label(newest_page.sessions[2].last_seen_at) == "Unknown time"


def test_chatgpt_capture_fallback_is_unknown_until_source_time_is_refreshed(tmp_path: Path) -> None:
    history_path = tmp_path / "llm" / "chatgpt" / "history.parquet"
    write_parquet_rows_atomic(
        history_path,
        [
            _history_row(
                "legacy-chatgpt",
                "legacy-chatgpt:0",
                "Legacy ChatGPT message",
                first_seen_at="2026-08-14T02:27:07Z",
                last_seen_at="2026-08-14T02:27:07Z",
            )
        ],
        GEMINI_HISTORY_SCHEMA,
    )

    page = query_chat_history(tmp_path, source="chatgpt")

    assert page.items[0].last_seen_at == ""
    assert format_chat_message_timestamp_label(page.items[0].last_seen_at) == "Unknown time"


@pytest.mark.parametrize(
    ("revision", "expected"),
    [
        ("2026-10-20T00:00:00Z", "2026-10-20T00:00:00Z"),
        ("2026-10-20T08:00:00+08:00", "2026-10-20T00:00:00Z"),
        (1_792_454_400, "2026-10-20T00:00:00Z"),
        (1_792_454_400.125, "2026-10-20T00:00:00.125000Z"),
        (" 1792454400 ", "2026-10-20T00:00:00Z"),
        (0, "1970-01-01T00:00:00Z"),
        ("0", "1970-01-01T00:00:00Z"),
    ],
)
def test_provider_revision_accepts_only_explicit_utc_instants(revision: object, expected: str) -> None:
    assert _provider_revision_timestamp(revision) == expected


@pytest.mark.parametrize(
    "revision",
    [
        True,
        False,
        None,
        {},
        [],
        "",
        "opaque-revision",
        "2026-10-20",
        "2026-10-20T08:00:00",
        -1,
        "-1",
        float("nan"),
        float("inf"),
        "NaN",
        "Infinity",
        "1e309",
        pytest.param(10 ** 1_000, id="integer-overflow"),
        "1969-12-31T23:59:59Z",
        "9999-12-31T23:59:59-23:59",
    ],
)
def test_provider_revision_rejects_ambiguous_or_unrepresentable_times(revision: object) -> None:
    assert _provider_revision_timestamp(revision) == ""


def test_chatgpt_session_uses_latest_provider_time_without_changing_message_clocks(
    tmp_path: Path,
) -> None:
    rows = [
        dict(
            _history_row(
                "legacy", "legacy:user", "First message", message_index=0,
                first_seen_at="2026-10-21T00:00:00Z", last_seen_at="",
            ),
            platform="chatgpt",
            provider_revision="1792454400",
        ),
        dict(
            _history_row(
                "legacy", "legacy:assistant", "Second message", role="assistant",
                message_index=1, first_seen_at="2026-10-21T00:00:00Z", last_seen_at="",
            ),
            platform="chatgpt",
            author_label="ChatGPT",
            provider_revision="2026-10-19T08:00:00+08:00",
        ),
    ]
    write_parquet_rows_atomic(
        tmp_path / "llm/chatgpt/history.parquet", rows, CHATGPT_HISTORY_SCHEMA,
    )

    page = query_chat_history(tmp_path, source="chatgpt", session="chatgpt:legacy")

    assert page.current_session is not None
    assert page.current_session.last_seen_at == "2026-10-20T00:00:00Z"
    assert page.current_session.first_seen_at == "2026-10-21T00:00:00Z"
    assert page.current_session.latest_message == "Second message"
    assert [item.message_key for item in page.items] == ["legacy:user", "legacy:assistant"]
    assert [item.content_text for item in page.items] == ["First message", "Second message"]
    assert [item.session_updated_at for item in page.items] == [
        "2026-10-20T00:00:00Z", "2026-10-19T00:00:00Z",
    ]
    assert all(item.first_seen_at == "2026-10-21T00:00:00Z" for item in page.items)
    assert all(item.last_seen_at == "" for item in page.items)
    assert all(format_chat_message_timestamp_label(item.last_seen_at) == "Unknown time" for item in page.items)


def test_chatgpt_session_prefers_actual_message_time_over_newer_provider_revision(tmp_path: Path) -> None:
    rows = [
        dict(
            _history_row(
                "mixed", "mixed:known", "Dated message", message_index=0,
                first_seen_at="2026-10-21T00:00:00Z", last_seen_at="2026-10-18T12:00:00Z",
            ),
            platform="chatgpt",
            provider_revision="2026-10-20T00:00:00Z",
        ),
        dict(
            _history_row(
                "mixed", "mixed:unknown", "Undated later message", role="assistant",
                message_index=1, first_seen_at="2026-10-21T00:00:00Z", last_seen_at="",
            ),
            platform="chatgpt",
            provider_revision="2026-10-21T00:00:00Z",
        ),
    ]
    write_parquet_rows_atomic(
        tmp_path / "llm/chatgpt/history.parquet", rows, CHATGPT_HISTORY_SCHEMA,
    )

    page = query_chat_history(tmp_path, source="chatgpt", session="chatgpt:mixed")

    assert page.current_session is not None
    assert page.current_session.last_seen_at == "2026-10-18T12:00:00Z"
    assert [item.message_key for item in page.items] == ["mixed:known", "mixed:unknown"]
    assert [item.last_seen_at for item in page.items] == ["2026-10-18T12:00:00Z", ""]


@pytest.mark.parametrize("source", ["claude", "gemini", "codex", "claude_code", "grok", "grok_build"])
def test_other_sources_ignore_chatgpt_provider_revision_for_session_time(tmp_path: Path, source: str) -> None:
    row = dict(
        _history_row(
            "other", "other:0", "Original source message",
            first_seen_at="2026-10-21T00:00:00Z", last_seen_at="2026-10-18T12:00:00Z",
        ),
        platform=source,
        provider_revision="2026-10-20T00:00:00Z",
    )
    write_parquet_rows_atomic(tmp_path / "llm" / source / "history.parquet", [row], CHATGPT_HISTORY_SCHEMA)

    page = query_chat_history(tmp_path, source=source, session_view=True)

    assert page.sessions[0].last_seen_at == "2026-10-18T12:00:00Z"
    assert page.items[0].last_seen_at == "2026-10-18T12:00:00Z"
    assert page.items[0].session_updated_at == ""


@pytest.mark.parametrize(
    ("sort", "expected"),
    [
        ("newest", ["newer", "older", "unknown"]),
        ("oldest", ["older", "newer", "unknown"]),
    ],
)
def test_chatgpt_session_provider_times_sort_with_unknown_sessions_last(
    tmp_path: Path, sort: str, expected: list[str],
) -> None:
    rows = [
        dict(
            _history_row(
                identity, f"{identity}:0", f"Synthetic {identity} message",
                first_seen_at="2026-10-21T00:00:00Z", last_seen_at="",
            ),
            platform="chatgpt",
            provider_revision=revision,
        )
        for identity, revision in (
            ("older", "2026-10-18T12:00:00Z"),
            ("unknown", "opaque-revision"),
            ("newer", "2026-10-20T00:00:00Z"),
        )
    ]
    write_parquet_rows_atomic(tmp_path / "llm/chatgpt/history.parquet", rows, CHATGPT_HISTORY_SCHEMA)

    page = query_chat_history(tmp_path, source="chatgpt", session_view=True, sort=sort)

    assert [item.conversation_id for item in page.sessions] == expected
    assert page.sessions[-1].last_seen_at == ""
    assert format_chat_message_timestamp_label(page.sessions[-1].last_seen_at) == "Unknown time"
    assert all(item.last_seen_at == "" for item in page.items)


def _claude_capture_fallback_rows() -> list[dict[str, object]]:
    """Make capture order disagree with the actual conversation update order."""
    rows = []
    for conversation_id, captured_at, source_time in (
        ("newest", "2026-09-26T08:00:00Z", "2026-09-23T12:00:00Z"),
        ("middle", "2026-09-26T09:00:00Z", "2026-09-17T12:00:00Z"),
        ("oldest", "2026-09-26T10:00:00Z", "2026-09-10T12:00:00Z"),
        ("unknown", "2026-09-26T11:00:00Z", ""),
    ):
        messages = [("user", captured_at)]
        if source_time:
            messages.append(("assistant", source_time))
        for index, (role, last_seen_at) in enumerate(messages):
            rows.append(
                {
                    **_history_row(
                        conversation_id,
                        f"{conversation_id}:{role}",
                        f"Synthetic {conversation_id} {role} message",
                        role=role,
                        conversation_title=f"Claude {conversation_id}",
                        first_seen_at=captured_at,
                        last_seen_at=last_seen_at,
                        message_index=index,
                    ),
                    "platform": "claude",
                    "conversation_url": f"https://claude.ai/chat/{conversation_id}",
                    "author_label": "You" if role == "user" else "Claude",
                }
            )
    return rows


def test_claude_sessions_aggregate_source_time_and_keep_capture_fallback_last(
    tmp_path: Path,
) -> None:
    write_parquet_rows_atomic(
        tmp_path / "llm/claude/history.parquet",
        _claude_capture_fallback_rows(),
        CLAUDE_HISTORY_SCHEMA,
    )

    for sort, expected_order in (
        ("newest", ["newest", "middle", "oldest", "unknown"]),
        ("oldest", ["oldest", "middle", "newest", "unknown"]),
    ):
        page = query_chat_history(tmp_path, source="claude", session_view=True, sort=sort)
        assert [session.conversation_id for session in page.sessions] == expected_order
        by_id = {session.conversation_id: session for session in page.sessions}
        assert by_id["newest"].last_seen_at == "2026-09-23T12:00:00Z"
        assert by_id["middle"].last_seen_at == "2026-09-17T12:00:00Z"
        assert by_id["oldest"].last_seen_at == "2026-09-10T12:00:00Z"
        for conversation_id in ("newest", "middle", "oldest"):
            session = by_id[conversation_id]
            assert session.message_count == 2
            assert session.latest_role == "assistant"
            assert session.latest_message == f"Synthetic {conversation_id} assistant message"
        assert by_id["unknown"].last_seen_at == ""
        assert format_chat_message_timestamp_label(by_id["unknown"].last_seen_at) == "Unknown time"
        assert by_id["unknown"].first_seen_at == "2026-09-26T11:00:00Z"
        assert all(message.last_seen_at == "" for message in page.items if message.role == "user")


def test_claude_adjacent_sessions_follow_source_time_with_unknown_sessions_last(
    tmp_path: Path,
) -> None:
    write_parquet_rows_atomic(
        tmp_path / "llm/claude/history.parquet",
        _claude_capture_fallback_rows(),
        CLAUDE_HISTORY_SCHEMA,
    )

    for sort, previous_id, next_id in (
        ("newest", "newest", "oldest"),
        ("oldest", "oldest", "newest"),
    ):
        middle_page = query_chat_history(
            tmp_path, source="claude", session_view=True, session="claude:middle", sort=sort,
        )
        assert middle_page.previous_session is not None
        assert middle_page.previous_session.conversation_id == previous_id
        assert middle_page.next_session is not None
        assert middle_page.next_session.conversation_id == next_id
        unknown_page = query_chat_history(
            tmp_path, source="claude", session_view=True, session="claude:unknown", sort=sort,
        )
        assert unknown_page.previous_session is not None
        assert unknown_page.previous_session.conversation_id == next_id
        assert unknown_page.next_session is None


def test_query_chatgpt_history_lists_sessions_on_the_home_page(tmp_path: Path) -> None:
    history_path = tmp_path / "llm" / "chatgpt" / "history.parquet"
    rows = [
        dict(
            _history_row(
                "chat-new",
                "chat-new:user",
                "ChatGPT first message",
                conversation_title="Newest ChatGPT session",
                last_seen_at="2026-08-12T08:00:00Z",
            ),
            platform="chatgpt",
            conversation_url="https://chatgpt.com/c/chat-new",
        ),
        dict(
            _history_row(
                "chat-new",
                "chat-new:assistant",
                "ChatGPT complete response",
                role="assistant",
                conversation_title="Newest ChatGPT session",
                last_seen_at="2026-08-12T08:01:00Z",
            ),
            platform="chatgpt",
            conversation_url="https://chatgpt.com/c/chat-new",
        ),
        dict(
            _history_row(
                "chat-old",
                "chat-old:user",
                "Older ChatGPT message",
                conversation_title="Older ChatGPT session",
                last_seen_at="2026-08-11T08:00:00Z",
            ),
            platform="chatgpt",
            conversation_url="https://chatgpt.com/c/chat-old",
        ),
    ]
    write_parquet_rows_atomic(history_path, rows, GEMINI_HISTORY_SCHEMA)

    page = query_chat_history(tmp_path, source="chatgpt", session_view=True, page=1)
    second_page = query_chat_history(tmp_path, source="chatgpt", session_view=True, page=2)

    assert page.total_count == 3
    assert page.conversation_count == 2
    assert page.total_pages == 1
    assert len(page.sessions) == 2
    assert page.sessions[0].source == "chatgpt"
    assert page.sessions[0].conversation_id == "chat-new"
    assert page.sessions[0].message_count == 2
    assert {message.message_key for message in page.items} == {
        "chat-new:user",
        "chat-new:assistant",
        "chat-old:user",
    }
    assert second_page.current_page == 1


def test_query_chat_history_opens_one_session_and_searches_all_sessions(tmp_path: Path) -> None:
    history_path = tmp_path / "llm" / "gemini" / "history.parquet"
    rows = [
        _history_row("demo", f"demo:{index}", f"Message {index}", message_index=index)
        for index in range(3)
    ]
    rows.append(
        _history_row(
            "atour",
            "atour:0",
            "A separate cached message",
            conversation_title="亚朵星球：体验驱动的睡眠专家",
            last_seen_at="2026-08-11T05:00:00Z",
        )
    )
    write_parquet_rows_atomic(history_path, rows, GEMINI_HISTORY_SCHEMA)

    index_page = query_chat_history(tmp_path, source="gemini", session_view=True)
    session_id = index_page.sessions[0].stable_id
    detail_page = query_chat_history(
        tmp_path,
        source="gemini",
        session_view=True,
        session=session_id,
        page_size=2,
    )

    assert detail_page.session_detail
    assert detail_page.current_session is not None
    assert detail_page.current_session.conversation_title == "Demo conversation"
    assert detail_page.total_count == 3
    assert detail_page.total_pages == 2
    assert [message.message_index for message in detail_page.items] == [0, 1]
    assert detail_page.pagination_unit == "message"

    scoped_page = query_chat_history(
        tmp_path, source="gemini", query="亚朵", session=session_id, page=6,
    )
    assert scoped_page.session_detail
    assert scoped_page.total_count == 0
    assert scoped_page.current_page == 1
    across_pages = query_chat_history(
        tmp_path, source="gemini", session=session_id, query="2", page_size=2,
    )
    assert across_pages.total_count == 1
    assert across_pages.items[0].message_index == 2

    global_search_page = query_chat_history(
        tmp_path,
        source="gemini",
        query="亚朵",
        session_view=True,
    )
    assert not global_search_page.session_detail
    assert global_search_page.current_session is None
    assert global_search_page.total_count == 1
    assert global_search_page.conversation_count == 1
    assert [session.conversation_id for session in global_search_page.sessions] == ["atour"]
    assert [message.conversation_id for message in global_search_page.items] == ["atour"]


def test_build_chat_history_markdown_exports_the_complete_session(tmp_path: Path) -> None:
    history_path = tmp_path / "llm" / "gemini" / "history.parquet"
    rows = [
        _history_row("demo", "demo:0", "A question", message_index=0),
        _history_row(
            "demo",
            "demo:1",
            "A response",
            role="assistant",
            message_index=1,
            last_seen_at="2026-08-12T05:01:00Z",
        ),
    ]
    rows[0]["source_links"] = ["https://example.com/source"]
    write_parquet_rows_atomic(history_path, rows, GEMINI_HISTORY_SCHEMA)

    index_page = query_chat_history(tmp_path, source="gemini", session_view=True)
    detail_page = query_chat_history(
        tmp_path,
        source="gemini",
        session_view=True,
        session=index_page.sessions[0].stable_id,
        page_size=100,
    )

    markdown = build_chat_history_markdown(detail_page)
    assert markdown.startswith("# Demo conversation\n")
    assert "- Messages: 2" in markdown
    assert f"### 1. You · {format_chat_message_timestamp_label('2026-08-12T05:00:00Z')}" in markdown
    assert f"### 2. Gemini · {format_chat_message_timestamp_label('2026-08-12T05:01:00Z')}" in markdown
    assert "Source link 1: https://example.com/source" in markdown
    assert markdown.endswith("\n")
    customized = build_chat_history_markdown(detail_page, date_style="yyyy_mm_dd_cjk")
    assert "### 1. You · 2026年08月12日 13:00:00 (HKT)" in customized
    assert "Source link 1: https://example.com/source" in customized


def test_query_chat_history_exposes_adjacent_sessions_in_sorted_order(tmp_path: Path) -> None:
    history_path = tmp_path / "llm" / "gemini" / "history.parquet"
    rows = [
        _history_row("newest", "newest:0", "Newest", last_seen_at="2026-08-12T08:00:00Z"),
        _history_row("middle", "middle:0", "Middle", last_seen_at="2026-08-12T07:00:00Z"),
        _history_row("oldest", "oldest:0", "Oldest", last_seen_at="2026-08-12T06:00:00Z"),
    ]
    write_parquet_rows_atomic(history_path, rows, GEMINI_HISTORY_SCHEMA)

    index_page = query_chat_history(tmp_path, source="gemini", session_view=True)
    middle_id = index_page.sessions[1].stable_id
    detail_page = query_chat_history(
        tmp_path,
        source="gemini",
        session_view=True,
        session=middle_id,
    )

    assert detail_page.previous_session is not None
    assert detail_page.previous_session.conversation_id == "newest"
    assert detail_page.next_session is not None
    assert detail_page.next_session.conversation_id == "oldest"


def test_query_chat_history_session_home_uses_100_sessions_per_page(tmp_path: Path) -> None:
    history_path = tmp_path / "llm" / "gemini" / "history.parquet"
    rows = [
        _history_row(
            f"session-{index}",
            f"session-{index}:0",
            f"Message {index}",
            conversation_title=f"Session {index}",
            last_seen_at=f"2026-08-12T05:{index % 60:02d}:00Z",
        )
        for index in range(101)
    ]
    write_parquet_rows_atomic(history_path, rows, GEMINI_HISTORY_SCHEMA)

    first_page = query_chat_history(tmp_path, source="gemini", session_view=True)
    second_page = query_chat_history(tmp_path, source="gemini", session_view=True, page=2)

    assert first_page.page_size == 100
    assert first_page.total_pages == 2
    assert len(first_page.sessions) == 100
    assert len(second_page.sessions) == 1


def test_format_chat_message_timestamp_label_uses_zero_padded_day_in_display_timezone() -> None:
    expected = datetime.fromisoformat("2026-08-01T01:02:03+00:00").astimezone(
        ZoneInfo("Asia/Hong_Kong")
    )
    assert format_chat_message_timestamp_label("2026-08-01T01:02:03Z") == (
        f"{expected.day:02d}/{expected.month:02d}/{expected.year:04d} "
        f"{expected.hour:02d}:{expected.minute:02d}:{expected.second:02d} "
        "(HKT)"
    )


def test_chat_history_points_to_existing_media_without_copying_payload(tmp_path: Path) -> None:
    history_path = tmp_path / "llm" / "gemini" / "history.parquet"
    conversation_url = "https://gemini.google.com/app/demo"
    write_parquet_rows_atomic(
        history_path,
        [_history_row("demo", "demo:0:user", "A message")],
        GEMINI_HISTORY_SCHEMA,
    )
    media_item = LocalMediaItem(
        stable_id="media-demo",
        source="chatgpt",
        media_kind="image",
        relative_path="chatgpt/demo/image.png",
        filename="image.png",
        title="image.png",
        description="",
        creator="Demo",
        source_url=conversation_url,
        captured_at="2026-08-12T05:00:00Z",
        captured_at_label="12 Aug 2026",
        content_bytes=12,
        project_name="Demo",
    )

    page = attach_media_references(
        query_chat_history(tmp_path),
        [media_item],
        lambda stable_id: f"/browser?view=media&media_id={stable_id}",
        lambda item: f"/browser/media/{item.relative_path}",
    )

    assert page.items[0].media_refs[0].stable_id == "media-demo"
    assert page.items[0].media_refs[0].href == "/browser?view=media&media_id=media-demo"
    assert page.items[0].media_refs[0].media_url == "/browser/media/chatgpt/demo/image.png"
    assert page.items[0].media_refs[0].media_kind == "image"
    assert not hasattr(page.items[0], "media_payload")


def test_session_metadata_uses_newer_catalog_and_preserves_identity(tmp_path: Path) -> None:
    from datetime import UTC, timedelta
    from app.core.agent_source_cache import AgentSourceCache
    from app.core.resource_persistence import CHATGPT_HISTORY_SCHEMA

    row = _history_row("move-demo", "move-demo:0", "Original message")
    row.update(platform="chatgpt", conversation_url="https://chatgpt.com/c/move-demo")
    path = tmp_path / "llm/chatgpt/history.parquet"
    write_parquet_rows_atomic(path, [row], CHATGPT_HISTORY_SCHEMA)
    original_bytes = path.read_bytes()
    before = query_chat_history(tmp_path, source="chatgpt", session_view=True).sessions[0]
    cache = AgentSourceCache(tmp_path)
    payload = {"sessions": [{"title": "Renamed session", "url": "https://chatgpt.com/g/project/c/move-demo"}]}
    cache.store(platform="chatgpt", browser="edge", source_kind="project-sessions", payload=payload,
                now=datetime.now(UTC) - timedelta(days=1))
    assert query_chat_history(tmp_path).items[0].conversation_title == "Demo conversation"
    cache.store(platform="chatgpt", browser="edge", source_kind="project-sessions", payload=payload,
                now=datetime.now(UTC) + timedelta(seconds=1))
    after = query_chat_history(tmp_path, source="chatgpt", session_view=True).sessions[0]
    assert after.stable_id == before.stable_id
    assert after.conversation_title == "Renamed session"
    assert after.conversation_url == payload["sessions"][0]["url"]
    assert path.read_bytes() == original_bytes


def test_projects_use_latest_provider_catalog_and_stable_identity(tmp_path: Path) -> None:
    """Count containers once across browsers, retaining same-title distinct projects."""
    from datetime import UTC, timedelta
    from app.core.agent_source_cache import AgentSourceCache

    cache = AgentSourceCache(tmp_path)
    now = datetime.now(UTC)
    cache.store(platform="chatgpt", browser="chrome", source_kind="sources",
                payload={"projects": [{"id": "removed"}]}, now=now - timedelta(days=1))
    cache.store(platform="chatgpt", browser="edge", source_kind="browser-session",
                payload={"agent_sources": {"projects": [
                    {"id": "first", "title": "Same", "url": "https://chatgpt.com/g/first/project"},
                    {"id": "alias", "url": "https://chatgpt.com/g/first/project/?tracking=1"},
                    {"id": "second", "title": "Same"},
                    {"title": "No stable identity"}, None,
                ]}}, now=now)
    for platform in ("gemini", "grok", "claude"):
        cache.store(platform=platform, browser="edge", source_kind="sources",
                    payload={"projects": [{"id": "second"}]}, now=now)
    assert query_chat_history(tmp_path).project_count == 5
    assert query_chat_history(tmp_path, source="chatgpt", query="no matches", page=9).project_count == 2
    assert query_chat_history(tmp_path, source="gemini").project_count == 1
    cache.store(platform="gemini", browser="chrome", source_kind="sources",
                payload={"projects": []}, now=now + timedelta(seconds=1))
    assert query_chat_history(tmp_path).project_count == 4
    cache.store(platform="chatgpt", browser="edge", source_kind="sources",
                payload={"projects": "invalid"}, now=now + timedelta(seconds=2))
    assert query_chat_history(tmp_path).project_count == 4
