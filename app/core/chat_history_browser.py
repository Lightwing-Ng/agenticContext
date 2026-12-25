"""Read cached text sessions for the local browser."""

# Code version: v1.33.1-codex.0

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, Iterable
from urllib.parse import urlsplit, urlunsplit

from .agent_source_cache import agent_source_cache_path
from .codex_history import CODEX_HISTORY_FILENAME
from .date_display import DEFAULT_COMPACT_STYLE, DEFAULT_FULL_STYLE, format_datetime
from .gemini_source_turns import rendered_time_order
from .openclaw_history import OPENCLAW_HISTORY_FILENAME, OPENCLAW_SOURCE_LABELS

from .local_media_browser import (
    LocalMediaItem,
    LocalMediaPaginationItem,
    build_local_store_pagination,
    format_datetime_label,
)
from .resource_persistence import (
    CHATGPT_HISTORY_FILENAME,
    COPILOT_HISTORY_FILENAME,
    CLAUDE_HISTORY_FILENAME,
    GEMINI_HISTORY_FILENAME,
    GROK_HISTORY_FILENAME,
    X_HISTORY_FILENAME,
    ZHIHU_HISTORY_FILENAME,
    read_parquet_rows,
    resource_read_path,
    sqlite_read_errors,
)
from .zhihu_answers import normalize_zhihu_rich_text


CHAT_HISTORY_PAGE_SIZE = 100
CHAT_HISTORY_SESSION_PAGE_SIZE = 100
CHAT_HISTORY_SOURCE_VALUES = frozenset(
    {"all", "x", "chatgpt", "copilot", "codex", "claude", "claude_code", "gemini", "grok", "grok_build", "zhihu", "wechat"}
) | frozenset(OPENCLAW_SOURCE_LABELS)
CHAT_HISTORY_SORT_VALUES = frozenset({"newest", "oldest", "name"})
CHATGPT_NO_PROJECT_FILTER = "__no_project__"


@dataclass(frozen=True, slots=True)
class ChatHistoryMediaReference:
    """Point from one cached message to an existing media-browser item."""

    stable_id: str
    label: str
    href: str
    media_url: str
    media_kind: str
    alt_text: str


@dataclass(frozen=True, slots=True)
class ChatHistoryMessage:
    """Describe one typed message without duplicating any media payload."""

    stable_id: str
    source: str
    conversation_id: str
    conversation_url: str
    conversation_title: str
    message_key: str
    message_index: int
    role: str
    author_label: str
    content_text: str
    content_html: str
    source_links: tuple[str, ...]
    model_label: str
    first_seen_at: str
    last_seen_at: str
    media_refs: tuple[ChatHistoryMediaReference, ...] = ()
    session_updated_at: str = ""
    messaging: dict[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class ChatHistorySession:
    """Describe one session as the primary browser table row."""

    stable_id: str
    source: str
    conversation_id: str
    conversation_url: str
    conversation_title: str
    message_count: int
    first_seen_at: str
    last_seen_at: str
    latest_message: str
    latest_role: str
    latest_author_label: str
    model_label: str
    source_links: tuple[str, ...]
    media_refs: tuple[ChatHistoryMediaReference, ...] = ()

    messaging: dict[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class ChatHistoryProjectOption:
    """Identify one cached ChatGPT project without relying on its display name."""

    key: str
    name: str


@dataclass(frozen=True, slots=True)
class ChatHistoryPage:
    """Contain one filtered, sorted, and paginated text-history result."""

    items: tuple[ChatHistoryMessage, ...]
    total_count: int
    conversation_count: int
    current_page: int
    total_pages: int
    page_size: int = CHAT_HISTORY_PAGE_SIZE
    session_view: bool = False
    sessions: tuple[ChatHistorySession, ...] = ()
    session_id: str = ""
    current_session: ChatHistorySession | None = None
    previous_session: ChatHistorySession | None = None
    next_session: ChatHistorySession | None = None
    project_count: int = 0
    answerer_options: tuple[str, ...] = ()
    selected_answerer: str = ""
    project_options: tuple[ChatHistoryProjectOption, ...] = ()
    selected_project: str = ""
    messaging: dict[str, Any] | None = None
    _wechat_search_counts: dict[str, Any] | None = field(default=None, repr=False, compare=False)

    @property
    def session_detail(self) -> bool:
        """Return whether this page contains one session's complete message history."""
        return bool(self.session_id and self.current_session)

    @property
    def pagination_unit(self) -> str:
        """Return the user-visible unit represented by one page."""
        if self.current_session is not None and self.current_session.source == "zhihu":
            return "answer"
        if self.session_view and self.sessions and all(item.source == "zhihu" for item in self.sessions):
            return "answerer"
        return "message" if self.session_detail else ("session" if self.session_view else "message")

    @property
    def pagination_items(self) -> tuple[LocalMediaPaginationItem, ...]:
        """Reuse the local store's compact five-page pagination contract."""
        return build_local_store_pagination(self.total_pages, self.current_page)

    @property
    def pagination_active_index(self) -> int:
        """Return the zero-based index for the active pagination indicator."""
        for index, item in enumerate(self.pagination_items):
            if item.is_active:
                return index
        return 0


def chat_history_path(local_store_root: Path | str, source: str = "gemini") -> Path:
    """Return the typed history file for one supported chat source."""
    normalized_source = normalize_chat_history_source(source)
    filename = {
        **dict.fromkeys(OPENCLAW_SOURCE_LABELS, OPENCLAW_HISTORY_FILENAME),
        "x": X_HISTORY_FILENAME,
        "chatgpt": CHATGPT_HISTORY_FILENAME,
        "copilot": COPILOT_HISTORY_FILENAME,
        "codex": CODEX_HISTORY_FILENAME,
        "claude": CLAUDE_HISTORY_FILENAME,
        "claude_code": CLAUDE_HISTORY_FILENAME,
        "gemini": GEMINI_HISTORY_FILENAME,
        "grok": GROK_HISTORY_FILENAME,
        "grok_build": GROK_HISTORY_FILENAME,
        "zhihu": ZHIHU_HISTORY_FILENAME,
    }.get(normalized_source, GEMINI_HISTORY_FILENAME)
    return Path(local_store_root).expanduser() / "llm" / normalized_source / filename


def normalize_chat_history_source(value: str | None) -> str:
    """Normalize a text-cache source to the current allowlist."""
    normalized = str(value or "").strip().lower()
    return normalized if normalized in CHAT_HISTORY_SOURCE_VALUES else "all"


def normalize_chat_history_sort(value: str | None) -> str:
    """Normalize text-history ordering to the current allowlist."""
    normalized = str(value or "").strip().lower()
    return normalized if normalized in CHAT_HISTORY_SORT_VALUES else "newest"


def format_chat_message_timestamp_label(value: str | None, *, style: str = DEFAULT_COMPACT_STYLE) -> str:
    """Format a cached date or timestamp according to the UI datetime contract."""
    formatted = format_datetime_label(value, style=style)
    return "Unknown time" if formatted == "Unknown date" else formatted


def _safe_external_url(value: Any) -> str:
    """Keep only absolute HTTP(S) links from cached browser metadata."""
    try:
        parsed = urlsplit(str(value or "").strip())
    except ValueError:
        return ""
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return ""
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, parsed.query, parsed.fragment))


