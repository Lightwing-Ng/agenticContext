"""Bounded SQLite rowid-table reads for authenticated, commit-local pages.

Code version: v1.1.0-codex.0
"""

from array import array
from contextlib import closing
from functools import lru_cache
import re
import sqlite3
import struct

from .wechat_mac_refresh_projection import _owner_row, _project_message, _table
from .wechat_mac_refresh_source import MAX_NAMES, RefreshError, SourceSnapshotChanged
from .wechat_wcdb import WCDBDecodeError, WCDBBackendUnavailableError

USABLE = 4016
MAX_PAYLOAD = 4 * 1024 * 1024
MAX_DEPTH = 24


class InvalidTree(ValueError):
    """The source does not prove a complete supported b-tree or row."""


_ROW_ERRORS = (
    InvalidTree, WCDBDecodeError, WCDBBackendUnavailableError, RefreshError,
    TypeError, KeyError, UnicodeError, OverflowError,
)


def _varint(data, pos):
    n = 0
    for i in range(9):
        if pos >= len(data):
            raise InvalidTree("Incomplete SQLite varint")
        b = data[pos]
        pos += 1
        if i == 8:
            return (n << 8) | b, pos
        n = (n << 7) | (b & 127)
        if b < 128:
            return n, pos
    raise InvalidTree("Invalid SQLite varint")


def _record(data):
    end, pos = _varint(data, 0)
    if not pos <= end <= len(data):
        raise InvalidTree("Invalid record header")
    off = end
    result = []
    while pos < end:
        kind, pos = _varint(data, pos)
        if kind in (10, 11) or pos > end or len(result) >= 512:
            raise InvalidTree("Unsupported record type")
        size = (0, 1, 2, 3, 4, 6, 8, 8, 0, 0)[kind] if kind < 10 else (kind - 12) // 2
        value = data[off:off + size]
        if len(value) != size:
            raise InvalidTree("Incomplete record field")
        off += size
        if kind == 0:
            value = None
        elif kind in range(1, 7):
            value = int.from_bytes(value, "big", signed=True)
        elif kind == 7:
            value = struct.unpack(">d", value)[0]
        elif kind in (8, 9):
            value = kind - 8
        elif kind % 2:
            value = value.decode("utf-8")
        result.append(value)
    if off != len(data):
        raise InvalidTree("Record trailing bytes")
    return result


def _header(data, number):
    start = 100 if number == 1 else 0
    kind = data[start]
    if kind not in (5, 13):
        raise InvalidTree("Unsupported rowid table page")
    pointers = start + (12 if kind == 5 else 8)
    count = int.from_bytes(data[start + 3:start + 5], "big")
    if pointers + 2 * count > USABLE:
        raise InvalidTree("Invalid cell pointer count")
    cells = [v[0] for v in struct.iter_unpack(">H", data[pointers:pointers + 2 * count])]
    if any(not pointers + 2 * count <= p < USABLE for p in cells):
        raise InvalidTree("Invalid cell pointer")
    return kind, cells, int.from_bytes(data[start + 8:start + 12], "big")


def children(data, number):
    kind, cells, right = _header(data, number)
    if kind != 5:
        return ()
    return tuple(int.from_bytes(data[pos:pos + 4], "big") for pos in cells) + (right,)


def _leaf_cells(data, number):
    kind, cells, _ = _header(data, number)
    if kind != 13:
        return
    for pos in cells:
        size, pos = _varint(data, pos)
        rowid, pos = _varint(data, pos)
        if size > USABLE - 35:
            minimum = (USABLE - 12) * 32 // 255 - 23
            local = minimum + (size - minimum) % (USABLE - 4)
            if local > USABLE - 35:
                local = minimum
        else:
            local = size
        stop = pos + local
        if stop + 4 * (size > local) > USABLE:
            raise InvalidTree("Invalid local payload")
        overflow = int.from_bytes(data[stop:stop + 4], "big") if size > local else 0
        yield rowid, (size, data[pos:stop], overflow)


def _payload(cell, read):
    size, data, overflow = cell
    if size > MAX_PAYLOAD:
        raise InvalidTree("Oversize live record")
    data = bytearray(data)
    while len(data) < size:
        if not overflow:
            raise InvalidTree("Short overflow chain")
        page = read(overflow)
        overflow = int.from_bytes(page[:4], "big")
        data.extend(page[4:4 + min(USABLE - 4, size - len(data))])
    if overflow:
        raise InvalidTree("Long overflow chain")
    return bytes(data)


