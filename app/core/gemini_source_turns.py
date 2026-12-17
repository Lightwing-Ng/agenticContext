"""Validate complete Gemini conversation pages before projecting any text."""

# Code version: v1.1.0-codex.0

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import groupby
from typing import Any, Callable, Iterable


_MEDIA_ONLY = re.compile(
    r"(?:https?://googleusercontent\.com/(?:image_generation_content|generated_animated_image"
    r"|image_content|video_generation_content)/\S+\s*)+",
    re.IGNORECASE,
)


class GeminiIncompleteSnapshotError(RuntimeError):
    """The observed conversation cannot safely supplement the local history."""


@dataclass(frozen=True, slots=True)
class _Turn:
    identity: str
    parent: str
    parent_choice: str
    choice: str
    timestamp: str
    prompt: str
    answer: str
    has_media: bool


class GeminiMissingRootError(GeminiIncompleteSnapshotError):
    """A linked multi-page suffix stopped at a missing parent without a cursor."""

    def __init__(self, turns: list[_Turn], messages: list[dict[str, Any]]) -> None:
        super().__init__("Gemini omitted the beginning of this conversation.")
        self.turns = tuple(turns)
        self.messages = messages


def _field(value: Any, *indices: int) -> Any:
    for index in indices:
        if not isinstance(value, list) or index >= len(value):
            return None
        value = value[index]
    return value


def _text(value: Any) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise GeminiIncompleteSnapshotError("Unrecognized Gemini text field.")
    return value.replace("\x00", "").strip()


def _parse_turn(
    row: Any, conversation_id: str, normalize_timestamp: Callable[[Any], str],
) -> _Turn:
    owner = "c_" + conversation_id
    if _field(row, 0, 0) != owner or _field(row, 1, 0) not in (None, "", owner):
        raise GeminiIncompleteSnapshotError("Gemini returned a different conversation.")
    identity = _text(_field(row, 0, 1))
    parent = _text(_field(row, 1, 1))
    parent_choice = _text(_field(row, 1, 2))
    choice = _text(_field(row, 3, 3))
    replies = _field(row, 3, 0)
    if not identity or not choice or not isinstance(replies, list):
        raise GeminiIncompleteSnapshotError("Gemini did not identify the selected response.")
    selected = [reply for reply in replies if _field(reply, 0) == choice]
    if len(selected) != 1:
        raise GeminiIncompleteSnapshotError("The selected Gemini response is ambiguous.")
    pieces = _field(selected[0], 1)
    if pieces is not None and (not isinstance(pieces, list) or len(pieces) > 1):
        raise GeminiIncompleteSnapshotError("Unrecognized Gemini response parts.")
    stamp = normalize_timestamp(_field(row, 4))
    if not stamp:
        raise GeminiIncompleteSnapshotError("A Gemini turn has no source timestamp.")
    answer = _text(_field(pieces, 0))
    media_only = bool(_MEDIA_ONLY.fullmatch(answer))
    return _Turn(
        identity, parent, parent_choice, choice, stamp, _text(_field(row, 2, 0, 0)),
        "" if media_only else answer, media_only or bool(_field(row, 2, 0, 4)),
    )


