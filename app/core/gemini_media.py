"""Cache rendered first-party Gemini images through an owned Safari session.

Code version: v1.3.1-codex.0
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import tempfile
import time
import warnings
from contextlib import closing
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qsl, urlsplit

from PIL import Image, UnidentifiedImageError

from .browser_sessions import browser_descriptors, goto_with_retry
from .cache_timing import wait_for_cache_scan
from .config import LOCAL_STORE_ROOT, CrawlConfig
from .gemini_downloader import (
    GEMINI_HOME_URL,
    GEMINI_RENDER_SETTLE_MILLISECONDS,
    GeminiConversationLink,
    _fetch_gemini_conversation_rpc_payloads,
    _normalize_gemini_rpc_timestamp,
    _prepare_gemini_page_for_rendering,
    _wait_for_gemini_ready,
    collect_gemini_conversation_links,
    inspect_gemini_bot_check,
    inspect_gemini_session,
    normalize_gemini_conversation_url,
    wait_for_gemini_bot_check_clear,
)
from .gemini_source_turns import _field, read_source_messages
from .local_media_browser import BrowserDeletionCatalog
from .safari_automation import (
    SafariAuthenticationRequiredError,
    SafariContext,
    SafariPage,
    escape_applescript_text,
)
from .state import TaskSnapshot, TaskState


GEMINI_MEDIA_RELATIVE_DIR = Path("media") / "gemini"
GEMINI_MEDIA_CATALOG_FILENAME = "catalog.json"
GEMINI_MEDIA_SCHEMA_VERSION = 1
GEMINI_MEDIA_RETRY_LIMIT = 2
GEMINI_MAX_IMAGE_PIXELS = 40_000_000
GEMINI_SUPPORTED_IMAGE_FORMATS = {
    "JPEG": ".jpg",
    "MPO": ".jpg",
    "PNG": ".png",
    "GIF": ".gif",
    "WEBP": ".webp",
}
GEMINI_VOLATILE_QUERY_RE = re.compile(
    r"(?:^|[_-])(?:token|signature|sig|expires|expiry|exp|auth|jwt|key)(?:$|[_-])"
    r"|^(?:x-amz-|x-goog-|awsaccesskeyid|policy)",
    re.IGNORECASE,
)
GEMINI_MEDIA_HOSTS = frozenset({"lh3.googleusercontent.com"})
GEMINI_PREVIEW = re.compile(r"https://lh3\.google\.com/gg/([A-Za-z0-9_-]+)(=s[0-9]{1,5}-rw)?")
GEMINI_DIRECT_IMAGE = re.compile(r"https://lh3\.googleusercontent\.com/gg/([A-Za-z0-9_-]+)")
GEMINI_IMAGE_DOCUMENT = re.compile(r"https://lh3\.googleusercontent\.com/rd-gg/[A-Za-z0-9_-]+(=s[0-9]{1,5}-rw)?")


@dataclass(frozen=True, slots=True)
class GeminiImageCandidate:
    """One rendered message image. An unresolved preview has no download URL."""

    asset_id: str
    source_url: str = field(repr=False)
    source_fingerprint: str
    conversation_id: str
    conversation_url: str
    conversation_title: str
    message_index: int
    role: str
    alt_text: str
    preview_url: str = field(default="", repr=False)
    source_size: tuple[int, int] | None = None
    legacy_id: str = ""


@dataclass(frozen=True, slots=True)
class _ImageSource:
    """Keep a rotating URL separate from the selected turn's stable image slot."""

    url: str = field(repr=False)
    fingerprint: str
    size: tuple[int, int] | None


@dataclass(frozen=True, slots=True)
class GeminiMediaSyncResult:
    """Report real downloaded image bytes separately from discovered references."""

    sessions: int = 0
    discovered_images: int = 0
    cached_images: int = 0
    downloaded_images: int = 0
    skipped_known: int = 0
    skipped_excluded: int = 0
    skipped_unsupported: int = 0
    failed_images: int = 0
    failed_sessions: int = 0
    stopped: bool = False
    skipped_size: int = 0

    @property
    def incomplete(self) -> bool:
        return self.failed_images > 0 or self.failed_sessions > 0


class GeminiMediaSizeLimitError(RuntimeError):
    """Identify a configured size skip separately from a failed image transfer."""


class GeminiMediaAccessError(RuntimeError):
    """Stop opening images if the signed-in conversation or Google handoff changes."""


def gemini_media_dir(local_store_root: Path | str = LOCAL_STORE_ROOT) -> Path:
    """Return the dedicated Gemini media directory inside the local store."""

    return Path(local_store_root).expanduser() / GEMINI_MEDIA_RELATIVE_DIR


