"""Typed resource persistence with native media and compressed history SQLite stores."""

# Code version: v2.2.1-codex.0

from __future__ import annotations

import os
import sqlite3
import stat
import struct
import tempfile
from collections.abc import Iterable, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq

from .owner_only_files import ensure_owner_only


CHATGPT_CATALOG_FILENAME = ".chatgpt_catalog.sqlite3"
LEGACY_CHATGPT_CATALOG_FILENAME = ".chatgpt_catalog.json"
GROK_CATALOG_FILENAME = ".grok_catalog.sqlite3"
LEGACY_GROK_CATALOG_FILENAME = ".grok_catalog.json"
GROK_DOWNLOAD_MANIFEST_FILENAME = ".grok_download_manifest.sqlite3"
LEGACY_GROK_DOWNLOAD_MANIFEST_FILENAME = ".grok_download_manifest.json"
GROK_WORK_QUEUE_FILENAME = ".grok_work_queue.sqlite3"
LEGACY_GROK_WORK_QUEUE_FILENAME = ".grok_work_queue.json"
DELETED_MEDIA_FILENAME = ".browser_deleted.parquet"
LEGACY_DELETED_MEDIA_FILENAME = ".browser_deleted.json"
MEDIA_SOURCE_DELETION_REPORTS_FILENAME = ".browser_source_deletions.sqlite3"
X_CACHE_CATALOG_FILENAME = ".cache_catalog.sqlite3"
X_HISTORY_FILENAME = "history.sqlite3"
GEMINI_HISTORY_FILENAME = "history.sqlite3"
CHATGPT_HISTORY_FILENAME = "history.sqlite3"
GROK_HISTORY_FILENAME = "history.sqlite3"
CLAUDE_HISTORY_FILENAME = "history.sqlite3"
COPILOT_HISTORY_FILENAME = "history.sqlite3"
ZHIHU_HISTORY_FILENAME = "history.sqlite3"
PROMPT_FILENAME = "prompts.parquet"
PROMPT_REMARKS_FILENAME = "remarks.parquet"

CHATGPT_CATALOG_SCHEMA_VERSION = 2
GROK_CATALOG_SCHEMA_VERSION = 2
GROK_DOWNLOAD_MANIFEST_SCHEMA_VERSION = 2
GROK_WORK_QUEUE_SCHEMA_VERSION = 2
DELETED_MEDIA_SCHEMA_VERSION = 2
X_CACHE_CATALOG_SCHEMA_VERSION = 3
X_HISTORY_SCHEMA_VERSION = 1
GEMINI_HISTORY_SCHEMA_VERSION = 1
CHATGPT_HISTORY_SCHEMA_VERSION = 3
GROK_HISTORY_SCHEMA_VERSION = 1
CLAUDE_HISTORY_SCHEMA_VERSION = 1
COPILOT_HISTORY_SCHEMA_VERSION = 1
ZHIHU_HISTORY_SCHEMA_VERSION = 1
PROMPT_SCHEMA_VERSION = 2
PROMPT_REMARKS_SCHEMA_VERSION = 1


CHATGPT_CATALOG_SCHEMA = pa.schema(
    [
        pa.field("schema_version", pa.int16(), nullable=False),
        pa.field("file_id", pa.string(), nullable=False),
        pa.field("relative_path", pa.string(), nullable=False),
        pa.field("content_sha256", pa.string(), nullable=False),
        pa.field("content_bytes", pa.int64(), nullable=False),
        pa.field("source_url", pa.string(), nullable=False),
        pa.field("conversation_url", pa.string(), nullable=False),
        pa.field("alt_text", pa.string(), nullable=False),
        pa.field("width", pa.int32(), nullable=False),
        pa.field("height", pa.int32(), nullable=False),
        pa.field("first_seen_at", pa.string(), nullable=False),
        pa.field("last_seen_at", pa.string(), nullable=False),
        pa.field("prompt_markdown", pa.string(), nullable=False),
        pa.field("conversation_title", pa.string(), nullable=False),
        pa.field("created_at", pa.string(), nullable=False),
        pa.field("visual_signature", pa.string(), nullable=False),
    ]
)

GROK_CATALOG_SCHEMA = pa.schema(
    [
        pa.field("schema_version", pa.int16(), nullable=False),
        pa.field("identity", pa.string(), nullable=False),
        pa.field("relative_path", pa.string(), nullable=False),
        pa.field("media_kind", pa.string(), nullable=False),
        pa.field("content_sha256", pa.string(), nullable=False),
        pa.field("content_bytes", pa.int64(), nullable=False),
        pa.field("source_url", pa.string(), nullable=False),
        pa.field("first_seen_at", pa.string(), nullable=False),
        pa.field("last_seen_at", pa.string(), nullable=False),
    ]
)

