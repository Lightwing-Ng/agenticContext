"""Bind a native file card to one verified local attachment.

Code version: v1.0.0-codex.0
"""

from pathlib import Path
import re

from .wechat_mac_refresh_source import matches_native_account_directory
from .wechat_mac_resources import _FILE_LIMIT, _filename, _md5_identifier, _month
from .wechat_resource_index import _checksum, _MAX_XML
from .wechat_text import _Budget, _child, _leaf, _parse_document


_SUFFIXES = frozenset(
    ".bin .txt .md .csv .tsv .log .json .pdf .docx .xlsx .pptx .odt .ods .odp "
    ".pages .numbers .key .epub .zip .7z .rar .gz .tar .bz2 .xz "
    ".png .jpg .jpeg .gif .webp .heic .avif .bmp .tiff .tif .mp4 .mov .webm .m4v "
    ".mp3 .m4a .wav .flac .aac .ogg .opus".split()
)
_MAX_PROBES = 32


def _safe_name(value):
    name = _filename(value)
    if not name.strip() or any(char in name for char in (":", "<", ">", "\u202e")):
        return ""
    return name


def attachment_metadata(text):
    """Extract only direct original-file fields. CDNs and thumbnails are unrelated."""
    if not isinstance(text, str) or len(text) > _MAX_XML:
        return {}
    document = _parse_document(text, _Budget())
    if document is None or document.tag not in {"msg", "appmsg"}:
        return {}
    app = document if document.tag == "appmsg" else _child(document, "appmsg")
    carriers = [node for node in document.iter()
                if node.tag.rsplit("}", 1)[-1] in {"voicemsg", "img", "videomsg", "emoji", "appmsg"}]
    if (app is None or carriers != [app] or _leaf(app, "type") != "6"
            or len(app.findall("appattach")) > 1):
        return {}
    values = {}
    if app.find("title") is not None:
        name = _safe_name(_leaf(app, "title"))
        if not name:
            return {}
        values["filename"] = name
    # Both placements occur in file cards. Reject divergent declarations, even
    # when one of them would have located a matching file on this computer.
    for field in ("md5", "appattach/md5"):
        if app.find(field) is None:
            continue
        nodes = app.findall(field)
        if len(nodes) != 1 or len(nodes[0]):
            return {}
        value = nodes[0].text
        if not value:
            continue
        digest = _checksum(value)
        if not digest or values.get("checksum_md5", digest) != digest:
            return {}
        values["checksum_md5"] = digest
    if app.find("appattach/totallen") is not None:
        length = _leaf(app, "appattach/totallen")
        if not re.fullmatch(r"[0-9]{1,19}", length) or not 0 < int(length) <= 2**63 - 1:
            return {}
        values["byte_size"] = int(length)
    return values if "filename" in values or "checksum_md5" in values else {}


def valid_attachment_suffix(suffix):
    """Only inert, canonical extensions may appear in the private receipt path."""
    return isinstance(suffix, str) and suffix in _SUFFIXES


def attachment_suffix(ref):
    name = _safe_name(ref.get("filename") or ref.get("safe_title"))
    suffix = Path(name).suffix.lower()
    return suffix if valid_attachment_suffix(suffix) else ".bin"


def attachment_source(resolver, native, ref):
    """Require an exact digest in an authenticated owner's bounded, dated folders."""
    from .wechat_live_media import _MAX_FILE, _stream

    digest = _checksum(ref.get("checksum_md5"))
    size = ref.get("byte_size")
    peer = ref.get("peer_id")
    stamp = ref.get("unix_timestamp")
    label = ref.get("filename") or ref.get("safe_title")
    name = _safe_name(label)
    if (
        ref.get("kind") != "file" or ref.get("variant", "original") != "original"
        or not digest or (label and not name)
        or not isinstance(native, Path) or native.parent != resolver.modern_root
        or not matches_native_account_directory(ref.get("account_id"), native.name)
        or not isinstance(peer, str) or not 0 < len(peer) <= 256 or "\0" in peer
        or type(stamp) is not int or stamp <= 0 or not (month := _month(stamp))
        or size is not None and (type(size) is not int or not 0 < size <= _MAX_FILE)
    ):
        return None
    paths = (
        native / "msg/file" / month,
        native / "cache" / month / "Message" / _md5_identifier(peer) / "FileTemp",
    )
    filename = Path(name)
    collision = re.compile(re.escape(filename.stem) + r"(?: ?\([0-9]+\))?" + re.escape(filename.suffix))
    selected = None
    probes = total = 0
    for folder in paths:
        if not resolver._directory(folder):
            continue
        entries = resolver._entries(folder, _FILE_LIMIT)
        if entries is None:
            return None
        for entry in entries:
            path = folder / entry.name
            if size is None and not (
                name and collision.fullmatch(entry.name) or path.stem.lower() == digest
            ):
                continue
            # A native cache entry may be renamed arbitrarily. Length is only
            # a prefilter for those entries, never sufficient evidence by itself.
            for candidate, state in resolver._files((path,)):
                if size is not None and state.st_size != size:
                    continue
                probes += 1
                total += state.st_size
                if probes > _MAX_PROBES or total > 2 * _MAX_FILE:
                    return None
                try:
                    _, actual, _, length = _stream(candidate)
                except (OSError, ValueError):
                    return None
                if actual != digest or length != state.st_size:
                    continue
                if selected is not None:
                    return None
                selected = candidate
    return selected