def _timestamp_value(value: str) -> float:
    """Return a sortable UTC timestamp without making invalid rows fatal."""
    from datetime import UTC, datetime

    try:
        parsed = datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return 0.0
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.timestamp()


def _provider_revision_timestamp(value: Any) -> str:
    """Normalize a verified provider update time without inventing a timezone."""
    from datetime import UTC, datetime
    from math import isfinite

    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return ""
    if isinstance(value, str):
        value = value.strip()
        if not value:
            return ""
    try:
        numeric = float(value)
    except OverflowError:
        return ""
    except (TypeError, ValueError):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return ""
        if parsed.tzinfo is None:
            return ""
    else:
        if not isfinite(numeric) or numeric < 0:
            return ""
        try:
            parsed = datetime.fromtimestamp(numeric, tz=UTC)
        except (OverflowError, OSError, ValueError):
            return ""
    try:
        normalized = parsed.astimezone(UTC)
        if normalized.timestamp() < 0:
            return ""
        return normalized.isoformat().replace("+00:00", "Z")
    except (OverflowError, OSError, ValueError):
        return ""


def _message_from_row(row: dict[str, Any], source: str) -> ChatHistoryMessage | None:
    """Convert one persisted history row into a display-safe message."""
    content_text = str(row.get("content_text") or "").replace("\x00", "").strip()
    content_html = str(row.get("content_html") or "").replace("\x00", "").strip()
    conversation_id = str(row.get("conversation_id") or "").strip()
    message_key = str(row.get("message_key") or "").strip()
    if not content_text or not conversation_id or not message_key:
        return None

    source_links = tuple(
        dict.fromkeys(
            link
            for link in (_safe_external_url(value) for value in row.get("source_links") or [])
            if link
        )
    )
    stable_digest = hashlib.sha256(f"{source}:{message_key}".encode("utf-8")).hexdigest()[:24]
    first_seen_at = str(row.get("first_seen_at") or "").strip()
    persisted_last_seen_at = str(
        row.get("last_seen_at") or ("" if source == "copilot" else first_seen_at)
    ).strip()
    first_seen_value = _timestamp_value(first_seen_at)
    persisted_last_seen_value = _timestamp_value(persisted_last_seen_at)
    gemini_capture_fallback = (
        source == "gemini"
        and first_seen_value > 0
        and persisted_last_seen_value >= first_seen_value
    )
    capture_time_fallback = (
        source in {"chatgpt", "claude"}
        and first_seen_value > 0
        and persisted_last_seen_value == first_seen_value
    )
    last_seen_at = "" if gemini_capture_fallback or capture_time_fallback else persisted_last_seen_at
    return ChatHistoryMessage(
        stable_id=f"chat-{stable_digest}",
        source=source,
        conversation_id=conversation_id,
        conversation_url=(
            "" if source in {"claude_code", "codex", "grok_build", *OPENCLAW_SOURCE_LABELS} else _safe_external_url(row.get("conversation_url"))
        ),
        conversation_title=str(row.get("conversation_title") or "Untitled session").strip(),
        message_key=message_key,
        message_index=int(row.get("message_index") or 0),
        role=str(row.get("role") or "message").strip().lower(),
        author_label=str(row.get("author_label") or row.get("role") or "Message").strip(),
        content_text=content_text,
        content_html=content_html,
        source_links=source_links,
        model_label=str(row.get("model_label") or "").strip(),
        first_seen_at=first_seen_at,
        last_seen_at=last_seen_at,
        session_updated_at=(
            _provider_revision_timestamp(row.get("provider_revision"))
            if source == "chatgpt"
            else ""
        ),
    )


def _chat_history_source_paths(
    local_store_root: Path | str, source: str,
) -> tuple[tuple[str, Path], ...]:
    """Keep legacy scans and indexed overview source ordering identical."""
    normalized_source = normalize_chat_history_source(source)
    return (
        ((normalized_source, chat_history_path(local_store_root, normalized_source)),)
        if normalized_source != "all"
        else (
            ("x", chat_history_path(local_store_root, "x")),
            ("chatgpt", chat_history_path(local_store_root, "chatgpt")),
            ("copilot", chat_history_path(local_store_root, "copilot")),
            ("codex", chat_history_path(local_store_root, "codex")),
            ("claude", chat_history_path(local_store_root, "claude")),
            ("claude_code", chat_history_path(local_store_root, "claude_code")),
            ("gemini", chat_history_path(local_store_root, "gemini")),
            ("grok", chat_history_path(local_store_root, "grok")),
            ("grok_build", chat_history_path(local_store_root, "grok_build")),
            ("zhihu", chat_history_path(local_store_root, "zhihu")),
            *((source, chat_history_path(local_store_root, source)) for source in OPENCLAW_SOURCE_LABELS),
        )
    )


def load_chat_history_messages(
    local_store_root: Path | str,
    source: str = "all",
) -> tuple[ChatHistoryMessage, ...]:
    """Load all valid cached messages for one source without paging them."""
    messages = []
    for row_source, path in _chat_history_source_paths(local_store_root, source):
        rows = read_parquet_rows(path)
        if rows is None:
            continue
        messages.extend(
            item for row in rows
            if (item := _message_from_row(row, row_source)) is not None
        )
    return _refresh_session_metadata(local_store_root, tuple(messages))


def _refresh_session_metadata(
    local_store_root: Path | str, messages: tuple[ChatHistoryMessage, ...],
) -> tuple[ChatHistoryMessage, ...]:
    """Overlay newer discovery metadata without fetching or duplicating message bodies."""
    if not any(item.source == "chatgpt" for item in messages):
        return messages
    history_path = resource_read_path(chat_history_path(local_store_root, "chatgpt"))
    if not history_path.is_file():
        return messages
    history_updated = history_path.stat().st_mtime
    metadata: dict[str, tuple[float, str, str]] = {}
    for row in read_parquet_rows(agent_source_cache_path(local_store_root)) or []:
        observed = _timestamp_value(str(row.get("cached_at") or ""))
        if row.get("platform") != "chatgpt" or observed < history_updated:
            continue
        try:
            payload = json.loads(str(row.get("payload_json") or "{}"))
        except (TypeError, ValueError):
            continue
        if not isinstance(payload, dict):
            continue
        candidates = payload.get("sessions", payload.get("recent_sessions", []))
        if row.get("source_kind") == "session-history":
            candidates = [{"url": payload.get("conversation_url"), "title": payload.get("title")}]
        if not isinstance(candidates, list):
            continue
        for candidate in candidates:
            if not isinstance(candidate, dict):
                continue
            url = _safe_external_url(candidate.get("url"))
            parsed = urlsplit(url)
            if parsed.hostname != "chatgpt.com" or "/c/" not in parsed.path:
                continue
            conversation_id = parsed.path.rsplit("/c/", 1)[-1].strip("/")
            title = str(candidate.get("title") or "").strip()
            if not title or not conversation_id:
                continue
            if observed >= metadata.get(conversation_id, (0, "", ""))[0]:
                metadata[conversation_id] = (observed, title, url)
    return tuple(
        replace(item, conversation_title=metadata[item.conversation_id][1],
                conversation_url=metadata[item.conversation_id][2])
        if item.source == "chatgpt" and item.conversation_id in metadata else item
        for item in messages
    )