def _require_safe_store_path(path: Path, local_store_root: Path) -> None:
    """Reject links and escapes anywhere in a Gemini media storage path."""

    path = path.expanduser().absolute()
    local_store_root = local_store_root.expanduser().absolute()
    try:
        path.relative_to(local_store_root)
    except ValueError as exc:
        raise RuntimeError("Gemini media path escapes the local store.") from exc
    for component in (path, *path.parents):
        if component.is_symlink():
            raise RuntimeError("Gemini media storage path contains a symbolic link.")
        if component == local_store_root:
            break
    for component in local_store_root.parents:
        if component.is_symlink():
            raise RuntimeError("Gemini media storage path contains a symbolic link.")
    if not path.resolve(strict=False).is_relative_to(local_store_root.resolve(strict=False)):
        raise RuntimeError("Gemini media path escapes the local store.")


def _utc_now() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _safe_gemini_image_url(value: str) -> str:
    """Admit only Gemini first-party HTTPS images; never fetch arbitrary page links."""

    candidate = str(value or "").strip()
    try:
        parsed = urlsplit(candidate)
        port = parsed.port
    except ValueError:
        return ""
    if (
        parsed.scheme.lower() != "https"
        or not parsed.hostname
        or parsed.hostname.lower() not in GEMINI_MEDIA_HOSTS
        or port not in {None, 443}
        or parsed.username is not None
        or parsed.password is not None
        or not parsed.path.startswith("/")
    ):
        return ""
    return candidate


def _image_fingerprint(source_url: str) -> str:
    """Ignore expiring signatures while retaining stable first-party asset IDs."""

    parsed = urlsplit(source_url)
    stable_query = sorted(
        (key.lower(), value)
        for key, value in parse_qsl(parsed.query, keep_blank_values=False)
        if not GEMINI_VOLATILE_QUERY_RE.search(key)
    )
    identity = json.dumps(
        [parsed.hostname.lower(), parsed.path, stable_query],
        separators=(",", ":"),
    )
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()


def _gemini_image_sources(
    payloads: list[list[Any]], conversation_id: str,
) -> dict[tuple[str, str], _ImageSource]:
    """Index only attachment fields and the selected reply in the requested conversation."""
    sources: dict[tuple[str, str], _ImageSource] = {}
    rows = _field(payloads, 0, 0)
    if len(payloads) != 1 or not isinstance(rows, list):
        return sources

    def items(value: Any, *indices: int) -> list[Any]:
        values = _field(value, *indices)
        return values if isinstance(values, list) else []

    def add(role: str, record: Any, position: tuple[Any, ...]) -> None:
        url = _field(record, 3)
        match = GEMINI_DIRECT_IMAGE.fullmatch(url) if isinstance(url, str) else None
        if not match:
            return
        dimensions = items(record, 15)[:2]
        size = None
        if len(dimensions) == 2 and all(type(n) is int and n > 0 for n in dimensions):
            size = (dimensions[0], dimensions[1])
        fingerprint = ""
        if position and isinstance(turn, str) and turn:
            identity = json.dumps([owner, turn, role, *position], separators=(",", ":"))
            fingerprint = hashlib.sha256(identity.encode()).hexdigest()
        key = role, match[1]
        if fingerprint or key not in sources:
            sources[key] = _ImageSource(url, fingerprint, size)

    owner = f"c_{conversation_id}"
    gallery = {
        _field(image, 0, 3, 3)
        for group in items(payloads, 0, 3, 0)
        for image in items(group, 0)
        if isinstance(_field(image, 0, 3, 3), str)
    }
    for row in rows:
        if _field(row, 0, 0) != owner or _field(row, 1, 0) not in (None, "", owner):
            return {}
        turn = _field(row, 0, 1)
        # Context copies in field 4 do not establish a new owner or change the original slot.
        for group, attachment in enumerate(items(row, 2, 0, 4)):
            for index, upload in enumerate(items(attachment, 3)):
                add("user", upload, (group, index))
            for upload in items(attachment, 4):
                add("user", upload, ())
        choice = _field(row, 3, 3)
        if not isinstance(choice, str) or not choice:
            continue
        replies = items(row, 3, 0)
        selected = [reply for reply in replies if _field(reply, 0) == choice]
        if len(selected) != 1:
            continue
        for slot in (7, 45):
            for group, images in enumerate(items(selected[0], 12, slot)):
                if not isinstance(images, list):
                    continue
                for index, image in enumerate(images):
                    record = _field(image, 0, 3) if slot == 7 else _field(image, 0)
                    add("assistant", record, (choice, slot, group, index))
        # Older single-reply turns keep generated images in both the response and gallery.
        if len(replies) == 1 and not any(items(selected[0], 12, s) for s in (7, 45)):
            for group, part in enumerate(items(row, 3, 12, 0, 0)):
                for index, image in enumerate(items(part, 9, 0)):
                    record = _field(image, 0, 3)
                    url = _field(record, 3)
                    if isinstance(url, str) and url in gallery:
                        add("assistant", record, (choice, "gallery", group, index))
    return sources