def _walk_rows(read, root, dependencies, *, limit):
    stack = [(root, 0)]
    count = 0
    while stack:
        number, level = stack.pop()
        if level > MAX_DEPTH or number in dependencies:
            raise InvalidTree("Cyclic metadata b-tree")
        dependencies.add(number)
        data = read(number)
        nodes = children(data, number)
        if nodes:
            stack.extend((n, level + 1) for n in nodes)
        else:
            for rowid, cell in _leaf_cells(data, number):
                count += 1
                if count > limit:
                    raise InvalidTree("Oversize metadata table")
                def overflow(n):
                    dependencies.add(n)
                    return read(n)
                yield rowid, _record(_payload(cell, overflow))


@lru_cache(maxsize=32)
def _columns(definition):
    # SQLite interprets only the bounded column declaration on a private memory DB.
    if len(definition) > 32_768 or not re.fullmatch(r"\s*\(.+\)\s*", definition, re.S):
        raise InvalidTree("Unsupported table declaration")
    with closing(sqlite3.connect(":memory:")) as con:
        con.execute("PRAGMA trusted_schema=OFF")
        con.execute('CREATE TABLE probe ' + definition)
        rows = list(con.execute("PRAGMA table_xinfo(probe)"))
    if any(row[6] for row in rows):
        raise InvalidTree("Generated columns are unsupported")
    fields = tuple(row[1].lower() for row in rows)
    if "local_id" in fields:
        pk = [row for row in rows if row[5]]
        if len(pk) != 1 or pk[0][1].lower() != "local_id" or pk[0][2].upper() != "INTEGER":
            raise InvalidTree("Missing native rowid alias")
    return fields


def _fields(sql):
    if not isinstance(sql, str) or not re.match(r"^CREATE TABLE\s+", sql, re.I):
        raise InvalidTree("Invalid SQLite schema")
    return _columns(sql[sql.index("("):])


def _project_cell(cell, read, rowid, table, names, owner, *, since=None):
    from .wechat_live_media import add_media_locator

    peer, columns = table
    kind = "group" if peer.endswith(("@chatroom", "@im.chatroom")) else "direct"
    row = dict(zip(columns, _record(_payload(cell, read))))
    if since is not None and row.get("create_time", 0) < since:
        return None
    row["local_id"] = rowid
    row["compression_marker"] = row.get("wcdb_ct_message_content")
    message = _project_message(row, owner, kind, names, peer_id=peer)
    add_media_locator(row, message)
    return message


def _replaces_original(message, peer):
    if message["local_type"] & 0xffffffff not in (10000, 10002):
        return False
    from .wechat_message_recall_status import can_match_replacement
    from .wechat_recall_notices import recall_notice

    proof = {**message["native_text"], "message_type": message["local_type"] & 0xffffffff}
    event = recall_notice(message["text"], proof, peer_id=peer)
    return event and (
        event["target_server_id"] == message["server_id"]
        or can_match_replacement(event, proof, message["text"])
    )


def _same_message(body, notice):
    return (
        body["local_type"] & 0xffffffff not in (10000, 10002)
        and body.get("native_text", {}).get("text_extraction_kind") != "system_text"
        and type(body["create_time"]) is int and body["create_time"] > 0
        and type(notice["create_time"]) is int and body["create_time"] == notice["create_time"]
        and body["server_id"] == notice["server_id"]
        and body["local_id"] == notice["local_id"] > 0
    )


