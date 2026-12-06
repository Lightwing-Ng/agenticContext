"""Select available archive notice sources without starting a full-store verification.

Code version: v1.0.0-codex.0
"""

from __future__ import annotations

from contextlib import closing
from pathlib import Path
import sqlite3

from . import wechat_ipad_supplement as ipad
from . import wechat_macos_recovery as legacy
from . import wechat_macos_recovery_bank as bank
from . import wechat_secondary_completions as secondary
from .wechat_archive import _file_identity


# A cold open may validate a small, indexed checkpoint for this room. Larger
# checkpoint joins (and source-wide verification) belong to the explicit read.
_FAST_ROWS = 128


def _scoped_size(path, tables, session):
    """Bound both result size and source work, even on an unexpected schema."""
    if bank._identity(path, optional=True) is None:
        return 0
    count = 0
    with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro&immutable=1", uri=True)) as probe:
        probe.execute("PRAGMA trusted_schema=OFF")
        for table in tables:
            physical = probe.execute(
                "SELECT type,sql FROM sqlite_schema WHERE name=?", (table,),
            ).fetchone()
            if not physical or physical[0] != "table" or "VIRTUAL" in physical[1].upper():
                raise ValueError("Notice scope needs a physical archive table.")
            query = f"SELECT 1 FROM {table} WHERE conversation_id=? LIMIT ?"
            args = (session, _FAST_ROWS - count + 1)
            plan = probe.execute("EXPLAIN QUERY PLAN " + query, args)
            if not any("SEARCH " in row[3] and "(conversation_id=?)" in row[3] for row in plan):
                raise ValueError("Notice scope needs an indexed conversation.")
            count += sum(1 for _ in probe.execute(query, args))
            if count > _FAST_ROWS:
                break
    return count


def _completion_ready(history, session):
    path = history.with_name(secondary.FILENAME)
    identity = secondary._identity(path, optional=True)
    if identity is None:
        return True
    pins = secondary._pins(history)
    with secondary._LOCK:
        return any(
            secondary._validation_cache_key(path, identity, pins, scope) in secondary._CACHE
            for scope in (session, None)
        )


def notice_tables(repository, connection, session, *, full=False):
    """Open the normal timeline on request, or a verified subset on a cold open."""
    if full:
        return repository._timeline_tables(
            connection, _file_identity(repository.path), conversation_id=session,
            status_conversation_id=session,
        )
    history = Path(repository.path)
    conversations, messages = "main.conversations", "main.messages"
    problems = []
    # Metadata-only media overlays carry no departure or recall notices.
    conversations, messages, status = legacy.attach_mac_recovery(
        connection, history, conversations, messages, conversation_id=session,
    )
    if status not in {"absent", "ready"}:
        problems.append(status)
    conversations, messages, status = bank.attach_mac_recovery_bank(
        connection, history, conversations, messages, conversation_id=session, verified_only=True,
    )
    if status not in {"absent", "ready"}:
        problems.append(status)
    # A completion is relative to the full upstream timeline. When its
    # conversation has entries, defer the full overlay to the explicit read.
    try:
        path = history.with_name(secondary.FILENAME)
        if path.exists() or path.is_symlink():
            scoped = _scoped_size(path, ("entries",), session)
            if scoped or not _completion_ready(history, session):
                problems.append("pending")
        path = history.with_name(ipad.FILENAME)
        if path.exists() or path.is_symlink():
            scoped = _scoped_size(path, ("messages", "repairs"), session)
            if scoped > _FAST_ROWS or scoped and problems:
                problems.append("pending")
            else:
                conversations, messages, status = ipad.attach_ipad_supplement(
                    connection, history, conversations, messages, conversation_id=session,
                )
                if status not in {"absent", "ready"}:
                    problems.append(status)
    except (OSError, ValueError, sqlite3.Error):
        problems.append("pending")
    return conversations, messages, "partial" if problems else "ready"
