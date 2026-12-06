"""Focused tests for ChatGPT project image caching."""

# Code version: v1.45.1-codex.0

from __future__ import annotations

from contextlib import nullcontext
from dataclasses import replace
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
from queue import Queue
from threading import BoundedSemaphore, Event, Lock
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from PIL import Image

from app.core import chatgpt_cache_io
from app.core.browser_sessions import probe_browser_session
from app.core.chatgpt_cache_io import ChatGPTCacheReadTimeoutError
from app.core.chatgpt_downloader import (
    ChatGPTHistoryStore,
    ChatGPTImageSizeLimitError,
    ChatGPTRateLimitError,
    ChatGPTImageCandidate,
    ChatGPTImageCatalog,
    ChatGPTCatalogEntry,
    build_chatgpt_initial_snapshot,
    chatgpt_conversation_id,
    chatgpt_target_dir,
    collect_chatgpt_project_index_images,
    collect_conversation_images,
    collect_project_conversation_urls,
    download_chatgpt_image,
    enrich_chatgpt_project_index_prompts,
    extract_chatgpt_file_id,
    infer_image_extension,
    is_chatgpt_conversation_url,
    looks_like_image,
    reset_chatgpt_state,
    should_cache_chatgpt_candidate,
    sync_chatgpt_images,
)
from app.core.resource_persistence import (
    CHATGPT_HISTORY_SCHEMA,
    CHATGPT_HISTORY_SCHEMA_VERSION,
    read_parquet_rows,
    write_parquet_rows_atomic,
)
from app.core.chatgpt_downloader import (
    ChatGPTConversationWorkResult,
    ChatGPTImageDownloadWorkResult,
    CHATGPT_HOME_URL,
    PlaywrightError,
    _chatgpt_file_download_url,
    _chatgpt_conversation_worker,
    _extract_chatgpt_conversation_messages,
    _chatgpt_index_image_worker,
    _collect_all_chatgpt_conversation_urls_via_api,
    _chatgpt_project_id,
    _extract_chatgpt_conversation_image_payloads,
    _get_chatgpt_api_json,
    _get_chatgpt_api_json_via_page,
    _is_unavailable_chatgpt_image_error,
    _is_retryable_chatgpt_image_error,
    _is_recoverable_chatgpt_page_error,
    _iter_chatgpt_index_image_results,
    _iter_chatgpt_conversation_results,
    _iter_parallel_safari_prompt_metadata_results,
    _load_chatgpt_session_request_headers,
    _merge_current_conversation_images,
    _merge_chatgpt_conversation_payload_images,
    _wait_for_project_conversation_links,
    cache_chatgpt_conversation_history,
)
from app.core.config import CrawlConfig, DEFAULT_CHATGPT_PROJECT_NAME, DEFAULT_CHATGPT_PROJECT_URL
from app.core.safari_automation import SafariContext, SafariPage
from app.core.state import TaskState


PNG_PAYLOAD = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
    "0000000d49444154789c6360606060000000050001a5f645400000000049454e44ae426082"
)


def _visual_test_image_payload(image_format: str, *, quality: int | None = None) -> bytes:
    """Create one deterministic image payload for visual-deduplication coverage."""
    image = Image.new("RGB", (128, 96))
    image.putdata(
        [
            ((column * 37 + row * 11) % 256, (column * 7 + row * 29) % 256, (column * 19 + row * 5) % 256)
            for row in range(image.height)
            for column in range(image.width)
        ]
    )
    output = BytesIO()
    save_options = {"quality": quality} if quality is not None else {}
    image.save(output, format=image_format, **save_options)
    return output.getvalue()


@pytest.mark.parametrize("excluded", [
    {"channel": "analysis"},
    {"channel": "commentary"},
    {"channel": "summary"},
    {"metadata": {"channel": "commentary"}},
    {"recipient": "web.run"},
    {"recipient": "functions.search", "channel": "final"},
    {"end_turn": False},
    {"status": "in_progress"},
    {"status": "finished_partial"},
    {"metadata": {"is_visually_hidden_from_conversation": True}},
    {"content": {"content_type": "thoughts", "text": "Intermediate reasoning"}},
    {"content": {"content_type": "reasoning_recap", "text": "Reasoning summary"}},
    {"author": {"role": "tool"}},
])
def test_chatgpt_history_excludes_internal_messages_and_preserves_final_json(excluded: dict) -> None:
    final_text = '{"search_query": "This JSON is the requested final answer."}'
    payload = {"mapping": {
        "user": {"message": {
            "author": {"role": "user"},
            "content": {"content_type": "text", "parts": ["Return JSON"]},
        }},
        "internal": {"message": {
            "author": {"role": "assistant"},
            "content": {"content_type": "text", "parts": ["Checking sources"]},
            **excluded,
        }},
        "final": {"message": {
            "author": {"role": "assistant"},
            "recipient": "all", "channel": "final", "end_turn": True,
            "status": "finished_successfully",
            "content": {"content_type": "text", "parts": [final_text]},
        }},
    }}
    rows = _extract_chatgpt_conversation_messages(payload, "https://chatgpt.com/c/final-only", "now")
    assert [row["content_text"] for row in rows] == ["Return JSON", final_text]
    assert [row["message_index"] for row in rows] == [0, 1]
    assert [row["turn_index"] for row in rows] == [0, 0]


@pytest.mark.parametrize("content_type,hidden,expected", [
    ("text", False, 1),
    ("multimodal_text", False, 1),
    ("text", True, 0),
    ("user_editable_context", False, 0),
])
def test_chatgpt_history_preserves_user_json_but_excludes_hidden_context(
    content_type: str, hidden: bool, expected: int,
) -> None:
    payload = {"mapping": {"user": {"message": {
        "author": {"role": "user"},
        "metadata": {"is_visually_hidden_from_conversation": hidden},
        "content": {"content_type": content_type, "parts": ['{"search_query": []}']},
    }}}}
    rows = _extract_chatgpt_conversation_messages(payload, "https://chatgpt.com/c/user-json", "now")
    assert len(rows) == expected
    if expected:
        assert rows[0]["content_text"] == '{"search_query": []}'


@pytest.mark.parametrize("fetch_fails", [False, True])
def test_chatgpt_history_refilters_legacy_rows_even_with_matching_revision(
    tmp_path: Path, fetch_fails: bool,
) -> None:
    url = "https://chatgpt.com/c/legacy-filter"
    payload = {"mapping": {
        key: {"message": {
            "author": {"role": role}, "create_time": 1771059600,
            "content": {"parts": [key]},
        }}
        for key, role in (("user", "user"), ("progress", "assistant"), ("final", "assistant"))
    }}
    store = ChatGPTHistoryStore(tmp_path / "history.sqlite3")
    store.replace_conversation(url, payload, "2026-09-07T00:00:00Z", provider_revision="unchanged")
    store.save()
    legacy_rows = read_parquet_rows(store.path)
    for row in legacy_rows:
        row["schema_version"] = 2
    write_parquet_rows_atomic(store.path, legacy_rows, CHATGPT_HISTORY_SCHEMA)
    before = store.path.read_bytes()
    store = ChatGPTHistoryStore(store.path)
    payload["mapping"]["progress"]["message"]["channel"] = "commentary"
    payload["mapping"]["final"]["message"]["channel"] = "final"
    with patch(
        "app.core.chatgpt_downloader._get_chatgpt_api_json_via_page",
        return_value=payload,
        side_effect=RuntimeError("Unavailable") if fetch_fails else None,
    ) as fetch:
        result = cache_chatgpt_conversation_history(
            store, [url], object(), {}, TaskState("test"), lambda: False,
            conversation_revisions_by_id={"legacy-filter": "unchanged"},
        )
    fetch.assert_called_once()
    if fetch_fails:
        assert result == (0, 0, 0)
        assert store.path.read_bytes() == before
        return
    assert result == (1, 0, 0)
    rows = read_parquet_rows(store.path)
    assert [row["content_text"] for row in rows] == ["user", "final"]
    assert all(row["schema_version"] == CHATGPT_HISTORY_SCHEMA_VERSION for row in rows)
    assert all(row["first_seen_at"] == "2026-09-07T00:00:00Z" for row in rows)
    assert ChatGPTHistoryStore(store.path).conversation_revision_matches(url, "unchanged")


def test_chatgpt_history_cache_persists_visible_user_and_assistant_messages(tmp_path: Path) -> None:
    conversation_url = "https://chatgpt.com/c/session-complete"
    payload = {
        "title": "Complete session",
        "mapping": {
            "system-node": {
                "message": {"author": {"role": "system"}, "content": {"parts": ["ignored"]}}
            },
            "user-node": {
                "message": {
                    "author": {"role": "user"},
                    "create_time": 1771059600,
                    "content": {"parts": ["Please summarize this"]},
                }
            },
            "assistant-node": {
                "message": {
                    "author": {"role": "assistant"},
                    "create_time": 1771059900,
                    "content": {"parts": [{"text": "Here is the summary."}]},
                }
            },
        },
    }

    extracted = _extract_chatgpt_conversation_messages(
        payload,
        conversation_url,
        "2026-08-12T08:00:00Z",
    )
    assert [row["role"] for row in extracted] == ["user", "assistant"]
    assert [row["content_text"] for row in extracted] == [
        "Please summarize this",
        "Here is the summary.",
    ]
    assert [row["last_seen_at"] for row in extracted] == [
        "2026-02-14T09:00:00Z",
        "2026-02-14T09:05:00Z",
    ]

    history_store = ChatGPTHistoryStore(tmp_path / "llm" / "chatgpt" / "history.sqlite3")
    with patch(
        "app.core.chatgpt_downloader._get_chatgpt_api_json_via_page",
        return_value=payload,
    ):
        processed, new_messages, unchanged_sessions = cache_chatgpt_conversation_history(
            history_store,
            [conversation_url],
            object(),
            {},
            TaskState("test"),
            lambda: False,
        )

    rows = read_parquet_rows(history_store.path)
    assert processed == 1
    assert new_messages == 2
    assert unchanged_sessions == 0
    assert rows is not None
    assert [row["content_text"] for row in rows] == [
        "Please summarize this",
        "Here is the summary.",
    ]
    assert [row["last_seen_at"] for row in rows] == [
        "2026-02-14T09:00:00Z",
        "2026-02-14T09:05:00Z",
    ]


def test_chatgpt_history_cache_skips_only_matching_revisions(tmp_path: Path) -> None:
    conversation_url = "https://chatgpt.com/c/session-already-cached"
    history_store = ChatGPTHistoryStore(tmp_path / "llm" / "chatgpt" / "history.sqlite3")
    history_store.replace_conversation(
        conversation_url,
        {
            "mapping": {
                "user": {
                    "message": {
                        "author": {"role": "user"},
                        "create_time": 1771059600,
                        "content": {"parts": ["Already cached"]},
                    }
                }
            }
        },
        "2026-08-12T08:00:00Z",
        provider_revision="revision-1",
    )
    history_store.save()
    history_store = ChatGPTHistoryStore(history_store.path)

    with patch("app.core.chatgpt_downloader._get_chatgpt_api_json_via_page") as api_get:
        processed, new_messages, unchanged_sessions = cache_chatgpt_conversation_history(
            history_store,
            [conversation_url],
            object(),
            {},
            TaskState("test"),
            lambda: False,
            conversation_revisions_by_id={"session-already-cached": "revision-1"},
            conversation_titles_by_id={"session-already-cached": "Renamed cached session"},
        )

    assert (processed, new_messages, unchanged_sessions) == (1, 0, 1)
    api_get.assert_not_called()

    assert read_parquet_rows(history_store.path)[0]["conversation_title"] == "Renamed cached session"


def test_chatgpt_history_cache_refreshes_legacy_capture_times(tmp_path: Path) -> None:
    conversation_url = "https://chatgpt.com/c/session-legacy-time"
    captured_at = "2026-08-12T08:00:00Z"
    legacy_payload = {
        "mapping": {
            "user": {
                "message": {
                    "author": {"role": "user"},
                    "content": {"parts": ["Legacy message"]},
                }
            }
        }
    }
    refreshed_payload = {
        "mapping": {
            "user": {
                "message": {
                    "author": {"role": "user"},
                    "create_time": 1771059600,
                    "content": {"parts": ["Legacy message"]},
                }
            }
        }
    }
    history_store = ChatGPTHistoryStore(tmp_path / "llm" / "chatgpt" / "history.sqlite3")
    history_store.replace_conversation(conversation_url, legacy_payload, captured_at)
    history_store.save()

    with patch(
        "app.core.chatgpt_downloader._get_chatgpt_api_json_via_page",
        return_value=refreshed_payload,
    ) as api_get:
        processed, new_messages, unchanged_sessions = cache_chatgpt_conversation_history(
            history_store,
            [conversation_url],
            object(),
            {},
            TaskState("test"),
            lambda: False,
        )

    rows = read_parquet_rows(history_store.path)
    assert (processed, new_messages, unchanged_sessions) == (1, 0, 1)
    assert rows is not None
    assert rows[0]["first_seen_at"] == captured_at
    assert rows[0]["last_seen_at"] == "2026-02-14T09:00:00Z"
    api_get.assert_called_once()


def test_chatgpt_history_cache_refreshes_rows_without_source_timestamps(tmp_path: Path) -> None:
    conversation_url = "https://chatgpt.com/c/session-missing-time"
    history_path = tmp_path / "llm" / "chatgpt" / "history.sqlite3"
    write_parquet_rows_atomic(
        history_path,
        [
            {
                "schema_version": 1,
                "platform": "chatgpt",
                "conversation_id": "session-missing-time",
                "conversation_url": conversation_url,
                "conversation_title": "Missing source time",
                "message_key": "session-missing-time:user",
                "turn_index": 0,
                "message_index": 0,
                "role": "user",
                "author_label": "You",
                "content_text": "Needs a source timestamp",
                "content_html": "",
                "content_sha256": "missing-time-hash",
                "source_links": [],
                "model_label": "",
                "first_seen_at": "2026-08-12T08:00:00Z",
                "last_seen_at": "",
            }
        ],
        CHATGPT_HISTORY_SCHEMA,
    )

    history_store = ChatGPTHistoryStore(history_path)

    assert history_store.conversation_needs_timestamp_refresh(conversation_url)


class _FakeResponse:
    ok = True
    status = 200
    headers = {"content-type": "image/png"}

    def body(self) -> bytes:
        return PNG_PAYLOAD


class _FakeRequest:
    def __init__(self) -> None:
        self.urls: list[str] = []

    def get(self, url: str, **_kwargs) -> _FakeResponse:
        self.urls.append(url)
        return _FakeResponse()


class _FakeContext:
    def __init__(self) -> None:
        self.request = _FakeRequest()


def test_chatgpt_url_helpers_accept_original_estuary_assets() -> None:
    source_url = (
        "https://chatgpt.com/backend-api/estuary/content?"
        "id=file_0000000090648211ba8e0181b729f6b1&ts=496144&p=fs"
    )

    assert extract_chatgpt_file_id(source_url) == "file_0000000090648211ba8e0181b729f6b1"
    assert infer_image_extension(source_url, "image/png; charset=binary") == ".png"
    assert infer_image_extension(source_url, "image/png", b"\xff\xd8\xfflegacy-jpeg") == ".jpg"
    assert looks_like_image(PNG_PAYLOAD)
    assert not looks_like_image(b"<html>not an image</html>")
    assert chatgpt_target_dir(DEFAULT_CHATGPT_PROJECT_NAME).name == DEFAULT_CHATGPT_PROJECT_NAME
    assert _chatgpt_project_id(DEFAULT_CHATGPT_PROJECT_URL) == "g-p-demo-project"


def test_chatgpt_excludes_user_uploads_from_every_cache_mode() -> None:
    base = {
        "source_url": "https://chatgpt.com/backend-api/estuary/content?id=file_role",
        "file_id": "file_role",
        "conversation_url": "https://chatgpt.com/g/project/c/role",
    }

    assert not should_cache_chatgpt_candidate(ChatGPTImageCandidate(**base, message_role="user"))
    assert not should_cache_chatgpt_candidate(ChatGPTImageCandidate(**base, message_role=" User "))
    assert should_cache_chatgpt_candidate(ChatGPTImageCandidate(**base, message_role="assistant"))
    assert should_cache_chatgpt_candidate(ChatGPTImageCandidate(**base))

    known_upload = dict(base, file_id="file_000000000e6471fd89cf0af9b5bd16e5")
    assert not should_cache_chatgpt_candidate(ChatGPTImageCandidate(**known_upload, message_role="user"))
    assert not should_cache_chatgpt_candidate(ChatGPTImageCandidate(**dict(base, source_url="")))
    assert not should_cache_chatgpt_candidate(
        ChatGPTImageCandidate(
            **dict(
                base,
                source_url=(
                    "https://chatgpt.com/backend-api/estuary/content?"
                    "id=asset%23file_role%23thumbnail"
                ),
            )
        )
    )


def test_chatgpt_extracts_every_image_asset_and_prompt_from_all_conversation_branches() -> None:
    payload = {
        "current_node": "assistant-message",
        "mapping": {
            "user-message": {
                "parent": None,
                "message": {
                    "author": {"role": "user"},
                    "content": {
                        "parts": [
                            "**Keep the subject centered.**\n\n- Use soft studio light\n- Preserve the blue backdrop",
                            {
                                "asset_pointer": "file-service://file_user_original",
                                "content_type": "image/png",
                                "width": 1_024,
                                "height": 1_536,
                                "file_name": "user-reference.png",
                            },
                            {
                                "asset_pointer": "file-service://file_document",
                                "content_type": "application/pdf",
                            },
                        ]
                    },
                }
            },
            "assistant-message": {
                "parent": "user-message",
                "message": {
                    "author": {"role": "assistant"},
                    "content": {
                        "parts": [
                            {
                                "image_asset_pointer": "file-service://file_assistant_original",
                                "content_type": "image_asset_pointer",
                                "width": 1_536,
                                "height": 1_024,
                            },
                            {
                                "image_asset_pointer": "sediment://file_historical_missing",
                                "content_type": "image_asset_pointer",
                            }
                        ]
                    },
                }
            },
            "stale-branch-message": {
                "parent": "user-message",
                "message": {
                    "author": {"role": "assistant"},
                    "content": {
                        "parts": [
                            {
                                "asset_pointer": "sediment://file_stale_branch",
                                "content_type": "image_asset_pointer",
                            },
                            {
                                "asset_pointer": "file-service://file_branch_original",
                                "content_type": "image_asset_pointer",
                            }
                        ]
                    },
                },
            },
        }
    }

    candidates = _extract_chatgpt_conversation_image_payloads(payload)

    assert {candidate["fileId"] for candidate in candidates} == {
        "file_user_original",
        "file_assistant_original",
        "file_branch_original",
    }
    by_file_id = {candidate["fileId"]: candidate for candidate in candidates}
    assert by_file_id["file_user_original"]["messageRole"] == "user"
    assert by_file_id["file_user_original"]["width"] == 1_024
    assert by_file_id["file_assistant_original"]["messageRole"] == "assistant"
    expected_prompt = "**Keep the subject centered.**\n\n- Use soft studio light\n- Preserve the blue backdrop"
    assert by_file_id["file_user_original"]["promptMarkdown"] == expected_prompt
    assert by_file_id["file_assistant_original"]["promptMarkdown"] == expected_prompt
    assert by_file_id["file_branch_original"]["promptMarkdown"] == expected_prompt