def find_chat_history_message(
    local_store_root: Path | str,
    *,
    source: str,
    conversation_id: str,
    message_key: str,
) -> ChatHistoryMessage | None:
    """Resolve one durable message pointer from the current typed history cache."""
    normalized_source = normalize_chat_history_source(source)
    normalized_conversation_id = str(conversation_id or "").strip()[:160]
    normalized_message_key = str(message_key or "").strip()[:240]
    if (
        normalized_source == "all"
        or not normalized_conversation_id
        or not normalized_message_key
    ):
        return None
    history_path = chat_history_path(local_store_root, normalized_source)
    if history_path.suffix == ".sqlite3" and history_path.is_file():
        from .llm_sqlite import read_sqlite_rows

        with sqlite_read_errors(history_path):
            rows = read_sqlite_rows(history_path, conversation_id=normalized_conversation_id)
        messages = _refresh_session_metadata(
            local_store_root,
            tuple(
                message for row in rows
                if (message := _message_from_row(row, normalized_source)) is not None
            ),
        )
    else:
        messages = load_chat_history_messages(local_store_root, normalized_source)
    return next(
        (
            message
            for message in messages
            if message.conversation_id == normalized_conversation_id
            and message.message_key == normalized_message_key
        ),
        None,
    )


def _ordered_session_messages(messages: Iterable[ChatHistoryMessage]) -> tuple[ChatHistoryMessage, ...]:
    """Insert verified Gemini gap fills without rewriting historical keys or dates."""
    items = tuple(sorted(messages, key=lambda item: (
        item.message_index, _timestamp_value(item.last_seen_at), item.stable_id,
    )))
    if not items or items[0].source != "gemini":
        return items
    if any(not item.last_seen_at and item.author_label in {"You", "Gemini"} for item in items):
        return items
    order = rendered_time_order(
        (item.first_seen_at, item.last_seen_at) for item in items
        if item.author_label == "You" and item.content_html
    )

    def source_second(item: ChatHistoryMessage) -> float:
        raw = item.last_seen_at
        if item.author_label in {"You", "Gemini"} and item.content_html:
            raw = order.get((item.first_seen_at, raw), raw)
        # Takeout and browser copies can differ by a fraction of a second.
        return int(_timestamp_value(raw)) if raw else float("inf")

    return tuple(sorted(items, key=source_second))


def _sort_messages(messages: Iterable[ChatHistoryMessage], sort: str) -> tuple[ChatHistoryMessage, ...]:
    """Sort messages by recency or session title."""
    normalized_sort = normalize_chat_history_sort(sort)
    if normalized_sort == "name":
        return tuple(
            sorted(
                messages,
                key=lambda item: (item.conversation_title.casefold(), item.message_index, item.stable_id),
            )
        )
    direction = -1 if normalized_sort == "newest" else 1
    return tuple(
        sorted(
            messages,
            key=lambda item: (
                not bool(item.last_seen_at),
                direction * _timestamp_value(item.last_seen_at),
                item.stable_id,
            ),
        )
    )


def _build_chat_history_sessions(messages: Iterable[ChatHistoryMessage]) -> tuple[ChatHistorySession, ...]:
    """Aggregate messages into one deterministic row per session."""
    grouped: dict[tuple[str, str], list[ChatHistoryMessage]] = {}
    for message in messages:
        grouped.setdefault((message.source, message.conversation_id), []).append(message)

    sessions: list[ChatHistorySession] = []
    for (_source, conversation_id), conversation_messages in grouped.items():
        ordered_messages = tuple(
            sorted(
                conversation_messages,
                key=lambda item: (_timestamp_value(item.last_seen_at), item.message_index, item.stable_id),
            )
        )
        latest = ordered_messages[-1]
        last_seen_at = latest.last_seen_at
        if _source == "chatgpt" and not _provider_revision_timestamp(last_seen_at):
            last_seen_at = max(
                (
                    timestamp
                    for item in ordered_messages
                    if (timestamp := _provider_revision_timestamp(item.session_updated_at))
                ),
                key=_timestamp_value,
                default="",
            )
        source_links = tuple(dict.fromkeys(link for item in ordered_messages for link in item.source_links))
        first_seen_at = min(
            (item.first_seen_at for item in ordered_messages),
            key=_timestamp_value,
            default="",
        )
        sessions.append(
            ChatHistorySession(
                stable_id=f"session-{hashlib.sha256(f'{latest.source}:{conversation_id}'.encode('utf-8')).hexdigest()[:24]}",
                source=latest.source,
                conversation_id=conversation_id,
                conversation_url=latest.conversation_url,
                conversation_title=latest.conversation_title,
                message_count=len(ordered_messages),
                first_seen_at=first_seen_at,
                last_seen_at=last_seen_at,
                latest_message=latest.content_text,
                latest_role=latest.role,
                latest_author_label=latest.author_label,
                model_label=latest.model_label,
                source_links=source_links,
            )
        )
    return tuple(sessions)


def _zhihu_profile_url(messages: Iterable[ChatHistoryMessage]) -> str:
    """Return the first canonical Zhihu profile URL attached to an answer."""
    for message in messages:
        for link in message.source_links:
            parsed = urlsplit(link)
            if parsed.hostname in {"zhihu.com", "www.zhihu.com"} and parsed.path.startswith("/people/"):
                return urlunsplit((parsed.scheme, parsed.netloc, parsed.path.rstrip("/"), "", ""))
    return ""


def _build_zhihu_answerer_sessions(
    messages: Iterable[ChatHistoryMessage],
) -> tuple[ChatHistorySession, ...]:
    """Aggregate Zhihu answers into one deterministic row per literal answerer."""
    grouped: dict[tuple[str, str], list[ChatHistoryMessage]] = {}
    for message in messages:
        answerer = message.author_label.strip() or "Unknown answerer"
        profile_url = _zhihu_profile_url((message,))
        grouped.setdefault((answerer, profile_url), []).append(message)

    sessions: list[ChatHistorySession] = []
    for (answerer, profile_url), answer_messages in grouped.items():
        ordered_messages = _sort_messages(answer_messages, "oldest")
        latest = ordered_messages[-1]
        source_links = tuple(dict.fromkeys(link for item in ordered_messages for link in item.source_links))
        first_seen_at = min(
            (item.first_seen_at for item in ordered_messages),
            key=_timestamp_value,
            default="",
        )
        conversation_id = f"answerer:{profile_url or answerer}"
        sessions.append(
            ChatHistorySession(
                stable_id=f"session-{hashlib.sha256(f'zhihu:{conversation_id}'.encode('utf-8')).hexdigest()[:24]}",
                source="zhihu",
                conversation_id=conversation_id,
                conversation_url=profile_url,
                conversation_title=answerer,
                message_count=len(ordered_messages),
                first_seen_at=first_seen_at,
                last_seen_at=latest.last_seen_at,
                latest_message=latest.content_text,
                latest_role="answerer",
                latest_author_label=answerer,
                model_label="",
                source_links=source_links,
            )
        )
    return tuple(sessions)