def read_source_messages(
    conversation_id: str,
    fetch: Callable[[str | None], list[list[Any]]],
    normalize_timestamp: Callable[[Any], str],
    should_stop: Callable[[], bool],
) -> list[dict[str, Any]] | None:
    """Follow the newest-first cursor and verify the selected branch back to its root."""
    cursor = None
    cursors: set[str] = set()
    identities: set[str] = set()
    turns: list[_Turn] = []
    for _ in range(1_000):
        if should_stop():
            return None
        payloads = fetch(cursor)
        if should_stop():
            return None
        if not payloads:
            raise RuntimeError("Gemini did not return a readable conversation page.")
        rows = _field(payloads, 0, 0)
        if len(payloads) != 1 or not isinstance(rows, list) or not rows:
            raise GeminiIncompleteSnapshotError("Missing or ambiguous Gemini conversation page.")
        for row in rows:
            turn = _parse_turn(row, conversation_id, normalize_timestamp)
            if turn.identity in identities:
                raise GeminiIncompleteSnapshotError("Gemini repeated a turn across pages.")
            if turns:
                child = turns[-1]
                if child.parent != turn.identity or child.parent_choice != turn.choice:
                    raise GeminiIncompleteSnapshotError("Gemini response ancestry is incomplete.")
                if datetime.fromisoformat(turn.timestamp) >= datetime.fromisoformat(child.timestamp):
                    raise GeminiIncompleteSnapshotError("Gemini turn order is ambiguous.")
            turns.append(turn)
            identities.add(turn.identity)
        cursor = _field(payloads, 0, 1)
        if cursor is None or cursor == "":
            break
        if not isinstance(cursor, str) or not cursor.strip() or cursor in cursors:
            raise GeminiIncompleteSnapshotError("The Gemini conversation cursor did not advance.")
        cursors.add(cursor)
    else:
        raise GeminiIncompleteSnapshotError("Gemini reached the conversation page limit.")
    messages = []
    for index, turn in enumerate(reversed(turns)):
        for role, text in (("user", turn.prompt), ("assistant", turn.answer)):
            if text:
                messages.append({
                    "turn_index": index, "message_index": len(messages),
                    "role": role, "author_label": "You" if role == "user" else "Gemini",
                    "content_text": text, "message_timestamp": turn.timestamp,
                })
    if not messages and not all(turn.has_media for turn in turns):
        raise GeminiIncompleteSnapshotError("Gemini returned no verifiable message bodies.")
    if turns[-1].parent or turns[-1].parent_choice:
        if cursors and turns[-1].parent and turns[-1].parent_choice and messages:
            raise GeminiMissingRootError(turns, messages)
        raise GeminiIncompleteSnapshotError("Gemini omitted the beginning of this conversation.")
    return messages


def _matches_prompt(stored: str, prompt: str) -> bool:
    """Legacy bubbles can include a duplicate or collapsed preview before the full prompt."""
    stored = " ".join(stored.split())
    prompt = " ".join(prompt.split())
    if not prompt or not stored.endswith(prompt):
        return False
    prefix = stored.removesuffix(prompt).rstrip()
    if not prefix or prefix == prompt:
        return True
    preview = prefix.removesuffix("…").rstrip()
    return prefix.endswith("…") and bool(preview) and prompt.startswith(preview)


def rendered_time_order(
    prompts: Iterable[tuple[str, str]],
) -> dict[tuple[str, str], str]:
    """Recover ordering when one legacy render paired oldest-first prompts with newest-first times."""
    batches: dict[str, list[str]] = {}
    for captured, stamp in prompts:
        batches.setdefault(captured, []).append(stamp)
    order = {}
    for captured, times in batches.items():
        if len(times) < 2:
            continue
        try:
            instants = [datetime.fromisoformat(t) for t in times]
            descending = all(a > b for a, b in zip(instants, instants[1:]))
            if descending and instants[0] < datetime.fromisoformat(captured):
                order.update({(captured, old): new for old, new in zip(times, reversed(times))})
        except (TypeError, ValueError):
            continue
    return order


def _match_undated_turns(
    messages: list[dict[str, Any]],
    times: dict[datetime, list[dict[str, Any]]],
    undated: dict[int, list[dict[str, Any]]],
) -> None:
    """Match legacy prompts in order for this comparison only. Never assign dates on disk."""
    # A Takeout alternative can supply the only source time for its rendered turn.
    by_turn: dict[int, set[datetime]] = {}
    for stamp, rows in times.items():
        for row in rows:
            by_turn.setdefault(row["turn_index"], set()).add(stamp)
    for index in list(undated):
        stamps = by_turn.get(index, set())
        if stamps:
            if len(stamps) != 1:
                raise GeminiIncompleteSnapshotError("An undated Gemini turn has conflicting times.")
            times[next(iter(stamps))].extend(undated.pop(index))

    # Do not consume a duplicate prompt twice or align a prompt across a dated conflict.
    last_index = -1
    for message in messages:
        if message["role"] != "user":
            continue
        stamp = datetime.fromisoformat(message["message_timestamp"])
        if stamp in times or stamp.replace(microsecond=0) in times:
            continue
        for index, rows in undated.items():
            if index <= last_index:
                continue
            if any(
                row["role"] == "user" and stamp < datetime.fromisoformat(row["first_seen_at"])
                and _matches_prompt(row["content_text"], message["content_text"])
                for row in rows
            ):
                times[stamp] = rows
                last_index = index
                break