GROK_DOWNLOAD_MANIFEST_SCHEMA = pa.schema(
    [
        pa.field("schema_version", pa.int16(), nullable=False),
        pa.field("identity", pa.string(), nullable=False),
        pa.field("asset_id", pa.string(), nullable=False),
        pa.field("asset_name", pa.string(), nullable=False),
        pa.field("media_kind", pa.string(), nullable=False),
        pa.field("source_url", pa.string(), nullable=False),
        pa.field("status", pa.string(), nullable=False),
        pa.field("relative_path", pa.string(), nullable=False),
        pa.field("temp_relative_path", pa.string(), nullable=False),
        pa.field("content_sha256", pa.string(), nullable=False),
        pa.field("content_bytes", pa.int64(), nullable=False),
        pa.field("expected_bytes", pa.int64(), nullable=False),
        pa.field("created_at", pa.string(), nullable=False),
        pa.field("attempts", pa.int32(), nullable=False),
        pa.field("last_error", pa.string(), nullable=False),
        pa.field("updated_at", pa.string(), nullable=False),
    ]
)

GROK_WORK_QUEUE_SCHEMA = pa.schema(
    [
        pa.field("schema_version", pa.int16(), nullable=False),
        pa.field("asset_id", pa.string(), nullable=False),
        pa.field("identity", pa.string(), nullable=False),
        pa.field("asset_name", pa.string(), nullable=False),
        pa.field("media_kind", pa.string(), nullable=False),
        pa.field("source_url", pa.string(), nullable=False),
        pa.field("preview_url", pa.string(), nullable=False),
        pa.field("expected_bytes", pa.int64(), nullable=False),
        pa.field("created_at", pa.string(), nullable=False),
        pa.field("discovered_at", pa.string(), nullable=False),
        pa.field("updated_at", pa.string(), nullable=False),
        pa.field("status", pa.string(), nullable=False),
        pa.field("resolution_attempts", pa.int32(), nullable=False),
        pa.field("download_attempts", pa.int32(), nullable=False),
        pa.field("last_error", pa.string(), nullable=False),
    ]
)

DELETED_MEDIA_SCHEMA = pa.schema(
    [
        pa.field("schema_version", pa.int16(), nullable=False),
        pa.field("stable_id", pa.string(), nullable=False),
        pa.field("source", pa.string(), nullable=False),
        pa.field("resource_key", pa.string(), nullable=False),
        pa.field("original_relative_path", pa.string(), nullable=False),
        pa.field("preview_relative_path", pa.string(), nullable=False),
        pa.field("deleted_at", pa.string(), nullable=False),
        pa.field("media_kind", pa.string(), nullable=False),
        pa.field("filename", pa.string(), nullable=False),
        pa.field("title", pa.string(), nullable=False),
        pa.field("description", pa.string(), nullable=False),
        pa.field("creator", pa.string(), nullable=False),
        pa.field("source_url", pa.string(), nullable=False),
        pa.field("captured_at", pa.string(), nullable=False),
        pa.field("captured_at_label", pa.string(), nullable=False),
        pa.field("content_bytes", pa.int64(), nullable=False),
        pa.field("project_name", pa.string(), nullable=False),
        pa.field("alt_text", pa.string(), nullable=False),
        pa.field("prompt_markdown", pa.string(), nullable=False),
        pa.field("width", pa.int32(), nullable=False),
        pa.field("height", pa.int32(), nullable=False),
        pa.field("chatgpt_session_key", pa.string(), nullable=False),
        pa.field("chatgpt_branch_key", pa.string(), nullable=False),
    ]
)

PROMPT_SCHEMA = pa.schema(
    [
        pa.field("schema_version", pa.int16(), nullable=False),
        pa.field("source", pa.string(), nullable=False),
        pa.field("conversation_id", pa.string(), nullable=False),
        pa.field("message_key", pa.string(), nullable=False),
        pa.field("content_text", pa.string(), nullable=False),
        pa.field("conversation_title", pa.string(), nullable=False),
        pa.field("conversation_url", pa.string(), nullable=False),
        pa.field("author_label", pa.string(), nullable=False),
        pa.field("captured_at", pa.string(), nullable=False),
        pa.field("added_at", pa.string(), nullable=False),
    ]
)