def test_chatgpt_project_index_keeps_only_current_project_images() -> None:
    state = TaskState("test")
    state.update(discovered_images=2_344, queued_tweets=1_643, progress_unit="sessions")

    class _JsonResponse:
        ok = True
        status = 200

        def __init__(self, payload: dict[str, object]) -> None:
            self.payload = payload

        def text(self) -> str:
            return json.dumps(self.payload)

    class _IndexRequest:
        def __init__(self) -> None:
            self.urls: list[str] = []

        def get(self, url: str, **_kwargs) -> _JsonResponse:
            self.urls.append(url)
            snapshot = state.snapshot()
            assert snapshot["queued_tweets"] == 0
            assert snapshot["progress_unit"] == "images"
            if "after=next-page" in url:
                assert snapshot["message"].endswith("after page 1.")
                return _JsonResponse(
                    {
                        "items": [
                            {
                                "conversation_id": "project-second",
                                "asset_pointer": "file-service://file_project_second",
                                "url": "https://chatgpt.com/backend-api/estuary/content?id=file_project_second&sig=two",
                                "width": 1_536,
                                "height": 1_024,
                                "created_at": 1_786_362_721.382649,
                            }
                        ]
                    }
                )
            return _JsonResponse(
                {
                    "items": [
                        {
                            "conversation_id": "different-project",
                            "asset_pointer": "file-service://file_other_project",
                            "url": "https://chatgpt.com/backend-api/estuary/content?id=file_other_project&sig=other",
                        },
                        {
                            "conversation_id": "project-first",
                            "asset_pointer": "file-service://file_project_first",
                            "url": "https://chatgpt.com/backend-api/estuary/content?id=file_project_first&sig=one",
                            "encodings": {
                                "thumbnail": {
                                    "path": "https://chatgpt.com/backend-api/estuary/content?id=file_project_first&sig=thumb"
                                }
                            },
                            "width": 1_024,
                            "height": 1_536,
                            "created_at": 1_786_362_700.25,
                        },
                    ],
                    "cursor": "next-page",
                }
            )

    class _IndexContext:
        def __init__(self) -> None:
            self.request = _IndexRequest()

    context = _IndexContext()
    request_headers = {"authorization": "Bearer test-token", "oai-device-id": "device-id"}
    candidates = collect_chatgpt_project_index_images(
        context,
        DEFAULT_CHATGPT_PROJECT_URL,
        [
            "https://chatgpt.com/g/g-p-demo-project/c/project-first",
            "https://chatgpt.com/g/g-p-demo-project/c/project-second",
        ],
        request_headers,
        state,
        should_stop=lambda: False,
        conversation_titles_by_id={
            "project-first": "master 21",
            "project-second": "master 22",
        },
    )

    assert {candidate.file_id for candidate in candidates} == {
        "file_project_first",
        "file_project_second",
    }
    assert all(candidate.request_headers == request_headers for candidate in candidates)
    assert {candidate.file_id: candidate.created_at for candidate in candidates} == {
        "file_project_first": "1786362700.25",
        "file_project_second": "1786362721.382649",
    }
    assert {candidate.file_id: candidate.conversation_title for candidate in candidates} == {
        "file_project_first": "master 21",
        "file_project_second": "master 22",
    }
    assert any("after=next-page" in url for url in context.request.urls)
    snapshot = state.snapshot()
    assert snapshot["discovered_images"] == 2_344
    assert snapshot["queued_tweets"] == 0
    assert snapshot["message"].endswith("after page 2.")


def test_chatgpt_project_index_rejects_partial_results_after_retries() -> None:
    class _JsonResponse:
        ok = True
        status = 200

        @staticmethod
        def text() -> str:
            return json.dumps(
                {
                    "items": [
                        {
                            "conversation_id": "project-first",
                            "asset_pointer": "file-service://file_project_first",
                            "url": "https://chatgpt.com/backend-api/estuary/content?id=file_project_first",
                        }
                    ],
                    "cursor": "next-page",
                }
            )

    class _InterruptedRequest:
        def __init__(self) -> None:
            self.calls = 0

        def get(self, _url: str, **_kwargs):
            self.calls += 1
            if self.calls == 1:
                return _JsonResponse()
            raise RuntimeError("Safari request failed: Load failed")

    context = type("InterruptedContext", (), {"request": _InterruptedRequest()})()
    state = TaskState("test")

    with patch("app.core.chatgpt_downloader.wait_for_cache_scan", return_value=False) as wait, pytest.raises(
        RuntimeError,
        match="stopped before pagination completed",
    ):
        collect_chatgpt_project_index_images(
            context,
            DEFAULT_CHATGPT_PROJECT_URL,
            ["https://chatgpt.com/c/project-first"],
            {"authorization": "Bearer test-token"},
            state,
            should_stop=lambda: False,
        )

    assert context.request.calls == 4
    assert len(wait.call_args_list) == 2
    assert state.snapshot()["discovered_images"] == 1


def test_chatgpt_project_index_backfills_prompts_from_conversation_mappings() -> None:
    conversation_url = "https://chatgpt.com/c/project-first"
    candidate = ChatGPTImageCandidate(
        source_url="https://chatgpt.com/backend-api/estuary/content?id=file_project_first&sig=one",
        file_id="file_project_first",
        conversation_url=conversation_url,
        request_headers={"authorization": "Bearer test-token"},
    )
    payload = {
        "title": "Prompt metadata conversation",
        "current_node": "assistant-message",
        "mapping": {
            "user-message": {
                "parent": None,
                "message": {
                    "author": {"role": "user"},
                    "content": {"parts": ["**Create this image.**\n\n- Preserve the framing"]},
                },
            },
            "assistant-message": {
                "parent": "user-message",
                "message": {
                    "author": {"role": "assistant"},
                    "content": {
                        "parts": [
                            {
                                "asset_pointer": "sediment://file_project_first",
                                "content_type": "image_asset_pointer",
                            }
                        ]
                    },
                },
            },
        },
    }
    state = TaskState("test")
    persisted: list[ChatGPTImageCandidate] = []

    def persist_batch(candidates) -> int:
        persisted.extend(candidates)
        return len(candidates)

    with patch(
        "app.core.chatgpt_downloader._get_chatgpt_api_json",
        return_value=payload,
    ) as api_get:
        enriched = enrich_chatgpt_project_index_prompts(
            object(),
            DEFAULT_CHATGPT_PROJECT_URL,
            [candidate],
            {"authorization": "Bearer test-token"},
            state,
            should_stop=lambda: False,
            persist_batch=persist_batch,
        )

    assert enriched[0].source_url == candidate.source_url
    assert enriched[0].request_headers == candidate.request_headers
    assert enriched[0].prompt_markdown == "**Create this image.**\n\n- Preserve the framing"
    assert enriched[0].conversation_title == "Prompt metadata conversation"
    assert [item.file_id for item in persisted] == [candidate.file_id]
    assert api_get.call_count == 1
    assert api_get.call_args.args[1] == "https://chatgpt.com/backend-api/conversation/project-first"
    assert any("matched 1/1 images" in event for event in state.snapshot()["recent_events"])


def test_chatgpt_conversation_mapping_replaces_a_stale_project_index_prompt() -> None:
    conversation_url = "https://chatgpt.com/c/project-first"
    candidate = ChatGPTImageCandidate(
        source_url="https://chatgpt.com/backend-api/estuary/content?id=file_project_first&sig=one",
        file_id="file_project_first",
        conversation_url=conversation_url,
        prompt_markdown="Short stale project-index prompt",
        conversation_title="master 37",
        request_headers={"authorization": "Bearer test-token"},
    )
    authoritative_prompt = "**Keep this pose.**\n\n- Preserve the exact proportions\n- Use a white studio"
    payload = {
        "title": "master 37",
        "mapping": {
            "user-message": {
                "parent": None,
                "message": {
                    "author": {"role": "user"},
                    "content": {"parts": [authoritative_prompt]},
                },
            },
            "assistant-message": {
                "parent": "user-message",
                "message": {
                    "author": {"role": "assistant"},
                    "content": {
                        "parts": [
                            {
                                "asset_pointer": "sediment://file_project_first",
                                "content_type": "image_asset_pointer",
                            }
                        ]
                    },
                },
            },
        },
    }

    with patch(
        "app.core.chatgpt_downloader._get_chatgpt_api_json",
        return_value=payload,
    ) as api_get:
        enriched = enrich_chatgpt_project_index_prompts(
            object(),
            DEFAULT_CHATGPT_PROJECT_URL,
            [candidate],
            {"authorization": "Bearer test-token"},
            TaskState("test"),
            should_stop=lambda: False,
        )

    assert enriched[0].prompt_markdown == authoritative_prompt
    api_get.assert_called_once()


def test_chatgpt_authoritative_empty_prompt_clears_stale_catalog_metadata(tmp_path: Path) -> None:
    target_dir = tmp_path / "media" / "chatgpt" / "demo-project"
    conversation_url = "https://chatgpt.com/c/project-first"
    candidate = ChatGPTImageCandidate(
        source_url="https://chatgpt.com/backend-api/estuary/content?id=file_project_first",
        file_id="file_project_first",
        conversation_url=conversation_url,
        prompt_markdown="Stale prompt from a different image",
    )
    catalog = ChatGPTImageCatalog.build(target_dir)
    catalog.entries_by_file_id[candidate.file_id] = ChatGPTCatalogEntry(
        file_id=candidate.file_id,
        relative_path="img_file_project_first.png",
        content_sha256="",
        content_bytes=0,
        source_url=candidate.source_url,
        conversation_url=conversation_url,
        alt_text="",
        width=1_024,
        height=1_536,
        first_seen_at="2026-08-12T00:00:00Z",
        last_seen_at="2026-08-12T00:00:00Z",
        prompt_markdown=candidate.prompt_markdown,
    )

    cleared = replace(
        candidate,
        prompt_markdown="",
        prompt_metadata_authoritative=True,
    )

    assert catalog.update_metadata_batch((cleared,)) == 1
    assert catalog.entries_by_file_id[candidate.file_id].prompt_markdown == ""


def test_chatgpt_project_index_backfills_a_missing_session_title_even_with_a_prompt() -> None:
    conversation_url = "https://chatgpt.com/c/project-first"
    candidate = ChatGPTImageCandidate(
        source_url="https://chatgpt.com/backend-api/estuary/content?id=file_project_first",
        file_id="file_project_first",
        conversation_url=conversation_url,
        prompt_markdown="Already cached prompt",
    )
    payload = {
        "title": "master 21",
        "mapping": {},
    }

    with patch(
        "app.core.chatgpt_downloader._get_chatgpt_api_json",
        return_value=payload,
    ) as api_get:
        enriched = enrich_chatgpt_project_index_prompts(
            object(),
            DEFAULT_CHATGPT_PROJECT_URL,
            [candidate],
            {"authorization": "Bearer test-token"},
            TaskState("test"),
            should_stop=lambda: False,
        )

    assert enriched[0].prompt_markdown == "Already cached prompt"
    assert enriched[0].conversation_title == "master 21"
    api_get.assert_called_once()


def test_chatgpt_prompt_backfill_skips_conversations_with_complete_catalog_metadata() -> None:
    candidate = ChatGPTImageCandidate(
        source_url="https://chatgpt.com/backend-api/estuary/content?id=file_complete",
        file_id="file_complete",
        conversation_url="https://chatgpt.com/c/complete",
        prompt_markdown="Authoritative cached prompt",
        conversation_title="master 21",
    )
    state = TaskState("test")

    with patch("app.core.chatgpt_downloader._get_chatgpt_api_json") as api_get:
        enriched = enrich_chatgpt_project_index_prompts(
            object(),
            DEFAULT_CHATGPT_PROJECT_URL,
            [candidate],
            {"authorization": "Bearer test-token"},
            state,
            should_stop=lambda: False,
            skip_complete_conversations=True,
        )

    assert enriched == [candidate]
    api_get.assert_not_called()
    assert any(
        "Reused complete cached prompt metadata for 1 ChatGPT sessions" in event
        for event in state.snapshot()["recent_events"]
    )


def test_chatgpt_prompt_rate_limit_defers_metadata_without_blocking_image_sync() -> None:
    candidate = ChatGPTImageCandidate(
        source_url="https://chatgpt.com/backend-api/estuary/content?id=file_rate_limited",
        file_id="file_rate_limited",
        conversation_url="https://chatgpt.com/c/rate-limited",
        request_headers={"authorization": "Bearer test-token"},
    )
    state = TaskState("test")

    with patch(
        "app.core.chatgpt_downloader._get_chatgpt_api_json",
        side_effect=RuntimeError("ChatGPT API request returned HTTP 429."),
    ) as api_get, patch("app.core.chatgpt_downloader.time.sleep") as sleep:
        enriched = enrich_chatgpt_project_index_prompts(
            object(),
            DEFAULT_CHATGPT_PROJECT_URL,
            [candidate],
            {"authorization": "Bearer test-token"},
            state,
            should_stop=lambda: False,
        )

    assert enriched == [candidate]
    assert api_get.call_count == 1
    sleep.assert_not_called()
    assert any(
        "deferring the remaining prompt metadata and continuing the image sync" in event
        for event in state.snapshot()["recent_events"]
    )


def test_chatgpt_prompt_backfill_reports_each_incomplete_session_result() -> None:
    complete = ChatGPTImageCandidate(
        source_url="https://chatgpt.com/backend-api/estuary/content?id=file_complete",
        file_id="file_complete",
        conversation_url="https://chatgpt.com/c/complete",
        prompt_markdown="Cached prompt",
        conversation_title="Cached title",
    )
    incomplete = [
        ChatGPTImageCandidate(
            source_url=f"https://chatgpt.com/backend-api/estuary/content?id=file_pending_{index}",
            file_id=f"file_pending_{index}",
            conversation_url=f"https://chatgpt.com/c/pending-{index}",
        )
        for index in range(3)
    ]
    sibling = replace(incomplete[0], file_id="file_sibling")
    state = TaskState("test")
    state.update(progress_unit="images", queued_tweets=1_778, processed_tweets=1_778)
    observed_progress = []

    def fetch_mapping(_context, url, _headers, **_kwargs):
        snapshot = state.snapshot()
        observed_progress.append((
            snapshot["phase"], snapshot["progress_unit"],
            snapshot["processed_tweets"], snapshot["queued_tweets"],
        ))
        if url.endswith("pending-1"):
            raise RuntimeError("ChatGPT API request returned HTTP 503.")
        return {"title": "Recovered title", "mapping": {}}

    with patch(
        "app.core.chatgpt_downloader._get_chatgpt_api_json", side_effect=fetch_mapping,
    ) as api_get:
        enriched = enrich_chatgpt_project_index_prompts(
            object(),
            DEFAULT_CHATGPT_PROJECT_URL,
            [complete, *incomplete, sibling],
            {"authorization": "Bearer test-token"},
            state,
            should_stop=lambda: False,
            skip_complete_conversations=True,
        )

    assert observed_progress == [
        ("enriching", "sessions", 0, 3),
        ("enriching", "sessions", 1, 3),
        ("enriching", "sessions", 2, 3),
    ]
    snapshot = state.snapshot()
    assert snapshot["processed_tweets"] == snapshot["queued_tweets"] == 3
    assert snapshot["failed_tweets"] == 0
    assert api_get.call_count == 3
    assert enriched[0] == complete
    assert enriched[-1].conversation_title == "Recovered title"


@pytest.mark.parametrize("completed_before_expiry", [1, 2])
def test_chatgpt_prompt_budget_defers_remaining_reads_and_persists_partial_metadata(
    tmp_path: Path, completed_before_expiry: int,
) -> None:
    candidates = [
        ChatGPTImageCandidate(
            source_url=f"https://chatgpt.com/backend-api/estuary/content?id=file_budget_{index}",
            file_id=f"file_budget_{index}",
            conversation_url=f"https://chatgpt.com/c/budget-{index}",
        )
        for index in range(3)
    ]
    catalog = ChatGPTImageCatalog(tmp_path / "media" / "chatgpt" / "budget-test")
    for candidate in candidates:
        assert download_chatgpt_image(_FakeContext(), catalog, catalog.target_dir, candidate)
    state = TaskState("test")
    clock = [100.0]
    fetched_file_ids = []

    def fetch_mapping(_context, url, _headers, **_kwargs):
        index = int(url.rsplit("-", 1)[1])
        candidate = candidates[index]
        fetched_file_ids.append(candidate.file_id)
        clock[0] += 61.0 if len(fetched_file_ids) == completed_before_expiry else 1.0
        return {
            "title": f"Recovered session {index}",
            "mapping": {
                "user": {
                    "parent": None,
                    "message": {
                        "author": {"role": "user"},
                        "content": {"parts": [f"Recovered prompt {index}"]},
                    },
                },
                "assistant": {
                    "parent": "user",
                    "message": {
                        "author": {"role": "assistant"},
                        "content": {"parts": [{
                            "asset_pointer": f"sediment://{candidate.file_id}",
                            "content_type": "image_asset_pointer",
                        }]},
                    },
                },
            },
        }

    with patch(
        "app.core.chatgpt_downloader.time.monotonic", side_effect=lambda: clock[0],
    ), patch(
        "app.core.chatgpt_downloader._get_chatgpt_api_json", side_effect=fetch_mapping,
    ) as api_get:
        enriched = enrich_chatgpt_project_index_prompts(
            object(),
            DEFAULT_CHATGPT_PROJECT_URL,
            candidates,
            {"authorization": "Bearer test-token"},
            state,
            should_stop=lambda: False,
            persist_batch=catalog.update_metadata_batch,
            time_budget_seconds=60.0,
        )

    assert api_get.call_count == completed_before_expiry
    rows = read_parquet_rows(catalog.catalog_path)
    assert rows is not None
    saved = {row["file_id"]: row for row in rows}
    for index, candidate in enumerate(enriched):
        expected_prompt = f"Recovered prompt {index}" if index < completed_before_expiry else ""
        assert candidate.prompt_markdown == expected_prompt
        assert saved[candidate.file_id]["prompt_markdown"] == expected_prompt
    snapshot = state.snapshot()
    assert snapshot["phase"] == "enriching"
    assert snapshot["progress_unit"] == "sessions"
    assert snapshot["processed_tweets"] == completed_before_expiry
    assert snapshot["queued_tweets"] == len(candidates)
    assert snapshot["failed_tweets"] == snapshot["task_failures"] == 0
    assert any(
        "budget" in event.lower() and "deferring" in event.lower()
        for event in snapshot["recent_events"]
    )


def test_chatgpt_prompt_metadata_uses_three_isolated_safari_pages_concurrently() -> None:
    context = SafariContext(DEFAULT_CHATGPT_PROJECT_URL)

    class _Page:
        def __init__(self) -> None:
            self.context = context
            self.closed = False

        def close(self) -> None:
            self.closed = True

    pages = [_Page(), _Page(), _Page()]
    active_lock = Lock()
    all_started = Event()
    active_calls = 0
    maximum_active_calls = 0

    def fetch_mapping(_page, _url, _headers):
        nonlocal active_calls, maximum_active_calls
        with active_lock:
            active_calls += 1
            maximum_active_calls = max(maximum_active_calls, active_calls)
            if active_calls == 3:
                all_started.set()
        assert all_started.wait(timeout=1)
        with active_lock:
            active_calls -= 1
        return {"mapping": {}}

    conversation_urls = [f"https://chatgpt.com/c/parallel-{index}" for index in range(3)]
    with patch.object(context, "new_page", side_effect=pages[1:]), patch(
        "app.core.chatgpt_downloader.open_chatgpt_page"
    ), patch(
        "app.core.chatgpt_downloader._get_chatgpt_api_json_via_page",
        side_effect=fetch_mapping,
    ):
        results = list(
            _iter_parallel_safari_prompt_metadata_results(
                pages[0],
                DEFAULT_CHATGPT_PROJECT_URL,
                conversation_urls,
                {"authorization": "Bearer test-token"},
                should_stop=lambda: False,
                worker_count=3,
            )
        )

    assert maximum_active_calls == 3
    assert {result.conversation_url for result in results} == set(conversation_urls)
    assert pages[0].closed is False
    assert pages[1].closed is True
    assert pages[2].closed is True


@pytest.mark.parametrize("error_type", (PlaywrightError, RuntimeError))
def test_chatgpt_api_retries_transient_browser_connection_errors(error_type) -> None:
    class _JsonResponse:
        ok = True
        status = 200

        @staticmethod
        def text() -> str:
            return '{"items": []}'

    class _RetryingRequest:
        def __init__(self) -> None:
            self.attempts = 0

        def get(self, _url: str, **_kwargs):
            self.attempts += 1
            if self.attempts < 3:
                raise error_type("socket hang up")
            return _JsonResponse()

    class _RetryingContext:
        def __init__(self) -> None:
            self.request = _RetryingRequest()

    context = _RetryingContext()
    with patch("app.core.chatgpt_downloader.time.sleep") as sleep:
        payload = _get_chatgpt_api_json(context, "https://chatgpt.com/backend-api/test", {})

    assert payload == {"items": []}
    assert context.request.attempts == 3
    assert [call.args[0] for call in sleep.call_args_list] == [1.0, 2.0]


def test_chatgpt_api_retries_rate_limits_with_retry_after() -> None:
    class _RateLimitedResponse:
        ok = False
        status = 429
        headers = {"Retry-After": "4"}

    class _ReadyResponse:
        ok = True
        status = 200
        headers = {}

        @staticmethod
        def text() -> str:
            return '{"items": []}'

    class _RateLimitedRequest:
        def __init__(self) -> None:
            self.attempts = 0

        def get(self, _url: str, **_kwargs):
            self.attempts += 1
            return _RateLimitedResponse() if self.attempts == 1 else _ReadyResponse()

    class _RateLimitedContext:
        def __init__(self) -> None:
            self.request = _RateLimitedRequest()

    context = _RateLimitedContext()
    with patch("app.core.chatgpt_downloader.time.sleep") as sleep:
        payload = _get_chatgpt_api_json(context, "https://chatgpt.com/backend-api/test", {})

    assert payload == {"items": []}
    assert context.request.attempts == 2
    sleep.assert_called_once_with(4.0)


