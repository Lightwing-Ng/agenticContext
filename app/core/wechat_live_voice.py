"""Bind a voice message to an exact, typed local voice cache entry.

Code version: v1.0.0-codex.0
"""

from __future__ import annotations

import hashlib
from pathlib import Path
import re
import stat

from .wechat_mac_refresh_source import matches_native_account_directory, read_stable
from .wechat_mac_resources import _md5_identifier, _month
from .wechat_resource_index import _checksum


_MAX_VOICE = 8 * 1024**2
_MAX_SCAN = 32 * 1024**2
_MAX_ENTRIES = 256
_MEDIA_TAGS = {"voicemsg", "img", "videomsg", "emoji", "appmsg"}
_SILK = (b"\x02#!SILK_V3", b"#!SILK_V3")
_AMR = b"#!AMR\n"
# AMR narrowband speech modes and SID, in bytes excluding the frame header.
_AMR_BYTES = (12, 13, 15, 17, 19, 20, 26, 31, 5)


def voice_metadata(root):
    """Keep direct message attributes only. Transport identifiers are not content digests."""
    if root is None or root.tag != "msg":
        return {}
    media = [node for node in root.iter() if node.tag.rsplit("}", 1)[-1] in _MEDIA_TAGS]
    if len(media) != 1 or media[0] is not root.find("voicemsg"):
        return {}
    node = media[0]
    if node.get("cancelflag", "0") != "0" or node.get("endflag", "1") != "1":
        return {}
    result = {}
    for name, field in (("voicelength", "voice_duration_ms"), ("length", "byte_size")):
        value = node.get(name, "")
        if re.fullmatch(r"[0-9]{1,10}", value) and 0 < int(value) <= 2**31 - 1:
            result[field] = int(value)
    digests = {_checksum(node.get(key)) for key in ("voicemd5", "md5") if node.get(key)}
    if len(digests) == 1 and "" not in digests and ("length" not in node.attrib or "byte_size" in result):
        result["checksum_md5"] = digests.pop()
    return result


def voice_suffix(header: bytes, size: int) -> str:
    """Recognize the container and require room for a complete first packet."""
    if type(size) is not int or not 0 < size <= _MAX_VOICE or not isinstance(header, bytes):
        return ""
    for magic in _SILK:
        if header.startswith(magic):
            offset = len(magic) + 2
            if len(header) < offset:
                return ""
            length = int.from_bytes(header[offset - 2:offset], "little", signed=True)
            return ".silk" if 0 < length <= size - offset else ""
    if header.startswith(_AMR) and len(header) > len(_AMR):
        toc = header[len(_AMR)]
        mode = (toc >> 3) & 15
        if not toc & 0x83 and mode < len(_AMR_BYTES) and size >= len(_AMR) + 1 + _AMR_BYTES[mode]:
            return ".amr"
    return ""


def voice_source(resolver, native: Path, ref) -> Path | None:
    """Ignore filenames and require one digest match within the verified peer and month."""
    peer = ref.get("peer_id")
    stamp = ref.get("unix_timestamp")
    expected = ref.get("byte_size")
    digest = _checksum(ref.get("checksum_md5"))
    if (
        not digest or not isinstance(native, Path) or native.parent != resolver.modern_root
        or not matches_native_account_directory(ref.get("account_id"), native.name)
        or not isinstance(peer, str) or not 0 < len(peer) <= 256 or "\0" in peer
        or type(stamp) is not int or stamp <= 0 or not (month := _month(stamp))
        or ref.get("kind", "audio") != "audio" or ref.get("variant", "original") != "original"
        or expected is not None and (type(expected) is not int or not 0 < expected <= _MAX_VOICE)
    ):
        return None
    folder = native / "cache" / month / "Message" / _md5_identifier(peer) / "VoiceTemp"
    match = None
    remaining = _MAX_SCAN
    for entry in resolver._entries(folder, _MAX_ENTRIES) or ():
        path = folder / entry.name
        metadata = resolver._metadata(path)
        if (metadata is None or not stat.S_ISREG(metadata.st_mode)
                or metadata.st_nlink != 1 or not 0 < metadata.st_size <= _MAX_VOICE
                or expected is not None and metadata.st_size != expected):
            continue
        if metadata.st_size > remaining:
            return None
        remaining -= metadata.st_size
        try:
            data = read_stable(path, metadata.st_size)
        except (OSError, ValueError):
            continue
        if (len(data) != metadata.st_size or not voice_suffix(data[:32], len(data))
                or hashlib.md5(data, usedforsecurity=False).hexdigest() != digest):
            continue
        if match is not None:
            return None
        match = path
    return match