PROMPT_LEGACY_SCHEMA = pa.schema(
    [
        pa.field("schema_version", pa.int16(), nullable=False),
        pa.field("source", pa.string(), nullable=False),
        pa.field("conversation_id", pa.string(), nullable=False),
        pa.field("message_key", pa.string(), nullable=False),
        pa.field("added_at", pa.string(), nullable=False),
    ]
)

PROMPT_REMARKS_SCHEMA = pa.schema(
    [
        pa.field("schema_version", pa.int16(), nullable=False),
        pa.field("prompt_id", pa.string(), nullable=False),
        pa.field("remark", pa.string(), nullable=False),
    ]
)

X_CACHE_CATALOG_SCHEMA = pa.schema(
    [
        pa.field("schema_version", pa.int16(), nullable=False),
        pa.field("relative_tweet_dir", pa.string(), nullable=False),
        pa.field("canonical_urls", pa.list_(pa.string()), nullable=False),
        pa.field("status_ids", pa.list_(pa.string()), nullable=False),
        pa.field("image_count", pa.int32(), nullable=False),
        pa.field("video_count", pa.int32(), nullable=False),
        pa.field("title", pa.string(), nullable=False),
        pa.field("description", pa.string(), nullable=False),
        pa.field("uploader", pa.string(), nullable=False),
        pa.field("uploader_id", pa.string(), nullable=False),
        pa.field("display_id", pa.string(), nullable=False),
        pa.field("webpage_url", pa.string(), nullable=False),
        pa.field("timestamp", pa.float64()),
        pa.field("upload_date", pa.string(), nullable=False),
        pa.field("resource_type", pa.string(), nullable=False),
    ]
)


# Media state uses native keyed rows, independently of compressed LLM histories.
MEDIA_SQLITE_SPECS = {
    MEDIA_SOURCE_DELETION_REPORTS_FILENAME: (
        pa.schema([
            pa.field("source", pa.string(), nullable=False),
            pa.field("resource_key", pa.string(), nullable=False),
            pa.field("reported_at", pa.string(), nullable=False),
        ]),
        ("source", "resource_key"),
        (),
    ),
    CHATGPT_CATALOG_FILENAME: (
        CHATGPT_CATALOG_SCHEMA,
        ("file_id",),
        ("content_sha256", "conversation_url", "relative_path", "visual_signature"),
    ),
    GROK_CATALOG_FILENAME: (
        GROK_CATALOG_SCHEMA,
        ("identity",),
        ("content_sha256", "relative_path", "media_kind"),
    ),
    GROK_DOWNLOAD_MANIFEST_FILENAME: (
        GROK_DOWNLOAD_MANIFEST_SCHEMA,
        ("identity",),
        ("asset_id", "status", "relative_path"),
    ),
    GROK_WORK_QUEUE_FILENAME: (
        GROK_WORK_QUEUE_SCHEMA,
        ("asset_id",),
        ("status", "identity", "media_kind"),
    ),
    X_CACHE_CATALOG_FILENAME: (
        X_CACHE_CATALOG_SCHEMA,
        ("relative_tweet_dir",),
        ("display_id", "webpage_url", "uploader_id"),
    ),
}

_HISTORY_MESSAGE_FIELDS = (
    pa.field("platform", pa.string(), nullable=False),
    pa.field("conversation_id", pa.string(), nullable=False),
    pa.field("conversation_url", pa.string(), nullable=False),
    pa.field("conversation_title", pa.string(), nullable=False),
    pa.field("message_key", pa.string(), nullable=False),
    pa.field("turn_index", pa.int32(), nullable=False),
    pa.field("message_index", pa.int32(), nullable=False),
    pa.field("role", pa.string(), nullable=False),
    pa.field("author_label", pa.string(), nullable=False),
    pa.field("content_text", pa.string(), nullable=False),
    pa.field("content_html", pa.string(), nullable=False),
    pa.field("content_sha256", pa.string(), nullable=False),
    pa.field("source_links", pa.list_(pa.string()), nullable=False),
    pa.field("model_label", pa.string(), nullable=False),
    pa.field("first_seen_at", pa.string(), nullable=False),
    pa.field("last_seen_at", pa.string(), nullable=False),
)


def _history_schema(*provider_fields: pa.Field) -> pa.Schema:
    """Build one provider schema without duplicating the common message fields."""

    return pa.schema(
        (
            pa.field("schema_version", pa.int16(), nullable=False),
            *provider_fields,
            *_HISTORY_MESSAGE_FIELDS,
        )
    )