@pytest.mark.parametrize(
    ("error_kind", "error_type", "message"),
    [
        ("rate_limit", ChatGPTRateLimitError, "HTTP 429"),
        ("server_error", RuntimeError, "HTTP 503"),
        ("browser_error", RuntimeError, "transient browser connection retries"),
        ("runtime_error", RuntimeError, "transient browser connection retries"),
        ("invalid_json", RuntimeError, "invalid JSON"),
    ],
)
def test_chatgpt_api_single_attempt_budget_never_retries_or_sleeps(
    error_kind: str, error_type: type[RuntimeError], message: str,
) -> None:
    status = 429 if error_kind == "rate_limit" else 503 if error_kind == "server_error" else 200
    response = SimpleNamespace(
        ok=status == 200,
        status=status,
        headers={"Retry-After": "4"},
        text=lambda: "invalid JSON",
    )
    error = (
        PlaywrightError("socket hang up") if error_kind == "browser_error"
        else RuntimeError("socket hang up") if error_kind == "runtime_error"
        else None
    )
    fetch = Mock(return_value=response, side_effect=error)
    context = SimpleNamespace(request=SimpleNamespace(get=fetch))

    with patch("app.core.chatgpt_downloader.time.sleep") as sleep, pytest.raises(
        error_type, match=message,
    ):
        _get_chatgpt_api_json(
            context,
            "https://chatgpt.com/backend-api/test",
            {"authorization": "Bearer test-token"},
            timeout_ms=1_250,
            max_attempts=1,
        )

    fetch.assert_called_once_with(
        "https://chatgpt.com/backend-api/test",
        timeout=1_250,
        headers={"authorization": "Bearer test-token"},
    )
    sleep.assert_not_called()


@pytest.mark.parametrize("stop_before_request", [False, True])
def test_chatgpt_api_interrupts_before_a_retry_without_sleeping(stop_before_request: bool) -> None:
    stop = Event()
    if stop_before_request:
        stop.set()

    def interrupted_fetch(*_args, **_kwargs):
        stop.set()
        raise RuntimeError("socket hang up")

    fetch = Mock(side_effect=interrupted_fetch)
    context = SimpleNamespace(request=SimpleNamespace(get=fetch))
    with patch("app.core.chatgpt_downloader.time.sleep") as sleep, patch(
        "app.core.chatgpt_downloader.wait_for_cache_scan",
    ) as wait, pytest.raises(RuntimeError, match="request interrupted"):
        _get_chatgpt_api_json(
            context, "https://chatgpt.com/backend-api/test", {}, should_stop=stop.is_set,
        )

    assert fetch.call_count == (0 if stop_before_request else 1)
    sleep.assert_not_called()
    wait.assert_not_called()


@pytest.mark.parametrize("bounded", [False, True])
def test_chatgpt_safari_page_api_forwards_timeout_and_optional_retry_controls(bounded: bool) -> None:
    response = SimpleNamespace(ok=True, status=200, text=lambda: '{"mapping": {}}')
    fetch = Mock(return_value=response)
    context = SafariContext(DEFAULT_CHATGPT_PROJECT_URL)
    context.request = SimpleNamespace(get_from_page=fetch)
    page = SimpleNamespace(context=context, url=DEFAULT_CHATGPT_PROJECT_URL)
    def should_stop() -> bool:
        return False
    options = {"max_attempts": 1, "should_stop": should_stop} if bounded else {}

    payload = _get_chatgpt_api_json_via_page(
        page,
        "https://chatgpt.com/backend-api/conversation/project-first",
        {"authorization": "Bearer test-token", "cookie": "must-not-be-forwarded"},
        timeout_ms=1_250,
        **options,
    )

    assert payload == {"mapping": {}}
    fetch.assert_called_once_with(
        page,
        "https://chatgpt.com/backend-api/conversation/project-first",
        timeout=1_250,
        headers={
            "authorization": "Bearer test-token",
            "Accept": "application/json",
            "Referer": DEFAULT_CHATGPT_PROJECT_URL,
        },
        **options,
    )


@pytest.mark.parametrize("timeout_ms", [60_000, 1_250])
def test_chatgpt_browser_page_api_uses_authorized_fetch_headers(timeout_ms: int) -> None:
    class _AuthorizedPage:
        def __init__(self) -> None:
            self.argument: dict[str, object] = {}

        def evaluate(self, _script: str, argument: dict[str, object]) -> dict[str, object]:
            self.argument = argument
            return {"status": 200, "payload": {"mapping": {"node": {}}}}

    page = _AuthorizedPage()
    payload = _get_chatgpt_api_json_via_page(
        page,
        "https://chatgpt.com/backend-api/conversation/project-first",
        {
            "authorization": "Bearer test-token",
            "oai-device-id": "device-id",
            "cookie": "must-not-be-forwarded",
        },
        timeout_ms=timeout_ms,
    )

    assert payload == {"mapping": {"node": {}}}
    assert page.argument["timeoutMs"] == timeout_ms
    assert page.argument["headers"] == {
        "authorization": "Bearer test-token",
        "oai-device-id": "device-id",
        "Accept": "application/json",
    }


def test_chatgpt_loads_and_reuses_safari_session_authorization() -> None:
    class _SessionResponse:
        ok = True
        status = 200

        @staticmethod
        def text() -> str:
            return '{"accessToken":"test-token"}'

    class _SessionRequest:
        def __init__(self) -> None:
            self.calls: list[tuple[str, dict[str, object]]] = []

        def get(self, url: str, **kwargs) -> _SessionResponse:
            self.calls.append((url, kwargs))
            return _SessionResponse()

    context = SafariContext("https://chatgpt.com/")
    context.request = _SessionRequest()

    first = _load_chatgpt_session_request_headers(context, "https://chatgpt.com/")
    second = _load_chatgpt_session_request_headers(context, "https://chatgpt.com/")

    assert first == second == {"authorization": "Bearer test-token"}
    assert len(context.request.calls) == 1
    assert context.request.calls[0][0] == "https://chatgpt.com/api/auth/session"


@pytest.mark.parametrize("safari", [False, True])
def test_chatgpt_session_authorization_forwards_bounded_transport_controls(safari: bool) -> None:
    context = SafariContext(DEFAULT_CHATGPT_PROJECT_URL) if safari else object()
    page = object()
    if safari:
        context.pages.append(page)
    def should_stop() -> bool:
        return False
    with patch(
        "app.core.chatgpt_downloader._get_chatgpt_api_json",
        return_value={"accessToken": "test-token"},
    ) as api_get, patch(
        "app.core.chatgpt_downloader._get_chatgpt_api_json_via_page",
        return_value={"accessToken": "test-token"},
    ) as page_get:
        headers = _load_chatgpt_session_request_headers(
            context,
            DEFAULT_CHATGPT_PROJECT_URL,
            timeout_ms=1_250,
            max_attempts=1,
            should_stop=should_stop,
        )

    assert headers == {"authorization": "Bearer test-token"}
    selected = page_get if safari else api_get
    unselected = api_get if safari else page_get
    selected.assert_called_once_with(
        page if safari else context,
        "https://chatgpt.com/api/auth/session",
        {"Accept": "application/json", "Referer": DEFAULT_CHATGPT_PROJECT_URL},
        timeout_ms=1_250,
        max_attempts=1,
        should_stop=should_stop,
    )
    unselected.assert_not_called()


def test_chatgpt_session_authorization_retries_transient_tls_disconnect() -> None:
    class _SessionResponse:
        ok = True
        status = 200

        @staticmethod
        def text() -> str:
            return '{"accessToken":"test-token"}'

    class _SessionRequest:
        def __init__(self) -> None:
            self.calls = 0

        def get(self, _url: str, **_kwargs: object) -> _SessionResponse:
            self.calls += 1
            if self.calls == 1:
                raise PlaywrightError(
                    "Client network socket disconnected before secure TLS connection was established"
                )
            return _SessionResponse()

    context = SafariContext("https://chatgpt.com/")
    context.request = _SessionRequest()

    with patch("app.core.chatgpt_downloader.time.sleep") as sleep:
        headers = _load_chatgpt_session_request_headers(context, "https://chatgpt.com/c/example")

    assert headers == {"authorization": "Bearer test-token"}
    assert context.request.calls == 2
    sleep.assert_called_once_with(1.0)


@pytest.mark.parametrize(
    "message",
    (
        "APIRequestContext.get: Client network socket disconnected before secure TLS connection was established",
        "APIRequestContext.get: socket hang up",
        "APIRequestContext.get: read ECONNRESET",
        "APIRequestContext.get: connect ETIMEDOUT",
        "Safari JavaScript failed: Safari media transfer state was replaced.",
    ),
)
def test_chatgpt_image_retries_platform_network_error_messages(message: str) -> None:
    assert _is_retryable_chatgpt_image_error(PlaywrightError(message))


def test_chatgpt_missing_image_assets_are_skipped_without_repeat_attempts(tmp_path: Path) -> None:
    catalog = ChatGPTImageCatalog.build(tmp_path / "media" / "chatgpt" / "demo-project")
    candidate = ChatGPTImageCandidate(
        source_url=_chatgpt_file_download_url("file_historical_missing"),
        file_id="file_historical_missing",
        conversation_url="https://chatgpt.com/c/project-conversation",
    )

    assert _is_unavailable_chatgpt_image_error(
        candidate,
        RuntimeError("ChatGPT file metadata request returned HTTP 404."),
    )
    direct_candidate = ChatGPTImageCandidate(
        source_url="https://chatgpt.com/backend-api/estuary/content?id=file_historical_direct",
        file_id="file_historical_direct",
        conversation_url="https://chatgpt.com/c/project-conversation",
    )
    assert _is_unavailable_chatgpt_image_error(
        direct_candidate,
        RuntimeError("ChatGPT image request returned HTTP 404."),
    )
    catalog.mark_unavailable(candidate.file_id)
    assert not catalog.claim_download(candidate.file_id)


def test_chatgpt_resolves_api_assets_to_their_original_download_url(tmp_path: Path) -> None:
    file_id = "file_api_image"
    download_url = f"https://chatgpt.com/backend-api/estuary/content?id={file_id}&sig=temporary"

    class _DownloadMetadataResponse:
        ok = True
        status = 200

        def text(self) -> str:
            return json.dumps({"download_url": download_url})

    class _ResolvedImageResponse:
        ok = True
        status = 200
        headers = {"content-type": "image/png"}

        def body(self) -> bytes:
            return PNG_PAYLOAD

    class _ResolvingRequest:
        def __init__(self) -> None:
            self.requests: list[tuple[str, dict[str, object]]] = []

        def get(self, url: str, **kwargs):
            self.requests.append((url, kwargs))
            if url == _chatgpt_file_download_url(file_id):
                return _DownloadMetadataResponse()
            assert url == download_url
            return _ResolvedImageResponse()

    class _ResolvingContext:
        def __init__(self) -> None:
            self.request = _ResolvingRequest()

    candidate = ChatGPTImageCandidate(
        source_url=_chatgpt_file_download_url(file_id),
        file_id=file_id,
        conversation_url="https://chatgpt.com/c/conversation-api-image",
        request_headers={"authorization": "Bearer test-token", "oai-device-id": "device-id"},
    )
    context = _ResolvingContext()
    target_dir = tmp_path / "media" / "chatgpt" / "demo-project"
    catalog = ChatGPTImageCatalog.build(target_dir)

    assert download_chatgpt_image(context, catalog, target_dir, candidate)
    assert [request[0] for request in context.request.requests] == [
        _chatgpt_file_download_url(file_id),
        download_url,
    ]
    assert context.request.requests[0][1]["headers"]["authorization"] == "Bearer test-token"
    assert catalog.entries_by_file_id[file_id].source_url == download_url


def test_chatgpt_refreshes_an_expired_project_index_image_url(tmp_path: Path) -> None:
    file_id = "file_expired_index_image"
    direct_url = f"https://chatgpt.com/backend-api/estuary/content?id={file_id}&sig=expired"
    refreshed_url = f"https://chatgpt.com/backend-api/estuary/content?id={file_id}&sig=refreshed"
    conversation_url = "https://chatgpt.com/c/project-index-conversation"

    class _NotFoundResponse:
        ok = False
        status = 404

    class _DownloadMetadataResponse:
        ok = True
        status = 200

        def text(self) -> str:
            return json.dumps({"download_url": refreshed_url})

    class _ResolvedImageResponse:
        ok = True
        status = 200
        headers = {"content-type": "image/png"}

        def body(self) -> bytes:
            return PNG_PAYLOAD

    class _RefreshingRequest:
        def __init__(self) -> None:
            self.urls: list[str] = []

        def get(self, url: str, **_kwargs):
            self.urls.append(url)
            if url == direct_url:
                return _NotFoundResponse()
            if url == _chatgpt_file_download_url(file_id, conversation_url):
                return _DownloadMetadataResponse()
            assert url == refreshed_url
            return _ResolvedImageResponse()

    class _RefreshingContext:
        def __init__(self) -> None:
            self.request = _RefreshingRequest()

    candidate = ChatGPTImageCandidate(
        source_url=direct_url,
        file_id=file_id,
        conversation_url=conversation_url,
        request_headers={"authorization": "Bearer test-token", "oai-device-id": "device-id"},
    )
    context = _RefreshingContext()
    target_dir = tmp_path / "media" / "chatgpt" / "demo-project"
    catalog = ChatGPTImageCatalog.build(target_dir)

    assert download_chatgpt_image(context, catalog, target_dir, candidate)
    assert context.request.urls == [
        direct_url,
        _chatgpt_file_download_url(file_id, conversation_url),
        refreshed_url,
    ]
    assert catalog.entries_by_file_id[file_id].source_url == refreshed_url


def test_chatgpt_prefers_a_rendered_original_url_over_an_unresolved_api_asset() -> None:
    conversation_url = "https://chatgpt.com/c/conversation-direct-url"
    file_id = "file_direct_url"
    candidates_by_file_id = {
        file_id: ChatGPTImageCandidate(
            source_url=_chatgpt_file_download_url(file_id, conversation_url),
            file_id=file_id,
            conversation_url=conversation_url,
            conversation_title="master 30",
            prompt_markdown="Authoritative conversation-mapping prompt",
            width=2_048,
            height=2_048,
            request_headers={"authorization": "Bearer test-token"},
        )
    }
    raw_candidate = {
        "sourceUrl": f"https://chatgpt.com/backend-api/estuary/content?id={file_id}&sig=temporary",
        "fileId": file_id,
        "promptMarkdown": "Incorrect nearest rendered prompt",
        "width": 1_024,
        "height": 1_024,
    }

    with patch("app.core.chatgpt_downloader._extract_original_image_payloads", return_value=[raw_candidate]):
        _merge_current_conversation_images(
            object(),
            conversation_url,
            candidates_by_file_id,
            "Conversation title",
        )

    assert candidates_by_file_id[file_id].source_url == raw_candidate["sourceUrl"]
    assert candidates_by_file_id[file_id].conversation_title == "master 30"
    assert (
        candidates_by_file_id[file_id].prompt_markdown
        == "Authoritative conversation-mapping prompt"
    )


@pytest.mark.parametrize("roles", [("user", "assistant"), ("assistant", "user")])
def test_upload_provenance_survives_api_and_rendered_image_merging(roles) -> None:
    url = "https://chatgpt.com/c/upload-test"
    mapping = {
        str(index): {"message": {"author": {"role": role}, "content": {
            "parts": [{"content_type": "image_asset_pointer", "asset_pointer": "sediment://file_upload"}],
        }}}
        for index, role in enumerate(roles)
    }
    candidates = {}
    _merge_chatgpt_conversation_payload_images({"mapping": mapping}, {}, url, candidates, "")
    with patch("app.core.chatgpt_downloader._extract_original_image_payloads", return_value=[{
        "sourceUrl": "https://chatgpt.com/backend-api/estuary/content?id=file_upload",
        "fileId": "file_upload", "width": 4096, "height": 4096,
    }]):
        _merge_current_conversation_images(object(), url, candidates, "")
    assert candidates["file_upload"].message_role == "user"
    assert not should_cache_chatgpt_candidate(candidates["file_upload"])


def test_upload_download_guard_never_requests_or_registers_a_file(tmp_path: Path) -> None:
    target_dir = tmp_path / "media" / "chatgpt" / "project"
    catalog = ChatGPTImageCatalog.build(target_dir)
    context = _FakeContext()
    candidate = ChatGPTImageCandidate(
        source_url="https://chatgpt.com/backend-api/estuary/content?id=file_upload",
        file_id="file_upload", conversation_url="https://chatgpt.com/c/upload-test",
        message_role="user",
    )
    assert not download_chatgpt_image(context, catalog, target_dir, candidate)
    assert not context.request.urls
    assert catalog.summarize() == 0
    assert not target_dir.exists()


def test_chatgpt_honors_local_resources_exclusions_in_the_canonical_store(tmp_path: Path) -> None:
    from app.core.local_media_browser import LocalMediaCatalog

    root = tmp_path / "local-store"
    target_dir = root / "media" / "chatgpt" / "project"
    catalog = ChatGPTImageCatalog.build(target_dir)
    context = _FakeContext()
    candidate = ChatGPTImageCandidate(
        source_url="https://chatgpt.com/backend-api/estuary/content?id=file_excluded",
        file_id="file_excluded", conversation_url="https://chatgpt.com/c/upload-test",
        message_role="assistant",
    )
    assert download_chatgpt_image(context, catalog, target_dir, candidate)
    media_catalog = LocalMediaCatalog(root)
    item = media_catalog.snapshot(force_refresh=True)[0]
    media_catalog.delete(item.stable_id)
    assert not (root / item.relative_path).exists()
    assert not download_chatgpt_image(context, catalog, target_dir, candidate)
    assert len(context.request.urls) == 1


def test_chatgpt_catalog_registers_downloads_and_skips_complete_files(tmp_path: Path) -> None:
    target_dir = tmp_path / "media" / "chatgpt" / "demo-project"
    candidate = ChatGPTImageCandidate(
        source_url="https://chatgpt.com/backend-api/estuary/content?id=file_demo",
        file_id="file_demo",
        conversation_url=DEFAULT_CHATGPT_PROJECT_URL.replace("/project", "/c/demo"),
        alt_text="A generated image",
        prompt_markdown="**Initial** prompt",
        width=1_024,
        height=1_536,
        message_role="assistant",
    )
    context = _FakeContext()
    catalog = ChatGPTImageCatalog.build(target_dir)

    assert download_chatgpt_image(context, catalog, target_dir, candidate)
    assert not download_chatgpt_image(context, catalog, target_dir, candidate)
    assert len(context.request.urls) == 1
    assert catalog.summarize() == 1
    refreshed_candidate = replace(
        candidate,
        conversation_title="A refreshed session",
        created_at="1786362721.382649",
        prompt_markdown="**Updated** prompt\n\n- Keep the pose",
    )
    assert catalog.update_metadata_batch((refreshed_candidate,)) == 1
    assert catalog.update_metadata_batch((refreshed_candidate,)) == 0

    reloaded = ChatGPTImageCatalog.build(target_dir)
    entry = reloaded.entries_by_file_id["file_demo"]
    assert reloaded.complete_entry("file_demo") == entry
    assert entry.conversation_title == "A refreshed session"
    assert entry.created_at == "1786362721.382649"
    assert entry.prompt_markdown == "**Updated** prompt\n\n- Keep the pose"
    assert (target_dir / entry.relative_path).read_bytes() == PNG_PAYLOAD


def test_chatgpt_catalog_does_not_reuse_prompt_for_an_unindexed_candidate(tmp_path: Path) -> None:
    target_dir = tmp_path / "media" / "chatgpt" / "demo-project"
    catalog = ChatGPTImageCatalog.build(target_dir)
    cached_candidate = ChatGPTImageCandidate(
        source_url="https://chatgpt.com/backend-api/estuary/content?id=file_known",
        file_id="file_known",
        conversation_url="https://chatgpt.com/c/known",
        prompt_markdown="Cached prompt",
        conversation_title="Cached session title",
        created_at="2026-08-11T00:00:00Z",
    )
    assert download_chatgpt_image(_FakeContext(), catalog, target_dir, cached_candidate)

    current_candidate = replace(
        cached_candidate,
        source_url="https://chatgpt.com/backend-api/estuary/content?id=file_known&sig=current",
        prompt_markdown="",
        conversation_title="Current session title",
        created_at="",
    )
    merged = catalog.merge_known_metadata((current_candidate,))[0]

    assert merged.source_url == current_candidate.source_url
    assert merged.prompt_markdown == ""
    assert merged.conversation_title == "Current session title"
    assert merged.created_at == "2026-08-11T00:00:00Z"