def _candidate_from_rendered_image(
    raw: dict[str, Any],
    conversation: GeminiConversationLink,
    sources: dict[tuple[str, str], _ImageSource] | None = None,
) -> GeminiImageCandidate | None:
    rendered_url = str(raw.get("source_url") or "")
    preview = GEMINI_PREVIEW.fullmatch(rendered_url)
    source_url = _safe_gemini_image_url(rendered_url)
    if not source_url and not preview:
        return None
    try:
        message_index = int(raw.get("message_index"))
        image_index = int(raw.get("image_index"))
    except (TypeError, ValueError):
        return None
    if message_index < 0 or image_index < 0:
        return None
    role = str(raw.get("role") or "").strip().lower()
    if role not in {"user", "assistant"}:
        return None
    source = None
    if preview:
        # A rendered preview needs an independent match in the selected conversation.
        source = (sources or {}).get((role, preview[1]))
        source_url = source.url if source else ""
    source_fingerprint = _image_fingerprint(source_url or rendered_url)
    identity = f"{conversation.conversation_id}:{message_index}:{image_index}:{source_fingerprint}"
    asset_id = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:24]
    legacy_id = ""
    if source and source.fingerprint:
        legacy_id = asset_id
        source_fingerprint = source.fingerprint
        asset_id = source_fingerprint[:24]
    return GeminiImageCandidate(
        asset_id=asset_id,
        source_url=source_url,
        source_fingerprint=source_fingerprint,
        conversation_id=conversation.conversation_id,
        conversation_url=conversation.url,
        conversation_title=conversation.title,
        message_index=message_index,
        role=role,
        alt_text=str(raw.get("alt_text") or "").strip()[:500],
        preview_url=rendered_url if preview else "",
        source_size=source.size if source else None,
        legacy_id=legacy_id,
    )


def _conversation_image_sources(
    page: SafariPage, conversation: GeminiConversationLink, should_stop: Callable[[], bool] | None,
) -> dict[tuple[str, str], _ImageSource]:
    """Use the existing Gemini cursor and ancestry checks for multi-page conversations."""
    stopped = should_stop or (lambda: False)
    first = _fetch_gemini_conversation_rpc_payloads(page, conversation, should_stop=should_stop)
    if not _field(first, 0, 1):
        return _gemini_image_sources(first, conversation.conversation_id)
    sources: dict[tuple[str, str], _ImageSource] = {}

    def fetch(cursor: str | None) -> list[list[Any]]:
        if cursor is None:
            payloads = first
        else:
            if stopped() or inspect_gemini_bot_check(page).get("detected") is not False:
                raise GeminiMediaAccessError("Could not verify Gemini access before reading earlier turns.")
            payloads = _fetch_gemini_conversation_rpc_payloads(
                page, conversation, cursor=cursor, should_stop=should_stop,
            )
        sources.update(_gemini_image_sources(payloads, conversation.conversation_id))
        return payloads

    read_source_messages(conversation.conversation_id, fetch, _normalize_gemini_rpc_timestamp, stopped)
    return sources


def discover_gemini_rendered_images(
    page: Any,
    conversation: GeminiConversationLink,
    *,
    should_stop: Callable[[], bool] | None = None,
) -> tuple[list[GeminiImageCandidate], int]:
    """Inspect loaded message bodies only; skip avatars, external URLs, blobs, and links."""

    payload = page.evaluate(
        r"""() => {
            const images = [];
            const user = 'user-query, section[data-test-id="user-query"]';
            const messages = user + ', model-response, section[data-test-id="model-response"]';
            /* A section may wrap a legacy element. Count each message once to keep asset IDs stable. */
            const containers = [...document.querySelectorAll(messages)]
                .filter(element => !element.parentElement?.closest(messages));
            containers.forEach((container, messageIndex) => {
                const role = container.matches(user) ? 'user' : 'assistant';
                [...container.querySelectorAll('img')].forEach((image, imageIndex) => {
                    /* Generated images can sit inside zoom buttons; exclude only avatar roots. */
                    if (image.closest('.avatar, .profile-picture, .bot-logo, .user-avatar')) return;
                    images.push({
                        source_url: String(image.currentSrc || image.src || ''),
                        alt_text: String(image.getAttribute('alt') || ''),
                        message_index: messageIndex,
                        image_index: imageIndex,
                        role,
                    });
                });
            });
            return { href: location.href, message_count: containers.length, images };
        }"""
    )
    if (
        not isinstance(payload, dict)
        or not isinstance(payload.get("images"), list)
        or not isinstance(payload.get("message_count"), int)
        or payload["message_count"] <= 0
    ):
        raise RuntimeError("Gemini did not expose rendered message containers for media inspection.")
    candidates: dict[str, GeminiImageCandidate] = {}
    sources: dict[tuple[str, str], _ImageSource] | None = None
    unsupported = 0
    for raw in payload["images"]:
        if not isinstance(raw, dict):
            unsupported += 1
            continue
        if sources is None and GEMINI_PREVIEW.fullmatch(str(raw.get("source_url") or "")):
            if should_stop and should_stop():
                break
            if normalize_gemini_conversation_url(str(payload.get("href") or "")) != conversation.url:
                raise RuntimeError("Gemini media inspection reached a different conversation.")
            sources = _conversation_image_sources(page, conversation, should_stop)
            if should_stop and should_stop():
                break
        candidate = _candidate_from_rendered_image(raw, conversation, sources)
        if candidate is None:
            unsupported += 1
            continue
        candidates.setdefault(candidate.asset_id, candidate)
    return list(candidates.values()), unsupported


