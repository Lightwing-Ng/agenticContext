"""Cache routes: one registered source per page, runtime control, and status.

Every cache source shares one page contract, one start/stop contract, and one
reconciled-snapshot rule, so they are registered from one registry rather than one
route per provider. Each source registers one runtime per content mode, so its text
and media tasks start, queue, stop, and report progress independently. The snapshot
builders are module-level because the Settings page renders two of them; everything
else is request handling for this surface.

The Safari mutual-exclusion check belongs to the Agent surface, so it arrives as a
capability instead of being reimplemented here.
"""

# Code version: v1.10.5-codex.0

from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from typing import Any

from flask import (
    Blueprint,
    Flask,
    abort,
    current_app,
    jsonify,
    redirect,
    render_template,
    request,
    url_for,
)

from app.core.agent import is_loopback_address
from app.core.browser import build_browser_options, browser_descriptors
from app.core.foundation import (
    APP_VERSION,
    DEFAULT_HOST,
    DEFAULT_PORT,
    PRODUCT_NAME,
    CacheTaskCoordinator,
    TaskState,
    get_log_file_path,
    utc_now,
)
from app.core.providers import (
    OPENCLAW_SOURCE_LABELS,
    build_chatgpt_initial_snapshot,
    chatgpt_conversation_id,
    build_grok_initial_snapshot,
    chatgpt_history_counts,
    is_chatgpt_conversation_url,
    normalize_zhihu_profile_url,
    reset_chatgpt_state,
    reset_grok_state,
)
from app.core.storage import (
    ResourceReadError,
    local_file_manager_label,
    open_directory_path,
)
from app.web.public_errors import public_diagnostic_payload, public_exception_message
from app.web.cache_sources import (
    CACHE_SOURCE_VIEWS,
    LLM_CACHE_SOURCE_VIEWS,
    LLM_SWITCHER_SOURCE_VIEWS,
    MEDIA_CACHE_SOURCE_VIEWS,
    cache_source_views_for_page,
    get_cache_source_view,
)
from app.web.config_store import SavedConfigStore
from app.web.form_config import parse_form_config
from app.web.navigation import is_supported_cache_browser, normalize_cache_content_mode
from app.web.presentation import reconcile_cached_snapshot
from app.web.youtube_cache_routes import register_youtube_cache_routes


CACHE_BLUEPRINT_NAME = "cache"

# A request that names no content mode keeps the mode its source always answered with.
# Status and start differ for ChatGPT: its legacy status reports media, its form text.
STATUS_DEFAULT_CONTENT_MODES = {"x": "media", "grok": "media", "chatgpt": "media"}
START_DEFAULT_CONTENT_MODES = {"x": "media", "grok": "media"}

# All public contention copy is composed from fixed application registry labels.
_CACHE_TASK_TITLES = tuple(
    f"{source.label} · {mode.title()}"
    for source in CACHE_SOURCE_VIEWS
    for mode in source.content_modes
)
_CACHE_START_PUBLIC_ERRORS = (
    'A cache job is already running.',
    'A cache task is already running in another Cache Likes window or browser. Stop it there before starting a new task.',
    'A Claude Code history import is already running.',
    'A cache task is already running in another Cache window. Stop it there before importing Claude Code history.',
    'A Grok history sync is already running.',
    'A cache task is already running in another Cache Likes window or browser. Stop it there before starting a Grok history sync.',
    'A Zhihu answer cache is already running.',
    'A cache task is already running in another window or browser. Stop it there before starting the Zhihu answer cache.',
    'A Gemini history sync is already running.',
    'A cache task is already running in another Cache Likes window or browser. Stop it there before starting a Gemini history sync.',
    'Another Cache window is reading this OpenClaw archive.',
    'A Grok Build history import is already running.',
    'A cache task is already running in another Cache window. Stop it there before importing Grok Build history.',
    'A Grok sync is already running.',
    'A cache task is already running in another Cache Likes window or browser. Stop it there before starting a Grok sync.',
    'A Microsoft Copilot history sync is already running.',
    'A cache task is already running in another Cache window. Stop it there before starting Microsoft Copilot history sync.',
    'A ChatGPT sync is already running.',
    'A cache task is already running in another Cache Likes window or browser. Stop it there before starting a ChatGPT sync.',
    'A Claude history sync is already running.',
    'A cache task is already running in another Cache Likes window or browser. Stop it there before starting a Claude history sync.',
    'A Codex history import is already running.',
    'A cache task is already running in another Cache window. Stop it there before importing Codex history.',
) + tuple(
    f"A {label} import is already running." for label in OPENCLAW_SOURCE_LABELS.values()
) + tuple(
    f"The {title} cache is already queued." for title in _CACHE_TASK_TITLES
) + tuple(
    f"{browser} is busy with the {holder} cache. Start the {title} cache after it finishes."
    for browser in ("Safari", "Edge", "Chrome")
    for holder in _CACHE_TASK_TITLES
    for title in _CACHE_TASK_TITLES
) + tuple(
    f"The {holder} cache is still running. Start the {title} cache after it finishes."
    for holder in _CACHE_TASK_TITLES
    for title in _CACHE_TASK_TITLES
) + tuple(
    f"The shadow cloud backup is running. Start the {title} cache after it finishes."
    for title in _CACHE_TASK_TITLES
)
_ZHIHU_PROFILE_PUBLIC_ERRORS = (
    "Enter a Zhihu profile answers URL.",
    "Enter a valid Zhihu profile answers URL.",
    "Use an https://www.zhihu.com/people/<name>/answers URL.",
    "Use a Zhihu people profile or its Answers tab URL.",
    "The Zhihu profile name is not valid.",
)