def test_chatgpt_prompt_backfill_rechecks_sibling_images_when_one_lacks_prompt(tmp_path: Path) -> None:
    conversation_url = "https://chatgpt.com/c/project-first"
    old_candidate = ChatGPTImageCandidate(
        source_url="https://chatgpt.com/backend-api/estuary/content?id=file_old",
        file_id="file_old",
        conversation_url=conversation_url,
        prompt_markdown="Stale index prompt",
        conversation_title="Session title",
    )
    new_candidate = ChatGPTImageCandidate(
        source_url="https://chatgpt.com/backend-api/estuary/content?id=file_new",
        file_id="file_new",
        conversation_url=conversation_url,
        conversation_title="Session title",
    )
    catalog = ChatGPTImageCatalog.build(tmp_path / "media" / "chatgpt" / "demo-project")
    merged = catalog.merge_known_metadata((old_candidate, new_candidate))
    assert [candidate.prompt_markdown for candidate in merged] == [
        "Stale index prompt",
        "",
    ]
    payload = {
        "title": "Session title",
        "mapping": {
            "old-user": {
                "parent": None,
                "message": {
                    "author": {"role": "user"},
                    "content": {"parts": ["Original image prompt"]},
                },
            },
            "old-assistant": {
                "parent": "old-user",
                "message": {
                    "author": {"role": "assistant"},
                    "content": {
                        "parts": [
                            {
                                "asset_pointer": "sediment://file_old",
                                "content_type": "image_asset_pointer",
                            }
                        ]
                    },
                },
            },
            "new-user": {
                "parent": "old-assistant",
                "message": {
                    "author": {"role": "user"},
                    "content": {"parts": ["Latest image correction"]},
                },
            },
            "new-assistant": {
                "parent": "new-user",
                "message": {
                    "author": {"role": "assistant"},
                    "content": {
                        "parts": [
                            {
                                "asset_pointer": "sediment://file_new",
                                "content_type": "image_asset_pointer",
                            }
                        ]
                    },
                },
            },
        },
    }

    with patch(
        "app.core.chatgpt_downloader._get_chatgpt_api_json",
        return_value=payload,
    ) as api_get:
        enriched = enrich_chatgpt_project_index_prompts(
            object(),
            conversation_url,
            list(merged),
            {"authorization": "Bearer test-token"},
            TaskState("test"),
            should_stop=lambda: False,
        )

    assert [candidate.prompt_markdown for candidate in enriched] == [
        "Original image prompt",
        "Latest image correction",
    ]
    api_get.assert_called_once()


def test_chatgpt_status_and_startup_do_not_read_or_repair_historical_media(tmp_path: Path) -> None:
    target_dir = tmp_path / "images"
    target_dir.mkdir()
    image_path = target_dir / "legacy.jpg"
    image_path.write_bytes(PNG_PAYLOAD)
    entry = ChatGPTCatalogEntry(
        file_id="file_legacy",
        relative_path=image_path.name,
        content_sha256="legacy",
        content_bytes=len(PNG_PAYLOAD),
        source_url="https://chatgpt.com/backend-api/estuary/content?id=file_legacy",
        conversation_url="https://chatgpt.com/c/legacy",
        alt_text="",
        width=1,
        height=1,
        first_seen_at="",
        last_seen_at="",
    )
    catalog = ChatGPTImageCatalog(target_dir, {entry.file_id: entry})
    catalog.entries_by_file_id["file_missing"] = replace(
        entry, file_id="file_missing", relative_path="missing.png",
    )
    catalog.save()
    catalog_before = catalog.catalog_path.read_bytes()
    real_open = Path.open

    def open_without_media(path, *args, **kwargs):
        if path == image_path:
            pytest.fail("A status snapshot must not open cached image contents.")
        return real_open(path, *args, **kwargs)

    with patch.object(Path, "open", open_without_media):
        snapshot = build_chatgpt_initial_snapshot("test", target_dir=target_dir)
        with patch(
            "app.core.chatgpt_downloader.ChatGPTHistoryStore",
            side_effect=AssertionError("Media startup must not load unrelated text history."),
        ):
            result = sync_chatgpt_images(
                TaskState("test"), target_dir=target_dir, should_stop=lambda: True,
            )

    assert snapshot.downloaded_images == 1
    assert result.stopped and result.cached_count == 1
    assert image_path.read_bytes() == PNG_PAYLOAD
    assert not image_path.with_suffix(".png").exists()
    assert catalog.catalog_path.read_bytes() == catalog_before


@pytest.mark.parametrize("operation", ["build", "prune", "summarize"])
@pytest.mark.parametrize("timeout_source", ["worker_deadline", "operating_system"])
def test_chatgpt_cache_read_timeout_preserves_images_and_catalog(
    tmp_path: Path, operation: str, timeout_source: str,
) -> None:
    image_path = tmp_path / "image.png"
    image_path.write_bytes(PNG_PAYLOAD)
    entry = ChatGPTCatalogEntry(
        file_id="file_cached",
        relative_path=image_path.name,
        content_sha256="cached",
        content_bytes=len(PNG_PAYLOAD),
        source_url="https://chatgpt.com/backend-api/estuary/content?id=file_cached",
        conversation_url="https://chatgpt.com/c/cached",
        alt_text="",
        width=1,
        height=1,
        first_seen_at="",
        last_seen_at="",
    )
    catalog = ChatGPTImageCatalog(tmp_path, {entry.file_id: entry})
    catalog.save()
    catalog_before = catalog.catalog_path.read_bytes()
    original_open = Path.open

    def open_with_os_timeout(path: Path, *args, **kwargs):
        if path == image_path:
            raise TimeoutError("The operating system timed out reading cached media.")
        return original_open(path, *args, **kwargs)

    timeout_patch = (
        patch.object(Path, "open", open_with_os_timeout)
        if timeout_source == "operating_system"
        else patch(
            "app.core.chatgpt_downloader.read_cached_image",
            side_effect=ChatGPTCacheReadTimeoutError("Cached image read timed out."),
        )
    )
    with timeout_patch, pytest.raises(ChatGPTCacheReadTimeoutError):
        if operation == "build":
            ChatGPTImageCatalog.build(tmp_path)
        elif operation == "prune":
            catalog.prune_incomplete_entries()
        else:
            catalog.summarize()

    assert image_path.read_bytes() == PNG_PAYLOAD
    assert catalog.catalog_path.read_bytes() == catalog_before
    assert entry.file_id in catalog.entries_by_file_id


def test_chatgpt_startup_reports_local_image_check_before_browser_launch(tmp_path: Path) -> None:
    state = TaskState("test")

    def blocked_catalog(*_args, **_kwargs):
        assert state.snapshot()["message"] == "Loading the existing ChatGPT image catalog."
        raise ChatGPTCacheReadTimeoutError("Cached image read timed out.")

    with patch("app.core.chatgpt_downloader.ChatGPTImageCatalog.build", blocked_catalog), patch(
        "app.core.chatgpt_downloader._launch_chatgpt_browser_context",
    ) as launch, pytest.raises(ChatGPTCacheReadTimeoutError):
        sync_chatgpt_images(state, target_dir=tmp_path)

    launch.assert_not_called()


@pytest.mark.parametrize("operation", ["normalize", "prune"])
def test_chatgpt_repair_reads_all_entries_before_mutating_files(tmp_path: Path, operation: str) -> None:
    first_path = tmp_path / ("first.jpg" if operation == "normalize" else "first.png")
    first_payload = PNG_PAYLOAD if operation == "normalize" else b"invalid-image"
    first_path.write_bytes(first_payload)
    blocked_path = tmp_path / "blocked.png"
    blocked_path.write_bytes(PNG_PAYLOAD)
    entries = {
        file_id: ChatGPTCatalogEntry(
            file_id=file_id,
            relative_path=path.name,
            content_sha256=file_id,
            content_bytes=path.stat().st_size,
            source_url=f"https://chatgpt.com/backend-api/estuary/content?id={file_id}",
            conversation_url="https://chatgpt.com/c/repair",
            alt_text="",
            width=0,
            height=0,
            first_seen_at="",
            last_seen_at="",
        )
        for file_id, path in (("file_first", first_path), ("file_second", blocked_path))
    }
    catalog = ChatGPTImageCatalog(tmp_path, entries)
    catalog.save()
    catalog_before = catalog.catalog_path.read_bytes()

    def read_until_blocked(path: Path, size: int = -1) -> bytes:
        if path == blocked_path:
            raise ChatGPTCacheReadTimeoutError("Cached image read timed out.")
        payload = path.read_bytes()
        return payload if size < 0 else payload[:size]

    with patch("app.core.chatgpt_downloader.read_cached_image", read_until_blocked), pytest.raises(
        ChatGPTCacheReadTimeoutError,
    ):
        if operation == "normalize":
            ChatGPTImageCatalog.build(tmp_path)
        else:
            catalog.prune_incomplete_entries()

    assert first_path.read_bytes() == first_payload
    assert blocked_path.read_bytes() == PNG_PAYLOAD
    assert catalog.catalog_path.read_bytes() == catalog_before
    assert set(catalog.entries_by_file_id) == {"file_first", "file_second"}
    if operation == "normalize":
        assert not first_path.with_suffix(".png").exists()


@pytest.mark.parametrize("engine", ["chromium", "safari"])
def test_chatgpt_new_download_persists_when_old_cache_reads_exhaust_the_pool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, engine: str,
) -> None:
    target_dir = tmp_path / "media" / "chatgpt" / "demo-project"
    target_dir.mkdir(parents=True)
    old_path = target_dir / "old.png"
    old_path.write_bytes(PNG_PAYLOAD)
    candidate = ChatGPTImageCandidate(
        source_url="https://chatgpt.com/backend-api/estuary/content?id=file_new",
        file_id="file_new",
        conversation_url="https://chatgpt.com/c/same-conversation",
    )
    old_entry = ChatGPTCatalogEntry(
        file_id="file_old",
        relative_path=old_path.name,
        content_sha256="old",
        content_bytes=len(PNG_PAYLOAD),
        source_url="https://chatgpt.com/backend-api/estuary/content?id=file_old",
        conversation_url=candidate.conversation_url,
        alt_text="",
        width=0,
        height=0,
        first_seen_at="",
        last_seen_at="",
    )
    catalog = ChatGPTImageCatalog(target_dir, {old_entry.file_id: old_entry})
    catalog.save()
    monkeypatch.setattr(chatgpt_cache_io, "_READ_SLOTS", BoundedSemaphore(0))
    context = _FakeContext()
    if engine == "safari":
        context = SafariContext(candidate.conversation_url)
        page = SafariPage(context, window_id=123)
        context.pages.append(page)

        def stream_to_path(_url, destination_path, _should_stop, **_kwargs):
            destination_path.write_bytes(PNG_PAYLOAD)
            return "image/png", False

        monkeypatch.setattr(page, "download_to_path", stream_to_path)

    assert download_chatgpt_image(context, catalog, target_dir, candidate)

    assert old_path.read_bytes() == PNG_PAYLOAD
    assert (target_dir / "img_file_new.png").read_bytes() == PNG_PAYLOAD
    rows = read_parquet_rows(catalog.catalog_path)
    assert rows is not None
    persisted = {row["file_id"]: row for row in rows}
    assert set(persisted) == {"file_old", "file_new"}
    assert persisted["file_new"]["visual_signature"]
    assert not persisted["file_old"]["visual_signature"]


def test_chatgpt_incoming_comparison_timeout_does_not_lose_a_valid_download(tmp_path: Path) -> None:
    candidate = ChatGPTImageCandidate(
        source_url="https://chatgpt.com/backend-api/estuary/content?id=file_incoming",
        file_id="file_incoming",
        conversation_url="https://chatgpt.com/c/incoming",
    )
    catalog = ChatGPTImageCatalog(tmp_path)
    with patch.object(
        catalog,
        "_entry_visual_record_unlocked",
        side_effect=ChatGPTCacheReadTimeoutError("Cached image read timed out."),
    ):
        assert download_chatgpt_image(_FakeContext(), catalog, tmp_path, candidate)

    assert (tmp_path / "img_file_incoming.png").read_bytes() == PNG_PAYLOAD
    rows = read_parquet_rows(catalog.catalog_path)
    assert rows and rows[0]["file_id"] == "file_incoming"


@pytest.mark.parametrize("old_state", ["missing", "truncated", "invalid_signature", "thumbnail", "timeout"])
def test_chatgpt_unusable_old_duplicate_cannot_delete_a_new_download(
    tmp_path: Path, old_state: str,
) -> None:
    old_path = tmp_path / "old.png"
    old_payload = {
        "truncated": PNG_PAYLOAD[:8],
        "invalid_signature": b"x" * len(PNG_PAYLOAD),
    }.get(old_state, PNG_PAYLOAD)
    if old_state != "missing":
        old_path.write_bytes(old_payload)
    candidate = ChatGPTImageCandidate(
        source_url="https://chatgpt.com/backend-api/estuary/content?id=file_new",
        file_id="file_new",
        conversation_url="https://chatgpt.com/c/same-conversation",
    )
    old_entry = ChatGPTCatalogEntry(
        file_id="file_old",
        relative_path=old_path.name,
        content_sha256=sha256(PNG_PAYLOAD).hexdigest(),
        content_bytes=len(PNG_PAYLOAD),
        source_url=(
            "https://chatgpt.com/backend-api/estuary/content?id=file_old"
            + ("&encoding=thumbnail" if old_state == "thumbnail" else "")
        ),
        conversation_url=candidate.conversation_url,
        alt_text="",
        width=2_048,
        height=2_048,
        first_seen_at="",
        last_seen_at="",
        visual_signature="persisted-higher-quality-image",
    )
    ChatGPTImageCatalog(tmp_path, {old_entry.file_id: old_entry}).save()
    catalog = ChatGPTImageCatalog.build(tmp_path, repair=False)
    read_guard = (
        patch(
            "app.core.chatgpt_downloader.read_cached_image",
            side_effect=ChatGPTCacheReadTimeoutError("Old cached image read timed out."),
        )
        if old_state == "timeout"
        else nullcontext()
    )
    with read_guard:
        assert download_chatgpt_image(_FakeContext(), catalog, tmp_path, candidate)

    assert (tmp_path / "img_file_new.png").read_bytes() == PNG_PAYLOAD
    if old_state == "missing":
        assert not old_path.exists()
    else:
        assert old_path.read_bytes() == old_payload
    rows = read_parquet_rows(catalog.catalog_path)
    assert rows and {row["file_id"] for row in rows} == {"file_old", "file_new"}


def test_chatgpt_catalog_persists_bounded_legacy_analysis_before_deduplication(tmp_path: Path) -> None:
    image_path = tmp_path / "legacy.png"
    image_path.write_bytes(PNG_PAYLOAD)
    entry = ChatGPTCatalogEntry(
        file_id="file_legacy",
        relative_path=image_path.name,
        content_sha256="legacy",
        content_bytes=len(PNG_PAYLOAD),
        source_url="https://chatgpt.com/backend-api/estuary/content?id=file_legacy",
        conversation_url="https://chatgpt.com/c/legacy",
        alt_text="",
        width=0,
        height=0,
        first_seen_at="",
        last_seen_at="",
    )
    ChatGPTImageCatalog(tmp_path, {entry.file_id: entry}).save()
    catalog = ChatGPTImageCatalog.build(tmp_path)
    rows = read_parquet_rows(catalog.catalog_path)
    assert rows and rows[0]["visual_signature"]
    assert (rows[0]["width"], rows[0]["height"]) == (1, 1)

    def analyze_without_rereading(paths, **_kwargs):
        assert paths == {}
        return {}

    with patch("app.core.chatgpt_downloader.analyze_image_paths", analyze_without_rereading):
        assert catalog.deduplicate_visual_duplicates().removed_count == 0


def test_chatgpt_catalog_prunes_missing_entries_during_load(tmp_path: Path) -> None:
    target_dir = tmp_path / "media" / "chatgpt" / "demo-project"
    candidate = ChatGPTImageCandidate(
        source_url="https://chatgpt.com/backend-api/estuary/content?id=file_valid",
        file_id="file_valid",
        conversation_url="https://chatgpt.com/c/valid",
    )
    catalog = ChatGPTImageCatalog.build(target_dir)
    assert download_chatgpt_image(_FakeContext(), catalog, target_dir, candidate)
    catalog.entries_by_file_id["file_missing"] = ChatGPTCatalogEntry(
        file_id="file_missing",
        relative_path="img_file_missing.png",
        content_sha256="missing",
        content_bytes=1_024,
        source_url="https://chatgpt.com/backend-api/estuary/content?id=file_missing",
        conversation_url="https://chatgpt.com/c/missing",
        alt_text="",
        width=1_024,
        height=1_024,
        first_seen_at="2026-08-11T00:00:00Z",
        last_seen_at="2026-08-11T00:00:00Z",
    )
    catalog.save()

    repaired = ChatGPTImageCatalog.build(target_dir)

    assert repaired.repair_result.removed_file_ids == ("file_missing",)
    assert repaired.summarize() == 1
    assert set(repaired.entries_by_file_id) == {"file_valid"}
    persisted = read_parquet_rows(repaired.catalog_path)
    assert persisted is not None
    assert {str(row["file_id"]) for row in persisted} == {"file_valid"}


def test_chatgpt_catalog_prunes_signature_only_corrupt_images_during_load(tmp_path: Path) -> None:
    target_dir = tmp_path / "media" / "chatgpt" / "demo-project"
    candidate = ChatGPTImageCandidate(
        source_url="https://chatgpt.com/backend-api/estuary/content?id=file_corrupt",
        file_id="file_corrupt",
        conversation_url="https://chatgpt.com/c/corrupt",
    )
    catalog = ChatGPTImageCatalog.build(target_dir)
    corrupt_path = target_dir / "img_file_corrupt.png"
    corrupt_path.parent.mkdir(parents=True, exist_ok=True)
    corrupt_path.write_bytes(b"\x89PNG\r\n\x1a\n" + (b"damaged" * 32))
    catalog.entries_by_file_id[candidate.file_id] = ChatGPTCatalogEntry(
        file_id=candidate.file_id,
        relative_path=corrupt_path.name,
        content_sha256="corrupt",
        content_bytes=corrupt_path.stat().st_size,
        source_url=candidate.source_url,
        conversation_url=candidate.conversation_url,
        alt_text="",
        width=0,
        height=0,
        first_seen_at="",
        last_seen_at="",
    )
    catalog.save()

    reloaded = ChatGPTImageCatalog.build(target_dir)

    assert candidate.file_id not in reloaded.entries_by_file_id
    assert not corrupt_path.exists()


def test_chatgpt_catalog_prunes_cached_thumbnail_encodings_during_load(tmp_path: Path) -> None:
    target_dir = tmp_path / "media" / "chatgpt" / "demo-project"
    thumbnail_path = target_dir / "img_file_thumbnail.webp"
    thumbnail_path.parent.mkdir(parents=True)
    thumbnail_payload = _visual_test_image_payload("WEBP")
    thumbnail_path.write_bytes(thumbnail_payload)
    catalog = ChatGPTImageCatalog(
        target_dir,
        {
            "file_thumbnail": ChatGPTCatalogEntry(
                file_id="file_thumbnail",
                relative_path=thumbnail_path.name,
                content_sha256="thumbnail",
                content_bytes=len(thumbnail_payload),
                source_url=(
                    "https://chatgpt.com/backend-api/estuary/content?"
                    "id=asset%23file_thumbnail%23thumbnail"
                ),
                conversation_url="https://chatgpt.com/c/thumbnail",
                alt_text="",
                width=512,
                height=512,
                first_seen_at="2026-08-11T00:00:00Z",
                last_seen_at="2026-08-11T00:00:00Z",
            )
        },
    )
    catalog.save()

    metadata_only = ChatGPTImageCatalog.build(target_dir, repair=False)
    with patch(
        "app.core.chatgpt_downloader.read_cached_image",
        side_effect=AssertionError("A known thumbnail must not be checked as an original image."),
    ):
        assert metadata_only.complete_entry("file_thumbnail") is None
        assert metadata_only.claim_download("file_thumbnail")
    assert thumbnail_path.read_bytes() == thumbnail_payload

    repaired = ChatGPTImageCatalog.build(target_dir)

    assert repaired.repair_result.removed_file_ids == ("file_thumbnail",)
    assert repaired.repair_result.removed_local_files == 1
    assert not thumbnail_path.exists()
    assert repaired.summarize() == 0


def test_chatgpt_skips_images_above_the_universal_cache_size_limit(tmp_path: Path) -> None:
    target_dir = tmp_path / "media" / "chatgpt" / "demo-project"
    candidate = ChatGPTImageCandidate(
        source_url="https://chatgpt.com/backend-api/estuary/content?id=file_oversized",
        file_id="file_oversized",
        conversation_url="https://chatgpt.com/c/oversized",
    )
    catalog = ChatGPTImageCatalog.build(target_dir)

    with pytest.raises(ChatGPTImageSizeLimitError, match="cache limit"):
        download_chatgpt_image(
            _FakeContext(),
            catalog,
            target_dir,
            candidate,
            max_file_size_bytes=len(PNG_PAYLOAD) - 1,
        )

    assert catalog.summarize() == 0
    assert not list(target_dir.glob("img_*"))