def _validated_image_extension(
    content: bytes, expected_size: tuple[int, int] | None = None,
) -> str:
    """Decode the complete image before assigning a local raster extension."""

    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(content)) as image:
                if expected_size is not None and image.size != expected_size:
                    return ""
                if image.width * image.height > GEMINI_MAX_IMAGE_PIXELS:
                    return ""
                image_format = str(image.format or "").upper()
                image.verify()
            extension = GEMINI_SUPPORTED_IMAGE_FORMATS.get(image_format, "")
            if not extension:
                return ""
            with Image.open(io.BytesIO(content)) as image:
                image.load()
                if image_format == "MPO":
                    # Some HDR JPEGs carry a second, lower-resolution gain map.
                    # Validate both frames and retain the original container bytes.
                    if image.n_frames != 2 or not content.endswith(b"\xff\xd9"):
                        return ""
                    width, height = image.size
                    image.seek(1)
                    if (
                        image.mode != "L" or image.width > width or image.height > height
                        or width * height + image.width * image.height > GEMINI_MAX_IMAGE_PIXELS
                    ):
                        return ""
                    image.load()
            return extension
    except (
        EOFError,
        IndexError,
        OSError,
        SyntaxError,
        UnidentifiedImageError,
        ValueError,
        Image.DecompressionBombWarning,
        Image.DecompressionBombError,
    ):
        return ""