def _build_resource_groups(
    messages: Iterable[ChatHistoryMessage], source: str,
) -> tuple[ChatHistorySession, ...]:
    """Build the source-specific hierarchy used by the text browser."""
    if source == "zhihu":
        return _build_zhihu_answerer_sessions(messages)
    return _build_chat_history_sessions(messages)


def _message_belongs_to_session(
    message: ChatHistoryMessage, session: ChatHistorySession,
) -> bool:
    """Return whether a message belongs to one source-specific resource group."""
    if session.source == "zhihu":
        if message.source != "zhihu" or message.author_label != session.latest_author_label:
            return False
        return (
            _zhihu_profile_url((message,)) == session.conversation_url
            if session.conversation_url
            else True
        )
    return (message.source, message.conversation_id) == (session.source, session.conversation_id)


def _sort_chat_history_sessions(
    sessions: Iterable[ChatHistorySession],
    sort: str,
) -> tuple[ChatHistorySession, ...]:
    """Sort session rows by recency or session title."""
    normalized_sort = normalize_chat_history_sort(sort)
    if normalized_sort == "name":
        return tuple(sorted(sessions, key=lambda item: (item.conversation_title.casefold(), item.stable_id)))
    direction = -1 if normalized_sort == "newest" else 1
    return tuple(
        sorted(
            sessions,
            key=lambda item: (
                not bool(item.last_seen_at),
                direction * _timestamp_value(item.last_seen_at),
                item.stable_id,
            ),
        )
    )


def _message_matches_query(message: ChatHistoryMessage, query_terms: tuple[str, ...]) -> bool:
    """Return whether every normalized search term appears in one message's searchable fields."""
    if not query_terms:
        return True
    searchable_text = " ".join(
        (
            message.conversation_title,
            message.author_label,
            message.role,
            message.model_label,
            message.content_text,
            message.content_html,
            *message.source_links,
        )
    ).casefold()
    return all(term in searchable_text for term in query_terms)


def count_cached_projects(local_store_root: Path | str, source: str = "all") -> int:
    """Count distinct project containers in each provider's latest cached catalog.

    Provider adapters normalize projects, Gems, and collections to projects.
    Source filtering applies; message search and pagination do not filter catalogs.
    Reading this metric never starts provider discovery or refreshes browser state.
    """
    selected_source = normalize_chat_history_source(source)
    latest: dict[str, tuple[float, list[Any]]] = {}
    for row in read_parquet_rows(agent_source_cache_path(local_store_root)) or []:
        platform = str(row.get("platform") or "").lower()
        if platform not in CHAT_HISTORY_SOURCE_VALUES or platform == "all":
            continue
        if selected_source != "all" and platform != selected_source:
            continue
        try:
            payload = json.loads(str(row.get("payload_json") or "{}"))
        except (TypeError, ValueError):
            continue
        if not isinstance(payload, dict):
            continue
        catalog = payload.get("agent_sources", payload)
        if not isinstance(catalog, dict) or not isinstance(catalog.get("projects"), list):
            continue
        observed = _timestamp_value(str(row.get("cached_at") or ""))
        if platform not in latest or observed >= latest[platform][0]:
            latest[platform] = (observed, catalog["projects"])
    identities: set[tuple[str, str]] = set()
    for platform, (_, projects) in latest.items():
        for project in projects:
            if not isinstance(project, dict):
                continue
            url = _safe_external_url(project.get("url"))
            if url:
                parsed = urlsplit(url)
                identity = urlunsplit((parsed.scheme.lower(), parsed.netloc.lower(), parsed.path.rstrip("/"), "", ""))
            else:
                identity = str(project.get("id") or "").strip()
            if identity:
                identities.add((platform, identity))
    return len(identities)


def _chatgpt_url_parts(value: Any) -> tuple[str, ...]:
    """Read a trusted cached ChatGPT path without following its URL."""
    try:
        parsed = urlsplit(str(value or "").strip())
        if (
            parsed.scheme.lower() != "https"
            or (parsed.hostname or "").lower() not in {"chatgpt.com", "www.chatgpt.com"}
            or parsed.port not in {None, 443}
            or parsed.username
            or parsed.password
        ):
            return ()
    except ValueError:
        return ()
    return tuple(parsed.path.strip("/").split("/"))


def _chatgpt_project_key(value: Any) -> str:
    """Normalize a project ID or URL, including renamed project URL slugs."""
    candidate = str(value or "").strip()
    parts = _chatgpt_url_parts(candidate)
    if parts:
        if len(parts) not in {2, 3} or parts[0] != "g":
            return ""
        if len(parts) == 3 and parts[2] != "project":
            return ""
        candidate = parts[1]
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,159}", candidate):
        return ""
    match = re.match(r"^(g-p-[0-9a-f]{32})(?:-|$)", candidate, re.IGNORECASE)
    return match.group(1).lower() if match else candidate


def _chatgpt_session_identity(candidate: dict[str, Any]) -> tuple[str, str]:
    """Read explicit project membership from a cached session URL or ID."""
    parts = _chatgpt_url_parts(candidate.get("url") or candidate.get("conversation_url"))
    if len(parts) == 4 and parts[0] == "g" and parts[2] == "c":
        return parts[3], _chatgpt_project_key(parts[1])
    if len(parts) == 2 and parts[0] == "c":
        return parts[1], ""
    return str(candidate.get("id") or "").strip(), ""