def test_chatgpt_catalog_removes_lower_quality_visual_duplicates(tmp_path: Path) -> None:
    target_dir = tmp_path / "media" / "chatgpt" / "demo-project"
    target_dir.mkdir(parents=True)
    high_content = _visual_test_image_payload("JPEG", quality=90)
    low_content = _visual_test_image_payload("JPEG", quality=20)
    assert len(high_content) > len(low_content)
    high_path = target_dir / "img_high.jpg"
    low_path = target_dir / "img_low.jpg"
    high_path.write_bytes(high_content)
    low_path.write_bytes(low_content)
    conversation_url = "https://chatgpt.com/g/project/c/visual-duplicate"
    catalog = ChatGPTImageCatalog(
        target_dir,
        {
            "file-high": ChatGPTCatalogEntry(
                file_id="file-high",
                relative_path=high_path.name,
                content_sha256="high",
                content_bytes=len(high_content),
                source_url="https://chatgpt.com/backend-api/estuary/content?id=file-high",
                conversation_url=conversation_url,
                alt_text="High quality copy",
                width=0,
                height=0,
                first_seen_at="2026-08-10T00:00:00Z",
                last_seen_at="2026-08-10T00:00:00Z",
            ),
            "file-low": ChatGPTCatalogEntry(
                file_id="file-low",
                relative_path=low_path.name,
                content_sha256="low",
                content_bytes=len(low_content),
                source_url="https://chatgpt.com/backend-api/estuary/content?id=file-low",
                conversation_url=conversation_url,
                alt_text="Citation thumbnail",
                width=0,
                height=0,
                first_seen_at="2026-08-10T00:00:00Z",
                last_seen_at="2026-08-10T00:00:00Z",
            ),
        },
    )

    result = catalog.deduplicate_visual_duplicates()

    assert result.removed_file_ids == ("file-low",)
    assert result.reclaimed_bytes == len(low_content)
    assert high_path.exists()
    assert not low_path.exists()
    assert set(catalog.entries_by_file_id) == {"file-high"}


def test_chatgpt_catalog_does_not_keep_an_incoming_lower_quality_duplicate(tmp_path: Path) -> None:
    target_dir = tmp_path / "media" / "chatgpt" / "demo-project"
    target_dir.mkdir(parents=True)
    high_content = _visual_test_image_payload("JPEG", quality=90)
    low_content = _visual_test_image_payload("JPEG", quality=20)
    assert len(high_content) > len(low_content)
    high_path = target_dir / "img_high.jpg"
    low_path = target_dir / "img_low.jpg"
    high_path.write_bytes(high_content)
    low_path.write_bytes(low_content)
    conversation_url = "https://chatgpt.com/g/project/c/visual-duplicate"
    catalog = ChatGPTImageCatalog.build(target_dir)
    high_candidate = ChatGPTImageCandidate(
        source_url="https://chatgpt.com/backend-api/estuary/content?id=file-high",
        file_id="file-high",
        conversation_url=conversation_url,
    )
    low_candidate = ChatGPTImageCandidate(
        source_url="https://chatgpt.com/backend-api/estuary/content?id=file-low",
        file_id="file-low",
        conversation_url=conversation_url,
    )

    assert catalog.register_download(
        high_candidate,
        high_path.name,
        "high",
        len(high_content),
        "2026-08-10T00:00:00Z",
    )
    assert not catalog.register_download(
        low_candidate,
        low_path.name,
        "low",
        len(low_content),
        "2026-08-10T00:00:01Z",
    )
    assert high_path.exists()
    assert not low_path.exists()
    assert set(catalog.entries_by_file_id) == {"file-high"}


def test_chatgpt_retries_a_transient_direct_image_failure(tmp_path: Path) -> None:
    class _TransientResponse:
        ok = False
        status = 503
        headers: dict[str, str] = {}

    class _RetryRequest:
        def __init__(self) -> None:
            self.urls: list[str] = []
            self.responses = [_TransientResponse(), _FakeResponse()]

        def get(self, url: str, **_kwargs):
            self.urls.append(url)
            return self.responses.pop(0)

    class _RetryContext:
        def __init__(self) -> None:
            self.request = _RetryRequest()

    target_dir = tmp_path / "media" / "chatgpt" / "demo-project"
    candidate = ChatGPTImageCandidate(
        source_url="https://chatgpt.com/backend-api/estuary/content?id=file_retry",
        file_id="file_retry",
        conversation_url="https://chatgpt.com/g/project/c/retry",
    )
    context = _RetryContext()
    catalog = ChatGPTImageCatalog.build(target_dir)

    with patch("app.core.chatgpt_downloader.time.sleep") as sleep:
        assert download_chatgpt_image(context, catalog, target_dir, candidate)

    assert len(context.request.urls) == 2
    sleep.assert_called_once_with(0.5)
    assert catalog.summarize() == 1


def test_chatgpt_streams_first_party_original_through_safari(tmp_path: Path) -> None:
    target_dir = tmp_path / "media" / "chatgpt" / "demo-project"
    candidate = ChatGPTImageCandidate(
        source_url="https://chatgpt.com/backend-api/estuary/content?id=file_safari",
        file_id="file_safari",
        conversation_url="https://chatgpt.com/c/safari",
        request_headers={"authorization": "Bearer test-token"},
    )
    context = SafariContext(candidate.conversation_url)
    page = SafariPage(context, window_id=123)
    context.pages.append(page)
    catalog = ChatGPTImageCatalog.build(target_dir)
    streamed_headers: list[dict[str, str]] = []
    streamed_limits: list[int] = []

    def stream_to_path(_url, destination_path, _should_stop, headers=None, max_bytes=0):
        destination_path.parent.mkdir(parents=True, exist_ok=True)
        destination_path.write_bytes(PNG_PAYLOAD)
        streamed_headers.append(dict(headers or {}))
        streamed_limits.append(max_bytes)
        return "image/png", False

    with patch.object(page, "download_to_path", side_effect=stream_to_path):
        assert download_chatgpt_image(
            context, catalog, target_dir, candidate, max_file_size_bytes=len(PNG_PAYLOAD) + 4
        )

    assert streamed_headers[0]["authorization"] == "Bearer test-token"
    assert streamed_limits == [len(PNG_PAYLOAD) + 4]
    assert (target_dir / "img_file_safari.png").read_bytes() == PNG_PAYLOAD
    assert catalog.summarize() == 1


def test_chatgpt_does_not_cache_index_thumbnail_when_safari_original_is_gone(tmp_path: Path) -> None:
    target_dir = tmp_path / "media" / "chatgpt" / "demo-project"
    direct_url = "https://chatgpt.com/backend-api/estuary/content?id=file_safari_fallback"
    fallback_url = direct_url + "&encoding=thumbnail"
    candidate = ChatGPTImageCandidate(
        source_url=direct_url,
        file_id="file_safari_fallback",
        conversation_url="https://chatgpt.com/c/safari-fallback",
        request_headers={"authorization": "Bearer test-token"},
    )
    context = SafariContext(candidate.conversation_url)
    page = SafariPage(context, window_id=123)
    context.pages.append(page)
    catalog = ChatGPTImageCatalog.build(target_dir)
    streamed_urls: list[str] = []

    class _NotFoundResponse:
        ok = False
        status = 404

    def stream_to_path(url, destination_path, _should_stop, headers=None, max_bytes=0):
        streamed_urls.append(url)
        raise RuntimeError("Safari media request returned HTTP 404 with 0 bytes.")

    with patch.object(page, "download_to_path", side_effect=stream_to_path), patch.object(
        context.request,
        "get",
        return_value=_NotFoundResponse(),
    ):
        with pytest.raises(RuntimeError, match="HTTP 404"):
            download_chatgpt_image(context, catalog, target_dir, candidate)

    assert streamed_urls == [direct_url]
    assert fallback_url not in streamed_urls
    assert catalog.summarize() == 0


def test_chatgpt_safari_refresh_keeps_the_media_byte_limit(tmp_path: Path) -> None:
    target_dir = tmp_path / "media" / "chatgpt" / "demo-project"
    candidate = ChatGPTImageCandidate(
        source_url="https://chatgpt.com/backend-api/estuary/content?id=file_refresh",
        file_id="file_refresh",
        conversation_url="https://chatgpt.com/c/refresh",
        request_headers={"authorization": "Bearer test-token"},
    )
    context = SafariContext(candidate.conversation_url)
    page = SafariPage(context, window_id=123)
    context.pages.append(page)
    catalog = ChatGPTImageCatalog.build(target_dir)
    observed_limits: list[int] = []
    signed_url = "https://storage.example/file_refresh.png"

    def stream_to_path(url, destination_path, _should_stop, headers=None, max_bytes=0):
        observed_limits.append(max_bytes)
        if url == candidate.source_url:
            raise RuntimeError("Safari media request returned HTTP 403 with 0 bytes.")
        assert url == signed_url
        assert "authorization" not in (headers or {})
        destination_path.write_bytes(PNG_PAYLOAD)
        return "image/png", False

    with patch.object(page, "download_to_path", side_effect=stream_to_path), patch(
        "app.core.chatgpt_downloader._resolve_chatgpt_image_source_url",
        side_effect=[candidate.source_url, signed_url],
    ):
        assert download_chatgpt_image(
            context, catalog, target_dir, candidate, max_file_size_bytes=len(PNG_PAYLOAD) + 4
        )

    assert observed_limits == [len(PNG_PAYLOAD) + 4] * 2
    assert catalog.summarize() == 1


@pytest.mark.parametrize("refresh_source", [False, True])
@pytest.mark.parametrize("limit_source", ["browser", "stream"])
def test_chatgpt_safari_rejects_oversize_before_writing_a_catalog_entry(
    tmp_path: Path,
    refresh_source: bool,
    limit_source: str,
) -> None:
    target_dir = tmp_path / "media" / "chatgpt" / "demo-project"
    candidate = ChatGPTImageCandidate(
        source_url="https://chatgpt.com/backend-api/estuary/content?id=file_large",
        file_id="file_large",
        conversation_url="https://chatgpt.com/c/large",
    )
    context = SafariContext(candidate.conversation_url)
    page = SafariPage(context, window_id=123)
    context.pages.append(page)
    catalog = ChatGPTImageCatalog.build(target_dir)
    limit = len(PNG_PAYLOAD) - 1

    calls = 0

    def reject_oversize(_url, _destination_path, _should_stop, headers=None, max_bytes=0):
        nonlocal calls
        calls += 1
        assert max_bytes == limit
        if refresh_source and calls == 1:
            raise RuntimeError("Safari media request returned HTTP 403 with 0 bytes.")
        if limit_source == "browser":
            raise RuntimeError(
                "Safari media request failed: Safari media exceeds the configured cache limit."
            )
        raise RuntimeError(f"Safari media exceeds the {limit:,}-byte cache limit.")

    with patch.object(page, "download_to_path", side_effect=reject_oversize), patch(
        "app.core.chatgpt_downloader._resolve_chatgpt_image_source_url",
        return_value=candidate.source_url,
    ):
        with pytest.raises(ChatGPTImageSizeLimitError, match="cache limit"):
            download_chatgpt_image(
                context, catalog, target_dir, candidate, max_file_size_bytes=limit
            )

    assert calls == (2 if refresh_source else 1)
    assert catalog.summarize() == 0
    assert not list(target_dir.glob("img_*"))


def test_chatgpt_safari_refuses_symlinked_partial_directory(tmp_path: Path) -> None:
    target_dir = tmp_path / "media" / "chatgpt" / "demo-project"
    target_dir.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (target_dir / ".chatgpt-partial").symlink_to(outside, target_is_directory=True)
    candidate = ChatGPTImageCandidate(
        source_url="https://chatgpt.com/backend-api/estuary/content?id=file_symlink",
        file_id="file_symlink",
        conversation_url="https://chatgpt.com/c/symlink",
    )
    context = SafariContext(candidate.conversation_url)
    page = SafariPage(context, window_id=123)
    context.pages.append(page)
    catalog = ChatGPTImageCatalog.build(target_dir)
    with patch.object(page, "download_to_path", side_effect=AssertionError("Unsafe download started")):
        with pytest.raises(RuntimeError, match="symbolic link"):
            download_chatgpt_image(context, catalog, target_dir, candidate)

    assert list(outside.iterdir()) == []
    assert catalog.summarize() == 0


def test_chatgpt_safari_tab_download_stays_on_the_supplied_page(tmp_path: Path) -> None:
    target_dir = tmp_path / "media" / "chatgpt" / "demo-project"
    candidate = ChatGPTImageCandidate(
        source_url="https://chatgpt.com/backend-api/estuary/content?id=file_tab",
        file_id="file_tab",
        conversation_url="https://chatgpt.com/c/tab",
        request_headers={"authorization": "Bearer test-token"},
    )
    context = SafariContext(candidate.conversation_url)
    primary_page = SafariPage(context, window_id=123)
    tab_page = SafariPage(context, window_id=123, tab_index=2)
    context.pages.extend([primary_page, tab_page])
    catalog = ChatGPTImageCatalog.build(target_dir)
    signed_url = "https://storage.example/file_tab.png"
    streamed_urls: list[str] = []

    class _DownloadMetadataResponse:
        ok = True
        status = 200

        def text(self) -> str:
            return json.dumps({"download_url": signed_url})

    def stream_to_path(url, destination_path, _should_stop, headers=None, max_bytes=0):
        streamed_urls.append(url)
        if url == candidate.source_url:
            raise RuntimeError("Safari media request returned HTTP 403 with 0 bytes.")
        destination_path.write_bytes(PNG_PAYLOAD)
        return "image/png", False

    with patch.object(tab_page, "download_to_path", side_effect=stream_to_path), patch.object(
        primary_page,
        "download_to_path",
        side_effect=AssertionError("The primary tab must not carry another tab's transfer"),
    ), patch.object(
        context.request,
        "get",
        side_effect=AssertionError("The primary request slot must not serve another tab"),
    ), patch.object(
        context.request,
        "get_from_page",
        return_value=_DownloadMetadataResponse(),
    ) as get_from_page:
        assert download_chatgpt_image(context, catalog, target_dir, candidate, page=tab_page)

    assert streamed_urls == [candidate.source_url, signed_url]
    get_from_page.assert_called_once()
    assert get_from_page.call_args.args[0] is tab_page
    assert get_from_page.call_args.args[1] == _chatgpt_file_download_url(
        "file_tab", candidate.conversation_url
    )
    assert (target_dir / "img_file_tab.png").read_bytes() == PNG_PAYLOAD


def test_chatgpt_reset_removes_only_the_dedicated_cache(tmp_path: Path) -> None:
    target_dir = tmp_path / "media" / "chatgpt" / "demo-project"
    candidate = ChatGPTImageCandidate(
        source_url="https://chatgpt.com/backend-api/estuary/content?id=file_reset",
        file_id="file_reset",
        conversation_url="https://chatgpt.com/g/project/c/reset",
        message_role="assistant",
    )
    catalog = ChatGPTImageCatalog.build(target_dir)
    download_chatgpt_image(_FakeContext(), catalog, target_dir, candidate)
    partial_dir = target_dir / ".chatgpt-partial"
    partial_dir.mkdir(exist_ok=True)
    (partial_dir / "orphan.part").write_bytes(b"partial")
    unrelated = tmp_path / "keep.txt"
    unrelated.write_text("keep", encoding="utf-8")

    result = reset_chatgpt_state(target_dir=target_dir)

    assert result.removed_media_files == 1
    assert result.removed_state_files == 1
    assert result.removed_partial_files == 1
    assert not target_dir.exists() or not any(target_dir.iterdir())
    assert unrelated.read_text(encoding="utf-8") == "keep"


def test_chatgpt_browser_probe_verifies_chromium_navigation_and_session() -> None:
    class _ProbeResponse:
        ok = True

        @staticmethod
        def text() -> str:
            return '{"accessToken":"test-token"}'

    class _ProbePage:
        def __init__(self) -> None:
            self.goto_calls: list[tuple[str, str, int]] = []

        def goto(self, url: str, wait_until: str, timeout: int) -> None:
            self.goto_calls.append((url, wait_until, timeout))

        @staticmethod
        def evaluate(_expression: str) -> dict[str, object]:
            return {
                "ok": True,
                "status": 200,
                "bodyText": '{"accessToken":"test-token"}',
                "error": "",
            }

    class _ProbeRequest:
        def get(self, _url: str, **_kwargs) -> _ProbeResponse:
            return _ProbeResponse()

    page = _ProbePage()
    context = type("ProbeContext", (), {"pages": [page], "request": _ProbeRequest()})()

    with patch(
        "app.core.browser_sessions.sync_playwright_or_error",
        return_value=nullcontext(object()),
    ), patch(
        "app.core.browser_sessions.launch_chromium_context",
        return_value=nullcontext(context),
    ):
        ready = probe_browser_session(
            "chatgpt",
            "edge",
            CrawlConfig(chatgpt_project_url="https://example.com/project"),
        )

    assert ready["can_download"] is True
    assert ready["account_name"] == "ChatGPT account"
    assert "account is ready" in ready["message"]
    assert page.goto_calls == [("https://chatgpt.com/", "domcontentloaded", 30_000)]


def test_chatgpt_browser_probe_verifies_safari_session_in_a_hidden_context(macos_host) -> None:
    class _ProbeResponse:
        ok = True
        status = 200

        @staticmethod
        def text() -> str:
            return '{"accessToken":"test-token"}'

    class _ProbePage:
        def __init__(self) -> None:
            self.goto_calls: list[tuple[str, str, int]] = []

        def goto(self, url: str, wait_until: str, timeout: int) -> None:
            self.goto_calls.append((url, wait_until, timeout))

        def wait_for_load_state(self, _state: str, _timeout: int) -> None:
            pass

    class _ProbeRequest:
        def get(self, _url: str, **_kwargs) -> _ProbeResponse:
            return _ProbeResponse()

    probe_page = _ProbePage()

    class _ProbeContext:
        primary_page = probe_page
        request = _ProbeRequest()

        def __enter__(self):
            return self

        def __exit__(self, _exc_type, _exc, _traceback) -> bool:
            return False

    with patch("app.core.browser_sessions.SafariContext", return_value=_ProbeContext()), patch(
        "app.core.browser_sessions.time.sleep"
    ):
        result = probe_browser_session(
            "chatgpt",
            "safari",
            CrawlConfig(chatgpt_browser="safari"),
        )

    assert result["logged_in"] is True
    assert result["can_download"] is True
    assert "account is ready" in result["message"]
    assert probe_page.goto_calls == [("https://chatgpt.com/", "domcontentloaded", 60_000)]


def test_chatgpt_accepts_a_single_chat_session_url() -> None:
    session_url = "https://chatgpt.com/g/g-p-demo-project/c/conversation-123"

    assert is_chatgpt_conversation_url(session_url)
    assert chatgpt_conversation_id(session_url) == "conversation-123"
    assert is_chatgpt_conversation_url("https://chatgpt.com/c/conversation-123?oai-dm=1")
    assert chatgpt_conversation_id("https://example.com/c/conversation-123") == ""
    assert not is_chatgpt_conversation_url(DEFAULT_CHATGPT_PROJECT_URL)
    assert not is_chatgpt_conversation_url("https://example.com/c/conversation-123")


def test_chatgpt_uses_a_single_chat_session_without_scanning_a_project() -> None:
    session_url = "https://chatgpt.com/c/conversation-123"
    state = TaskState("test")

    with patch("app.core.chatgpt_downloader.open_chatgpt_page") as open_page:
        conversation_urls = collect_project_conversation_urls(
            object(),
            session_url,
            state,
            should_stop=lambda: False,
        )

    assert conversation_urls == [session_url]
    open_page.assert_not_called()


def test_chatgpt_project_api_collects_authoritative_session_titles() -> None:
    conversation_id = "69523533-2780-8321-ac61-b6fd762cb455"

    class _ProjectResponse:
        ok = True
        status = 200

        @staticmethod
        def text() -> str:
            return json.dumps(
                {
                    "items": [
                        {
                            "id": conversation_id,
                            "title": "master 21",
                        }
                    ],
                    "cursor": "",
                }
            )

    class _ProjectRequest:
        @staticmethod
        def get(_url: str, **_kwargs):
            return _ProjectResponse()

    class _ProjectContext:
        request = _ProjectRequest()

    class _ProjectPage:
        context = _ProjectContext()

    titles_by_id: dict[str, str] = {}
    state = TaskState("test")
    with patch("app.core.chatgpt_downloader.open_chatgpt_page"):
        conversation_urls = collect_project_conversation_urls(
            _ProjectPage(),
            DEFAULT_CHATGPT_PROJECT_URL,
            state,
            should_stop=lambda: False,
            request_headers={"authorization": "Bearer test-token"},
            conversation_titles_by_id=titles_by_id,
        )

    assert conversation_urls == [
        "https://chatgpt.com/g/g-p-demo-project/"
        f"c/{conversation_id}"
    ]
    assert titles_by_id == {conversation_id: "master 21"}
    assert state.snapshot()["discovered_tweets"] == 1
    assert state.snapshot()["queued_tweets"] == 1