_UNREADABLE_CACHE = "The saved cache is unreadable. Current totals are unavailable."

# These exact server-owned status messages tell the user how to resume a cache.
_CACHE_STATUS_PUBLIC_ERRORS = _CACHE_START_PUBLIC_ERRORS + (
    _UNREADABLE_CACHE,
    "Zhihu requires human verification. Open Zhihu in the selected browser, "
    "complete verification manually, then retry.",
    "Zhihu requires sign-in or human verification. Open the profile in the selected "
    "browser, complete verification manually, then retry.",
    "Zhihu requires sign-in or human verification before its activity history can be read.",
    "Zhihu did not expose an authenticated account in the selected browser.",
)



@dataclass(frozen=True, slots=True)
class CacheRuntimeAdapter:
    """Connect one cache source and content mode to its task runtime."""

    state: TaskState
    service: Any
    hydrate_snapshot: Callable[[], Any]


@dataclass(frozen=True, slots=True)
class CacheRouteContext:
    """The registered cache runtimes plus the stores and policy these routes need.

    ``cache_runtimes`` maps each source to its runtimes by content mode.
    """

    cache_runtimes: dict[str, dict[str, CacheRuntimeAdapter]]
    config_store: SavedConfigStore
    media_catalog: Any
    cache_task_coordinator: CacheTaskCoordinator
    reject_active_safari_agent_for_cache: Callable[[str], Any]
    external_agent_operations_enabled: Callable[[], bool]
    reject_external_agent_operation: Callable[[], Any]


def _public_cache_snapshot(
    snapshot: dict[str, Any], *, completed_events: list[str] | None = None,
) -> dict[str, Any]:
    """Keep private worker diagnostics out of the public progress/status schema."""
    fallback = "The cache task reported an error. Please try again."
    metrics = snapshot.get("performance_metrics", {})
    if isinstance(metrics, dict) and metrics.get("gemini_failed_images"):
        fallback = (
            "Gemini Media is incomplete. Safari could not retrieve or verify all images. "
            "Progress includes failed attempts. Safari must verify each image before saving it."
        )
    elif isinstance(metrics, dict) and metrics.get("gemini_failed_sessions"):
        fallback = (
            "Gemini Media is incomplete. Safari could not inspect all conversations. "
            "Existing files were preserved."
        )
    elif (
        isinstance(metrics, dict)
        and metrics.get("status") == "incomplete"
        and metrics.get("sync_complete") is False
    ):
        fallback = (
            "Full history completeness is no longer verified. "
            "Run the cache again to verify the archive."
        )
    public = public_diagnostic_payload(
        snapshot, fallback=fallback, allowed=_CACHE_STATUS_PUBLIC_ERRORS,
        operation="read cache status",
    )
    if snapshot.get("last_error") or snapshot.get("phase") == "failed":
        public["message"] = public.get("last_error") or fallback
        # A later inventory warning does not erase a completed task's history.
        # Actual worker-failure events remain in the private runtime/server log.
        public["recent_events"] = (
            list(completed_events) if completed_events is not None else [public["message"]]
        )
    return public