class GeminiMediaCatalog:
    """Persist image provenance atomically without storing signed download URLs."""

    def __init__(self, root: Path) -> None:
        self.root = root.expanduser().absolute()
        self.local_store_root = self.root.parent.parent
        self.path = self.root / GEMINI_MEDIA_CATALOG_FILENAME
        self._records: dict[str, dict[str, Any]] = {}
        self._present_ids: set[str] = set()
        self._verified_signatures: dict[str, tuple[int, int, int, int, int]] = {}
        _require_safe_store_path(self.path, self.local_store_root)
        if self.path.exists():
            payload = json.loads(self.path.read_text(encoding="utf-8"))
            if (
                not isinstance(payload, dict)
                or payload.get("schema_version") != GEMINI_MEDIA_SCHEMA_VERSION
                or not isinstance(payload.get("assets"), list)
            ):
                raise RuntimeError("Gemini media catalog has an unsupported or invalid schema.")
            for raw in payload["assets"]:
                if not isinstance(raw, dict):
                    raise RuntimeError("Gemini media catalog contains an invalid asset record.")
                asset_id = str(raw.get("asset_id") or "")
                relative_path = str(raw.get("relative_path") or "")
                if (
                    not re.fullmatch(r"[0-9a-f]{24}", asset_id)
                    or not re.fullmatch(r"img_[0-9a-f]{24}\.(?:jpg|png|gif|webp)", relative_path)
                    or relative_path != f"img_{asset_id}{Path(relative_path).suffix}"
                ):
                    raise RuntimeError("Gemini media catalog contains an unsafe asset path.")
                self._records[asset_id] = dict(raw)
            self._present_ids = {
                asset_id
                for asset_id, record in self._records.items()
                if self._cached_record(record)
            }

    def _cached_record(self, record: dict[str, Any]) -> bool:
        path = self.root / str(record["relative_path"])
        _require_safe_store_path(path, self.local_store_root)
        try:
            return (
                path.is_file()
                and int(record.get("content_bytes") or 0) > 0
                and path.stat().st_size == int(record.get("content_bytes") or 0)
            )
        except (OSError, TypeError, ValueError):
            return False

    @property
    def cached_count(self) -> int:
        return len(self._present_ids)

    @property
    def takeout_count(self) -> int:
        """Count only present files explicitly attributed to Google Takeout."""
        count = 0
        for asset_id in self._present_ids:
            provenance = self._records[asset_id].get("import_provenance")
            if isinstance(provenance, dict) and provenance.get("source_kind") == "google_takeout":
                count += 1
        return count

    def contains(self, candidate: GeminiImageCandidate) -> bool:
        record = self._records.get(candidate.asset_id)
        if record is None and candidate.legacy_id and candidate.legacy_id in self._records:
            return self.contains(replace(
                candidate, asset_id=candidate.legacy_id, legacy_id="",
                source_fingerprint=_image_fingerprint(candidate.source_url),
            ))
        if (
            not record
            or record.get("source_fingerprint") != candidate.source_fingerprint
            or candidate.asset_id not in self._present_ids
        ):
            return False
        if not self._cached_record(record):
            self._present_ids.discard(candidate.asset_id)
            self._verified_signatures.pop(candidate.asset_id, None)
            return False
        path = self.root / str(record["relative_path"])
        stat_result = path.stat()
        signature = (
            stat_result.st_dev,
            stat_result.st_ino,
            stat_result.st_size,
            stat_result.st_mtime_ns,
            stat_result.st_ctime_ns,
        )
        if self._verified_signatures.get(candidate.asset_id) == signature:
            return True
        if hashlib.sha256(path.read_bytes()).hexdigest() == str(record.get("content_sha256") or ""):
            self._verified_signatures[candidate.asset_id] = signature
            return True
        self._present_ids.discard(candidate.asset_id)
        self._verified_signatures.pop(candidate.asset_id, None)
        return False

    def register(
        self,
        candidate: GeminiImageCandidate,
        *,
        relative_path: str,
        content: bytes,
    ) -> None:
        if not re.fullmatch(r"img_[0-9a-f]{24}\.(?:jpg|png|gif|webp)", relative_path):
            raise RuntimeError("Gemini media asset path is invalid.")
        if relative_path != f"img_{candidate.asset_id}{Path(relative_path).suffix}":
            raise RuntimeError("Gemini media asset path does not match its identity.")
        path = self.root / relative_path
        _require_safe_store_path(path, self.local_store_root)
        self._records[candidate.asset_id] = {
            "asset_id": candidate.asset_id,
            "relative_path": relative_path,
            "media_kind": "image",
            "conversation_id": candidate.conversation_id,
            "conversation_url": candidate.conversation_url,
            "conversation_title": candidate.conversation_title,
            "message_index": candidate.message_index,
            "role": candidate.role,
            "alt_text": candidate.alt_text,
            "source_fingerprint": candidate.source_fingerprint,
            "content_sha256": hashlib.sha256(content).hexdigest(),
            "content_bytes": len(content),
            "cached_at": _utc_now(),
        }
        self.save()
        self._present_ids.add(candidate.asset_id)
        stat_result = path.stat()
        self._verified_signatures[candidate.asset_id] = (
            stat_result.st_dev,
            stat_result.st_ino,
            stat_result.st_size,
            stat_result.st_mtime_ns,
            stat_result.st_ctime_ns,
        )

    def save(self) -> None:
        _require_safe_store_path(self.root, self.local_store_root)
        self.root.mkdir(parents=True, exist_ok=True)
        _require_safe_store_path(self.path, self.local_store_root)
        payload = {
            "schema_version": GEMINI_MEDIA_SCHEMA_VERSION,
            "assets": sorted(self._records.values(), key=lambda row: row["asset_id"]),
        }
        handle = tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=self.root,
            prefix=".catalog.",
            suffix=".tmp",
            delete=False,
        )
        try:
            with handle:
                json.dump(payload, handle, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                handle.flush()
                os.fsync(handle.fileno())
            _require_safe_store_path(self.path, self.local_store_root)
            os.replace(handle.name, self.path)
        finally:
            Path(handle.name).unlink(missing_ok=True)


def build_gemini_media_initial_snapshot(
    version: str,
    local_store_root: Path | str = LOCAL_STORE_ROOT,
) -> TaskSnapshot:
    """Report local inventory without attributing it to a Safari scan."""

    catalog = GeminiMediaCatalog(gemini_media_dir(local_store_root))
    count = catalog.cached_count
    takeout = catalog.takeout_count
    inventory = f"Local cache contains {count:,} image{'s' if count != 1 else ''}"
    if takeout:
        inventory += f", including {takeout:,} from Google Takeout"
    return TaskSnapshot(
        version=version,
        account_name="Gemini",
        output_dir=str(catalog.root),
        progress_unit="images",
        performance_metrics={"content_mode": "media"},
        downloaded_posts=count,
        downloaded_tweets=count,
        downloaded_images=count,
        message=f"{inventory}. No Safari scan results are available.",
    )


def _rendered_preview_size(
    page: SafariPage, candidate: GeminiImageCandidate, should_stop: Callable[[], bool],
) -> tuple[int, int]:
    """Authorize only a loaded preview that still belongs to the signed-in conversation."""
    preview = GEMINI_PREVIEW.fullmatch(candidate.preview_url)
    source = GEMINI_DIRECT_IMAGE.fullmatch(candidate.source_url)
    if not preview or not source or preview[1] != source[1]:
        raise RuntimeError("Gemini could not verify the image reference.")
    if inspect_gemini_bot_check(page).get("detected") is not False:
        raise GeminiMediaAccessError("Could not confirm that Gemini is clear of verification prompts.")
    session = inspect_gemini_session(page)
    if (
        session.get("signedOut") or session.get("unsupportedRegion") or session.get("serviceUnavailable")
        or not session.get("accountLabel")
        or normalize_gemini_conversation_url(session.get("href", "")) != candidate.conversation_url
    ):
        raise GeminiMediaAccessError("The authenticated Gemini conversation is no longer available.")
    script = r"""({url, role, conversation}) => {
            if (location.origin + location.pathname.replace(/\/$/, '') !== conversation) return null;
            const selector = role === 'user' ? 'user-query, section[data-test-id="user-query"]'
                : 'model-response, section[data-test-id="model-response"]';
            const img = [...document.images].find(node => node.closest(selector)
                && (node.currentSrc || node.src) === url);
            if (img && !img.complete) return 'loading';
            return img ? [img.naturalWidth, img.naturalHeight] : null;
        }"""
    params = {"url": candidate.preview_url, "role": candidate.role, "conversation": candidate.conversation_url}
    deadline = time.monotonic() + 10
    size = page.evaluate(script, params)
    while size == "loading" and time.monotonic() < deadline and not should_stop():
        page.wait_for_timeout(350)
        size = page.evaluate(script, params)
    if (
        not isinstance(size, list) or len(size) != 2
        or not all(type(n) is int and n > 0 for n in size)
        or size[0] * size[1] > GEMINI_MAX_IMAGE_PIXELS
    ):
        raise RuntimeError("Gemini did not expose a loaded preview of a supported size.")
    return size[0], size[1]


def _source_rendition(
    candidate: GeminiImageCandidate, preview_size: tuple[int, int],
) -> tuple[int, int] | None:
    """Predict the full image document from the matched Google record, independently of the tab."""
    preview = GEMINI_PREVIEW.fullmatch(candidate.preview_url)
    if not preview or not candidate.source_size:
        return None
    if preview[2]:
        bound = int(preview[2][2:-3])
    elif candidate.role == "user":
        # The unsuffixed upload preview is served with a 512-pixel long edge.
        bound = 512
    else:
        return None
    width, height = candidate.source_size
    longest = max(width, height)
    w, h = preview_size
    # Responsive previews can differ by one pixel after rounding the shorter edge.
    if abs(w * height - h * width) > longest:
        return None
    target = min(bound, longest)
    size = ((width * target + longest // 2) // longest, (height * target + longest // 2) // longest)
    if size[0] < w or size[1] < h or size[0] * size[1] > GEMINI_MAX_IMAGE_PIXELS:
        return None
    return size


def _safari_image_document(
    viewer: SafariPage, candidate: GeminiImageCandidate, size: tuple[int, int], should_stop: Callable[[], bool],
) -> tuple[str, tuple[int, int]]:
    """Wait for Safari's native image viewer to commit the signed Google image document."""
    preview_url = candidate.preview_url
    preview = GEMINI_PREVIEW.fullmatch(preview_url)
    if not preview or should_stop():
        raise RuntimeError("Gemini image navigation was canceled or invalid.")
    # Let Safari handle the Google account handoff. The byte transfer still rejects redirects.
    viewer._run_in_window(
        'if (URL of targetTab) is not "about:blank" then error "Expected a new image tab."\n'
        f'set URL of targetTab to "{escape_applescript_text(preview_url)}"',
        reveal_tab=True, retry_transient=False,
    )
    deadline = time.monotonic() + 25
    while time.monotonic() < deadline and not should_stop():
        viewer.wait_for_timeout(250)
        if should_stop():
            break
        url = viewer.url
        if url in ("", "about:blank", preview_url):
            continue
        target = GEMINI_IMAGE_DOCUMENT.fullmatch(url)
        if not target or target[1] != preview[2]:
            raise GeminiMediaAccessError("Gemini opened an unexpected image destination.")
        # Safari may publish the new tab URL before switching away from the previous document.
        document = viewer.evaluate("""() => {
            const img = document.images[0];
            return {
                url: location.href, ready: document.readyState, mime: document.contentType,
                image: document.images.length === 1 && img.src === location.href && img.complete,
                width: img?.naturalWidth, height: img?.naturalHeight
            };
        }""")
        if not isinstance(document, dict) or document.get("url") != url or document.get("ready") != "complete":
            continue
        if document.get("mime") not in ("image/jpeg", "image/png", "image/gif", "image/webp"):
            raise GeminiMediaAccessError("Safari did not open a supported Gemini image document.")
        actual = document.get("width"), document.get("height")
        if document.get("image") is not True or actual not in (size, _source_rendition(candidate, size)):
            raise RuntimeError("Safari did not confirm the expected Gemini image.")
        if viewer.url != url:
            raise GeminiMediaAccessError("The Gemini image destination changed.")
        return url, actual
    raise RuntimeError("Gemini image navigation stopped or timed out.")


def _download_gemini_image(
    page: Any,
    catalog: GeminiMediaCatalog,
    candidate: GeminiImageCandidate,
    should_stop: Callable[[], bool],
    max_bytes: int,
) -> bool:
    """Save one authenticated first-party image only after full byte validation."""

    if catalog.contains(candidate):
        return False
    if not _safe_gemini_image_url(candidate.source_url):
        raise RuntimeError("Gemini did not supply a direct image URL.")
    if max_bytes <= 0:
        raise ValueError("Gemini media downloads require a positive byte limit.")
    partial_dir = catalog.root / ".partial"
    partial_path = partial_dir / f"{candidate.asset_id}.part"
    _require_safe_store_path(partial_dir, catalog.local_store_root)
    partial_dir.mkdir(parents=True, exist_ok=True)
    _require_safe_store_path(partial_path, catalog.local_store_root)
    try:
        expected_size = None
        try:
            if candidate.preview_url:
                expected_size = _rendered_preview_size(page, candidate, should_stop)
                if should_stop():
                    raise RuntimeError("Gemini image download stopped.")
                viewer = page.context.new_page()
                if (
                    viewer.context is not page.context
                    or viewer.window_id != page.window_id
                    or viewer.tab_index == page.tab_index
                ):
                    raise RuntimeError("Gemini requires a separate task-owned image tab.")
                with closing(viewer):
                    url, expected_size = _safari_image_document(viewer, candidate, expected_size, should_stop)
                    content_type, _resumed = viewer.download_to_path(
                        url, partial_path, should_stop, max_bytes=max_bytes, reject_redirects=True,
                    )
            else:
                content_type, _resumed = page.download_to_path(
                    candidate.source_url, partial_path, should_stop, max_bytes=max_bytes, reject_redirects=True,
                )
        except RuntimeError as exc:
            if max_bytes > 0 and re.fullmatch(
                r"(?:Safari media request failed: )?Safari media exceeds the "
                r"(?:configured|[\d,]+-byte) cache limit\.",
                str(exc),
            ):
                raise GeminiMediaSizeLimitError(
                    "Gemini image exceeded the configured media size limit."
                ) from exc
            raise
        _require_safe_store_path(partial_path, catalog.local_store_root)
        size = partial_path.stat().st_size
        if size <= 0:
            raise RuntimeError("Gemini returned an empty image response.")
        if size > max_bytes:
            raise GeminiMediaSizeLimitError("Gemini image exceeded the configured media size limit.")
        if str(content_type or "").lower().startswith(("text/", "application/json")):
            raise RuntimeError("Gemini returned a non-image response.")
        content = partial_path.read_bytes()
        extension = _validated_image_extension(content, expected_size)
        if not extension:
            raise RuntimeError("Gemini returned an unsupported or incomplete raster image.")
        relative_path = f"img_{candidate.asset_id}{extension}"
        destination = catalog.root / relative_path
        _require_safe_store_path(destination, catalog.local_store_root)
        os.replace(partial_path, destination)
        catalog.register(candidate, relative_path=relative_path, content=content)
        return True
    finally:
        _require_safe_store_path(partial_path, catalog.local_store_root)
        partial_path.unlink(missing_ok=True)


def sync_gemini_media(
    state: TaskState,
    config: CrawlConfig,
    should_stop: Callable[[], bool],
    local_store_root: Path | str = LOCAL_STORE_ROOT,
) -> GeminiMediaSyncResult:
    """Cache real rendered Gemini image files from a task-owned Safari window."""

    descriptor = browser_descriptors(config).get(config.gemini_browser)
    if descriptor is None:
        raise RuntimeError(f"Unsupported Gemini browser: {config.gemini_browser}")
    if descriptor.engine != "safari":
        raise RuntimeError("Gemini rendered-image cache currently requires Safari.")

    catalog = GeminiMediaCatalog(gemini_media_dir(local_store_root))
    deletion_catalog = BrowserDeletionCatalog(catalog.local_store_root)
    state.update(
        phase="collecting",
        progress_unit="images",
        account_name="Gemini",
        output_dir=str(catalog.root),
        downloaded_posts=catalog.cached_count,
        downloaded_tweets=catalog.cached_count,
        downloaded_images=catalog.cached_count,
        message="Opening authenticated Gemini messages to discover rendered images...",
    )
    state.append_event("Gemini Media caches supported first-party raster images rendered in message bodies.")

    discovered_images = 0
    downloaded_images = 0
    skipped_known = 0
    skipped_excluded = 0
    skipped_unsupported = 0
    skipped_size = 0
    failed_images = 0
    failed_sessions = 0
    processed_images = 0
    processed_sessions = 0
    stopped = False
    with SafariContext(GEMINI_HOME_URL, lock_blocking=False) as context:
        page = context.primary_page
        if should_stop():
            stopped = True
            conversations: list[GeminiConversationLink] = []
        else:
            conversations = collect_gemini_conversation_links(page, config, should_stop, state)
            stopped = should_stop()
            if not conversations and not stopped:
                raise RuntimeError(
                    "Gemini media discovery returned no rendered sessions. "
                    "The authenticated Chats page may not have loaded."
                )
            if not stopped:
                state.update(
                    phase="downloading",
                    discovered_tweets=len(conversations),
                    discovery_complete=False,
                    message=f"Found {len(conversations):,} Gemini sessions; caching rendered images...",
                )
                state.append_event(f"Found {len(conversations):,} Gemini sessions in Safari.")

        for index, conversation in enumerate(conversations, start=1):
            if should_stop():
                stopped = True
                break
            if index > 1 and wait_for_cache_scan(
                config.cache_scan_wait("gemini", "media"), should_stop
            ):
                stopped = True
                break
            try:
                goto_with_retry(
                    page, conversation.url, attempts=2, timeout_ms=90_000, should_stop=should_stop
                )
                if should_stop():
                    stopped = True
                    break
                page.wait_for_timeout(GEMINI_RENDER_SETTLE_MILLISECONDS)
                _prepare_gemini_page_for_rendering(page)
                if not wait_for_gemini_bot_check_clear(page, state, should_stop, "downloading"):
                    stopped = True
                    break
                _wait_for_gemini_ready(page)
                candidates, unsupported = discover_gemini_rendered_images(
                    page, conversation, should_stop=should_stop,
                )
            except GeminiMediaAccessError:
                raise
            except Exception as exc:
                if should_stop():
                    stopped = True
                    break
                failed_sessions += 1
                state.update(failed_tweets=failed_images + failed_sessions)
                state.append_event(
                    f"Failed to inspect Gemini session {index:,}/{len(conversations):,}: "
                    f"{type(exc).__name__}."
                )
                continue
            processed_sessions += 1
            skipped_unsupported += unsupported
            discovered_images += len(candidates)
            state.update(
                discovered_images=discovered_images,
                queued_tweets=discovered_images,
                processed_tweets=processed_images,
                downloaded_images=catalog.cached_count,
                failed_tweets=failed_images + failed_sessions,
            )
            for candidate in candidates:
                if should_stop():
                    stopped = True
                    break
                if deletion_catalog.is_excluded("gemini", candidate.asset_id) or (
                    candidate.legacy_id and deletion_catalog.is_excluded("gemini", candidate.legacy_id)
                ):
                    skipped_excluded += 1
                    processed_images += 1
                    state.update(
                        processed_tweets=processed_images,
                        skipped_tweets=skipped_known + skipped_excluded + skipped_size,
                    )
                    continue
                if catalog.contains(candidate):
                    skipped_known += 1
                    processed_images += 1
                    state.update(
                        processed_tweets=processed_images,
                        skipped_tweets=skipped_known + skipped_excluded + skipped_size,
                    )
                    continue
                last_error: Exception | None = None
                attempts = GEMINI_MEDIA_RETRY_LIMIT if candidate.source_url and not candidate.preview_url else 1
                for _attempt in range(attempts):
                    try:
                        if _download_gemini_image(
                            page,
                            catalog,
                            candidate,
                            should_stop,
                            config.max_media_file_size_bytes,
                        ):
                            downloaded_images += 1
                        last_error = None
                        break
                    except (SafariAuthenticationRequiredError, GeminiMediaAccessError):
                        raise
                    except GeminiMediaSizeLimitError:
                        skipped_size += 1
                        last_error = None
                        state.append_event(
                            f"Skipped Gemini image {candidate.asset_id} above the "
                            f"{config.max_media_file_size_mib:,} MiB cache limit."
                        )
                        break
                    except Exception as exc:
                        last_error = exc
                        if should_stop():
                            stopped = True
                            break
                if last_error is not None and not stopped:
                    failed_images += 1
                    state.append_event(
                        f"Failed Gemini image {candidate.asset_id} in session "
                        f"{index:,}/{len(conversations):,}: {type(last_error).__name__}."
                    )
                processed_images += 1
                state.update(
                    processed_tweets=processed_images,
                    downloaded_posts=catalog.cached_count,
                    downloaded_tweets=catalog.cached_count,
                    downloaded_images=catalog.cached_count,
                    skipped_tweets=skipped_known + skipped_excluded + skipped_size,
                    failed_tweets=failed_images + failed_sessions,
                )
            if stopped:
                break

    stopped = stopped or should_stop()
    result = GeminiMediaSyncResult(
        sessions=processed_sessions,
        discovered_images=discovered_images,
        cached_images=catalog.cached_count,
        downloaded_images=downloaded_images,
        skipped_known=skipped_known,
        skipped_excluded=skipped_excluded,
        skipped_unsupported=skipped_unsupported,
        failed_images=failed_images,
        failed_sessions=failed_sessions,
        stopped=stopped,
        skipped_size=skipped_size,
    )
    message = (
        f"{'Stopped' if stopped else 'Finished'} Gemini rendered-image cache after "
        f"{processed_sessions:,}/{len(conversations):,} sessions: "
        f"{discovered_images:,} eligible images, {downloaded_images:,} new files, "
        f"{skipped_known:,} already cached, {skipped_excluded:,} excluded by deletion, "
        f"{skipped_size:,} over the size limit, "
        f"{skipped_unsupported:,} unsupported references, "
        f"{failed_images + failed_sessions:,} failures; {result.cached_images:,} recorded files present. "
        "Other attachments and videos are outside this image-only mode."
    )
    state.update(
        phase="stopped" if stopped else ("failed" if result.incomplete else "completed"),
        discovered_tweets=len(conversations),
        discovery_complete=not stopped,
        discovered_images=discovered_images,
        queued_tweets=discovered_images,
        processed_tweets=processed_images,
        downloaded_posts=result.cached_images,
        downloaded_tweets=result.cached_images,
        downloaded_images=result.cached_images,
        skipped_tweets=skipped_known + skipped_excluded + skipped_size,
        failed_tweets=failed_images + failed_sessions,
        performance_metrics={
            "content_mode": "media",
            "gemini_failed_images": failed_images,
            "gemini_failed_sessions": failed_sessions,
        },
        message=message,
    )
    state.append_event(message)
    return result