def test_chatgpt_history_api_collects_all_sessions_outside_the_media_project() -> None:
    class _HistoryResponse:
        ok = True
        status = 200

        def __init__(self, payload: dict[str, object]) -> None:
            self._payload = payload

        def text(self) -> str:
            return json.dumps(self._payload)

    class _HistoryRequest:
        calls: list[str] = []

        @classmethod
        def get(cls, url: str, **_kwargs):
            cls.calls.append(url)
            if "offset=101" in url:
                return _HistoryResponse({"items": []})
            if "offset=0" in url:
                return _HistoryResponse(
                    {
                        "items": [
                            {"id": "studio-session", "title": "Studio image session"},
                            *[
                                {"id": f"filler-{index}", "title": f"Filler {index}"}
                                for index in range(99)
                            ],
                        ]
                    }
                )
            return _HistoryResponse(
                {
                    "items": [
                        {"id": "personal-session", "title": "Personal text session"},
                    ]
                }
            )

    class _HistoryContext:
        request = _HistoryRequest()

    titles: dict[str, str] = {}
    urls = _collect_all_chatgpt_conversation_urls_via_api(
        _HistoryContext(),
        DEFAULT_CHATGPT_PROJECT_URL,
        {"authorization": "Bearer test-token"},
        TaskState("test"),
        should_stop=lambda: False,
        conversation_titles_by_id=titles,
    )

    assert urls[0] == "https://chatgpt.com/c/studio-session"
    assert urls[-1] == "https://chatgpt.com/c/personal-session"
    assert len(urls) == 101
    assert titles["studio-session"] == "Studio image session"
    assert titles["personal-session"] == "Personal text session"
    assert any("/backend-api/conversations?" in url for url in _HistoryRequest.calls)


class _ClosableBrowserContext:
    def new_page(self) -> object:
        return object()

    def close(self) -> None:
        pass


def test_chatgpt_sync_launches_edge_offscreen_with_a_rendered_window(tmp_path: Path) -> None:
    state = TaskState("test")
    browser_context = _ClosableBrowserContext()

    with patch(
        "app.core.chatgpt_downloader.sync_playwright",
        return_value=nullcontext(object()),
    ), patch(
        "app.core.chatgpt_downloader.launch_chromium_context",
        return_value=nullcontext(browser_context),
    ) as launch_context, patch(
        "app.core.chatgpt_downloader.collect_project_conversation_urls",
        return_value=[],
    ):
        result = sync_chatgpt_images(
            state,
            config=CrawlConfig(),
            target_dir=tmp_path / "media" / "chatgpt" / DEFAULT_CHATGPT_PROJECT_NAME,
        )

    assert result.discovered_conversations == 0
    assert launch_context.call_args.kwargs["headless"] is False
    assert launch_context.call_args.kwargs["background_window"] is True


def test_chatgpt_sync_accepts_safari_without_playwright(tmp_path: Path, macos_host) -> None:
    state = TaskState("test")
    browser_context = _ClosableBrowserContext()

    with patch("app.core.chatgpt_downloader.sync_playwright", None), patch(
        "app.core.chatgpt_downloader._launch_chatgpt_browser_context",
        return_value=nullcontext(browser_context),
    ) as launch_context, patch(
        "app.core.chatgpt_downloader.collect_project_conversation_urls",
        return_value=[],
    ):
        result = sync_chatgpt_images(
            state,
            config=CrawlConfig(chatgpt_browser="safari"),
            target_dir=tmp_path / "media" / "chatgpt" / DEFAULT_CHATGPT_PROJECT_NAME,
        )

    assert result.discovered_conversations == 0
    assert launch_context.call_args.args[0].engine == "safari"
    assert launch_context.call_args.args[1] == DEFAULT_CHATGPT_PROJECT_URL
    assert any("offscreen Safari" in event for event in state.snapshot()["recent_events"])


def test_chatgpt_text_sync_uses_safari_home_and_skips_media_pipeline(
    tmp_path: Path, macos_host
) -> None:
    state = TaskState("test")
    browser_context = _ClosableBrowserContext()
    conversation_urls = [
        "https://chatgpt.com/c/session-1",
        "https://chatgpt.com/c/session-2",
    ]

    with patch("app.core.chatgpt_downloader.sync_playwright", None), patch(
        "app.core.chatgpt_downloader._launch_chatgpt_browser_context",
        return_value=nullcontext(browser_context),
    ) as launch_context, patch(
        "app.core.chatgpt_downloader.open_chatgpt_page",
    ) as open_page, patch(
        "app.core.chatgpt_downloader._load_chatgpt_session_request_headers",
        return_value={"authorization": "Bearer demo"},
    ), patch(
        "app.core.chatgpt_downloader._collect_all_chatgpt_conversation_urls_via_api",
        return_value=conversation_urls,
    ) as collect_all, patch(
        "app.core.chatgpt_downloader.cache_chatgpt_conversation_history",
        return_value=(2, 4, 0),
    ) as cache_history, patch(
        "app.core.chatgpt_downloader.collect_project_conversation_urls",
    ) as collect_project, patch(
        "app.core.chatgpt_downloader.collect_chatgpt_project_index_images",
    ) as collect_media:
        result = sync_chatgpt_images(
            state,
            config=CrawlConfig(chatgpt_browser="safari", chatgpt_text_startup_timeout_seconds=32.0,
                               cache_scan_waits={"chatgpt_text": 1.3}),
            target_dir=tmp_path / "media" / "chatgpt" / DEFAULT_CHATGPT_PROJECT_NAME,
            content_mode="text",
        )

    assert result.discovered_conversations == 2
    assert launch_context.call_args.args[0].engine == "safari"
    assert launch_context.call_args.args[1] == CHATGPT_HOME_URL
    open_page.assert_called_once()
    collect_all.assert_called_once()
    cache_history.assert_called_once()
    assert cache_history.call_args.kwargs["scan_wait_seconds"] == 1.3
    assert open_page.call_args.kwargs["startup_timeout_seconds"] == 32.0
    collect_project.assert_not_called()
    collect_media.assert_not_called()
    snapshot = state.snapshot()
    assert snapshot["processed_tweets"] == 2
    assert snapshot["progress_unit"] == "sessions"
    assert snapshot["discovery_complete"] is True


def test_chatgpt_blank_media_url_scans_all_sessions_as_assistant_only(
    tmp_path: Path, macos_host
) -> None:
    state = TaskState("test")
    browser_context = _ClosableBrowserContext()
    conversation_urls = [
        "https://chatgpt.com/c/session-1",
        "https://chatgpt.com/c/session-2",
    ]

    with patch("app.core.chatgpt_downloader.sync_playwright", None), patch(
        "app.core.chatgpt_downloader._launch_chatgpt_browser_context",
        return_value=nullcontext(browser_context),
    ) as launch_context, patch(
        "app.core.chatgpt_downloader.open_chatgpt_page",
    ) as open_page, patch(
        "app.core.chatgpt_downloader._load_chatgpt_session_request_headers",
        return_value={"authorization": "Bearer demo"},
    ), patch(
        "app.core.chatgpt_downloader._collect_all_chatgpt_conversation_urls_via_api",
        return_value=conversation_urls,
    ) as collect_all, patch(
        "app.core.chatgpt_downloader.collect_project_conversation_urls",
    ) as collect_project, patch(
        "app.core.chatgpt_downloader.collect_chatgpt_project_index_images",
    ) as collect_project_media, patch(
        "app.core.chatgpt_downloader._iter_chatgpt_conversation_results",
        return_value=iter(()),
    ) as conversation_results:
        result = sync_chatgpt_images(
            state,
            config=CrawlConfig(
                chatgpt_browser="safari",
                chatgpt_project_url="",
            ),
            target_dir=tmp_path / "media" / "chatgpt" / DEFAULT_CHATGPT_PROJECT_NAME,
        )

    assert result.discovered_conversations == 2
    assert launch_context.call_args.args[1] == CHATGPT_HOME_URL
    open_page.assert_called_once()
    collect_all.assert_called_once()
    collect_project.assert_not_called()
    collect_project_media.assert_not_called()
    conversation_results.assert_called_once()
    assert conversation_results.call_args.kwargs["assistant_only"] is True
    # Session scans navigate their page, so Safari keeps them on one serialized worker.
    assert conversation_results.call_args.args[7] == 1
    assert any(
        "User-uploaded media will be excluded" in event
        for event in state.snapshot()["recent_events"]
    )


def test_chatgpt_direct_session_refresh_skips_the_global_project_image_index(
    tmp_path: Path, macos_host
) -> None:
    session_url = "https://chatgpt.com/g/g-p-demo/c/session-123"
    state = TaskState("test")
    browser_context = _ClosableBrowserContext()

    with patch("app.core.chatgpt_downloader.sync_playwright", None), patch(
        "app.core.chatgpt_downloader._launch_chatgpt_browser_context",
        return_value=nullcontext(browser_context),
    ), patch(
        "app.core.chatgpt_downloader.collect_project_conversation_urls",
        return_value=[session_url],
    ), patch(
        "app.core.chatgpt_downloader.collect_chatgpt_project_index_images",
    ) as project_index, patch(
        "app.core.chatgpt_downloader._iter_chatgpt_conversation_results",
        return_value=iter(()),
    ) as conversation_results:
        result = sync_chatgpt_images(
            state,
            config=CrawlConfig(
                chatgpt_browser="safari",
                chatgpt_project_url=session_url,
            ),
            target_dir=tmp_path / "media" / "chatgpt" / DEFAULT_CHATGPT_PROJECT_NAME,
        )

    assert result.discovered_conversations == 1
    project_index.assert_not_called()
    conversation_results.assert_called_once()
    assert conversation_results.call_args.args[7] == 1
    assert any(
        "skipping the global project image index" in event
        for event in state.snapshot()["recent_events"]
    )
    assert any(
        "Starting 1 ChatGPT worker" in event
        for event in state.snapshot()["recent_events"]
    )


def test_chatgpt_sync_uses_the_project_image_index_without_legacy_page_scans(tmp_path: Path) -> None:
    state = TaskState("test")
    browser_context = _ClosableBrowserContext()
    candidate = ChatGPTImageCandidate(
        source_url="https://chatgpt.com/backend-api/estuary/content?id=file_index_only",
        file_id="file_index_only",
        conversation_url="https://chatgpt.com/c/project-index-only",
    )

    with patch(
        "app.core.chatgpt_downloader.sync_playwright",
        return_value=nullcontext(object()),
    ), patch(
        "app.core.chatgpt_downloader.launch_chromium_context",
        return_value=nullcontext(browser_context),
    ), patch(
        "app.core.chatgpt_downloader.collect_project_conversation_urls",
        return_value=[candidate.conversation_url],
    ), patch(
        "app.core.chatgpt_downloader.collect_chatgpt_project_index_images",
        return_value=[candidate],
    ), patch(
        "app.core.chatgpt_downloader._iter_chatgpt_index_image_results",
        return_value=iter([ChatGPTImageDownloadWorkResult(candidate.file_id, skipped=True)]),
    ), patch("app.core.chatgpt_downloader._iter_chatgpt_conversation_results") as conversation_results, patch(
        "app.core.chatgpt_downloader.open_chatgpt_page",
    ), patch(
        "app.core.chatgpt_downloader._load_chatgpt_session_request_headers", return_value={},
    ):
        result = sync_chatgpt_images(
            state,
            config=CrawlConfig(),
            target_dir=tmp_path / "media" / "chatgpt" / DEFAULT_CHATGPT_PROJECT_NAME,
        )

    assert result.discovered_conversations == 1
    assert result.discovered_images == 1
    snapshot = state.snapshot()
    assert snapshot["queued_tweets"] == 1
    assert snapshot["processed_tweets"] == 1
    assert snapshot["progress_unit"] == "images"
    conversation_results.assert_not_called()


@pytest.mark.parametrize(
    "metadata_outcome",
    [
        "complete", "stop_after_download", "stop_during_open", "stop_during_auth",
        "stop_during_auth_error", "stop_during_metadata", "error",
    ],
)
def test_chatgpt_sync_downloads_before_prompt_backfill_and_preserves_saved_work(
    tmp_path: Path, metadata_outcome: str,
) -> None:
    target_dir = tmp_path / "media" / "chatgpt" / "demo-project"
    known = ChatGPTImageCandidate(
        source_url="https://chatgpt.com/backend-api/estuary/content?id=file_known",
        file_id="file_known",
        conversation_url="https://chatgpt.com/c/known-session",
        prompt_markdown="Previously saved prompt.",
    )
    incoming = ChatGPTImageCandidate(
        source_url="https://chatgpt.com/backend-api/estuary/content?id=file_new",
        file_id="file_new",
        conversation_url="https://chatgpt.com/c/new-session",
    )
    catalog = ChatGPTImageCatalog(target_dir)
    assert download_chatgpt_image(_FakeContext(), catalog, target_dir, known)
    known_path = target_dir / "img_file_known.png"
    new_path = target_dir / "img_file_new.png"
    indexed_candidates = [replace(known, prompt_markdown=""), incoming]
    discovery_context = SimpleNamespace(page=object())
    metadata_context = SimpleNamespace(page=object())
    fresh_headers = {"authorization": "Bearer refreshed-session"}
    stop = Event()
    events: list[str] = []
    state = TaskState("test")

    def launch_context(_descriptor, _url):
        if not events:
            return nullcontext(discovery_context)
        assert events == ["download"]
        snapshot = state.snapshot()
        assert snapshot["phase"] == "enriching"
        assert snapshot["progress_unit"] == "sessions"
        assert snapshot["processed_tweets"] == snapshot["queued_tweets"] == 0
        return nullcontext(metadata_context)

    def collect_sessions(_page, _url, _state, _should_stop, **kwargs):
        kwargs["request_headers"].update({"authorization": "Bearer discovery-session"})
        return [known.conversation_url, incoming.conversation_url]

    def open_metadata(*_args, **_kwargs):
        if metadata_outcome == "stop_during_open":
            stop.set()

    def load_metadata_headers(*_args, **_kwargs):
        if metadata_outcome in {"stop_during_auth", "stop_during_auth_error"}:
            stop.set()
        if metadata_outcome == "stop_during_auth_error":
            raise RuntimeError("ChatGPT API request interrupted.")
        return fresh_headers

    def download_index(candidates, _descriptor, active_catalog, destination, _should_stop, *_args, **_kwargs):
        for candidate in candidates:
            downloaded = download_chatgpt_image(_FakeContext(), active_catalog, destination, candidate)
            if downloaded:
                events.append("download")
            yield ChatGPTImageDownloadWorkResult(
                candidate.file_id,
                downloaded=downloaded,
                skipped=not downloaded,
                already_cached=not downloaded,
            )
        if metadata_outcome == "stop_after_download":
            stop.set()

    def backfill(context, _url, candidates, headers, _state, should_stop, **kwargs):
        assert events == ["download"]
        assert new_path.read_bytes() == PNG_PAYLOAD
        assert context is metadata_context
        assert headers == fresh_headers
        assert kwargs["browser_page"] is metadata_context.page
        assert kwargs["skip_complete_conversations"] is True
        assert kwargs["time_budget_seconds"] == 60.0
        snapshot = _state.snapshot()
        assert snapshot["phase"] == "enriching"
        assert snapshot["progress_unit"] == "sessions"
        rows_before = read_parquet_rows(catalog.catalog_path)
        assert rows_before is not None
        saved_before = {row["file_id"]: row for row in rows_before}
        assert saved_before[known.file_id]["prompt_markdown"] == known.prompt_markdown
        assert saved_before[incoming.file_id]["prompt_markdown"] == ""
        events.append("backfill")
        if metadata_outcome == "error":
            raise RuntimeError("Prompt metadata connection failed.")
        if metadata_outcome == "stop_during_metadata":
            stop.set()
            assert should_stop()
            return candidates
        enriched = [
            replace(
                candidate,
                prompt_markdown=f"Complete authoritative prompt for {candidate.file_id}.",
                prompt_metadata_authoritative=True,
                conversation_title=f"Authoritative title for {candidate.file_id}",
            )
            for candidate in candidates
        ]
        assert kwargs["persist_batch"](enriched) == 2
        return enriched

    expected_outcome = (
        pytest.raises(RuntimeError, match="Prompt metadata connection failed")
        if metadata_outcome == "error"
        else nullcontext()
    )
    with patch(
        "app.core.chatgpt_downloader._launch_chatgpt_browser_context",
        side_effect=launch_context,
    ) as launch, patch(
        "app.core.chatgpt_downloader._chatgpt_context_page", side_effect=lambda context: context.page,
    ), patch(
        "app.core.chatgpt_downloader.collect_project_conversation_urls", collect_sessions,
    ), patch(
        "app.core.chatgpt_downloader.collect_chatgpt_project_index_images", return_value=indexed_candidates,
    ), patch(
        "app.core.chatgpt_downloader._iter_chatgpt_index_image_results", download_index,
    ), patch(
        "app.core.chatgpt_downloader.enrich_chatgpt_project_index_prompts", side_effect=backfill,
    ) as enrich, patch(
        "app.core.chatgpt_downloader.open_chatgpt_page",
        side_effect=open_metadata,
    ) as open_page, patch(
        "app.core.chatgpt_downloader._load_chatgpt_session_request_headers",
        side_effect=load_metadata_headers,
    ) as load_headers, expected_outcome:
        result = sync_chatgpt_images(
            state,
            config=CrawlConfig(chatgpt_startup_timeout_seconds=120.0),
            target_dir=target_dir,
            should_stop=stop.is_set,
        )

    assert known_path.read_bytes() == PNG_PAYLOAD
    assert new_path.read_bytes() == PNG_PAYLOAD
    rows = read_parquet_rows(catalog.catalog_path)
    assert rows is not None
    saved = {row["file_id"]: row for row in rows}
    assert set(saved) == {known.file_id, incoming.file_id}
    if metadata_outcome == "complete":
        for candidate in indexed_candidates:
            assert saved[candidate.file_id]["prompt_markdown"] == (
                f"Complete authoritative prompt for {candidate.file_id}."
            )
            assert saved[candidate.file_id]["conversation_title"] == (
                f"Authoritative title for {candidate.file_id}"
            )
    else:
        assert saved[known.file_id]["prompt_markdown"] == known.prompt_markdown
        assert saved[incoming.file_id]["prompt_markdown"] == ""
    if metadata_outcome == "stop_after_download":
        assert events == ["download"]
        assert launch.call_count == 1
        enrich.assert_not_called()
        open_page.assert_not_called()
        load_headers.assert_not_called()
    else:
        assert launch.call_count == 2
        open_page.assert_called_once()
        assert open_page.call_args.kwargs["startup_timeout_seconds"] == 60.0
        if metadata_outcome == "stop_during_open":
            assert events == ["download"]
            load_headers.assert_not_called()
            enrich.assert_not_called()
        else:
            load_headers.assert_called_once_with(
                metadata_context,
                DEFAULT_CHATGPT_PROJECT_URL,
                timeout_ms=60_000,
                max_attempts=1,
                should_stop=stop.is_set,
            )
            if metadata_outcome in {"stop_during_auth", "stop_during_auth_error"}:
                assert events == ["download"]
                enrich.assert_not_called()
            else:
                assert events == ["download", "backfill"]
    if metadata_outcome != "error":
        assert result.downloaded_count == 1
        assert result.cached_count == 2
        assert result.stopped is (metadata_outcome != "complete")
        snapshot = state.snapshot()
        assert snapshot["progress_unit"] == "images"
        assert snapshot["processed_tweets"] == snapshot["queued_tweets"] == 2