def resolve_cache_runtime(
    context: CacheRouteContext,
    source_key: str,
    content_mode: str | None = None,
    *,
    defaults: dict[str, str] = STATUS_DEFAULT_CONTENT_MODES,
) -> tuple[str, CacheRuntimeAdapter]:
    """Return the content mode and runtime that answer one source request."""
    runtimes = context.cache_runtimes.get(source_key)
    if not runtimes:
        raise KeyError(source_key)
    requested_mode = str(content_mode or "").strip().lower()
    if requested_mode in runtimes:
        return requested_mode, runtimes[requested_mode]
    default_mode = defaults.get(source_key, "text")
    if default_mode in runtimes:
        return default_mode, runtimes[default_mode]
    # A single-mode source answers every request with the runtime it has.
    return next(iter(runtimes.items()))


def build_reconciled_cache_snapshot(
    context: CacheRouteContext,
    source_key: str,
    content_mode: str | None = None,
) -> dict[str, Any]:
    """Refresh one source and content mode without discarding live task status."""
    mode, runtime = resolve_cache_runtime(
        context,
        source_key,
        content_mode or request.args.get("content_mode"),
    )
    live = runtime.state.snapshot()
    if (
        source_key == "chatgpt"
        and mode == "media"
        and live["running"]
        and live["phase"] != "queued"
    ):
        # Polling must remain responsive while a worker is reading the local store.
        # ChatGPT's hidden text metrics use that mode's own in-memory totals.
        text_runtime = context.cache_runtimes[source_key].get("text")
        if text_runtime is not None:
            text_snapshot = text_runtime.state.snapshot()
            live["cached_sessions"] = text_snapshot["downloaded_posts"]
            live["cached_messages"] = text_snapshot["downloaded_tweets"]
        return _public_cache_snapshot(live)
    try:
        hydrated = asdict(runtime.hydrate_snapshot())
    except ResourceReadError:
        live = runtime.state.snapshot()
        live["last_error"] = live["last_error"] or _UNREADABLE_CACHE
        return _public_cache_snapshot(live)
    live = runtime.state.snapshot()
    # A mode that has not run, failed, or been reset in this process has no task status
    # of its own, so the store is the whole answer.
    unstarted = (
        not live["running"]
        and live["phase"] == "idle"
        and not live["started_at"]
        and not live["last_error"]
        and not live["recent_events"]
    )
    if unstarted:
        snapshot = hydrated
    elif live["running"] and live["phase"] == "queued":
        # A queued task has not touched the store yet: keep the cached totals on its
        # page and show only that it is waiting, and for what.
        snapshot = {
            **hydrated,
            "running": True,
            "phase": live["phase"],
            "message": live["message"],
            "started_at": live["started_at"],
            "recent_events": live["recent_events"],
        }
    elif source_key == "copilot" and not live["running"]:
        # Coverage must match the archive currently on disk, even after a finished
        # task. Keep operational history while replacing stale completion proof.
        snapshot = {
            **hydrated,
            "recent_events": live["recent_events"],
            "task_failures": live["task_failures"],
            "started_at": live["started_at"] or hydrated["started_at"],
            "finished_at": live["finished_at"] or hydrated["finished_at"],
        }
    else:
        snapshot = reconcile_cached_snapshot(live, hydrated)
    if source_key == "chatgpt":
        if mode == "text":
            snapshot["cached_sessions"] = hydrated["downloaded_posts"]
            snapshot["cached_messages"] = hydrated["downloaded_tweets"]
        else:
            try:
                snapshot.update(chatgpt_history_counts(context.media_catalog.local_store_root))
            except ResourceReadError:
                snapshot["last_error"] = snapshot["last_error"] or _UNREADABLE_CACHE
    completed_events = (
        live["recent_events"]
        if source_key == "copilot"
        and live["phase"] == "finished"
        and not live["last_error"]
        else None
    )
    return _public_cache_snapshot(snapshot, completed_events=completed_events)

def build_reconciled_grok_snapshot(context: CacheRouteContext) -> dict[str, Any]:
    """Refresh Grok cache counters from disk without discarding live task status."""
    return build_reconciled_cache_snapshot(context, "grok")

def build_reconciled_grok_history_snapshot(context: CacheRouteContext) -> dict[str, Any]:
    """Refresh Grok text-history counters from disk without discarding live task status."""
    return build_reconciled_cache_snapshot(context, "grok", "text")

def build_reconciled_chatgpt_snapshot(context: CacheRouteContext) -> dict[str, Any]:
    """Refresh ChatGPT image counters from disk without discarding live task status."""
    return build_reconciled_cache_snapshot(context, "chatgpt")