X_HISTORY_SCHEMA = _history_schema()
GEMINI_HISTORY_SCHEMA = _history_schema()
CHATGPT_HISTORY_SCHEMA = _history_schema(
    pa.field("provider_revision", pa.string(), nullable=True)
)
GROK_HISTORY_SCHEMA = _history_schema()
CLAUDE_HISTORY_SCHEMA = _history_schema()
COPILOT_HISTORY_SCHEMA = _history_schema()
ZHIHU_HISTORY_SCHEMA = _history_schema()


class ResourceReadError(RuntimeError):
    """A canonical resource is present or inaccessible and cannot be trusted."""


@contextmanager
def sqlite_read_errors(path: Path):
    """Report the same storage failure for full and indexed reads."""
    try:
        yield
    except (
        OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError,
        sqlite3.Error, struct.error, pa.ArrowException,
    ) as error:
        raise ResourceReadError(f"SQLite store is unreadable and was not overwritten: {path}") from error


def resource_read_path(path: Path) -> Path:
    """Select legacy Parquet only when the canonical directory entry is absent."""
    path = Path(path)
    if path.suffix != ".sqlite3":
        return path
    with sqlite_read_errors(path):
        try:
            entry = path.lstat()
        except FileNotFoundError:
            return path.with_suffix(".parquet")
        if stat.S_ISLNK(entry.st_mode):
            entry = path.stat()
        if not stat.S_ISREG(entry.st_mode):
            raise ResourceReadError(f"SQLite store is not a regular file: {path}")
    return path


def read_parquet_rows(path: Path) -> list[dict[str, Any]] | None:
    """Read a resource without hiding a failed SQLite read behind legacy data."""
    path = resource_read_path(path)
    if path.suffix == ".sqlite3":
        from .llm_sqlite import read_sqlite_rows
        from .media_sqlite import media_store_for, sqlite_storage_kind

        with sqlite_read_errors(path):
            kind = sqlite_storage_kind(path)
            if kind == "media":
                return media_store_for(path).rows()
            if kind == "llm":
                return read_sqlite_rows(path)
            raise ValueError("Unrecognized existing SQLite resource format.")
    if not path.is_file():
        return None
    try:
        with path.open("rb") as handle:
            with pq.ParquetFile(handle) as reader:
                return [dict(row) for row in reader.read().to_pylist()]
    except (OSError, ValueError, pa.ArrowException):
        return None


def write_parquet_rows_atomic(
    path: Path,
    rows: Iterable[Mapping[str, Any]],
    schema: pa.Schema,
) -> None:
    """Commit SQLite state or atomically replace a legacy Parquet resource."""
    path = Path(path)
    if path.suffix == ".sqlite3":
        from .llm_sqlite import write_sqlite_rows
        from .media_sqlite import media_store_for, sqlite_storage_kind

        if path.exists() or path.is_symlink():
            kind = sqlite_storage_kind(path)
            if kind == "unknown":
                raise ValueError("Unrecognized existing SQLite resource format.")
        else:
            is_llm_catalog = (
                path.name == X_CACHE_CATALOG_FILENAME and path.parent.name == "llm"
            )
            kind = "media" if path.name in MEDIA_SQLITE_SPECS and not is_llm_catalog else "llm"
        if kind == "media":
            media_store_for(path, schema).replace_rows(rows)
        else:
            write_sqlite_rows(path, rows, schema)
        return
    materialized_rows = [dict(row) for row in rows]
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=path.parent,
    )
    os.close(descriptor)
    temporary_path = Path(temporary_name)
    try:
        table = pa.Table.from_pylist(materialized_rows, schema=schema)
        with temporary_path.open("wb") as handle:
            ensure_owner_only(temporary_path)
            pq.write_table(table, handle, compression="zstd")
        with temporary_path.open("rb") as handle:
            with pq.ParquetFile(handle) as reader:
                verified = reader.read()
                if verified.num_rows != len(materialized_rows) or verified.schema.names != schema.names:
                    raise RuntimeError(f"Parquet verification failed for {path}.")
        os.replace(temporary_path, path)
    finally:
        if temporary_path.exists():
            temporary_path.unlink()


def retire_legacy_file(path: Path) -> bool:
    """Remove one superseded legacy state file after its Parquet replacement is durable."""
    try:
        path.unlink()
    except FileNotFoundError:
        return False
    return True


read_resource_rows = read_parquet_rows
write_resource_rows_atomic = write_parquet_rows_atomic