def test_chatgpt_sync_prioritizes_pending_prompt_metadata_across_bounded_runs(tmp_path: Path) -> None:
    target_dir = tmp_path / "media" / "chatgpt" / "bounded-runs"
    candidates = [
        ChatGPTImageCandidate(
            source_url=f"https://chatgpt.com/backend-api/estuary/content?id=file_session_{index}",
            file_id=f"file_session_{index}",
            conversation_url=f"https://chatgpt.com/c/session-{index}",
        )
        for index in range(2)
    ]
    context = SimpleNamespace(page=object())
    metadata_orders = []

    def collect_sessions(_page, _url, _state, _should_stop, **kwargs):
        kwargs["request_headers"].update({"authorization": "Bearer test-token"})
        return [candidate.conversation_url for candidate in candidates]

    def download_index(indexed, _descriptor, catalog, destination, *_args, **_kwargs):
        for candidate in indexed:
            downloaded = download_chatgpt_image(_FakeContext(), catalog, destination, candidate)
            yield ChatGPTImageDownloadWorkResult(
                candidate.file_id, downloaded=downloaded, skipped=not downloaded,
                already_cached=not downloaded,
            )

    def bounded_backfill(_context, _url, indexed, _headers, _state, _should_stop, **kwargs):
        metadata_orders.append([candidate.file_id for candidate in indexed])
        assert kwargs["time_budget_seconds"] == 0.01
        first = replace(
            indexed[0],
            conversation_title=f"Recovered title for {indexed[0].file_id}",
            prompt_markdown=f"Recovered prompt for {indexed[0].file_id}",
            prompt_metadata_authoritative=True,
        )
        assert kwargs["persist_batch"]([first]) == 1
        return [first, *indexed[1:]]

    with patch(
        "app.core.chatgpt_downloader.CHATGPT_PROMPT_METADATA_TIME_BUDGET_SECONDS", 0.01,
    ), patch(
        "app.core.chatgpt_downloader._launch_chatgpt_browser_context",
        side_effect=lambda *_args, **_kwargs: nullcontext(context),
    ), patch(
        "app.core.chatgpt_downloader._chatgpt_context_page", return_value=context.page,
    ), patch(
        "app.core.chatgpt_downloader.collect_project_conversation_urls", collect_sessions,
    ), patch(
        "app.core.chatgpt_downloader.collect_chatgpt_project_index_images",
        side_effect=lambda *_args, **_kwargs: list(candidates),
    ), patch(
        "app.core.chatgpt_downloader._iter_chatgpt_index_image_results", download_index,
    ), patch(
        "app.core.chatgpt_downloader.enrich_chatgpt_project_index_prompts", bounded_backfill,
    ), patch(
        "app.core.chatgpt_downloader.open_chatgpt_page",
    ), patch(
        "app.core.chatgpt_downloader._load_chatgpt_session_request_headers",
        return_value={"authorization": "Bearer test-token"},
    ):
        for completed_count in (1, 2):
            result = sync_chatgpt_images(TaskState("test"), config=CrawlConfig(), target_dir=target_dir)
            assert result.cached_count == 2
            assert not result.stopped
            assert result.failed_count == 0
            catalog = ChatGPTImageCatalog.build(target_dir)
            assert sum(
                bool(entry.prompt_markdown and entry.conversation_title)
                for entry in catalog.entries_by_file_id.values()
            ) == completed_count

    assert metadata_orders == [
        [candidates[0].file_id, candidates[1].file_id],
        [candidates[1].file_id, candidates[0].file_id],
    ]


@pytest.mark.parametrize(
    "worker_results",
    [
        (),
        (
            ChatGPTImageDownloadWorkResult("file_new", downloaded=True),
            ChatGPTImageDownloadWorkResult("file_duplicate", skipped=True),
        ),
    ],
)
def test_chatgpt_sync_publishes_already_cached_index_images_as_one_batch(
    tmp_path: Path,
    worker_results: tuple[ChatGPTImageDownloadWorkResult, ...],
) -> None:
    state = TaskState("test")
    cached_results = [
        ChatGPTImageDownloadWorkResult(f"file_cached_{index}", skipped=True, already_cached=True)
        for index in range(60)
    ]
    results = [*cached_results, *worker_results]
    candidates = [
        ChatGPTImageCandidate(
            source_url=f"https://chatgpt.com/backend-api/estuary/content?id={result.candidate_file_id}",
            file_id=result.candidate_file_id,
            conversation_url="https://chatgpt.com/c/project-batch",
        )
        for result in results
    ]
    progress_before_workers: list[tuple[int, int]] = []

    def result_stream():
        yield from cached_results
        # A worker needs seconds to open its browser; the cached run must already be visible.
        snapshot = state.snapshot()
        progress_before_workers.append((snapshot["processed_tweets"], snapshot["skipped_tweets"]))
        yield from worker_results

    with patch(
        "app.core.chatgpt_downloader.sync_playwright",
        return_value=nullcontext(object()),
    ), patch(
        "app.core.chatgpt_downloader.launch_chromium_context",
        return_value=nullcontext(_ClosableBrowserContext()),
    ), patch(
        "app.core.chatgpt_downloader.collect_project_conversation_urls",
        return_value=["https://chatgpt.com/c/project-batch"],
    ), patch(
        "app.core.chatgpt_downloader.collect_chatgpt_project_index_images",
        return_value=candidates,
    ), patch(
        "app.core.chatgpt_downloader._iter_chatgpt_index_image_results",
        return_value=result_stream(),
    ), patch.object(ChatGPTImageCatalog, "summarize", return_value=0) as summarize, patch(
        "app.core.chatgpt_downloader.open_chatgpt_page",
    ), patch(
        "app.core.chatgpt_downloader._load_chatgpt_session_request_headers", return_value={},
    ):
        sync_chatgpt_images(
            state,
            config=CrawlConfig(),
            target_dir=tmp_path / "media" / "chatgpt" / DEFAULT_CHATGPT_PROJECT_NAME,
        )

    snapshot = state.snapshot()
    assert progress_before_workers == [(60, 60)]
    assert snapshot["processed_tweets"] == len(results)
    assert snapshot["skipped_tweets"] == 60 + sum(result.skipped for result in worker_results)
    events = [event.split("] ", 1)[1] for event in snapshot["recent_events"]]
    assert [event for event in events if "already cached" in event] == [
        "Skipped 60 direct ChatGPT project-index images that were already cached."
    ]
    # The cached run is reported once: no per-image recount and no per-page progress lines.
    assert summarize.call_count < 10
    assert [event for event in events if event.startswith("Cached ")] == (
        [f"Cached {len(results)}/{len(results)} direct ChatGPT project-index images."]
        if worker_results
        else []
    )


@pytest.mark.parametrize(("download_workers", "expected_tabs"), [(4, 3), (2, 2), (1, 1)])
def test_chatgpt_sync_spreads_safari_index_downloads_across_tabs(
    tmp_path: Path,
    macos_host,
    download_workers: int,
    expected_tabs: int,
) -> None:
    state = TaskState("test")
    candidate = ChatGPTImageCandidate(
        source_url="https://chatgpt.com/backend-api/estuary/content?id=file_safari_index",
        file_id="file_safari_index",
        conversation_url="https://chatgpt.com/c/project-safari-index",
    )

    with patch("app.core.chatgpt_downloader.sync_playwright", None), patch(
        "app.core.chatgpt_downloader._launch_chatgpt_browser_context",
        return_value=nullcontext(_ClosableBrowserContext()),
    ), patch(
        "app.core.chatgpt_downloader.collect_project_conversation_urls",
        return_value=[candidate.conversation_url],
    ), patch(
        "app.core.chatgpt_downloader.collect_chatgpt_project_index_images",
        return_value=[candidate],
    ), patch(
        "app.core.chatgpt_downloader._iter_chatgpt_index_image_results",
        return_value=iter(()),
    ) as index_results, patch(
        "app.core.chatgpt_downloader._iter_chatgpt_conversation_results"
    ) as conversation_results, patch(
        "app.core.chatgpt_downloader.open_chatgpt_page",
    ), patch(
        "app.core.chatgpt_downloader._load_chatgpt_session_request_headers", return_value={},
    ):
        sync_chatgpt_images(
            state,
            config=CrawlConfig(chatgpt_browser="safari", download_workers=download_workers),
            target_dir=tmp_path / "media" / "chatgpt" / DEFAULT_CHATGPT_PROJECT_NAME,
        )

    assert index_results.call_args.args[5] == expected_tabs
    conversation_results.assert_not_called()
    events = state.snapshot()["recent_events"]
    assert any(f"Using up to {expected_tabs} Safari tabs" in event for event in events) == (
        expected_tabs > 1
    )
    assert any("one serialized Safari media worker" in event for event in events) == (
        expected_tabs == 1
    )


class _ConversationPage:
    def __init__(self) -> None:
        self.waits: list[int] = []

    def wait_for_timeout(self, milliseconds: int) -> None:
        self.waits.append(milliseconds)


def test_chatgpt_scans_the_nested_message_view_in_both_directions() -> None:
    page = _ConversationPage()
    directions: list[str] = []
    raw_candidate = {
        "sourceUrl": "https://chatgpt.com/backend-api/estuary/content?id=file_user_image",
        "fileId": "file_user_image",
        "messageRole": "user",
    }

    def scroll_message_view(_page, direction: str) -> dict[str, object]:
        directions.append(direction)
        return {"height": 1_200, "atBoundary": True, "moved": False}

    with patch("app.core.chatgpt_downloader.open_chatgpt_page"), patch(
        "app.core.chatgpt_downloader._extract_original_image_payloads",
        return_value=[raw_candidate],
    ), patch(
        "app.core.chatgpt_downloader._scroll_chatgpt_message_view",
        side_effect=scroll_message_view,
    ):
        candidates = collect_conversation_images(
            page,
            "https://chatgpt.com/c/conversation-123",
            should_stop=lambda: False,
            scan_wait_seconds=0.2,
        )

    assert candidates == []
    assert set(directions) == {"top", "bottom"}
    assert page.waits
    assert set(page.waits) == {200}


def test_chatgpt_recycles_tabs_after_recoverable_page_failures() -> None:
    assert _is_recoverable_chatgpt_page_error(RuntimeError("Page crashed"))
    assert _is_recoverable_chatgpt_page_error(RuntimeError("frame was detached"))
    assert _is_recoverable_chatgpt_page_error(RuntimeError("ERR_ABORTED"))
    assert _is_recoverable_chatgpt_page_error(RuntimeError("net::ERR_SSL_BAD_RECORD_MAC_ALERT"))
    assert _is_recoverable_chatgpt_page_error(RuntimeError("net::ERR_SSL_VERSION_OR_CIPHER_MISMATCH"))
    assert _is_recoverable_chatgpt_page_error(RuntimeError("net::ERR_CONNECTION_RESET"))
    assert _is_recoverable_chatgpt_page_error(RuntimeError("chrome-error://chromewebdata/"))
    assert _is_recoverable_chatgpt_page_error(RuntimeError("ChatGPT startup timed out after 60 seconds"))
    assert not _is_recoverable_chatgpt_page_error(RuntimeError("HTTP 403"))


def test_chatgpt_parallel_iterator_partitions_conversations_across_bounded_workers(tmp_path: Path) -> None:
    assignments_seen: list[list[int]] = []

    def fake_worker(
        assignments,
        _descriptor,
        _catalog,
        _target_dir,
        _startup_timeout_seconds,
        _scan_wait_seconds,
        _should_stop,
        result_queue,
    ) -> None:
        assignments_seen.append([index for index, _url in assignments])
        for index, url in assignments:
            result_queue.put(ChatGPTConversationWorkResult(index, url))

    urls = [f"https://chatgpt.com/c/conversation-{index}" for index in range(5)]
    with patch("app.core.chatgpt_downloader._chatgpt_conversation_worker", side_effect=fake_worker):
        results = list(
            _iter_chatgpt_conversation_results(
                urls,
                object(),
                ChatGPTImageCatalog.build(tmp_path / "demo-project"),
                tmp_path / "demo-project",
                60,
                0.5,
                lambda: False,
                worker_count=3,
            )
        )

    assert sorted(result.conversation_index for result in results) == [1, 2, 3, 4, 5]
    assert len(assignments_seen) == 3
    assert sorted(index for assignment in assignments_seen for index in assignment) == [1, 2, 3, 4, 5]


def test_chatgpt_assistant_only_worker_excludes_uploaded_and_unknown_media(
    tmp_path: Path,
) -> None:
    conversation_url = "https://chatgpt.com/c/conversation-123"
    candidates = [
        ChatGPTImageCandidate(
            source_url="https://chatgpt.com/backend-api/estuary/content?id=file_generated",
            file_id="file_generated",
            conversation_url=conversation_url,
            message_role="assistant",
        ),
        ChatGPTImageCandidate(
            source_url="https://chatgpt.com/backend-api/estuary/content?id=file_uploaded",
            file_id="file_uploaded",
            conversation_url=conversation_url,
            message_role="user",
        ),
        ChatGPTImageCandidate(
            source_url="https://chatgpt.com/backend-api/estuary/content?id=file_unknown",
            file_id="file_unknown",
            conversation_url=conversation_url,
        ),
    ]
    result_queue: Queue[ChatGPTConversationWorkResult] = Queue()
    page = object()

    with patch(
        "app.core.chatgpt_downloader._launch_chatgpt_browser_context",
        return_value=nullcontext(object()),
    ), patch(
        "app.core.chatgpt_downloader._chatgpt_context_page",
        return_value=page,
    ), patch(
        "app.core.chatgpt_downloader._collect_chatgpt_conversation_with_recovery",
        return_value=(page, candidates, None),
    ), patch(
        "app.core.chatgpt_downloader.download_chatgpt_image",
        return_value=True,
    ) as download_image:
        _chatgpt_conversation_worker(
            [(1, conversation_url)],
            object(),
            object(),
            tmp_path,
            60,
            0.5,
            lambda: False,
            result_queue,
            assistant_only=True,
        )

    result = result_queue.get_nowait()
    assert result.candidate_file_ids == ("file_generated",)
    assert result.downloaded_count == 1
    assert download_image.call_count == 1
    assert download_image.call_args.args[3].file_id == "file_generated"


def test_chatgpt_project_index_iterator_partitions_direct_image_downloads(tmp_path: Path) -> None:
    assignments_seen: list[list[str]] = []

    def fake_worker(candidates, _descriptor, _catalog, _target_dir, _should_stop, result_queue) -> None:
        assignments_seen.append([candidate.file_id for candidate in candidates])
        for candidate in candidates:
            result_queue.put(ChatGPTImageDownloadWorkResult(candidate.file_id, downloaded=True))

    candidates = [
        ChatGPTImageCandidate(
            source_url=f"https://chatgpt.com/backend-api/estuary/content?id=file_index_{index}",
            file_id=f"file_index_{index}",
            conversation_url="https://chatgpt.com/c/project-conversation",
        )
        for index in range(5)
    ]
    with patch("app.core.chatgpt_downloader._chatgpt_index_image_worker", side_effect=fake_worker):
        results = list(
            _iter_chatgpt_index_image_results(
                candidates,
                object(),
                ChatGPTImageCatalog.build(tmp_path / "demo-project"),
                tmp_path / "demo-project",
                lambda: False,
                worker_count=3,
            )
        )

    assert {result.candidate_file_id for result in results} == {candidate.file_id for candidate in candidates}
    assert len(assignments_seen) == 3
    assert {file_id for assignment in assignments_seen for file_id in assignment} == {
        candidate.file_id for candidate in candidates
    }


def test_chatgpt_project_index_iterator_does_not_start_workers_after_stop(tmp_path: Path) -> None:
    candidate = ChatGPTImageCandidate(
        source_url="https://chatgpt.com/backend-api/estuary/content?id=file_stopped",
        file_id="file_stopped",
        conversation_url="https://chatgpt.com/c/stopped",
    )

    with patch("app.core.chatgpt_downloader._chatgpt_index_image_worker") as worker:
        results = list(
            _iter_chatgpt_index_image_results(
                [candidate],
                object(),
                ChatGPTImageCatalog.build(tmp_path / "demo-project"),
                tmp_path / "demo-project",
                should_stop=lambda: True,
                worker_count=3,
            )
        )

    assert results == []
    worker.assert_not_called()


def test_chatgpt_project_index_iterator_reports_complete_files_without_redownloading(tmp_path: Path) -> None:
    target_dir = tmp_path / "demo-project"
    target_dir.mkdir()
    existing_path = target_dir / "img_file_existing.png"
    existing_path.write_bytes(PNG_PAYLOAD)
    catalog = ChatGPTImageCatalog(
        target_dir,
        {
            "file_existing": ChatGPTCatalogEntry(
                file_id="file_existing",
                relative_path=existing_path.name,
                content_sha256="",
                content_bytes=len(PNG_PAYLOAD),
                source_url="https://example.com/existing.png",
                conversation_url="https://chatgpt.com/c/project-conversation",
                alt_text="",
                width=0,
                height=0,
                first_seen_at="",
                last_seen_at="",
            )
        },
    )
    candidates = [
        ChatGPTImageCandidate(
            source_url="https://example.com/existing.png",
            file_id="file_existing",
            conversation_url="https://chatgpt.com/c/project-conversation",
        ),
        ChatGPTImageCandidate(
            source_url="https://example.com/missing.png",
            file_id="file_missing",
            conversation_url="https://chatgpt.com/c/project-conversation",
        ),
    ]
    assignments_seen: list[list[str]] = []

    def fake_worker(worker_candidates, _descriptor, _catalog, _target_dir, _should_stop, result_queue) -> None:
        assignments_seen.append([candidate.file_id for candidate in worker_candidates])
        for candidate in worker_candidates:
            result_queue.put(ChatGPTImageDownloadWorkResult(candidate.file_id, downloaded=True))

    with patch("app.core.chatgpt_downloader._chatgpt_index_image_worker", side_effect=fake_worker):
        results = list(
            _iter_chatgpt_index_image_results(
                candidates,
                object(),
                catalog,
                target_dir,
                lambda: False,
                worker_count=3,
            )
        )

    assert assignments_seen == [["file_missing"]]
    assert {result.candidate_file_id for result in results} == {"file_existing", "file_missing"}
    existing_result = next(result for result in results if result.candidate_file_id == "file_existing")
    assert existing_result.skipped is True
    # Only the file that was complete before any worker started is marked for batching.
    assert [result.candidate_file_id for result in results if result.already_cached] == [
        "file_existing"
    ]


@pytest.mark.parametrize("old_file_exists", [False, True])
@pytest.mark.parametrize("stop_after_new_download", [False, True])
def test_chatgpt_project_index_downloads_new_images_before_checking_old_files(
    tmp_path: Path, old_file_exists: bool, stop_after_new_download: bool,
) -> None:
    old_path = tmp_path / "old.png"
    if old_file_exists:
        old_path.write_bytes(PNG_PAYLOAD)
    old_entry = ChatGPTCatalogEntry(
        file_id="file_old",
        relative_path=old_path.name,
        content_sha256="old",
        content_bytes=len(PNG_PAYLOAD),
        source_url="https://chatgpt.com/backend-api/estuary/content?id=file_old",
        conversation_url="https://chatgpt.com/c/old-session",
        alt_text="",
        width=0,
        height=0,
        first_seen_at="",
        last_seen_at="",
    )
    catalog = ChatGPTImageCatalog(tmp_path, {old_entry.file_id: old_entry})
    candidates = [
        ChatGPTImageCandidate(
            source_url=old_entry.source_url,
            file_id=old_entry.file_id,
            conversation_url=old_entry.conversation_url,
        ),
        ChatGPTImageCandidate(
            source_url="https://chatgpt.com/backend-api/estuary/content?id=file_new",
            file_id="file_new",
            conversation_url="https://chatgpt.com/c/new-session",
        ),
    ]
    new_path = tmp_path / "img_file_new.png"
    stop = Event()
    events: list[str] = []
    assignments: list[list[str]] = []
    original_complete_entry = catalog.complete_entry

    def check_entry(file_id: str):
        if file_id == old_entry.file_id:
            assert new_path.read_bytes() == PNG_PAYLOAD
            events.append("check-old")
        return original_complete_entry(file_id)

    def worker(pending, _descriptor, active_catalog, destination, _should_stop, result_queue):
        assignments.append([candidate.file_id for candidate in pending])
        for candidate in pending:
            assert download_chatgpt_image(_FakeContext(), active_catalog, destination, candidate)
            events.append(f"download-{candidate.file_id}")
            if stop_after_new_download:
                stop.set()
            result_queue.put(ChatGPTImageDownloadWorkResult(candidate.file_id, downloaded=True))

    with patch.object(catalog, "complete_entry", side_effect=check_entry), patch(
        "app.core.chatgpt_downloader._chatgpt_index_image_worker", side_effect=worker,
    ):
        results = list(_iter_chatgpt_index_image_results(
            candidates, object(), catalog, tmp_path, stop.is_set, worker_count=1,
        ))

    assert events[0] == "download-file_new"
    assert results[0].candidate_file_id == "file_new"
    assert results[0].downloaded
    assert new_path.read_bytes() == PNG_PAYLOAD
    if stop_after_new_download:
        assert assignments == [["file_new"]]
        assert events == ["download-file_new"]
        assert len(results) == 1
    else:
        assert results[1].candidate_file_id == old_entry.file_id
        assert results[1].already_cached is old_file_exists
        assert results[1].downloaded is not old_file_exists
        assert assignments == ([["file_new"]] if old_file_exists else [["file_new"], ["file_old"]])