def build_cache_activity(context: CacheRouteContext) -> dict[str, Any]:
    """Read active and queued task summaries without scanning caches or probing browsers."""
    phase_messages = {
        "queued": "Queued. Waiting to start.",
        "starting": "Preparing the cache task.",
        "collecting": "Discovering items to cache.",
        "downloading": "Caching items.",
        "enriching": "Completing image prompt metadata.",
        "committing": "Saving cached items.",
        "stopping": "Stopping after the current work item.",
    }
    units = {"items", "images", "conversations", "sessions", "resources", "answers"}
    task_states = context.cache_task_coordinator.task_states()
    tasks = []
    for source_key, runtimes in context.cache_runtimes.items():
        source = get_cache_source_view(source_key)
        if source is None:
            continue
        for content_mode, runtime in runtimes.items():
            snapshot = runtime.state.snapshot()
            if not snapshot["running"]:
                continue
            phase = snapshot["phase"]
            if phase not in phase_messages:
                phase = "running"
            message = phase_messages.get(phase, "Cache task in progress.")
            if phase == "queued":
                # The coordinator words this from registry labels, never from task output.
                message = task_states.get(f"{source_key}:{content_mode}", {}).get("message") or message
            unit = snapshot.get("progress_unit", "items")
            tasks.append({
                "id": f"{source_key}:{content_mode}",
                "source": source_key,
                "label": source.label,
                "content_mode": content_mode if content_mode in {"text", "media"} else "",
                "phase": phase,
                "message": message,
                "processed": max(0, int(snapshot.get("processed_tweets", 0))),
                "total": max(0, int(snapshot.get("queued_tweets", 0))),
                "unit": unit if unit in units else "items",
            })
    tasks.sort(key=lambda task: (task["phase"] == "queued", task["label"].casefold(), task["id"]))
    return {"tasks": tasks}


def cache_source_switcher_path(
    context: CacheRouteContext,
    current_source_key: str,
    target_source_key: str,
) -> str:
    """Return the canonical Cache destination for one source option."""
    target_source = get_cache_source_view(target_source_key)
    if (
        get_cache_source_view(current_source_key) is None
        or target_source is None
        or target_source.key not in context.cache_runtimes
    ):
        return ""
    view_args = request.view_args or {}
    content_mode = normalize_cache_content_mode(view_args.get("content_mode"))
    if content_mode not in target_source.content_modes:
        content_mode = target_source.content_modes[0]
    browser = str(
        view_args.get("browser")
        or getattr(context.config_store.config, target_source.browser_config_field, "")
        or ""
    ).strip().lower()
    if target_source.supported_browsers and browser not in target_source.supported_browsers:
        browser = str(
            getattr(context.config_store.config, target_source.browser_config_field, "") or ""
        ).strip().lower()
        if browser not in target_source.supported_browsers:
            browser = target_source.supported_browsers[0]
    if not target_source.show_content_mode or not is_supported_cache_browser(browser):
        return url_for(f"{CACHE_BLUEPRINT_NAME}.cache_source", source_key=target_source.key)
    return url_for(
        f"{CACHE_BLUEPRINT_NAME}.cache_source_selected",
        source_key=target_source.key,
        content_mode=content_mode,
        browser=browser,
    )