def source_additions(
    previous: list[dict[str, Any]],
    messages: list[dict[str, Any]],
    captured_at: str,
) -> list[dict[str, Any]]:
    """Match source turns by time and prompt, preserving DOM and Takeout variants."""
    def instant(value: str) -> datetime:
        try:
            parsed = datetime.fromisoformat(value)
            if parsed.tzinfo:
                return parsed.astimezone(UTC)
        except (ValueError, TypeError):
            pass
        raise GeminiIncompleteSnapshotError("Gemini source time is invalid.")

    captured = instant(captured_at)
    if any(instant(message["message_timestamp"]) >= captured for message in messages):
        raise GeminiIncompleteSnapshotError("A Gemini source time is not before capture.")
    if not previous:
        return messages
    if not messages:
        raise GeminiIncompleteSnapshotError("Gemini returned no text for a cached conversation.")
    if [row["message_index"] for row in previous] != list(range(len(previous))):
        raise GeminiIncompleteSnapshotError("Cached Gemini positions are ambiguous.")
    times: dict[datetime, list[dict[str, Any]]] = {}
    undated: dict[int, list[dict[str, Any]]] = {}
    # The proposed pairing must still pass the source prompt checks below.
    order = rendered_time_order(
        (row["first_seen_at"], row["last_seen_at"]) for row in previous
        if row.get("author_label") == "You" and row.get("content_html")
    )
    for row in previous:
        raw = row["last_seen_at"]
        if row.get("author_label") in {"You", "Gemini"} and row.get("content_html"):
            raw = order.get((row["first_seen_at"], raw), raw)
        stamp = instant(raw)
        seen = instant(row["first_seen_at"])
        if stamp < seen:
            times.setdefault(stamp, []).append(row)
        elif row.get("author_label") in {"You", "Gemini"}:
            if stamp != seen:
                raise GeminiIncompleteSnapshotError("A Gemini source time follows its capture.")
            undated.setdefault(row["turn_index"], []).append(row)
    legacy_capture = None
    if undated:
        legacy_capture = max(instant(row["first_seen_at"]) for row in previous)
        _match_undated_turns(messages, times, undated)
    if not times:
        raise GeminiIncompleteSnapshotError("No trustworthy cached Gemini time anchor.")

    latest = max(times)
    last_match = None
    used_anchors: set[datetime] = set()
    new_turn = max(row["turn_index"] for row in previous)
    additions = []
    for _, group in groupby(messages, key=lambda item: item["turn_index"]):
        turn = list(group)
        stamp = instant(turn[0]["message_timestamp"])
        # Takeout timestamps may omit the fractional part of the same source instant.
        second = stamp.replace(microsecond=0)
        matches = times.get(stamp, [])
        if stamp != second:
            matches = matches + times.get(second, [])
        if matches:
            last_match = stamp if stamp in times else second
            if last_match in used_anchors:
                raise GeminiIncompleteSnapshotError("Two Gemini turns share one cached time anchor.")
            used_anchors.add(last_match)
            for message in turn:
                candidates = [row for row in matches if row["role"] == message["role"]]
                if message["role"] == "user":
                    if not any(
                        _matches_prompt(row["content_text"], message["content_text"])
                        for row in candidates
                    ):
                        raise GeminiIncompleteSnapshotError("The cached Gemini prompt conflicts with its source.")
                elif not candidates:
                    raise GeminiIncompleteSnapshotError("A cached Gemini turn has no matching response.")
            continue
        if legacy_capture and stamp <= legacy_capture:
            raise GeminiIncompleteSnapshotError("Cannot distinguish a gap from undated Gemini history.")
        # A complete parent chain can prove a missing interior turn. Require an
        # earlier match here and the newest cached anchor below before publishing.
        if last_match is None or stamp <= last_match or (stamp > latest and last_match != latest):
            raise GeminiIncompleteSnapshotError("Cannot anchor the Gemini extension to cached history.")
        new_turn += 1
        for message in turn:
            additions.append({
                **message, "turn_index": new_turn, "message_index": len(previous) + len(additions),
            })
    if last_match != latest:
        raise GeminiIncompleteSnapshotError("The newest cached Gemini turn is missing from the source.")
    return additions


def covers_visible_suffix(
    previous: list[dict[str, Any]], suffix: GeminiMissingRootError, captured_at: str,
) -> bool:
    """Require older dated history and every visible turn before allowing a read-only result."""
    try:
        if source_additions(previous, suffix.messages, captured_at):
            return False
        first = datetime.fromisoformat(suffix.turns[-1].timestamp).replace(microsecond=0)
        return any(
            row["role"] == "user"
            and datetime.fromisoformat(row["last_seen_at"]) < first
            and datetime.fromisoformat(row["last_seen_at"]) < datetime.fromisoformat(row["first_seen_at"])
            for row in previous
        )
    except GeminiIncompleteSnapshotError:
        return False