class TableIndex:
    """Index message b-tree pointers and identity metadata, never scan message leaves."""

    def __init__(self, read, page_count, owner):
        schema_pages = set()
        tables = {}
        for _, row in _walk_rows(read, 1, schema_pages, limit=60_000):
            kind, name, _, root, sql = row
            if kind == "table" and (name == "Name2Id" or re.fullmatch(r"Msg_[0-9a-f]{32}", name)):
                tables[name] = root, sql
        if "Name2Id" not in tables:
            raise InvalidTree("Missing native identity table")
        name_root, sql = tables.pop("Name2Id")
        fields = _fields(sql)
        names = {}
        for rowid, values in _walk_rows(read, name_root, schema_pages, limit=MAX_NAMES):
            row = dict(zip(fields, values))
            names[rowid] = {"rowid": rowid, "user_name": row["user_name"],
                            "is_session": row.get("is_session")}
        _owner_row(names, owner)
        self.names = names
        self.metadata_pages = schema_pages
        self.tables = {}
        self.roots = array("I", [0]) * (page_count + 1)
        for row in names.values():
            peer = row["user_name"]
            if not isinstance(peer, str) or not peer:
                continue
            table = _table(peer)
            if table not in tables:
                continue
            root, sql = tables.pop(table)
            self.tables[root] = peer, _fields(sql)
            self._index_pointers(read, root)

    def _index_pointers(self, read, root):
        # All leaves of a rowid b-tree are at the same depth. Determine depth
        # along one branch so other leaf bodies are never read during indexing.
        level = 0
        n = root
        while True:
            ch = children(read(n), n)
            if not ch:
                break
            level += 1
            if level > MAX_DEPTH:
                raise InvalidTree("Oversize table depth")
            n = ch[0]
        stack = [(root, level)]
        while stack:
            n, depth = stack.pop()
            if not 0 < n < len(self.roots) or self.roots[n]:
                raise InvalidTree("Ambiguous table ownership")
            self.roots[n] = root
            if depth:
                ch = children(read(n), n)
                if not ch:
                    raise InvalidTree("Unbalanced message table")
                stack.extend((node, depth - 1) for node in ch)

    def refresh_pointers(self, pages, page_count):
        if len(self.roots) <= page_count:
            self.roots.extend(array("I", [0]) * (page_count + 1 - len(self.roots)))
        pending = {n for n, data in pages.items() if n != 1 and data[0] == 5}
        for _ in range(MAX_DEPTH):
            found = {n for n in pending if self.roots[n]}
            if not found:
                break
            for n in found:
                for child in children(pages[n], n):
                    if not 0 < child <= page_count:
                        raise InvalidTree("Invalid table child")
                    self.roots[child] = self.roots[n]
            pending -= found

    def route(self, read, number, rowid):
        root = self.roots[number]
        if root not in self.tables:
            return None
        n = root
        for _ in range(MAX_DEPTH + 1):
            if n == number:
                return self.tables[root]
            data = read(n)
            kind, cells, right = _header(data, n)
            if kind != 5:
                return None
            n = right
            for pos in cells:
                if rowid <= _varint(data, pos + 4)[0]:
                    n = int.from_bytes(data[pos:pos + 4], "big")
                    break
        raise InvalidTree("Message table route is too deep")

    def changed_rows(self, read, previous, pages, page_count, owner, since, *, prior_index=None):
        self.refresh_pointers(pages, page_count)
        result = []
        gap = False
        for number, data in pages.items():
            if number == 1 or data[0] != 13 or not self.roots[number]:
                continue
            cells = dict(_leaf_cells(data, number))
            if not cells:
                continue
            table = self.route(read, number, next(iter(cells)))
            if not table:
                continue
            peer = table[0]
            old = previous(number)
            prior = dict(_leaf_cells(old, number)) if old and old[0] == 13 else {}
            for rowid, cell in cells.items():
                if cell == prior.get(rowid) and not cell[2]:
                    continue
                try:
                    msg = _project_cell(cell, read, rowid, table, self.names, owner, since=None if old else since)
                    if msg is None:
                        continue
                except SourceSnapshotChanged:
                    raise
                except _ROW_ERRORS:
                    gap = True
                    continue
                if prior_index and rowid in prior and _replaces_original(msg, peer):
                    # A new checkpoint may have skipped the send at startup.
                    # Read the displaced cell and every overflow page exclusively
                    # from the acknowledged image, using its own sender table.
                    try:
                        index = prior_index()
                        if (
                            len(prior) == int.from_bytes(old[3:5], "big")
                            and len(cells) == int.from_bytes(data[3:5], "big")
                            and index.route(previous, number, rowid) == table
                            and self.route(read, number, rowid) == table
                        ):
                            body = _project_cell(prior[rowid], previous, rowid, table, index.names, owner)
                            if _same_message(body, msg):
                                msg["_previous_committed"] = body
                    except SourceSnapshotChanged:
                        raise
                    except _ROW_ERRORS:
                        gap = True
                result.append((peer, msg))
        return result, gap