def register_cache_routes(app: Flask, context: CacheRouteContext) -> None:
    """Register the cache pages, runtime control, and status endpoints."""
    blueprint = Blueprint(CACHE_BLUEPRINT_NAME, __name__)
    app.extensions["youtube_cache_shutdown"] = register_youtube_cache_routes(
        blueprint, context.media_catalog.local_store_root, context.config_store,
        context.cache_task_coordinator,
        context.external_agent_operations_enabled, context.reject_external_agent_operation,
    )
    app.template_global("cache_source_switcher_path")(
        lambda current_source_key, target_source_key: cache_source_switcher_path(
            context, current_source_key, target_source_key
        )
    )

    @blueprint.app_context_processor
    def inject_cache_source_views() -> dict[str, Any]:
        """Expose the ordered cache registry to every dock instance."""
        return {
            "cache_sources": MEDIA_CACHE_SOURCE_VIEWS,
            "llm_cache_sources": LLM_CACHE_SOURCE_VIEWS,
            "chat_history_sources": LLM_SWITCHER_SOURCE_VIEWS,
            "product_name": PRODUCT_NAME,
            "beta_enabled": "beta" in current_app.blueprints,
        }

    def render_cache_source_page(
        source_key: str,
        *,
        content_mode: str | None = None,
        browser: str | None = None,
    ):
        """Render one source through the shared cache-page contract."""
        cache_source = get_cache_source_view(source_key)
        if cache_source is None or source_key not in context.cache_runtimes:
            abort(404)
        browser_options = build_browser_options(context.config_store.config)
        if cache_source.supported_browsers:
            browser_options = [
                option
                for option in browser_options
                if option["id"] in cache_source.supported_browsers
            ]
        available_browser_ids = {option["id"] for option in browser_options}
        requested_browser = str(browser or "").strip().lower()
        selected_browser_id = str(
            getattr(context.config_store.config, cache_source.browser_config_field, "") or ""
        )
        if requested_browser:
            if requested_browser not in available_browser_ids:
                abort(404)
            selected_browser_id = requested_browser
        cache_content_mode = normalize_cache_content_mode(
            content_mode or request.args.get("content_mode")
        )
        if cache_content_mode not in cache_source.content_modes:
            cache_content_mode = cache_source.content_modes[0]
        if cache_source.is_local:
            browser_options = []
            selected_browser_id = ""
            cache_content_mode = "text"
        selected_browser_label = next(
            (
                option["label"]
                for option in browser_options
                if option["id"] == selected_browser_id
            ),
            "Safari" if selected_browser_id == "safari" else "background browser",
        )
        return render_template(
            cache_source.template_name,
            cache_source=cache_source,
            cache_source_options=tuple(
                source
                for source in cache_source_views_for_page(source_key)
                if source.key in context.cache_runtimes
            ),
            snapshot=build_reconciled_cache_snapshot(context, source_key, cache_content_mode),
            history_snapshot=(
                build_reconciled_grok_history_snapshot(context) if source_key == "grok" else None
            ),
            saved_config=context.config_store.config,
            browser_options=browser_options,
            selected_browser_id=selected_browser_id,
            selected_browser_label=selected_browser_label,
            cache_content_mode=cache_content_mode,
            youtube_cache_loopback=is_loopback_address(request.remote_addr),
            file_manager_label=local_file_manager_label(),
            version=APP_VERSION,
            default_host=DEFAULT_HOST,
            default_port=DEFAULT_PORT,
            log_file_path=str(get_log_file_path()),
        )

    def cache_source_url(source_key: str) -> str:
        """Build the canonical page URL for one registered cache source."""
        cache_source = get_cache_source_view(source_key)
        if cache_source is None:
            return url_for(f"{CACHE_BLUEPRINT_NAME}.cache_source", source_key=source_key)
        view_args = request.view_args or {}
        content_mode = normalize_cache_content_mode(
            request.form.get("cache_content_mode")
            or request.form.get("chatgpt_content_mode")
            or request.args.get("content_mode")
            or view_args.get("content_mode")
        )
        if content_mode not in cache_source.content_modes:
            content_mode = cache_source.content_modes[0]
        browser = str(
            request.form.get(cache_source.browser_config_field)
            or view_args.get("browser")
            or getattr(context.config_store.config, cache_source.browser_config_field, "")
            or ""
        ).strip().lower()
        if cache_source.supported_browsers and browser not in cache_source.supported_browsers:
            browser = str(
                getattr(context.config_store.config, cache_source.browser_config_field, "") or ""
            ).strip().lower()
        if cache_source.show_content_mode and is_supported_cache_browser(browser):
            return url_for(
                f"{CACHE_BLUEPRINT_NAME}.cache_source_selected",
                source_key=source_key,
                content_mode=content_mode,
                browser=browser,
            )
        return url_for(f"{CACHE_BLUEPRINT_NAME}.cache_source", source_key=source_key)

    def legacy_cache_source_redirect(source_key: str):
        """Redirect a legacy cache page path while preserving its query string."""
        location = cache_source_url(source_key)
        if request.query_string:
            location = f"{location}?{request.query_string.decode('latin-1')}"
        return redirect(location)

    @blueprint.get("/cache/<source_key>")
    def cache_source(source_key: str):
        if get_cache_source_view(source_key) is None or source_key not in context.cache_runtimes:
            abort(404)
        return render_cache_source_page(source_key)

    @blueprint.get("/cache/<source_key>/<content_mode>/<browser>")
    def cache_source_selected(source_key: str, content_mode: str, browser: str):
        cache_source = get_cache_source_view(source_key)
        if (
            cache_source is None
            or source_key not in context.cache_runtimes
            or not cache_source.show_content_mode
            or content_mode not in cache_source.content_modes
            or not is_supported_cache_browser(browser)
        ):
            abort(404)
        return render_cache_source_page(
            source_key,
            content_mode=content_mode,
            browser=browser,
        )

    @blueprint.get("/")
    def index():
        return legacy_cache_source_redirect("x")

    @blueprint.get("/grok")
    def grok():
        return legacy_cache_source_redirect("grok")

    @blueprint.get("/chatgpt")
    def chatgpt():
        return legacy_cache_source_redirect("chatgpt")

    @blueprint.get("/gemini")
    def gemini():
        return legacy_cache_source_redirect("gemini")

    @blueprint.get("/claude")
    def claude():
        return legacy_cache_source_redirect("claude")

    @blueprint.get("/zhihu")
    def zhihu():
        return legacy_cache_source_redirect("zhihu")


    @blueprint.post("/api/cache/<source_key>/output-directory/open")
    def open_cache_output_directory(source_key: str):
        if not is_loopback_address(request.remote_addr):
            return jsonify({"error": "Local folders can only be opened from this computer."}), 403
        if get_cache_source_view(source_key) is None or source_key not in context.cache_runtimes:
            abort(404)

        output_directory = str(build_reconciled_cache_snapshot(context, source_key).get("output_dir") or "").strip()
        if not output_directory or output_directory == "-":
            return jsonify({"error": "The output directory is not available yet."}), 409
        try:
            open_directory_path(output_directory)
        except (OSError, ValueError) as exc:
            return jsonify({"error": public_exception_message(
                exc, fallback=f"Unable to open {local_file_manager_label()}. Please try again.",
                operation="open cache output directory",
            )}), 409
        return jsonify({"opened": True, "file_manager": local_file_manager_label()})


    def requested_form_content_mode() -> str:
        """Return the content mode a start or stop form names, if it names one."""
        return str(
            request.form.get("cache_content_mode")
            or request.form.get("chatgpt_content_mode")
            or ""
        ).strip().lower()

    def start_cache_source_runtime(source_key: str, content_mode: str | None = None):
        """Persist shared form values and start, or queue, one mode of a source."""
        cache_source = get_cache_source_view(source_key)
        if cache_source is None or source_key not in context.cache_runtimes:
            abort(404)
        content_mode, runtime = resolve_cache_runtime(
            context,
            source_key,
            content_mode or requested_form_content_mode(),
            defaults=START_DEFAULT_CONTENT_MODES,
        )
        config = parse_form_config(context.config_store.config, preserve_missing_booleans=True)
        browser_name = getattr(config, cache_source.browser_config_field, "")
        if not cache_source.is_local:
            busy_response = context.reject_active_safari_agent_for_cache(browser_name)
            if busy_response is not None:
                return busy_response
        context.config_store.replace(config)
        runtime_config = config
        if cache_source.require_browser_ready:
            descriptor = browser_descriptors(runtime_config).get(browser_name)
            if descriptor is None:
                runtime.state.finish_error(f"Unsupported {cache_source.label} browser: {browser_name}")
                return redirect(cache_source_url(source_key))
        try:
            if source_key == "grok":
                # Grok text and media are separate services; neither takes a mode.
                runtime.service.start(runtime_config)
            elif source_key == "gemini" and "gemini_recheck_sha256" in request.form:
                runtime.service.start(
                    runtime_config,
                    content_mode=content_mode,
                    recheck_checkpoint_sha256=request.form["gemini_recheck_sha256"].strip(),
                )
            elif source_key == "zhihu":
                runtime.service.start(
                    runtime_config,
                    author_url=request.form.get("zhihu_author_url", "").strip(),
                )
            else:
                runtime.service.start(runtime_config, content_mode=content_mode)
        except RuntimeError as exc:
            message = public_exception_message(
                exc, fallback="The cache task could not start. Please try again.",
                allowed=_CACHE_START_PUBLIC_ERRORS, operation="start cache task",
            )
            if runtime.service.is_running():
                runtime.state.append_event(message)
                runtime.state.update(last_error=message)
            else:
                runtime.state.finish_error(message)
        return redirect(cache_source_url(source_key))

    def stop_cache_source_runtime(source_key: str, content_mode: str | None = None):
        """Request a safe stop, or leave the queue, for one mode of a source."""
        runtimes = context.cache_runtimes.get(source_key)
        if get_cache_source_view(source_key) is None or not runtimes:
            abort(404)
        requested_mode = content_mode or requested_form_content_mode()
        if requested_mode:
            _mode, runtime = resolve_cache_runtime(
                context,
                source_key,
                requested_mode,
                defaults=START_DEFAULT_CONTENT_MODES,
            )
            runtime.service.request_stop()
        else:
            # A legacy stop names no mode, so it stops whatever this source is running.
            for runtime in runtimes.values():
                runtime.service.request_stop()
        return redirect(cache_source_url(source_key))

    @blueprint.post("/cache/<source_key>/start")
    def start_cache_source(source_key: str):
        return start_cache_source_runtime(source_key)

    @blueprint.post("/cache/<source_key>/stop")
    def stop_cache_source(source_key: str):
        return stop_cache_source_runtime(source_key)

    @blueprint.post("/start")
    def start():
        return start_cache_source_runtime("x")

    @blueprint.post("/stop")
    def stop():
        return stop_cache_source_runtime("x")

    @blueprint.post("/grok/start")
    def start_grok():
        return start_cache_source_runtime("grok")

    @blueprint.post("/grok/stop")
    def stop_grok():
        return stop_cache_source_runtime("grok")

    @blueprint.post("/cache/grok/text/start")
    def start_grok_text_history():
        return start_cache_source_runtime("grok", "text")

    @blueprint.post("/cache/grok/text/stop")
    def stop_grok_text_history():
        return stop_cache_source_runtime("grok", "text")

    @blueprint.post("/chatgpt/start")
    def start_chatgpt():
        return start_cache_source_runtime("chatgpt")

    @blueprint.post("/chatgpt/stop")
    def stop_chatgpt():
        return stop_cache_source_runtime("chatgpt")

    @blueprint.post("/gemini/start")
    def start_gemini():
        return start_cache_source_runtime("gemini")

    @blueprint.post("/gemini/stop")
    def stop_gemini():
        return stop_cache_source_runtime("gemini")

    @blueprint.post("/claude/start")
    def start_claude():
        return start_cache_source_runtime("claude")

    @blueprint.post("/claude/stop")
    def stop_claude():
        return stop_cache_source_runtime("claude")

    @blueprint.post("/chatgpt/reset")
    def reset_chatgpt():
        _mode, runtime = resolve_cache_runtime(context, "chatgpt")
        # Reset stays unavailable while either ChatGPT mode is running or queued.
        if any(entry.service.is_running() for entry in context.cache_runtimes["chatgpt"].values()):
            runtime.state.append_event("Reset skipped because a ChatGPT sync is still running.")
            runtime.state.update(last_error="Cannot reset ChatGPT state while a sync is running.")
            return redirect(cache_source_url("chatgpt"))

        result = reset_chatgpt_state(project_name=context.config_store.config.chatgpt_project_name)
        snapshot = build_chatgpt_initial_snapshot(
            APP_VERSION,
            project_name=context.config_store.config.chatgpt_project_name,
        )
        message = (
            f"Reset ChatGPT state. Removed {result.removed_media_files} image files, "
            f"{result.removed_state_files} state files, "
            f"{result.removed_partial_files} partial files."
        )
        snapshot.message = message
        snapshot.recent_events = [f"[{utc_now()}] {message}"]
        runtime.state.replace_snapshot(snapshot)
        return redirect(cache_source_url("chatgpt"))

    @blueprint.post("/grok/reset")
    def reset_grok():
        _mode, runtime = resolve_cache_runtime(context, "grok")
        if runtime.service.is_running():
            runtime.state.append_event("Reset skipped because a Grok sync is still running.")
            runtime.state.update(last_error="Cannot reset Grok state while a sync is running.")
            return redirect(cache_source_url("grok"))

        result = reset_grok_state()
        snapshot = build_grok_initial_snapshot(APP_VERSION)
        message = (
            f"Reset Grok state. Removed {result.removed_media_files} media files, "
            f"{result.removed_state_files} state files, "
            f"{result.removed_partial_files} partial files."
        )
        snapshot.message = message
        snapshot.recent_events = [f"[{utc_now()}] {message}"]
        runtime.state.replace_snapshot(snapshot)
        return redirect(cache_source_url("grok"))

    @blueprint.get("/api/status")
    def api_status():
        return jsonify(build_reconciled_cache_snapshot(context, "x"))

    @blueprint.get("/api/grok/status")
    def api_grok_status():
        return jsonify(build_reconciled_cache_snapshot(context, "grok"))

    @blueprint.get("/api/cache/grok/text/status")
    def api_grok_text_status():
        return jsonify(build_reconciled_grok_history_snapshot(context))

    @blueprint.get("/api/chatgpt/status")
    def api_chatgpt_status():
        return jsonify(build_reconciled_cache_snapshot(context, "chatgpt"))

    @blueprint.get("/api/gemini/status")
    def api_gemini_status():
        return jsonify(build_reconciled_cache_snapshot(context, "gemini"))

    @blueprint.get("/api/claude/status")
    def api_claude_status():
        return jsonify(build_reconciled_cache_snapshot(context, "claude"))

    @blueprint.get("/api/zhihu/status")
    def api_zhihu_status():
        return jsonify(build_reconciled_cache_snapshot(context, "zhihu"))

    @blueprint.get("/api/cache/<source_key>/status")
    def api_cache_status(source_key: str):
        if get_cache_source_view(source_key) is None or source_key not in context.cache_runtimes:
            abort(404)
        return jsonify(build_reconciled_cache_snapshot(context, source_key))

    @blueprint.get("/api/cache/activity")
    def api_cache_activity():
        response = jsonify(build_cache_activity(context))
        response.headers["Cache-Control"] = "no-store"
        return response

    @blueprint.post("/api/browser/chatgpt/session/refresh")
    def refresh_browser_chatgpt_session():
        """Start a targeted ChatGPT refresh for one valid conversation URL."""
        if not context.external_agent_operations_enabled():
            return context.reject_external_agent_operation()
        payload = request.get_json(silent=True) or {}
        conversation_url = str(payload.get("conversation_url") or "").strip()
        if not is_chatgpt_conversation_url(conversation_url):
            return jsonify({"error": "A valid ChatGPT session URL is required."}), 400

        busy_response = context.reject_active_safari_agent_for_cache(
            context.config_store.config.chatgpt_browser
        )
        if busy_response is not None:
            return busy_response

        resource_count = sum(
            item.source == "chatgpt"
            for item in context.media_catalog.snapshot(force_refresh=True)
        )
        session_config = replace(context.config_store.config, chatgpt_project_url=conversation_url)
        _mode, runtime = resolve_cache_runtime(context, "chatgpt", "media")
        try:
            # The page waits for this refresh, so it fails at once instead of queueing.
            runtime.service.start(session_config, allow_queue=False)
        except RuntimeError as exc:
            return jsonify({"error": public_exception_message(
                exc, fallback="The cache refresh could not start. Please try again.",
                allowed=_CACHE_START_PUBLIC_ERRORS, operation="start targeted cache refresh",
            )}), 409
        return (
            jsonify(
                {
                    "started": True,
                    "session_key": chatgpt_conversation_id(conversation_url),
                    "resource_count": resource_count,
                    "status_url": url_for(f"{CACHE_BLUEPRINT_NAME}.api_chatgpt_status"),
                }
            ),
            202,
        )

    @blueprint.post("/api/browser/zhihu/answerer/refresh")
    def refresh_browser_zhihu_answerer():
        """Start a newest-answers Zhihu refresh for one answerer's public profile."""
        if not context.external_agent_operations_enabled():
            return context.reject_external_agent_operation()
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            payload = {}
        try:
            profile = normalize_zhihu_profile_url(payload.get("profile_url"))
        except ValueError as exc:
            return jsonify({"error": public_exception_message(
                exc, fallback="Enter a valid Zhihu profile answers URL.",
                allowed=_ZHIHU_PROFILE_PUBLIC_ERRORS, operation="validate Zhihu profile",
            )}), 400

        config = context.config_store.config
        busy_response = context.reject_active_safari_agent_for_cache(config.zhihu_browser)
        if busy_response is not None:
            return busy_response

        _mode, runtime = resolve_cache_runtime(context, "zhihu")
        try:
            # The page waits for this refresh, so it fails at once instead of queueing.
            runtime.service.start(
                config,
                author_url=profile.profile_url,
                latest_only=True,
                allow_queue=False,
            )
        except RuntimeError as exc:
            return jsonify({"error": public_exception_message(
                exc, fallback="The cache refresh could not start. Please try again.",
                allowed=_CACHE_START_PUBLIC_ERRORS, operation="start targeted cache refresh",
            )}), 409
        return (
            jsonify(
                {
                    "started": True,
                    "author_token": profile.author_token,
                    "status_url": url_for(f"{CACHE_BLUEPRINT_NAME}.api_zhihu_status"),
                }
            ),
            202,
        )

    app.register_blueprint(blueprint)


__all__ = [
    "CACHE_BLUEPRINT_NAME",
    "CacheRouteContext",
    "CacheRuntimeAdapter",
    "build_cache_activity",
    "build_reconciled_cache_snapshot",
    "build_reconciled_chatgpt_snapshot",
    "build_reconciled_grok_history_snapshot",
    "build_reconciled_grok_snapshot",
    "register_cache_routes",
    "resolve_cache_runtime",
]