def _cached_chatgpt_project_filter(
    local_store_root: Path | str,
    messages: tuple[ChatHistoryMessage, ...],
) -> tuple[tuple[ChatHistoryProjectOption, ...], dict[str, str]]:
    """Read cached project names and explicit session membership without discovery.

    Catalogs can be partial, so absence never proves that a session has no project.
    Only the provider's root recent-session catalog confirms an ordinary chat.
    The newest explicit membership wins when a session has moved between projects.
    """
    latest_projects: tuple[float, list[Any]] | None = None
    project_sessions: dict[str, tuple[float, list[Any]]] = {}
    project_observations: dict[str, float] = {}
    membership: dict[str, tuple[float, str]] = {}

    def record_membership(conversation_id: str, project_key: str, observed: float) -> None:
        previous = membership.get(conversation_id)
        if conversation_id and (
            previous is None
            or observed > previous[0]
            or (observed == previous[0] and project_key != CHATGPT_NO_PROJECT_FILTER)
        ):
            membership[conversation_id] = observed, project_key

    for message in messages:
        conversation_id, project_key = _chatgpt_session_identity(
            {"url": message.conversation_url}
        )
        if project_key:
            observed = max(
                _timestamp_value(message.first_seen_at),
                _timestamp_value(message.last_seen_at),
            )
            record_membership(conversation_id, project_key, observed)
    for row in read_parquet_rows(agent_source_cache_path(local_store_root)) or []:
        if str(row.get("platform") or "").lower() != "chatgpt":
            continue
        try:
            payload = json.loads(str(row.get("payload_json") or "{}"))
        except (TypeError, ValueError):
            continue
        if not isinstance(payload, dict):
            continue
        observed = _timestamp_value(str(row.get("cached_at") or ""))
        catalog = payload.get("agent_sources", payload)
        if isinstance(catalog, dict) and isinstance(catalog.get("projects"), list):
            if latest_projects is None or observed >= latest_projects[0]:
                latest_projects = observed, catalog["projects"]
        if row.get("source_kind") == "project-sessions":
            project_key = _chatgpt_project_key(row.get("project_url") or payload.get("project_url"))
            sessions = payload.get("sessions")
            if project_key and isinstance(sessions, list):
                for candidate in sessions:
                    if isinstance(candidate, dict):
                        conversation_id, _ = _chatgpt_session_identity(candidate)
                        if conversation_id:
                            project_observations[conversation_id] = max(
                                observed, project_observations.get(conversation_id, 0.0),
                            )
                if project_key not in project_sessions or observed >= project_sessions[project_key][0]:
                    project_sessions[project_key] = observed, sessions
        if row.get("source_kind") == "session-history":
            candidates = [payload]
        elif row.get("source_kind") != "project-sessions" and isinstance(catalog, dict):
            candidates = catalog.get("sessions", catalog.get("recent_sessions", []))
        else:
            candidates = []
        if isinstance(candidates, list):
            for candidate in candidates:
                if not isinstance(candidate, dict):
                    continue
                conversation_id, project_key = _chatgpt_session_identity(candidate)
                if project_key:
                    record_membership(conversation_id, project_key, observed)
        root_sessions = catalog.get("recent_sessions") if isinstance(catalog, dict) else None
        if row.get("source_kind") in {"sources", "browser-session"} and isinstance(root_sessions, list):
            for candidate in root_sessions:
                if not isinstance(candidate, dict) or any(
                    candidate.get(key) not in (None, "", False)
                    for key in ("project_id", "project_url", "gizmo_id", "gizmo_type")
                ):
                    continue
                parts = _chatgpt_url_parts(candidate.get("url") or candidate.get("conversation_url"))
                if len(parts) == 2 and parts[0] == "c" and parts[1]:
                    record_membership(parts[1], CHATGPT_NO_PROJECT_FILTER, observed)
    for project_key, (observed, sessions) in sorted(project_sessions.items()):
        for session in sessions:
            if not isinstance(session, dict):
                continue
            conversation_id, _ = _chatgpt_session_identity(session)
            record_membership(conversation_id, project_key, observed)
    names: dict[str, str] = {}
    for project in latest_projects[1] if latest_projects else []:
        if not isinstance(project, dict):
            continue
        key = _chatgpt_project_key(project.get("url")) or _chatgpt_project_key(project.get("id"))
        if key:
            name = str(project.get("title") or project.get("name") or "").replace("\x00", "").strip()
            if key not in names or names[key] == "Untitled project":
                names[key] = name or "Untitled project"
    options = tuple(
        ChatHistoryProjectOption(key, name)
        for key, name in sorted(names.items(), key=lambda item: (item[1].casefold(), item[0]))
    )
    return options, {
        conversation_id: value[1]
        for conversation_id, value in membership.items()
        if value[1] != CHATGPT_NO_PROJECT_FILTER
        or value[0] > project_observations.get(conversation_id, -1.0)
    }


def _indexed_session_message(session: ChatHistorySession) -> ChatHistoryMessage:
    """Represent summary metadata without loading its conversation body."""
    return ChatHistoryMessage(
        stable_id=session.stable_id,
        source=session.source,
        conversation_id=session.conversation_id,
        conversation_url=session.conversation_url,
        conversation_title=session.conversation_title,
        message_key="",
        message_index=0,
        role=session.latest_role,
        author_label=session.latest_author_label,
        content_text="",
        content_html="",
        source_links=session.source_links,
        model_label=session.model_label,
        first_seen_at=session.first_seen_at,
        last_seen_at=session.last_seen_at,
    )


