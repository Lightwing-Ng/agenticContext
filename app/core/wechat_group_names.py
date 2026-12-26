"""Project time-stamped group names from notices in the validated WeChat timeline.

Code version: v1.1.0-codex.0
"""

from collections import defaultdict
from datetime import datetime
import json
import re

from .wechat_contacts import classify_wechat_identifier
from .wechat_text import _system_xml_payload, extract_wechat_text


_ENGLISH_CHANGE = re.compile(
    r'(?:You|"[^"\r\n]+") changed the group name to "(?P<title>[^\r\n]+)"'
)
_CHINESE_CHANGE = re.compile(
    r'(?:你|“[^”\r\n]+”|「[^」\r\n]+」|"[^"\r\n]+")'
    r'(?:已)?(?:'
    r'(?:修改|更改)(?:群名|群聊名称|群組名稱)'
    r'|(?:将|將)(?:群名|群聊名称|群組名稱)(?:修改|更改|變更)'
    r')(?:为|為)(?P<quoted>[^\r\n]+)'
)
_QUOTES = {'"': '"', '“': '”', '「': '」'}
_TABLE = re.compile(r"(?:(?:main|temp)\.)?[A-Za-z_][A-Za-z0-9_]*")
RENAME_FILTER = (
    "time_sort>0 AND instr(quality_flags,'\"system_notice\"')>0 "
    "AND (instr(text,'changed the group name to ')>0 OR instr(text,'群名')>0 "
    "OR instr(text,'群聊名称')>0 OR instr(text,'群組名稱')>0)"
)


def _renamed_title(text, peer, message_type):
    if text.startswith("System Message:"):
        text = text.removeprefix("System Message:").lstrip(" \t")
    if payload := _system_xml_payload(text, peer):
        projection = extract_wechat_text(message_type, payload)
        if projection is None or projection.get("system_message_subtype") != "sysmsgtemplate":
            return ""
        text = projection["text"]
    if match := _ENGLISH_CHANGE.fullmatch(text):
        return match["title"]
    if match := _CHINESE_CHANGE.fullmatch(text):
        quoted = match["quoted"]
        if _QUOTES.get(quoted[0]) == quoted[-1]:
            return quoted[1:-1]
    return ""


def group_name_projections(connection, message_table, conversations):
    """Read dated system evidence for the requested conversation IDs only."""
    if _TABLE.fullmatch(message_table) is None:
        raise ValueError("Group names need a validated timeline table.")
    peers = {
        row["id"]: row["peer_id"]
        for row in conversations
        if row["kind"] == "group"
        and classify_wechat_identifier(row["peer_id"])["kind"] == "group"
    }
    if not peers:
        return {}
    if len(peers) == 1:
        # Let SQLite push the bound conversation ID into every layer of the timeline.
        scope = "m.conversation_id=?"
        parameters = tuple(peers)
    else:
        scope = "m.conversation_id IN (SELECT value FROM json_each(?))"
        parameters = (json.dumps(list(peers)),)
    rows = connection.execute(
        f"SELECT m.conversation_id,m.id,m.text,m.timestamp_value,m.timestamp_label,m.provenance "
        f"FROM {message_table} m WHERE {scope} AND {RENAME_FILTER}",
        parameters,
    )
    return _project_names(peers, rows)


def _project_names(peers, rows, *, live=False):
    changes = defaultdict(dict)
    for row in rows:
        try:
            proof = json.loads(row["provenance"])
            stamp = datetime.fromisoformat(row["timestamp_value"])
        except (TypeError, ValueError):
            continue
        if not isinstance(proof, dict):
            continue
        message_type = proof.get("message_type")
        if (
            stamp.utcoffset() is None
            or proof.get("text_extraction_kind") != "system_text"
            or type(message_type) is not int
            or message_type not in (10000, 10002)
            or proof.get("system_message_subtype") not in (None, "", "sysmsgtemplate")
        ):
            continue
        session = row["conversation_id"]
        if live:
            from .wechat_live_store import matches_live_message

            if not matches_live_message(
                row["id"], row["text"], proof, row["account"], row["peer"], message_type,
            ) or proof["unix_timestamp"] != stamp.timestamp():
                continue
        title = _renamed_title(row["text"], peers[session], message_type)
        if not title.strip() or "\0" in title:
            continue
        observations = changes[session]
        key = (stamp, title)
        prior = observations.get(key)
        if prior is None or row["id"] < prior["message_id"]:
            observations[key] = {
                "title": title,
                "timestamp_value": row["timestamp_value"],
                "timestamp_label": row["timestamp_label"],
                "message_id": row["id"],
            }

    projections = {}
    for session, observations in changes.items():
        ordered = sorted(observations, reverse=True)
        stamp, title = ordered[0]
        if len(ordered) > 1 and ordered[1][0] == stamp:
            title = ""
        projections[session] = {
            "title": title,
            "changes": tuple(observations[key] for key in ordered),
        }
    return projections


def saved_group_names(connection, message_table, conversations):
    """Retain the latest clock, including conflicts, beside the original import title."""
    return {
        session: [projection["changes"][0]["timestamp_value"], projection["title"]]
        for session, projection in group_name_projections(
            connection, message_table, conversations
        ).items()
    }


def resolved_group_titles(history, groups, saved):
    """Combine the latest saved and Live observations before sorting or paging."""
    from .wechat_live_store import live_group_renames

    titles = {session: title for session, (_, title) in saved.items() if title and session in groups}
    if not groups or history is None:
        return titles
    peers = {
        session: peer for session, (_, peer) in groups.items()
        if classify_wechat_identifier(peer)["kind"] == "group"
    }
    rows = (
        row for row in live_group_renames(history, groups=peers)
        if row["conversation_id"] in peers
        and isinstance(row["account"], str) and row["account"]
        and groups[row["conversation_id"]] == ("account:" + row["account"], row["peer"])
    )
    for session, projection in _project_names(peers, rows, live=True).items():
        title = projection["title"]
        if session in saved:
            latest = datetime.fromisoformat(projection["changes"][0]["timestamp_value"])
            prior = datetime.fromisoformat(saved[session][0])
            if latest < prior:
                continue
            if latest == prior and title != saved[session][1]:
                title = ""
        if title:
            titles[session] = title
        else:
            titles.pop(session, None)
    return titles


def latest_group_titles(connection, message_table, conversations, *, history=None):
    conversations = list(conversations)
    saved = saved_group_names(connection, message_table, conversations)
    if history is None:
        return {session: title for session, (_, title) in saved.items() if title}
    groups = {row["id"]: (row["account_key"], row["peer_id"]) for row in conversations}
    return resolved_group_titles(history, groups, saved)