def test_chatgpt_project_index_worker_refreshes_authorization_before_download(tmp_path: Path) -> None:
    candidate = ChatGPTImageCandidate(
        source_url="https://chatgpt.com/backend-api/estuary/content?id=file_index_refresh",
        file_id="file_index_refresh",
        conversation_url="https://chatgpt.com/c/project-conversation",
        request_headers={
            "authorization": "Bearer stale-token",
            "oai-device-id": "device-id",
        },
    )
    context = object()
    result_queue: Queue[ChatGPTImageDownloadWorkResult] = Queue()

    with patch(
        "app.core.chatgpt_downloader._launch_chatgpt_browser_context",
        return_value=nullcontext(context),
    ), patch(
        "app.core.chatgpt_downloader._load_chatgpt_session_request_headers",
        return_value={"authorization": "Bearer fresh-token"},
    ) as load_headers, patch(
        "app.core.chatgpt_downloader.download_chatgpt_image",
        return_value=True,
    ) as download:
        _chatgpt_index_image_worker(
            [candidate],
            object(),
            ChatGPTImageCatalog.build(tmp_path / "demo-project"),
            tmp_path / "demo-project",
            lambda: False,
            result_queue,
        )

    effective_candidate = download.call_args.args[3]
    assert effective_candidate.request_headers == {
        "authorization": "Bearer fresh-token",
        "oai-device-id": "device-id",
    }
    load_headers.assert_called_once_with(context, candidate.conversation_url)
    assert result_queue.get_nowait().downloaded is True


def test_chatgpt_project_index_worker_retries_transient_startup_failure(tmp_path: Path) -> None:
    candidate = ChatGPTImageCandidate(
        source_url="https://chatgpt.com/backend-api/estuary/content?id=file_index_retry",
        file_id="file_index_retry",
        conversation_url="https://chatgpt.com/c/project-conversation",
    )
    context = object()
    result_queue: Queue[ChatGPTImageDownloadWorkResult] = Queue()

    with patch(
        "app.core.chatgpt_downloader._launch_chatgpt_browser_context",
        side_effect=[RuntimeError("Safari request failed: Fetch is aborted"), nullcontext(context)],
    ) as launch_context, patch(
        "app.core.chatgpt_downloader._load_chatgpt_session_request_headers",
        return_value={"authorization": "Bearer fresh-token"},
    ), patch(
        "app.core.chatgpt_downloader.download_chatgpt_image",
        return_value=True,
    ), patch("app.core.chatgpt_downloader.time.sleep") as sleep:
        _chatgpt_index_image_worker(
            [candidate],
            object(),
            ChatGPTImageCatalog.build(tmp_path / "demo-project"),
            tmp_path / "demo-project",
            lambda: False,
            result_queue,
        )

    assert launch_context.call_count == 2
    sleep.assert_called_once()
    assert result_queue.get_nowait().downloaded is True


def test_chatgpt_project_index_defers_unreadable_cache_and_downloads_new_images(tmp_path: Path) -> None:
    candidates = [
        ChatGPTImageCandidate(
            source_url=f"https://chatgpt.com/backend-api/estuary/content?id={file_id}",
            file_id=file_id,
            conversation_url="https://chatgpt.com/c/project-conversation",
        )
        for file_id in ("file_blocked", "file_new")
    ]
    catalog = ChatGPTImageCatalog(tmp_path, {
        "file_blocked": ChatGPTCatalogEntry(
            file_id="file_blocked",
            relative_path="blocked.png",
            content_sha256="blocked",
            content_bytes=len(PNG_PAYLOAD),
            source_url=candidates[0].source_url,
            conversation_url=candidates[0].conversation_url,
            alt_text="",
            width=1,
            height=1,
            first_seen_at="",
            last_seen_at="",
        ),
    })

    def worker(pending, _descriptor, _catalog, _target_dir, _should_stop, result_queue):
        assert [candidate.file_id for candidate in pending] == ["file_new"]
        result_queue.put(ChatGPTImageDownloadWorkResult("file_new", downloaded=True))

    with patch.object(
        catalog, "complete_entry", side_effect=ChatGPTCacheReadTimeoutError("Timed out."),
    ), patch("app.core.chatgpt_downloader._chatgpt_index_image_worker", worker):
        results = list(_iter_chatgpt_index_image_results(
            candidates, object(), catalog, tmp_path, lambda: False, worker_count=1,
        ))

    assert [result.candidate_file_id for result in results] == ["file_new", "file_blocked"]
    assert results[0].downloaded
    assert results[1].error == "Timed out."
    assert not results[1].skipped and not results[1].downloaded


def test_chatgpt_project_index_iterator_bounds_worker_cleanup_wait(tmp_path: Path) -> None:
    release_worker = Event()
    candidate = ChatGPTImageCandidate(
        source_url="https://chatgpt.com/backend-api/estuary/content?id=file_index_cleanup",
        file_id="file_index_cleanup",
        conversation_url="https://chatgpt.com/c/project-conversation",
    )

    def lingering_worker(candidates, _descriptor, _catalog, _target_dir, _should_stop, result_queue) -> None:
        result_queue.put(ChatGPTImageDownloadWorkResult(candidates[0].file_id, downloaded=True))
        release_worker.wait(timeout=1)

    try:
        with patch(
            "app.core.chatgpt_downloader._chatgpt_index_image_worker",
            side_effect=lingering_worker,
        ), patch(
            "app.core.chatgpt_downloader.CHATGPT_WORKER_JOIN_TIMEOUT_SECONDS",
            0.01,
        ):
            results = list(
                _iter_chatgpt_index_image_results(
                    [candidate],
                    object(),
                    ChatGPTImageCatalog.build(tmp_path / "demo-project"),
                    tmp_path / "demo-project",
                    lambda: False,
                    worker_count=1,
                )
            )
    finally:
        release_worker.set()

    assert [result.candidate_file_id for result in results] == [candidate.file_id]


def _safari_index_candidates(count: int) -> list[ChatGPTImageCandidate]:
    return [
        ChatGPTImageCandidate(
            source_url=f"https://chatgpt.com/backend-api/estuary/content?id=file_tab_{index}",
            file_id=f"file_tab_{index}",
            conversation_url="https://chatgpt.com/c/project-conversation",
        )
        for index in range(count)
    ]


@pytest.mark.parametrize(("worker_count", "expected_tabs"), [(3, 3), (1, 1)])
def test_chatgpt_project_index_iterator_gives_safari_one_worker_with_tabs(
    tmp_path: Path,
    worker_count: int,
    expected_tabs: int,
) -> None:
    worker_calls: list[tuple[list[str], int]] = []

    def fake_worker(
        candidates,
        _descriptor,
        _catalog,
        _target_dir,
        _should_stop,
        result_queue,
        safari_tab_count: int = 1,
    ) -> None:
        worker_calls.append(([candidate.file_id for candidate in candidates], safari_tab_count))
        for candidate in candidates:
            result_queue.put(ChatGPTImageDownloadWorkResult(candidate.file_id, downloaded=True))

    candidates = _safari_index_candidates(5)
    with patch("app.core.chatgpt_downloader._chatgpt_index_image_worker", side_effect=fake_worker):
        results = list(
            _iter_chatgpt_index_image_results(
                candidates,
                SimpleNamespace(engine="safari"),
                ChatGPTImageCatalog.build(tmp_path / "demo-project"),
                tmp_path / "demo-project",
                lambda: False,
                worker_count=worker_count,
            )
        )

    # Safari serializes task contexts, so one worker owns every candidate and its tabs.
    assert worker_calls == [([candidate.file_id for candidate in candidates], expected_tabs)]
    assert {result.candidate_file_id for result in results} == {
        candidate.file_id for candidate in candidates
    }


def test_chatgpt_safari_index_worker_downloads_through_parallel_tabs(tmp_path: Path) -> None:
    candidates = _safari_index_candidates(6)
    context = SafariContext(candidates[0].conversation_url)
    primary_page = SafariPage(context, window_id=123)
    context.pages.append(primary_page)
    extra_pages = [SafariPage(context, window_id=123, tab_index=index) for index in (2, 3)]
    result_queue: Queue[ChatGPTImageDownloadWorkResult] = Queue()
    active_lock = Lock()
    all_tabs_active = Event()
    active_downloads = 0
    downloads: list[tuple[str, object, dict[str, str]]] = []

    def download(_context, _catalog, _target_dir, candidate, max_file_size_bytes=0, page=None, should_stop=None):
        nonlocal active_downloads
        with active_lock:
            active_downloads += 1
            downloads.append((candidate.file_id, page, candidate.request_headers))
            if active_downloads == 3:
                all_tabs_active.set()
        # No transfer finishes until all three tabs carry one at the same time.
        assert all_tabs_active.wait(timeout=2)
        with active_lock:
            active_downloads -= 1
        return True

    with patch(
        "app.core.chatgpt_downloader._launch_chatgpt_browser_context",
        return_value=nullcontext(context),
    ), patch("app.core.chatgpt_downloader.open_chatgpt_page") as open_page, patch(
        "app.core.chatgpt_downloader._load_chatgpt_session_request_headers",
        return_value={"authorization": "Bearer fresh-token"},
    ), patch.object(context, "new_page", side_effect=extra_pages), patch(
        "app.core.chatgpt_downloader.download_chatgpt_image",
        side_effect=download,
    ):
        _chatgpt_index_image_worker(
            candidates,
            SimpleNamespace(engine="safari"),
            ChatGPTImageCatalog.build(tmp_path / "demo-project"),
            tmp_path / "demo-project",
            lambda: False,
            result_queue,
            safari_tab_count=3,
        )

    assert all_tabs_active.is_set()
    assert [call.args[0] for call in open_page.call_args_list] == [primary_page, *extra_pages]
    assert {page for _file_id, page, _headers in downloads} == {primary_page, *extra_pages}
    assert sorted(file_id for file_id, _page, _headers in downloads) == [
        candidate.file_id for candidate in candidates
    ]
    assert all(
        headers == {"authorization": "Bearer fresh-token"}
        for _file_id, _page, headers in downloads
    )
    results = [result_queue.get_nowait() for _ in candidates]
    assert result_queue.empty()
    assert sorted(result.candidate_file_id for result in results) == [
        candidate.file_id for candidate in candidates
    ]
    assert all(result.downloaded for result in results)


def test_chatgpt_safari_index_worker_continues_when_an_extra_tab_cannot_open(
    tmp_path: Path,
) -> None:
    candidates = _safari_index_candidates(4)
    context = SafariContext(candidates[0].conversation_url)
    primary_page = SafariPage(context, window_id=123)
    context.pages.append(primary_page)
    result_queue: Queue[ChatGPTImageDownloadWorkResult] = Queue()
    download_pages: list[object] = []

    class _BrokenTab:
        closed = False

        def close(self) -> None:
            self.closed = True

    broken_tab = _BrokenTab()

    def open_page(page, _url, settle_ms=2_500) -> None:
        if page is broken_tab:
            raise RuntimeError("ChatGPT startup timed out after 60 seconds while opening the page.")

    def download(_context, _catalog, _target_dir, _candidate, max_file_size_bytes=0, page=None, should_stop=None):
        download_pages.append(page)
        return True

    with patch(
        "app.core.chatgpt_downloader._launch_chatgpt_browser_context",
        return_value=nullcontext(context),
    ), patch("app.core.chatgpt_downloader.open_chatgpt_page", side_effect=open_page), patch(
        "app.core.chatgpt_downloader._load_chatgpt_session_request_headers",
        return_value={"authorization": "Bearer fresh-token"},
    ), patch.object(context, "new_page", side_effect=[broken_tab]) as new_page, patch(
        "app.core.chatgpt_downloader.download_chatgpt_image",
        side_effect=download,
    ):
        _chatgpt_index_image_worker(
            candidates,
            SimpleNamespace(engine="safari"),
            ChatGPTImageCatalog.build(tmp_path / "demo-project"),
            tmp_path / "demo-project",
            lambda: False,
            result_queue,
            safari_tab_count=3,
        )

    # The failed tab is released, no further tab is attempted, and the primary tab finishes the work.
    new_page.assert_called_once()
    assert broken_tab.closed is True
    assert download_pages == [primary_page] * len(candidates)
    results = [result_queue.get_nowait() for _ in candidates]
    assert result_queue.empty()
    assert all(result.downloaded for result in results)


def test_chatgpt_project_startup_timeout_is_explicit() -> None:
    class _ProjectPage:
        def wait_for_timeout(self, _milliseconds: int) -> None:
            pass

    with patch(
        "app.core.chatgpt_downloader._extract_project_links",
        return_value=[],
    ), patch(
        "app.core.chatgpt_downloader._has_load_more_conversations",
        return_value=False,
    ):
        with pytest.raises(RuntimeError, match="after 1 seconds"):
            _wait_for_project_conversation_links(
                _ProjectPage(),
                DEFAULT_CHATGPT_PROJECT_URL,
                should_stop=lambda: False,
                startup_timeout_seconds=1,
                scan_wait_seconds=0.1,
            )


def test_chatgpt_default_runtime_history_root_and_reset(tmp_path: Path) -> None:
    from app.core.chatgpt_downloader import chatgpt_history_counts

    target = tmp_path / "local_store" / "media" / "chatgpt" / "demo"
    history = tmp_path / "local_store" / "llm" / "chatgpt" / "history.sqlite3"
    store = ChatGPTHistoryStore(history)
    store.replace_conversation("https://chatgpt.com/c/demo", {
        "mapping": {"user": {"message": {
            "author": {"role": "user"}, "content": {"parts": ["Canonical history"]},
        }}},
    }, "2026-09-05T00:00:00Z")
    store.save()
    with patch("app.core.chatgpt_downloader.chatgpt_target_dir", return_value=target):
        with patch("app.core.chatgpt_downloader.ChatGPTImageCatalog.build") as build_media:
            result = sync_chatgpt_images(TaskState("test"), should_stop=lambda: True, content_mode="text")
            build_media.assert_not_called()
        assert result.cached_messages == 1
        assert chatgpt_history_counts(tmp_path / "local_store") == {"cached_sessions": 1, "cached_messages": 1}
        reset_chatgpt_state()
    assert not history.exists()
    assert not (tmp_path / "local_store" / "media" / "llm").exists()


@pytest.mark.parametrize("revision", ["", "new-revision"])
def test_chatgpt_history_refreshes_changed_or_unknown_revision(tmp_path: Path, revision: str) -> None:
    url = "https://chatgpt.com/c/freshness"
    payload = {"mapping": {"user": {"message": {
        "author": {"role": "user"}, "create_time": 1771059600,
        "content": {"parts": ["Original"]},
    }}}}
    store = ChatGPTHistoryStore(tmp_path / "history.sqlite3")
    store.replace_conversation(url, payload, "2026-09-05T00:00:00Z", provider_revision="old-revision")
    store.save()
    payload["mapping"]["assistant"] = {"message": {
        "author": {"role": "assistant"}, "create_time": 1771059900,
        "content": {"parts": ["New reply"]},
    }}
    store = ChatGPTHistoryStore(store.path)
    with patch("app.core.chatgpt_downloader._get_chatgpt_api_json_via_page", return_value=payload) as api_get:
        result = cache_chatgpt_conversation_history(
            store, [url], object(), {}, TaskState("test"), lambda: False,
            conversation_revisions_by_id={"freshness": revision},
        )
    api_get.assert_called_once()
    assert result == (1, 1, 0)
    assert ChatGPTHistoryStore(store.path).cached_messages == 2
    assert {row["provider_revision"] for row in read_parquet_rows(store.path)} == {revision}


def test_chatgpt_text_service_does_not_report_partial_sync_as_success() -> None:
    from app.core.chatgpt_downloader import ChatGPTSyncResult
    from app.core.chatgpt_service import ChatGPTDownloadService

    state = TaskState("test")
    service = ChatGPTDownloadService(state)
    service._content_mode = "text"
    with patch("app.core.chatgpt_service.sync_chatgpt_images", return_value=ChatGPTSyncResult(incomplete=True)):
        service._run()
    assert state.snapshot()["phase"] == "failed"
    assert "incomplete" in state.snapshot()["message"]


def test_chatgpt_discovery_records_provider_update_time() -> None:
    from app.core.chatgpt_downloader import _collect_all_chatgpt_conversation_urls_via_api

    revisions = {}
    with patch("app.core.chatgpt_downloader._get_chatgpt_api_json", side_effect=[
        {"items": [{"id": "known", "update_time": 12345}, {"id": "unknown"}]},
        {"items": []},
    ]):
        urls = _collect_all_chatgpt_conversation_urls_via_api(
            object(), "https://chatgpt.com/", {"Authorization": "fixture"},
            TaskState("test"), lambda: False, conversation_revisions_by_id=revisions,
        )
    assert len(urls) == 2
    assert revisions == {"known": "12345"}


@pytest.mark.parametrize("attempted_failures", [0, 1])
def test_stopped_text_sync_counts_only_attempted_failures(tmp_path: Path, attempted_failures: int) -> None:
    state = TaskState("test")
    store = ChatGPTHistoryStore(tmp_path / "history.sqlite3")
    stops = iter([False] * attempted_failures + [True])
    with patch(
        "app.core.chatgpt_downloader._get_chatgpt_api_json_via_page",
        side_effect=RuntimeError("Unavailable session"),
    ) as fetch:
        result = cache_chatgpt_conversation_history(
            store, ["https://chatgpt.com/c/first", "https://chatgpt.com/c/pending"],
            object(), {}, state, lambda: next(stops),
        )
    assert result == (0, 0, 0)
    assert fetch.call_count == attempted_failures
    assert state.snapshot()["failed_tweets"] == attempted_failures


def _text_session_payload(text: str) -> dict[str, object]:
    return {"mapping": {"user": {"message": {
        "author": {"role": "user"}, "create_time": 1771059600,
        "content": {"parts": [text]},
    }}}}


def test_chatgpt_text_history_cools_down_through_browser_rate_limit_then_paces(
    tmp_path: Path,
) -> None:
    class _ThrottledBrowserPage:
        def __init__(self) -> None:
            self.results = [
                {"status": 429, "payload": None},
                {"status": 200, "payload": _text_session_payload("First")},
                {"status": 200, "payload": _text_session_payload("Second")},
            ]

        def evaluate(self, _script: str, _argument: dict[str, object]) -> dict[str, object]:
            return self.results.pop(0)

    state = TaskState("test")
    store = ChatGPTHistoryStore(tmp_path / "history.sqlite3")
    with patch("app.core.chatgpt_downloader.wait_for_cache_scan", return_value=False) as wait:
        result = cache_chatgpt_conversation_history(
            store, ["https://chatgpt.com/c/first", "https://chatgpt.com/c/second"],
            _ThrottledBrowserPage(), {}, state, lambda: False,
        )

    assert result == (2, 2, 0)
    assert [call.args[0] for call in wait.call_args_list] == [60.0, 2.0]
    assert state.snapshot()["failed_tweets"] == 0
    events = "\n".join(state.snapshot()["recent_events"])
    assert "cooling down for 60 s" in events
    assert "spacing session requests by 2 s" in events


@pytest.mark.parametrize("stop_during_cooldown", [False, True])
def test_chatgpt_text_history_defers_only_after_every_cooldown(
    tmp_path: Path, stop_during_cooldown: bool,
) -> None:
    state = TaskState("test")
    store = ChatGPTHistoryStore(tmp_path / "history.sqlite3")
    with (
        patch(
            "app.core.chatgpt_downloader._get_chatgpt_api_json_via_page",
            side_effect=ChatGPTRateLimitError("ChatGPT API request returned HTTP 429."),
        ) as fetch,
        patch(
            "app.core.chatgpt_downloader.wait_for_cache_scan",
            return_value=stop_during_cooldown,
        ) as wait,
    ):
        result = cache_chatgpt_conversation_history(
            store, ["https://chatgpt.com/c/first", "https://chatgpt.com/c/pending"],
            object(), {}, state, lambda: False,
        )

    assert result == (0, 0, 0)
    if stop_during_cooldown:
        assert fetch.call_count == 1
        assert state.snapshot()["failed_tweets"] == 0
        return
    assert [call.args[0] for call in wait.call_args_list] == [60.0, 120.0, 240.0, 480.0]
    assert fetch.call_count == 5
    assert state.snapshot()["failed_tweets"] == 1
    assert "still rate-limited at session 1/2" in "\n".join(state.snapshot()["recent_events"])


def test_chatgpt_discovery_cools_down_then_paces_rate_limited_list_pages() -> None:
    with (
        patch("app.core.chatgpt_downloader._get_chatgpt_api_json", side_effect=[
            ChatGPTRateLimitError("ChatGPT API request returned HTTP 429."),
            {"items": [{"id": "recovered"}]},
            {"items": []},
        ]),
        patch("app.core.chatgpt_downloader.wait_for_cache_scan", return_value=False) as wait,
    ):
        urls = _collect_all_chatgpt_conversation_urls_via_api(
            object(), "https://chatgpt.com/", {"Authorization": "fixture"},
            TaskState("test"), lambda: False,
        )
    assert urls == ["https://chatgpt.com/c/recovered"]
    assert [call.args[0] for call in wait.call_args_list] == [60.0, 2.0]