def _query_indexed_history(
    local_store_root: Path | str,
    *,
    source: str,
    sort: str,
    page: object,
    page_size: int,
    session_view: bool,
    session: str,
    project: str,
    project_count: int,
) -> ChatHistoryPage | None:
    """Page summaries and decode only displayed SQLite conversations.

    Search and Zhihu's author hierarchy keep their established full projection.
    Returning None selects that implementation for an older or missing index.
    """
    from .llm_sqlite import read_sqlite_conversations, read_sqlite_summaries

    all_sessions: list[ChatHistorySession] = []
    project_messages: list[ChatHistoryMessage] = []
    paths = dict(_chat_history_source_paths(local_store_root, source))

    def file_identity(path: Path) -> tuple[int, int, int, int] | None:
        with sqlite_read_errors(path):
            try:
                status = path.stat()
            except FileNotFoundError:
                return None
        return status.st_ino, status.st_size, status.st_mtime_ns, status.st_ctime_ns

    initial_identities = {path: file_identity(path) for path in paths.values()}

    def unchanged_snapshot() -> bool:
        return all(
            file_identity(path) == identity
            for path, identity in initial_identities.items()
        )

    for path in paths.values():
        if path.suffix != ".sqlite3":
            return None
        source_path = resource_read_path(path)
        if source_path != path:
            if source_path.is_file():
                return None
            continue
        with sqlite_read_errors(path):
            stored_summaries = read_sqlite_summaries(path)
            if stored_summaries is None:
                return None
            for summary in stored_summaries:
                data = summary["session"]
                indexed_session = ChatHistorySession(
                    **{**data, "source_links": tuple(data["source_links"]), "media_refs": ()},
                )
                all_sessions.append(indexed_session)
                representative = _indexed_session_message(indexed_session)
                for observation in summary.get("project_observations", ()):
                    project_messages.append(replace(
                        representative,
                        conversation_url=observation["url"],
                        first_seen_at=observation["first_seen_at"],
                        last_seen_at=observation["last_seen_at"],
                    ))
    refreshed = _refresh_session_metadata(
        local_store_root, tuple(_indexed_session_message(item) for item in all_sessions),
    )
    all_sessions = [
        replace(
            item, conversation_title=metadata.conversation_title,
            conversation_url=metadata.conversation_url,
        )
        for item, metadata in zip(all_sessions, refreshed, strict=True)
    ]
    project_options: tuple[ChatHistoryProjectOption, ...] = ()
    selected_project = ""
    if source == "chatgpt":
        project_options, membership = _cached_chatgpt_project_filter(
            local_store_root,
            _refresh_session_metadata(local_store_root, tuple(project_messages)),
        )
        requested_project = str(project or "").replace("\x00", "").strip()[:240]
        selected_project = _chatgpt_project_key(requested_project) or requested_project
        if selected_project:
            known_project = selected_project == CHATGPT_NO_PROJECT_FILTER or any(
                item.key == selected_project for item in project_options
            )
            if not known_project:
                project_options += (
                    ChatHistoryProjectOption(selected_project, "Unavailable project"),
                )
            all_sessions = [
                item for item in all_sessions
                if known_project and membership.get(item.conversation_id) == selected_project
            ]
    ordered_sessions = _sort_chat_history_sessions(all_sessions, sort)
    requested_session = str(session or "").strip()[:160]
    selected_index = next(
        (
            index for index, item in enumerate(ordered_sessions)
            if requested_session and (
                item.stable_id == requested_session
                or f"{item.source}:{item.conversation_id}" == requested_session
            )
        ),
        -1,
    )
    if selected_index < 0 and not session_view:
        return None
    if selected_index >= 0 and ordered_sessions[selected_index].source == "zhihu":
        return None

    safe_page_size = max(1, int(page_size))
    try:
        requested_page = max(1, int(page))
    except (TypeError, ValueError):
        requested_page = 1

    def load_conversations(sessions: tuple[ChatHistorySession, ...]) -> tuple[ChatHistoryMessage, ...]:
        conversations: dict[str, list[str]] = {}
        for item in sessions:
            conversations.setdefault(item.source, []).append(item.conversation_id)
        messages = []
        for row_source, identities in conversations.items():
            with sqlite_read_errors(paths[row_source]):
                rows = read_sqlite_conversations(paths[row_source], identities)
            messages.extend(
                message for row in rows
                if (message := _message_from_row(row, row_source)) is not None
            )
        return _refresh_session_metadata(local_store_root, tuple(messages))

    def hydrate_sessions(
        sessions: tuple[ChatHistorySession, ...],
        messages: tuple[ChatHistoryMessage, ...],
    ) -> tuple[ChatHistorySession, ...] | None:
        hydrated = {
            (item.source, item.conversation_id): item
            for item in _build_chat_history_sessions(messages)
        }
        if any((item.source, item.conversation_id) not in hydrated for item in sessions):
            return None
        return tuple(hydrated[item.source, item.conversation_id] for item in sessions)

    if selected_index >= 0:
        selected = ordered_sessions[selected_index]
        neighbors = ordered_sessions[
            max(0, selected_index - 1) : selected_index + 2
        ]
        loaded_messages = load_conversations(neighbors)
        hydrated_neighbors = hydrate_sessions(neighbors, loaded_messages)
        if hydrated_neighbors is None:
            return None
        hydrated = {item.stable_id: item for item in hydrated_neighbors}
        selected = hydrated[selected.stable_id]
        messages = _ordered_session_messages(
            item for item in loaded_messages if _message_belongs_to_session(item, selected)
        )
        total_pages = max(1, (len(messages) + safe_page_size - 1) // safe_page_size)
        current_page = min(total_pages, requested_page)
        start = (current_page - 1) * safe_page_size
        if not unchanged_snapshot():
            return None
        return ChatHistoryPage(
            items=messages[start : start + safe_page_size],
            total_count=len(messages),
            conversation_count=1,
            current_page=current_page,
            total_pages=total_pages,
            page_size=safe_page_size,
            session_view=True,
            sessions=(selected,),
            session_id=selected.stable_id,
            current_session=selected,
            previous_session=(
                hydrated[ordered_sessions[selected_index - 1].stable_id]
                if selected_index > 0 else None
            ),
            next_session=(
                hydrated[ordered_sessions[selected_index + 1].stable_id]
                if selected_index + 1 < len(ordered_sessions) else None
            ),
            project_count=project_count,
            project_options=project_options,
            selected_project=selected_project,
        )
    total_pages = max(1, (len(ordered_sessions) + safe_page_size - 1) // safe_page_size)
    current_page = min(total_pages, requested_page)
    start = (current_page - 1) * safe_page_size
    page_sessions = ordered_sessions[start : start + safe_page_size]
    loaded_messages = load_conversations(page_sessions)
    hydrated_page = hydrate_sessions(page_sessions, loaded_messages)
    if hydrated_page is None:
        return None
    page_sessions = hydrated_page
    selected_answerers = {
        (item.latest_author_label, item.conversation_url)
        for item in page_sessions if item.source == "zhihu"
    }
    messages = tuple(sorted(
        (
            item for item in loaded_messages
            if item.source != "zhihu" or (
                item.author_label, _zhihu_profile_url((item,)),
            ) in selected_answerers
        ),
        key=lambda item: (
            item.source, item.conversation_id, item.message_index,
            _timestamp_value(item.last_seen_at), item.stable_id,
        ),
    ))
    if not unchanged_snapshot():
        return None
    return ChatHistoryPage(
        items=messages,
        total_count=sum(item.message_count for item in ordered_sessions),
        conversation_count=len(ordered_sessions),
        current_page=current_page,
        total_pages=total_pages,
        page_size=safe_page_size,
        session_view=True,
        sessions=page_sessions,
        project_count=project_count,
        project_options=project_options,
        selected_project=selected_project,
    )


def query_chat_history(
    local_store_root: Path | str,
    *,
    source: str = "all",
    query: str = "",
    sort: str = "newest",
    page: object = 1,
    page_size: int = CHAT_HISTORY_PAGE_SIZE,
    session_view: bool = False,
    session: str = "",
    answerer: str = "",
    project: str = "",
    account: str = "",
    chat_kind: str = "all",
    strict_wechat_timeline: bool = False,
    primary_wechat_archive: bool = False,
    wechat_live_read_pin=None,
    recalled_only: bool = False,
) -> ChatHistoryPage:
    """Read cached text sessions, global search results, or one session's complete history."""
    normalized_source = normalize_chat_history_source(source)
    if normalized_source == "wechat":
        from .wechat_history_browser import query_wechat_history

        return query_wechat_history(
            local_store_root, account=account, chat_kind=chat_kind, query=query,
            sort=sort, page=page, page_size=page_size, session=session,
            strict_timeline=strict_wechat_timeline,
            primary_archive_only=primary_wechat_archive,
            live_read_pin=wechat_live_read_pin,
            recalled_only=recalled_only,
        )
    normalized_query = str(query or "").strip()[:120].casefold()
    query_terms = tuple(normalized_query.split())
    project_count = 0 if normalized_source == "zhihu" else count_cached_projects(
        local_store_root, normalized_source,
    )
    if (
        normalized_source != "zhihu"
        and not query_terms
        and (session_view or str(session or "").strip())
    ):
        indexed = _query_indexed_history(
            local_store_root,
            source=normalized_source,
            sort=sort,
            page=page,
            page_size=page_size,
            session_view=session_view,
            session=session,
            project=project,
            project_count=project_count,
        )
        if indexed is not None:
            return indexed
    all_messages = load_chat_history_messages(local_store_root, normalized_source)
    project_options: tuple[ChatHistoryProjectOption, ...] = ()
    selected_project = ""
    if normalized_source == "chatgpt":
        project_options, project_membership = _cached_chatgpt_project_filter(
            local_store_root, all_messages,
        )
        requested_project = str(project or "").replace("\x00", "").strip()[:240]
        selected_project = _chatgpt_project_key(requested_project) or requested_project
        if selected_project:
            known_project = selected_project == CHATGPT_NO_PROJECT_FILTER or any(
                item.key == selected_project for item in project_options
            )
            if not known_project:
                project_options += (ChatHistoryProjectOption(selected_project, "Unavailable project"),)
            all_messages = tuple(
                item for item in all_messages
                if known_project and project_membership.get(item.conversation_id) == selected_project
            )
    answerer_options = (
        tuple(
            sorted(
                {item.author_label for item in all_messages if item.author_label},
                key=str.casefold,
            )
        )
        if normalized_source == "zhihu"
        else ()
    )
    requested_answerer = str(answerer or "").replace("\x00", "").strip()[:160]
    selected_answerer = (
        requested_answerer if requested_answerer in answerer_options else ""
    )
    requested_session = str(session or "").strip()[:160]
    all_sessions = _sort_chat_history_sessions(
        _build_resource_groups(all_messages, normalized_source), sort,
    )
    selected_session = None
    if requested_session:
        selected_session = next(
            (
                item
                for item in all_sessions
                if item.stable_id == requested_session
                or f"{item.source}:{item.conversation_id}" == requested_session
            ),
            None,
        )
    if selected_session is None and requested_session and normalized_source == "zhihu":
        legacy_answer = next(
            (
                item
                for item in _build_chat_history_sessions(all_messages)
                if item.stable_id == requested_session
                or f"{item.source}:{item.conversation_id}" == requested_session
            ),
            None,
        )
        if legacy_answer is not None:
            selected_session = next(
                (
                    group
                    for group in all_sessions
                    if any(
                        message.conversation_id == legacy_answer.conversation_id
                        and _message_belongs_to_session(message, group)
                        for message in all_messages
                    )
                ),
                None,
            )
    if selected_session is not None:
        selected_index = next(
            (index for index, item in enumerate(all_sessions) if item.stable_id == selected_session.stable_id),
            -1,
        )
        session_messages = tuple(
            message
            for message in all_messages
            if _message_belongs_to_session(message, selected_session)
        )
        if selected_session.source == "zhihu":
            session_messages = _sort_messages(session_messages, sort)
        else:
            session_messages = _ordered_session_messages(session_messages)
        if query_terms:
            session_messages = tuple(
                message for message in session_messages if _message_matches_query(message, query_terms)
            )
        safe_page_size = max(1, int(page_size))
        try:
            requested_page = max(1, int(page))
        except (TypeError, ValueError):
            requested_page = 1
        total_pages = max(1, (len(session_messages) + safe_page_size - 1) // safe_page_size)
        current_page = min(total_pages, requested_page)
        start = (current_page - 1) * safe_page_size
        return ChatHistoryPage(
            items=session_messages[start : start + safe_page_size],
            total_count=len(session_messages),
            conversation_count=1,
            project_count=project_count,
            project_options=project_options,
            selected_project=selected_project,
            current_page=current_page,
            total_pages=total_pages,
            page_size=safe_page_size,
            session_view=True,
            sessions=(selected_session,),
            session_id=selected_session.stable_id,
            current_session=selected_session,
            previous_session=all_sessions[selected_index - 1] if selected_index > 0 else None,
            next_session=all_sessions[selected_index + 1] if 0 <= selected_index < len(all_sessions) - 1 else None,
            answerer_options=answerer_options,
            selected_answerer=(
                selected_session.latest_author_label
                if selected_session.source == "zhihu"
                else selected_answerer
            ),
        )

    messages = (
        tuple(item for item in all_messages if item.author_label == selected_answerer)
        if selected_answerer
        else all_messages
    )
    if query_terms:
        messages = tuple(item for item in messages if _message_matches_query(item, query_terms))

    safe_page_size = max(1, int(page_size))
    try:
        requested_page = max(1, int(page))
    except (TypeError, ValueError):
        requested_page = 1
    total_count = len(messages)
    sessions = _sort_chat_history_sessions(
        _build_resource_groups(messages, normalized_source), sort,
    )
    if session_view:
        safe_page_size = max(1, int(page_size))
        total_pages = max(1, (len(sessions) + safe_page_size - 1) // safe_page_size)
        current_page = min(total_pages, requested_page)
        start = (current_page - 1) * safe_page_size
        page_sessions = sessions[start : start + safe_page_size]
        selected_conversations = {
            (group.source, group.conversation_id) for group in page_sessions
        }
        selected_answerers = {
            (group.latest_author_label, group.conversation_url)
            for group in page_sessions
            if group.source == "zhihu"
        }
        page_items = tuple(
            sorted(
                (
                    message
                    for message in messages
                    if (
                        (
                            message.author_label,
                            _zhihu_profile_url((message,)),
                        ) in selected_answerers
                        if message.source == "zhihu"
                        else (message.source, message.conversation_id) in selected_conversations
                    )
                ),
                key=lambda item: (
                    item.source,
                    item.conversation_id,
                    item.message_index,
                    _timestamp_value(item.last_seen_at),
                    item.stable_id,
                ),
            )
        )
    else:
        ordered = _sort_messages(messages, sort)
        total_pages = max(1, (total_count + safe_page_size - 1) // safe_page_size)
        current_page = min(total_pages, requested_page)
        start = (current_page - 1) * safe_page_size
        page_items = ordered[start : start + safe_page_size]
        page_sessions = sessions
    return ChatHistoryPage(
        items=tuple(page_items),
        total_count=total_count,
        conversation_count=(
            len(sessions)
            if normalized_source == "zhihu"
            else len({(item.source, item.conversation_id) for item in messages})
        ),
        project_count=project_count,
        project_options=project_options,
        selected_project=selected_project,
        current_page=current_page,
        total_pages=total_pages,
        page_size=safe_page_size,
        session_view=bool(session_view),
        sessions=tuple(page_sessions),
        answerer_options=answerer_options,
        selected_answerer=selected_answerer,
    )


def build_chat_history_markdown(
    page: ChatHistoryPage, *, message_count: int | None = None, date_style: str | None = None
) -> str:
    """Render a cached session page as a portable Markdown document."""
    if not page.session_detail or page.current_session is None:
        return ""

    session = page.current_session
    title = " ".join(session.conversation_title.split()) or "Untitled session"
    exported_count = session.message_count if message_count is None else message_count
    source_label = {
        **OPENCLAW_SOURCE_LABELS,
        "chatgpt": "ChatGPT Chat",
        "copilot": "Microsoft Copilot",
        "codex": "Codex",
        "claude": "Claude Chat",
        "claude_code": "Claude Code",
        "grok": "Grok Chat",
        "grok_build": "Grok Build",
    }.get(
        session.source, session.source.title(),
    )
    lines = [f"# {title}", "", f"- Source: {'WeChat' if session.source == 'wechat' else source_label}"]
    if session.messaging:
        origin = session.messaging
        lines.extend((
            f"- Source account: {origin['account_label']}",
            f"- Source account ID: {origin['account_id'] or 'Unconfirmed'}",
            f"- Account identity: {origin['identity_status']}",
            f"- Conversation type: {origin['kind']}",
            f"- Conversation ID: {origin['peer_id'] or 'Unavailable in source'}",
            f"- Archive: {origin['source_label']} / {origin['source_file']}",
        ))
    if session.messaging and session.messaging.get("viewer_account_label"):
        lines.append(
            f"- Viewer account label: {json.dumps(session.messaging['viewer_account_label'], ensure_ascii=False)}"
        )
    lines.append(
        f"- {'Answers' if session.source == 'zhihu' else 'Messages'}: {exported_count:,}"
    )
    if session.conversation_url:
        lines.append(f"- Original: {session.conversation_url}")
    lines.extend(("", "## Answers" if session.source == "zhihu" else "## Messages", ""))

    for index, message in enumerate(page.items, start=1):
        role = (
            " ".join(message.conversation_title.split()) or "Untitled question"
            if session.source == "zhihu"
            else " ".join(message.author_label.split()) or message.role.title() or "Message"
        )
        if message.messaging and message.messaging.get("viewer_display_name"):
            role = message.messaging["viewer_display_name"]
        if message.messaging:
            timestamp = message.messaging["timestamp_label"]
            if timestamp:
                timestamp = format_datetime(
                    message.last_seen_at,
                    style=date_style or DEFAULT_FULL_STYLE,
                    seconds="precision: minute" not in message.messaging["time_basis"],
                    fallback=timestamp,
                )
        else:
            timestamp = format_chat_message_timestamp_label(
                message.last_seen_at, style=date_style or DEFAULT_COMPACT_STYLE
            )
        content = message.content_text.strip()
        if session.source == "zhihu" and message.content_html:
            normalized_markdown = normalize_zhihu_rich_text(
                message.content_html
            ).content_markdown
            if normalized_markdown:
                content = normalized_markdown
        content = content or "(empty message)"
        lines.extend((f"### {index}. {role} · {timestamp}", "", content, ""))
        if message.messaging:
            context = message.messaging
            identifier_label = (
                "Original export identifier"
                if context.get("sender_identifier_namespace") == "unverified_export_field"
                else "Sender ID"
            )
            lines.extend((
                f"- Direction: {context['direction']}",
                f"- {identifier_label}: {context['sender_id'] or 'Unavailable in source'}",
                f"- Time basis: {context['time_basis']}",
                f"- Source record: {json.dumps(context['provenance'], ensure_ascii=False)}",
            ))
            contact = context.get("contact")
            if isinstance(contact, dict) and contact.get("id"):
                lines.extend((
                    f"- Contact ID: {contact['id']}",
                    f"- Contact identity: {contact.get('identity_status', 'unresolved')}",
                    f"- Source display name: {json.dumps(message.author_label, ensure_ascii=False)}",
                ))
            if "source_snapshot_id" in context:
                lines.extend((
                    f"- Archive: {context['source_label']} / {context['source_file']}",
                    f"- Source snapshot: {context['source_snapshot_id']}",
                ))
                if context.get("backup_id"):
                    lines.append(f"- Backup ID: {context['backup_id']}")
            if context['quality_flags']:
                lines.append(f"- Source limitations: {', '.join(context['quality_flags'])}")
            lines.append("")
            if message.source == "wechat":
                from .wechat_session_export import forwarded_export_items

                forwarded = forwarded_export_items(context.get("forwarded_record"))
                if forwarded:
                    lines.extend(("#### Forwarded statements", ""))
                    for child in forwarded:
                        speaker = (
                            child["viewer_display_name"]
                            or child["sender_label"]
                            or "Unknown original sender"
                        )
                        clock = child["timestamp_label"] or "Unknown time"
                        if child["timestamp_label"]:
                            clock = format_datetime(
                                child["timestamp_value"],
                                style=date_style or DEFAULT_FULL_STYLE,
                                seconds="precision: minute" not in child["time_basis"],
                                fallback=clock,
                            )
                        position = ".".join(map(str, child["component_path"]))
                        lines.extend((
                            f"##### {position}. {speaker} · {clock}",
                            "",
                            child["text"],
                            "",
                            f"- Sender ID: {child['sender_id'] or 'Unavailable in source'}",
                            f"- Time basis: {child['time_basis']}",
                            f"- Original source clock: {json.dumps(child['source_clock'], ensure_ascii=False)}",
                            f"- Source record: {json.dumps(child['provenance'], ensure_ascii=False)}",
                            "",
                        ))
        for link_index, source_link in enumerate(message.source_links, start=1):
            lines.append(f"Source link {link_index}: {source_link}")
        if message.source_links:
            lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def attach_media_references(
    page: ChatHistoryPage,
    media_items: Iterable[LocalMediaItem],
    media_href_factory: Callable[[str], str],
    media_url_factory: Callable[[LocalMediaItem], str],
) -> ChatHistoryPage:
    """Attach browser pointers and local preview URLs without copying files."""
    media_by_link: dict[str, list[LocalMediaItem]] = {}
    for item in media_items:
        for link in (item.source_url, item.resource_key):
            normalized_link = _safe_external_url(link)
            if normalized_link:
                media_by_link.setdefault(normalized_link, []).append(item)

    def references_for_links(candidate_links: Iterable[str]) -> tuple[ChatHistoryMediaReference, ...]:
        related: dict[str, LocalMediaItem] = {}
        for link in candidate_links:
            for item in media_by_link.get(link, []):
                related[item.stable_id] = item
        return tuple(
            ChatHistoryMediaReference(
                stable_id=item.stable_id,
                label=item.filename,
                href=media_href_factory(item.stable_id),
                media_url=media_url_factory(item),
                media_kind=item.media_kind,
                alt_text=item.alt_text or item.title or item.filename or "Cached media",
            )
            for item in related.values()
        )

    enriched_items: list[ChatHistoryMessage] = []
    for message in page.items:
        refs = references_for_links((message.conversation_url, *message.source_links))
        enriched_items.append(replace(message, media_refs=refs))
    enriched_sessions = tuple(
        replace(
            session,
            media_refs=references_for_links((session.conversation_url, *session.source_links)),
        )
        for session in page.sessions
    )
    return replace(page, items=tuple(enriched_items), sessions=enriched_sessions)
