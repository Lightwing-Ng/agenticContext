"""Focused regression tests for the local web console."""

# Code version: v1.156.20-codex.0

from __future__ import annotations

import pytest
from bs4 import BeautifulSoup

from dataclasses import asdict
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
from tests.unittest_runtime import unittest
from unittest.mock import ANY, patch

from app.core.owner_only_files import owner_only_problem
from app.core.state import TaskSnapshot
from app.core.config import CrawlConfig
from app.core.foundation import is_macos_host
from app.core.chat_history_browser import query_chat_history
from app.core.computer_use_agent import ComputerUseSettings
from app.core.local_media_browser import LocalMediaCatalog, LocalMediaPage, local_file_manager_label, stable_media_id
from app.core.resource_persistence import (
    CHATGPT_HISTORY_SCHEMA,
    GEMINI_HISTORY_SCHEMA,
    write_parquet_rows_atomic,
)
from app.web.app import create_app
from app.web.presentation import (
    cached_message_source_links,
    format_media_size,
    reconcile_cached_snapshot,
    render_agent_response,
    render_agent_response_copy_text,
    render_cached_message,
    render_prompt_markdown,
)
from app.web.cache_sources import CACHE_SOURCE_VIEWS
from app.web.date_display import DateDisplayStore
from app.core.openclaw_history import OPENCLAW_SOURCE_LABELS


SIDEBAR_SCRIPT_PATH = Path(__file__).resolve().parents[1] / "app/web/static/sidebar.js"
SETTINGS_NAVIGATION_SCRIPT_PATH = (
    Path(__file__).resolve().parents[1] / "app/web/static/settings-navigation.js"
)
SETTINGS_DIRECTORY_PICKER_SCRIPT_PATH = (
    Path(__file__).resolve().parents[1] / "app/web/static/settings-directory-picker.js"
)
COMPUTER_USE_AGENT_SCRIPT_PATH = (
    Path(__file__).resolve().parents[1] / "app/web/static/computer-use-agent.js"
)
AGENT_SETTINGS_SCRIPT_PATH = (
    Path(__file__).resolve().parents[1] / "app/web/static/agent-settings.js"
)
CACHE_PAGE_SCRIPT_PATH = Path(__file__).resolve().parents[1] / "app/web/static/cache-page.js"
CHATGPT_PAGE_SCRIPT_PATH = Path(__file__).resolve().parents[1] / "app/web/static/chatgpt-page.js"
SEGMENTED_CONTROL_SCRIPT_PATH = Path(__file__).resolve().parents[1] / "app/web/static/segmented-control.js"
PAGINATION_MOTION_SCRIPT_PATH = Path(__file__).resolve().parents[1] / "app/web/static/pagination-motion.js"
BROWSER_SESSION_PICKER_SCRIPT_PATH = (
    Path(__file__).resolve().parents[1] / "app/web/static/browser-session-picker.js"
)
BROWSER_SESSION_STATUS_SCRIPT_PATH = (
    Path(__file__).resolve().parents[1] / "app/web/static/browser-session-status.js"
)
NUMERIC_INPUT_FORMAT_SCRIPT_PATH = (
    Path(__file__).resolve().parents[1] / "app/web/static/numeric-input-format.js"
)
LOCAL_MEDIA_BROWSER_SCRIPT_PATH = Path(__file__).resolve().parents[1] / "app/web/static/local-media-browser.js"
BROWSER_SEARCH_SCRIPT_PATH = Path(__file__).resolve().parents[1] / "app/web/static/browser-search.js"
BROWSER_FILTER_SELECT_SCRIPT_PATH = Path(__file__).resolve().parents[1] / "app/web/static/browser-filter-select.js"
BROWSER_SOURCE_FILTER_SCRIPT_PATH = Path(__file__).resolve().parents[1] / "app/web/static/browser-source-filter.js"
BROWSER_SEARCH_STYLE_PATH = Path(__file__).resolve().parents[1] / "app/web/static/browser-search.css"
BROWSER_SESSION_MESSAGES_SCRIPT_PATH = (
    Path(__file__).resolve().parents[1] / "app/web/static/browser-session-messages.js"
)
FUSE_ASSET_PATH = Path(__file__).resolve().parents[1] / "app/web/static/vendor/fuse.min.mjs"
KATEX_ASSET_ROOT = Path(__file__).resolve().parents[1] / "app/web/static/vendor/katex"
THEME_MODE_SCRIPT_PATH = Path(__file__).resolve().parents[1] / "app/web/static/theme-mode.js"
BROWSER_TEMPLATE_PATH = Path(__file__).resolve().parents[1] / "app/web/templates/browser.html"
CACHE_PAGE_TEMPLATE_PATH = Path(__file__).resolve().parents[1] / "app/web/templates/_cache_page.html"
PAGINATION_TEMPLATE_PATH = Path(__file__).resolve().parents[1] / "app/web/templates/_pagination.html"
WAITING_MODAL_SCRIPT_PATH = Path(__file__).resolve().parents[1] / "app/web/static/waiting-modal.js"
LANGUAGE_RENDERING_SCRIPT_PATH = Path(__file__).resolve().parents[1] / "app/web/static/language-rendering.js"
LOADING_SPINNER_ASSET_PATH = Path(__file__).resolve().parents[1] / "app/web/static/images/loading.spinner.svg"
FAVICON_ASSET_PATH = Path(__file__).resolve().parents[1] / "app/web/static/images/favicon.svg"
GEMINI_LOGO_ASSET_PATH = (
    Path(__file__).resolve().parents[1]
    / "app/web/static/images/Google_Gemini_logo_2025_symbol.svg"
)
MAGNIFYING_GLASS_ASSET_PATH = Path(__file__).resolve().parents[1] / "app/web/static/images/magnifyingglass.svg"


def _asset_version_key(filename: str) -> str:
    source = (SIDEBAR_SCRIPT_PATH.parent / filename).read_text(encoding="utf-8")
    version = re.search(r"Code version:\s*(v\d+\.\d+\.\d+(?:-[\w.]+)?)", source[:200])
    if version is None:
        raise AssertionError(f"Missing source version header: {filename}")
    return f"{Path(filename).stem}-{version[1]}"


class WebAppTests(unittest.TestCase):
    def test_application_root_opens_x_cache(self) -> None:
        with TemporaryDirectory() as raw_root:
            root = Path(raw_root)
            app = create_app(
                root / "store",
                computer_use_settings_path=root / "settings.json",
                computer_use_runtime_root=root / "runtime",
                agent_external_operations_enabled=False,
            )
            try:
                with app.test_client() as client:
                    response = client.get("/?content_mode=text&route_probe=a%2Bb")
            finally:
                app.extensions["runtime_shutdown"]()
        self.assertEqual(response.status_code, 302)
        path, _, query = response.headers["Location"].partition("?")
        self.assertEqual(path.split("/")[:3], ["", "cache", "x"])
        self.assertEqual(query, "content_mode=text&route_probe=a%2Bb")

    def test_runtime_shutdown_callback_stops_browser_services_once(self) -> None:
        """Signals and atexit share one idempotent browser cleanup callback."""
        events: list[str] = []
        with TemporaryDirectory() as raw_root, patch(
            "app.web.app.atexit.register"
        ) as register:
            root = Path(raw_root)
            app = create_app(
                root / "store",
                computer_use_settings_path=root / "settings.json",
                computer_use_runtime_root=root / "runtime",
            )
            callback = app.extensions["runtime_shutdown"]
            jury_service = app.extensions["jury_service"]
            agent_session_pool = app.extensions["agent_session_pool"]
            with patch.object(
                jury_service,
                "stop_at_exit",
                side_effect=lambda: events.append("jury"),
            ), patch.object(
                agent_session_pool,
                "stop_at_exit",
                side_effect=lambda: events.append("agent"),
            ):
                callback()
                callback()

        register.assert_called_once_with(callback)
        self.assertEqual(events, ["jury", "agent"])

    def test_agent_final_envelopes_share_safe_live_and_history_rendering(self) -> None:
        source = json.dumps({
            "action": "final",
            "summary": "## Result\n\n**Verified** <script>unsafe()</script>",
            "verification": ["One check"],
            "limitations": ["No live run"],
        })
        rendered = str(render_agent_response(source))
        self.assertIn("<h2>Result</h2>", rendered)
        self.assertIn("<strong>Verified</strong>", rendered)
        self.assertIn("<li>One check</li>", rendered)
        self.assertIn("<li>No live run</li>", rendered)
        self.assertNotIn("<script>", rendered)
        self.assertEqual(render_agent_response(f"```json\n{source}\n```"), rendered)
        for ordinary in ('{"action":"list","path":"."}', '{"action":"final"}', '```json\n{broken}\n```'):
            self.assertEqual(render_agent_response(ordinary), render_prompt_markdown(ordinary))

    def test_agent_response_preserves_math_delimiters_for_local_katex(self) -> None:
        source = (
            "Amount remains ordinary: $36,646.96\n\n"
            r"\[$14,523.85-\text{cost basis}=$1,755.92\]"
            "\n\n"
            r"Inline \(x^2 + y^2\) and `\[literal code\]`."
        )

        rendered = str(render_agent_response(source))

        self.assertIn("$36,646.96", rendered)
        self.assertIn(r"\[$14,523.85-\text{cost basis}=$1,755.92\]", rendered)
        self.assertIn(r"\(x^2 + y^2\)", rendered)
        self.assertIn(r"<code>\[literal code\]</code>", rendered)
        self.assertNotIn("\ue000", rendered)

    def test_agent_response_renders_grok_citations_and_tables_without_provider_markup(self) -> None:
        marker = (
            '<grok:render card_id="066a7b" card_type="citation_card" '
            'type="render_inline_citation"><argument name="citation_id">81</argument>'
            '</grok:render>'
        )
        source = (
            "核对证据。**「研究」Session 更新 — 结论**\n\n"
            "### 1. Evidence\n\n"
            f"- **Source**: verified {marker}\n\n"
            "| Item | Evidence |\n| --- | --- |\n| A | B |\n\n"
            "<script>alert('unsafe')</script>"
        )
        citations = [{
            "card_id": "066a7b",
            "citation_id": "81",
            "url": "https://www.example.com/source",
            "label": "Example",
        }]

        rendered = str(
            render_agent_response(source, provider="grok", citations=citations)
        )
        copied = render_agent_response_copy_text(
            source,
            provider="grok",
            citations=citations,
        )

        self.assertTrue(rendered.startswith("<p><strong>「研究」Session 更新 — 结论</strong>"))
        self.assertIn("<h3>1. Evidence</h3>", rendered)
        self.assertIn('<div class="agent-markdown-table-shell"', rendered)
        self.assertIn('<a class="agent-inline-citation"', rendered)
        self.assertIn('href="https://www.example.com/source"', rendered)
        self.assertIn('rel="noopener noreferrer nofollow"', rendered)
        self.assertNotIn("核对证据", rendered)
        self.assertNotIn("grok:render", rendered)
        self.assertNotIn("citation_id", rendered)
        self.assertNotIn("<script>", rendered)
        self.assertIn("&lt;script&gt;", rendered)
        self.assertNotIn("核对证据", copied)
        self.assertNotIn("grok:render", copied)
        self.assertIn("[Example](https://www.example.com/source)", copied)

        unresolved = str(render_agent_response(source, provider="grok"))
        self.assertIn("agent-inline-citation--unresolved", unresolved)
        self.assertIn("Source 81", unresolved)
        self.assertNotIn("grok:render", unresolved)

    def test_local_katex_vendor_bundle_is_complete(self) -> None:
        self.assertTrue((KATEX_ASSET_ROOT / "katex.min.js").is_file())
        self.assertTrue((KATEX_ASSET_ROOT / "katex.min.css").is_file())
        self.assertTrue((KATEX_ASSET_ROOT / "contrib/auto-render.min.js").is_file())
        self.assertTrue((KATEX_ASSET_ROOT / "fonts/KaTeX_Main-Regular.woff2").is_file())
        self.assertIn("MIT License", (KATEX_ASSET_ROOT / "LICENSE").read_text(encoding="utf-8"))
        self.assertIn(
            "sha512-h+UCwkZ+4Jz8WQ7MLGfj7UVFrRCizGb912fwF4luGdYsC5paYG1vx+jy+KRcC/"
            "XkpjGva/P7nAWuxNnPzRvzHw==",
            (KATEX_ASSET_ROOT / "NOTICE.md").read_text(encoding="utf-8"),
        )

    def test_agent_history_reuses_parquet_after_restart_and_preserves_source(self) -> None:
        source = json.dumps({"action": "final", "summary": "**Restored**"})
        collected = {"title": "Saved task", "history": [{"prompt": "Inspect", "response": source}]}
        url = "/api/agent/chatgpt-session-history?browser=edge&conversation_url=https://chatgpt.com/c/cache-test"
        with TemporaryDirectory() as root:
            app = create_app(Path(root) / "store")
            with patch("app.web.agent_routes.fetch_chatgpt_conversation_history", return_value=collected) as fetch:
                first = app.test_client().get(url).get_json()
                second = app.test_client().get(url).get_json()
                with (
                    patch("app.core.agent_source_cache._utc_now", return_value=datetime.now(timezone.utc) + timedelta(days=7)),
                    patch("app.core.agent_source_cache.AgentSourceCache._start_background_refresh_locked") as refresh,
                ):
                    restarted = create_app(Path(root) / "store").test_client().get(url).get_json()
                    refresh.assert_not_called()
            fetch.assert_called_once()
            with patch("app.web.agent_routes.fetch_chatgpt_conversation_history", return_value=collected) as fetch:
                app.test_client().get(url + "&refresh=1")
                fetch.assert_called_once()
            self.assertTrue((Path(root) / "store/agent/agent_source_catalog.parquet").is_file())
        self.assertEqual(first["cache"]["status"], "miss")
        self.assertEqual(second["cache"]["layer"], "memory")
        self.assertEqual(restarted["cache"]["layer"], "parquet")
        self.assertEqual(restarted["cache"]["status"], "stale")
        self.assertEqual(restarted["history"][0]["response"], source)
        self.assertIn("<strong>Restored</strong>", restarted["history"][0]["response_html"])

    def test_agent_history_rejects_client_placeholder_without_live_collection(self) -> None:
        url = (
            "/api/agent/chatgpt-session-history?browser=edge&conversation_url="
            "https://chatgpt.com/c/WEB:06e00f92-a12e-4896-8eac-816b6a3a8920"
        )
        with TemporaryDirectory() as raw_root:
            app = create_app(Path(raw_root) / "local_store")
            with patch("app.web.agent_routes.fetch_chatgpt_conversation_history") as fetch:
                response = app.test_client().get(url)

        self.assertEqual(response.status_code, 409)
        self.assertEqual(
            response.get_json()["error"],
            (
                "ChatGPT has not assigned this task a server conversation ID yet. "
                "History remains unavailable until the provider finishes that transition."
            ),
        )
        fetch.assert_not_called()

    def test_agent_history_humanizes_cached_controller_transport_prompt(self) -> None:
        conversation_url = "https://chatgpt.com/c/cached-controller-history"
        raw_prompt = (
            "Controller observation for turn 303:\n"
            '{"ok":false,"action":"final","error":"limitations must be an array"}\n'
            "Return exactly one strict JSON controller action."
        )
        cached_payload = {
            "conversation_url": conversation_url,
            "title": "Read Project Instructions",
            "history": [{"prompt": raw_prompt, "response": "Finished"}],
            "limit": 100,
        }
        url = (
            "/api/agent/chatgpt-session-history?browser=edge&conversation_url="
            f"{conversation_url}"
        )
        with TemporaryDirectory() as raw_root:
            app = create_app(Path(raw_root) / "local_store")
            app.extensions["agent_source_cache"].store(
                platform="chatgpt",
                browser="edge",
                source_kind="session-history",
                project_url=conversation_url,
                payload=cached_payload,
            )
            with patch("app.web.agent_routes.fetch_chatgpt_conversation_history") as fetch:
                response = app.test_client().get(url)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["history"][0]["prompt"], "Read Project Instructions")
        fetch.assert_not_called()

    """Validate the index page renders live progress metrics."""

    def test_cache_source_registry_is_alphabetized_and_extensible(self) -> None:
        labels = [source.label for source in CACHE_SOURCE_VIEWS]

        self.assertEqual(labels, sorted(labels, key=str.casefold))
        self.assertEqual(
            {source.key for source in CACHE_SOURCE_VIEWS},
            {"chatgpt", "claude", "claude_code", "codex", "gemini", "grok_build", "grok", "copilot", "x", "zhihu", *OPENCLAW_SOURCE_LABELS},
        )
        regular_sources = [source for source in CACHE_SOURCE_VIEWS if source.key not in OPENCLAW_SOURCE_LABELS]
        self.assertEqual(len({source.template_name for source in regular_sources}), len(regular_sources))
        self.assertEqual(
            {source.template_name for source in CACHE_SOURCE_VIEWS if source.key in OPENCLAW_SOURCE_LABELS},
            {"openclaw.html"},
        )
        self.assertEqual(
            {source.start_button_label for source in CACHE_SOURCE_VIEWS if not source.is_local},
            {"Start"},
        )
        self.assertEqual(
            {source.key: source.start_button_label for source in CACHE_SOURCE_VIEWS if source.is_local},
            {
                "claude_code": "Read local sessions", "codex": "Read local sessions",
                "grok_build": "Read local sessions",
                **dict.fromkeys(OPENCLAW_SOURCE_LABELS, "Read archived sessions"),
            },
        )
        self.assertEqual(
            {source.key for source in CACHE_SOURCE_VIEWS if source.show_content_mode},
            {"chatgpt", "claude", "copilot", "gemini", "grok", "x", "zhihu"},
        )
        self.assertEqual(
            {source.key for source in CACHE_SOURCE_VIEWS if source.browser_panel_label == "Authorized browser"},
            {"chatgpt", "claude", "copilot", "gemini", "grok", "zhihu"},
        )

    def test_cache_source_switcher_uses_one_complete_registry_on_gemini(self) -> None:
        app = create_app()

        with app.test_client() as client:
            body = client.get("/cache/gemini").get_data(as_text=True)

        option_ids = [
            body.index(f'id="cache_source_switcher_option_{source}"')
            for source in ("chatgpt", "claude", "gemini", "grok", "x", "zhihu")
        ]
        assert option_ids == sorted(option_ids)
        for source in ("chatgpt", "claude", "gemini", "grok", "zhihu"):
            expected_path = f"/cache/{source}/text/edge"
            self.assertIn(
                f'data-cache-source-switcher-path="{expected_path}"',
                body,
            )

    def test_cache_pages_use_source_specific_reported_metric_label(self) -> None:
        app = create_app()

        with app.test_client() as client:
            bodies = {
                source.key: client.get(f"/cache/{source.key}").get_data(as_text=True)
                for source in CACHE_SOURCE_VIEWS
            }

        for source_key, body in bodies.items():
            with self.subTest(source=source_key):
                self.assertIn(
                    "Answers reported" if source_key == "zhihu" else "Sessions discovered",
                    body,
                )
                self.assertNotIn("Posts discovered", body)
                self.assertNotIn("Assets discovered", body)

    def test_chatgpt_source_switcher_includes_gemini(self) -> None:
        app = create_app()

        with app.test_client() as client:
            body = client.get("/cache/chatgpt").get_data(as_text=True)

        option_ids = [
            body.index(f'id="cache_source_switcher_option_{source}"')
            for source in ("chatgpt", "claude", "gemini", "grok", "x", "zhihu")
        ]
        assert option_ids == sorted(option_ids)
        self.assertIn('data-cache-source-switcher-path="/cache/gemini/text/edge"', body)

    def test_cache_source_switcher_never_routes_to_an_agent_surface(self) -> None:
        app = create_app()

        with app.test_client() as client:
            body = client.get("/cache/chatgpt").get_data(as_text=True)

        paths = re.findall(r'data-cache-source-switcher-path="([^"]*)"', body)
        self.assertTrue(paths)
        self.assertTrue(all(path.startswith("/cache/") for path in paths))
        self.assertTrue(all(not path.startswith("/agent/") for path in paths))
        self.assertIn('id="cache_source_switcher_option_claude"', body)
        self.assertIn('data-cache-source-switcher-path="/cache/claude/text/edge"', body)

    def test_gemini_logo_asset_is_square_symbol_only_and_full_color(self) -> None:
        markup = GEMINI_LOGO_ASSET_PATH.read_text(encoding="utf-8")

        self.assertIn('viewBox="0 0 64.895 64.896"', markup)
        self.assertNotIn("currentColor", markup)
        self.assertNotIn("<text", markup)
        for color in ("#FC413D", "#FFE432", "#00B95C", "#3186FF"):
            with self.subTest(color=color):
                self.assertIn(color, markup)

    def test_index_shows_resource_counters_without_duplicate_progress_metrics(self) -> None:
        app = create_app()

        with app.test_client() as client:
            response = client.get("/cache/x")

        body = response.get_data(as_text=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn('id="downloaded_posts"', body)
        self.assertIn('id="cached_text_posts"', body)
        self.assertNotIn('id="progress_downloaded_posts"', body)
        self.assertIn('id="downloaded_images"', body)
        self.assertNotIn('id="progress_downloaded_images"', body)
        self.assertIn('id="downloaded_videos"', body)
        self.assertNotIn('id="progress_downloaded_videos"', body)

    def test_pages_declare_the_sibling_style_favicon(self) -> None:
        app = create_app()

        with app.test_client() as client:
            responses = (
                client.get("/cache/x"),
                client.get("/browser"),
                client.get("/settings"),
                client.get("/agent", follow_redirects=True),
            )

        favicon_markup = FAVICON_ASSET_PATH.read_text(encoding="utf-8")
        self.assertIn('fill="#0055cc"', favicon_markup)
        self.assertIn('fill="#16a34a"', favicon_markup)
        for response in responses:
            self.assertEqual(response.status_code, 200)
            body = response.get_data(as_text=True)
            self.assertIn(
                '<link rel="icon" type="image/svg+xml" href="/static/images/favicon.svg?v=',
                body,
            )

    def test_user_facing_page_titles_use_agentic_context_brand(self) -> None:
        app = create_app()

        with app.test_client() as client:
            responses = (
                client.get("/cache/x"),
                client.get("/browser"),
                client.get("/settings"),
                client.get("/settings/style-tokens"),
                client.get("/agent", follow_redirects=True),
            )

        for response in responses:
            self.assertEqual(response.status_code, 200)
            body = response.get_data(as_text=True)
            self.assertIn("<title>AgenticContext", body)
            self.assertNotIn("CacheLikesFromTwitter", body)

    def test_local_resources_document_titles(self) -> None:
        template = BROWSER_TEMPLATE_PATH.read_text(encoding="utf-8")
        self.assertNotIn("product_name ~ ' Browser'", template)
        with create_app().test_client() as client:
            for view, source in (("text", "chatgpt"), ("media", "chatgpt"), ("prompts", "chatgpt"), ("text", "wechat")):
                with self.subTest(view=view, source=source):
                    response = client.get("/browser", query_string={"view": view, "source": source})
                    self.assertEqual(response.status_code, 200)
                    title = "WeChat · Local resources" if source == "wechat" else "AgenticContext Local resources"
                    self.assertIn(f"<title>{title}</title>", response.get_data(as_text=True))

    def test_pages_load_the_global_simplified_chinese_language_boundary(self) -> None:
        app = create_app()

        with app.test_client() as client:
            responses = (
                client.get("/cache/x"),
                client.get("/browser"),
                client.get("/settings"),
                client.get("/agent", follow_redirects=True),
            )

        for response in responses:
            self.assertEqual(response.status_code, 200)
            body = response.get_data(as_text=True)
            self.assertIn(
                'src="/static/language-rendering.js?v=language-rendering-v1.0.0-codex.1"',
                body,
            )

        script = LANGUAGE_RENDERING_SCRIPT_PATH.read_text(encoding="utf-8")
        for fragment in (
            'const SIMPLIFIED_CHINESE_LANGUAGE = "zh-CN";',
            "const HAN_CHARACTER_PATTERN =",
            "new MutationObserver",
            "attributeFilter: LANGUAGE_TEXT_ATTRIBUTES,",
            'document.addEventListener("input", (event) => {',
            'boundary.setAttribute("lang", SIMPLIFIED_CHINESE_LANGUAGE);',
        ):
            with self.subTest(fragment=fragment):
                self.assertIn(fragment, script)

    @pytest.mark.usefixtures("macos_host")
    def test_agent_uses_canonical_browser_provider_paths(self) -> None:
        with patch(
            "app.core.computer_use_agent.load_computer_use_settings",
            return_value=ComputerUseSettings(
                browser="edge", platform="chatgpt", operating_system="macos"
            ),
        ):
            app = create_app()

        with app.test_client() as client:
            legacy = client.get("/agent")
            selected = client.get("/agent/edge/gemini")
            safari_grok = client.get("/agent/safari/grok")
            safari_gemini = client.get("/agent/safari/gemini")

        self.assertEqual(legacy.status_code, 302)
        self.assertEqual(legacy.headers["Location"], "/agent/tunnel/chatgpt")
        self.assertEqual(selected.status_code, 200)
        body = selected.get_data(as_text=True)
        self.assertIn(
            'name="platform" value="gemini" data-agent-combobox-input data-agent-platform-input',
            body,
        )
        self.assertIn('name="browser" value="edge"', body)
        self.assertIn('data-browser-session-platform="gemini"', body)
        self.assertIn('href="/agent/edge/gemini"', body)
        self.assertEqual(safari_grok.status_code, 200)
        safari_grok_body = safari_grok.get_data(as_text=True)
        self.assertIn("Grok Web Agent", safari_grok_body)
        self.assertIn('name="browser" value="safari"', safari_grok_body)
        self.assertIn('data-browser-session-platform="grok"', safari_grok_body)
        self.assertEqual(safari_gemini.status_code, 200)
        safari_gemini_body = safari_gemini.get_data(as_text=True)
        self.assertIn("Gemini Web Agent", safari_gemini_body)
        self.assertIn('name="browser" value="safari"', safari_gemini_body)
        self.assertIn('data-browser-session-platform="gemini"', safari_gemini_body)

    def test_cache_timing_settings_survive_partial_start_forms(self) -> None:
        with TemporaryDirectory() as folder, patch("app.web.config_store.load_saved_config", return_value=CrawlConfig()), patch("app.web.config_store.save_config") as save:
            app = create_app(Path(folder) / "store")
            with app.test_client() as client:
                response = client.post("/settings", data={
                    "cache_scan_wait_chatgpt_text": "0.7",
                    "cache_scan_wait_claude_text": "1.2",
                    "cache_scan_wait_grok_text": "0.4",
                    "cache_scan_wait_grok_media": "2.4",
                    "chatgpt_scan_wait_seconds": "3",
                    "chatgpt_text_startup_timeout_seconds": "35",
                })
                self.assertEqual(response.status_code, 302)
                body = client.get("/settings").get_data(as_text=True)
                for label in ("ChatGPT Chat · Text", "ChatGPT Chat · Media", "Claude Chat · Text", "Gemini · Text", "Grok Chat · Text", "Grok Chat · Media"):
                    self.assertIn(label, body)
                with patch("app.core.chatgpt_service.ChatGPTDownloadService.start") as start:
                    response = client.post("/cache/chatgpt/start", data={"chatgpt_content_mode": "text"})
                self.assertEqual(response.status_code, 302)
                config = start.call_args.args[0]
                self.assertEqual(config.cache_scan_wait("chatgpt", "text"), 0.7)
                self.assertEqual(config.cache_scan_wait("claude", "text"), 1.2)
                self.assertEqual(config.cache_scan_wait("grok", "text"), 0.4)
                self.assertEqual(config.cache_scan_wait("grok", "media"), 2.4)
                self.assertEqual(config.chatgpt_scan_wait_seconds, 3)
                self.assertEqual(config.chatgpt_text_startup_timeout_seconds, 35)
                self.assertEqual(save.call_count, 2)

    def test_x_start_preserves_media_limits_configured_in_settings(self) -> None:
        saved_config = CrawlConfig(
            max_media_items=1234,
            max_scroll_rounds=5678,
            scroll_pause_seconds=2.5,
            stale_round_limit=12,
        )
        with TemporaryDirectory() as folder, patch(
            "app.web.config_store.load_saved_config",
            return_value=saved_config,
        ), patch("app.web.config_store.save_config"):
            app = create_app(Path(folder) / "store")
            with patch("app.core.service.CacheLikesService.start") as start:
                response = app.test_client().post(
                    "/cache/x/start",
                    data={"x_browser": "chrome", "cache_content_mode": "text"},
                )

        self.assertEqual(response.status_code, 302)
        start.assert_called_once()
        started_config = start.call_args.args[0]
        self.assertEqual(started_config.max_media_items, 1234)
        self.assertEqual(started_config.max_scroll_rounds, 5678)
        self.assertEqual(started_config.scroll_pause_seconds, 2.5)
        self.assertEqual(started_config.stale_round_limit, 12)

    def test_chatgpt_removes_obsolete_notice_with_selected_safari(self) -> None:
        with patch(
            "app.web.config_store.load_saved_config",
            return_value=CrawlConfig(chatgpt_browser="safari"),
        ), patch("app.core.browser_sessions.is_macos_host", return_value=True):
            app = create_app()
        with app.test_client() as client:
            response = client.get("/cache/chatgpt")

        body = response.get_data(as_text=True)
        self.assertEqual(response.status_code, 200)
        self.assertNotIn('aria-label="ChatGPT sync notice"', body)
        self.assertIn('name="chatgpt_browser"', body)
        self.assertNotIn("offscreen Edge session", body)

    def test_chatgpt_removes_obsolete_notice_when_registry_is_host_limited(self) -> None:
        with patch(
            "app.web.config_store.load_saved_config",
            return_value=CrawlConfig(chatgpt_browser="safari"),
        ), patch("app.core.browser_sessions.is_macos_host", return_value=False):
            app = create_app()

        with app.test_client() as client:
            response = client.get("/cache/chatgpt")

        body = response.get_data(as_text=True)
        self.assertEqual(response.status_code, 200)
        self.assertNotIn('aria-label="ChatGPT sync notice"', body)

    def test_pages_share_the_direct_cache_dock_link(self) -> None:
        with TemporaryDirectory() as raw_root:
            app = create_app(Path(raw_root) / "local_store")
            with app.test_client() as client:
                grok_response = client.get("/cache/grok")
                chatgpt_response = client.get("/cache/chatgpt")
                gemini_response = client.get("/cache/gemini")
                claude_response = client.get("/cache/claude")
                zhihu_response = client.get("/cache/zhihu")
                index_response = client.get("/cache/x")
                settings_response = client.get("/settings")
                browser_response = client.get("/browser?view=media")
                agent_response = client.get("/agent", follow_redirects=True)

        grok_body = grok_response.get_data(as_text=True)
        chatgpt_body = chatgpt_response.get_data(as_text=True)
        gemini_body = gemini_response.get_data(as_text=True)
        claude_body = claude_response.get_data(as_text=True)
        zhihu_body = zhihu_response.get_data(as_text=True)
        index_body = index_response.get_data(as_text=True)
        settings_body = settings_response.get_data(as_text=True)
        browser_body = browser_response.get_data(as_text=True)
        agent_body = agent_response.get_data(as_text=True)

        self.assertEqual(grok_response.status_code, 200)
        self.assertEqual(chatgpt_response.status_code, 200)
        self.assertEqual(gemini_response.status_code, 200)
        self.assertEqual(claude_response.status_code, 200)
        self.assertEqual(zhihu_response.status_code, 200)
        self.assertEqual(settings_response.status_code, 200)
        self.assertEqual(browser_response.status_code, 200)
        self.assertNotIn('<p class="workspace-kicker">Live snapshot</p>', grok_body)
        self.assertNotIn('class="notice-floating notice-floating-banner notice-inline-banner grok-warning-banner"', grok_body)
        self.assertNotIn("Forced workaround", grok_body)
        self.assertNotIn('<p class="workspace-kicker">Live snapshot</p>', index_body)
        self.assertNotIn('<p class="workspace-kicker">Live snapshot</p>', chatgpt_body)
        self.assertIn('data-section-link="settings"', grok_body)
        self.assertIn('data-cache-source-switcher-path="/cache/chatgpt/text/edge"', grok_body)
        self.assertIn('data-section-link="local-resources"', browser_body)
        self.assertIn("Gemini cache overview", gemini_body)
        self.assertIn("Claude Chat cache overview", claude_body)
        self.assertIn('name="claude_browser"', claude_body)
        self.assertIn("Browser-rendered history", claude_body)
        for body in (index_body, grok_body, chatgpt_body, gemini_body, claude_body, zhihu_body):
            with self.subTest(cache_summary_removed=True, title=body.split("<title>")[1].split("</title>")[0]):
                self.assertNotIn('class="summary-list"', body)
                for field in ("started_at", "finished_at", "output_dir"):
                    self.assertNotIn(f'data-status-field="{field}"', body)
        self.assertIn('action="/cache/claude/start"', claude_body)
        self.assertIn(
            "--cache-source-mark: url('/static/images/Google_Gemini_logo_2025_symbol.svg')",
            gemini_body,
        )
        self.assertIn(
            'class="cache-source-mark browser-source-filter-mark is-full-color"',
            gemini_body,
        )
        self.assertIn('name="gemini_browser"', gemini_body)
        self.assertNotIn('name="gemini_max_conversations"', gemini_body)
        self.assertNotIn("Max sessions", gemini_body)
        self.assertIn("Sessions discovered", gemini_body)
        self.assertNotIn("Conversations discovered", gemini_body)
        self.assertNotIn('name="gemini_scroll_pause_seconds"', gemini_body)
        self.assertNotIn('name="gemini_stale_round_limit"', gemini_body)
        self.assertIn('action="/cache/gemini/start"', gemini_body)
        self.assertNotIn('class="cache-common-config"', gemini_body)
        self.assertIn('href="/settings#settings-downloads"', index_body)
        self.assertIn('class="secondary-button cache-settings-link"', index_body)
        self.assertIn(">Open media settings</a>", index_body)
        for field_name in (
            "max_media_items",
            "max_scroll_rounds",
            "scroll_pause_seconds",
            "stale_round_limit",
        ):
            with self.subTest(media_setting=field_name):
                self.assertNotIn(f'name="{field_name}"', index_body)
                self.assertIn(f'name="{field_name}"', settings_body)
        for body, provider_label in ((grok_body, "Grok Chat"), (chatgpt_body, "ChatGPT Chat")):
            self.assertIn('href="/settings#settings-llm"', body)
            self.assertIn(f">Open {provider_label} settings</a>", body)
            self.assertNotIn('class="cache-common-config', body)
        self.assertIn('href="/settings#settings-llm"', gemini_body)
        self.assertIn(">Open Gemini settings</a>", gemini_body)
        self.assertIn('id="settings_llm_heading">LLM settings</h3>', settings_body)
        for field_name in (
            "gemini_max_conversations",
            "gemini_scroll_pause_seconds",
            "gemini_stale_round_limit",
        ):
            with self.subTest(llm_setting=field_name):
                self.assertIn(f'name="{field_name}"', settings_body)
        self.assertIn('href="/settings#settings-llm"', claude_body)
        self.assertIn(">Open Claude Chat settings</a>", claude_body)
        self.assertIn('href="/settings#settings-downloads"', zhihu_body)
        self.assertIn(">Open Zhihu settings</a>", zhihu_body)
        self.assertIn('name="zhihu_author_url"', zhihu_body)
        self.assertIn('name="zhihu_browser"', zhihu_body)
        self.assertIn('value="edge"', zhihu_body)
        self.assertIn('class="shared-select-text-input"', zhihu_body)
        self.assertNotIn("Leave blank to cache answers upvoted by the signed-in account.", zhihu_body)
        self.assertIn("Answer text and rich-text structure are stored", zhihu_body)
        self.assertIn("replaces each original image with a local placeholder", zhihu_body)
        self.assertIn("Zhihu answers cache overview", zhihu_body)
        self.assertIn("--cache-source-mark: url('/static/images/zhihu.svg')", zhihu_body)
        self.assertNotIn('data-browser-option="safari"', zhihu_body)
        self.assertIn("ChatGPT Chat cache overview", chatgpt_body)
        self.assertIn("workspace-header cache-workspace-header", chatgpt_body)
        self.assertIn("cache-overview-title-card", chatgpt_body)
        self.assertIn("cache-workspace-content", chatgpt_body)
        self.assertLess(
            chatgpt_body.index("cache-overview-title-card"),
            chatgpt_body.index('id="overview"'),
        )
        self.assertIn("Sessions discovered", chatgpt_body)
        self.assertGreaterEqual(chatgpt_body.count('href="/cache/chatgpt/text/edge"'), 1)
        self.assertGreaterEqual(chatgpt_body.count('href="/cache/chatgpt/media/edge"'), 1)
        self.assertIn(
            'chatgpt-page.js?v=chatgpt-page-v1.4.1-codex.0',
            chatgpt_body,
        )
        self.assertIn('data-browser-session-account-label="ChatGPT Chat"', chatgpt_body)
        self.assertIn('data-browser-session-hide-ready-message="true"', chatgpt_body)
        self.assertIn(
            'class="browser-session-status-field-label">Account:</span>',
            chatgpt_body,
        )
        self.assertIn(
            'class="browser-session-status-field-value browser-session-status-account" '
            'data-role="browser-session-account">Not detected</span>',
            chatgpt_body,
        )
        self.assertNotIn(">ChatGPT account</strong>", chatgpt_body)
        self.assertNotIn("The ChatGPT account in the selected browser is ready.", chatgpt_body)
        self.assertIn('data-chatgpt-content-mode-input', chatgpt_body)
        self.assertIn('data-chatgpt-media-config', chatgpt_body)
        self.assertIn('data-chatgpt-project-picker', chatgpt_body)
        self.assertIn('data-chatgpt-project-trigger', chatgpt_body)
        self.assertIn('data-chatgpt-project-menu', chatgpt_body)
        self.assertIn('data-chatgpt-project-url', chatgpt_body)
        self.assertIn('data-chatgpt-project-name', chatgpt_body)
        self.assertIn('Choose a recent project', chatgpt_body)
        self.assertIn('All generated media', chatgpt_body)
        self.assertIn('name="chatgpt_project_url"', chatgpt_body)
        self.assertIn('name="chatgpt_project_name"', chatgpt_body)
        chatgpt_form = BeautifulSoup(chatgpt_body, "html.parser").select_one('form[action="/cache/chatgpt/start"]')
        self.assertIsNotNone(chatgpt_form)
        self.assertIsNone(chatgpt_form.select_one('input[type="url"]'))
        self.assertIsNotNone(chatgpt_form.select_one('input[name="chatgpt_project_url"][type="hidden"]'))
        self.assertNotIn('name="chatgpt_startup_timeout_seconds"', chatgpt_body)
        self.assertNotIn('name="chatgpt_scan_wait_seconds"', chatgpt_body)
        self.assertNotIn("Project or chat URL", chatgpt_body)
        self.assertIn("Known images skipped this run", chatgpt_body)
        self.assertIn("Media failures this run", chatgpt_body)
        self.assertIn("Task failures", chatgpt_body)
        self.assertIn('data-status-field="task_failures"', chatgpt_body)
        self.assertNotIn('class="summary-list"', chatgpt_body)
        self.assertNotIn('data-status-field="output_dir"', chatgpt_body)
        self.assertNotIn('data-output-directory-open', chatgpt_body)
        self.assertIn('data-platform="chatgpt"', chatgpt_body)
        self.assertIn('action="/cache/chatgpt/start"', chatgpt_body)
        self.assertNotIn('class="status-copy chatgpt-sidebar-note"', chatgpt_body)
        self.assertIn('id="status_progress_value"', chatgpt_body)
        self.assertIn('id="progress_processed_label"', chatgpt_body)
        self.assertIn(f'cache-page.js?v={_asset_version_key("cache-page.js")}', chatgpt_body)
        self.assertIn('numeric-display.js?v=numeric-display-v1.1.0-codex.0', chatgpt_body)
        self.assertIn(f'segmented-control.js?v={_asset_version_key("segmented-control.js")}', chatgpt_body)
        self.assertIn('data-cache-content-mode', chatgpt_body)
        self.assertIn('href="/cache/chatgpt/text/edge"', chatgpt_body)
        self.assertIn('href="/cache/chatgpt/media/edge"', chatgpt_body)
        self.assertIn('data-cache-content-mode', grok_body)
        self.assertIn(
            'href="/cache/grok/text/edge"',
            grok_body,
        )
        self.assertIn('href="/cache/grok/media/edge"', grok_body)
        self.assertNotIn('class="cache-secondary-action"', grok_body)
        self.assertNotIn('action="/cache/grok/text/start"', grok_body)
        self.assertNotIn('action="/cache/grok/text/stop"', grok_body)
        self.assertIn('data-cache-content-mode', gemini_body)
        self.assertIn(
            'href="/cache/gemini/text/edge"',
            gemini_body,
        )
        self.assertIn('href="/cache/gemini/media/edge"', gemini_body)
        self.assertIn('data-cache-content-mode', claude_body)
        self.assertIn(
            'href="/cache/claude/text/edge"',
            claude_body,
        )
        self.assertIn('href="/cache/claude/media/edge"', claude_body)
        for body in (index_body, grok_body, chatgpt_body, gemini_body, claude_body, zhihu_body):
            with self.subTest(cache_action_state=body[:40]):
                self.assertIn('data-cache-action-row', body)
                self.assertIn('data-action-running="false"', body)
                stop_form_start = body.index('class="sidebar-form sidebar-form-stop"')
                stop_form_end = body.index(">", stop_form_start)
                self.assertIn("hidden", body[stop_form_start:stop_form_end])
                self.assertIn(">Start</button>", body)
        self.assertIn('browser-session-status.js?v=browser-session-status-v1.14.1-codex.0', chatgpt_body)
        self.assertIn('browser-session-picker.js?v=browser-session-picker-v1.10.1-codex.0', chatgpt_body)
        chatgpt_form_identifier = chatgpt_body.index('id="start_form_chatgpt"')
        chatgpt_form_start = chatgpt_body.rfind("<form", 0, chatgpt_form_identifier)
        chatgpt_form_end = chatgpt_body.index("</form>", chatgpt_form_start)
        chatgpt_form = chatgpt_body[chatgpt_form_start:chatgpt_form_end]
        self.assertIn('class="field chatgpt-project-field"', chatgpt_form)
        self.assertNotIn('data-cache-number-field', chatgpt_form)
        self.assertNotIn('id="chatgpt_project_url_help"', chatgpt_form)
        self.assertIn('data-chatgpt-project-selected-icon', chatgpt_form)
        cache_page_script = CACHE_PAGE_SCRIPT_PATH.read_text(encoding="utf-8")
        chatgpt_page_script = CHATGPT_PAGE_SCRIPT_PATH.read_text(encoding="utf-8")
        numeric_input_script = NUMERIC_INPUT_FORMAT_SCRIPT_PATH.read_text(encoding="utf-8")
        self.assertIn("function initializeNumberSteppers()", numeric_input_script)
        self.assertNotIn("function initializeNumberSteppers()", cache_page_script)
        self.assertIn("data.progress_unit", cache_page_script)
        self.assertIn('const cacheActionRow = document.querySelector("[data-cache-action-row]");', cache_page_script)
        self.assertIn(
            "const cacheSelectionPathPattern = /^\\/cache\\/([^/]+)\\/(text|media)\\/(safari|edge|chrome)$/;",
            cache_page_script,
        )
        self.assertIn("function cacheCanonicalPath(mode, browserId)", cache_page_script)
        self.assertIn("function syncCacheSelectionUrl(mode, browserId, { replace = false } = {})", cache_page_script)
        picker_script = BROWSER_SESSION_PICKER_SCRIPT_PATH.read_text(encoding="utf-8")
        self.assertIn("function cacheSelectionFromUrl()", picker_script)
        self.assertIn("function syncCacheBrowserUrl(browserId)", picker_script)
        self.assertIn("const urlSelection = cacheSelectionFromUrl();", picker_script)
        self.assertIn('option.setAttribute("href", `/cache/${sourceSegment}/${optionMode}/${browserSegment}`);', picker_script)
        self.assertIn('cacheActionRow.dataset.actionRunning = String(isRunning);', cache_page_script)
        self.assertIn('const startAction = document.querySelector(".sidebar-form-start");', cache_page_script)
        self.assertIn('startAction.hidden = isRunning;', cache_page_script)
        self.assertIn('stopAction.hidden = !isRunning;', cache_page_script)
        for source, body in (
            ("x", index_body),
            ("grok", grok_body),
            ("chatgpt", chatgpt_body),
            ("settings", settings_body),
        ):
            with self.subTest(common_config_source=source):
                if source == "settings":
                    self.assertEqual(body.count('class="cache-common-config"'), 1)
                    self.assertIn('name="download_workers"', body)
                    self.assertIn('name="max_media_file_size_mib"', body)
                    self.assertIn('id="settings_cache_common_config_help"', body)
                    self.assertIn(
                        'numeric-input-format.js?v=numeric-input-format-v1.1.0-codex.1',
                        body,
                    )
                    continue
                self.assertNotIn('class="cache-common-config', body)
                self.assertNotIn('name="download_workers"', body)
                self.assertNotIn('name="max_media_file_size_mib"', body)
                self.assertNotIn(f'id="{source}_cache_common_config_help"', body)
                settings_target = "/settings#settings-downloads" if source == "x" else "/settings#settings-llm"
                self.assertIn(f'href="{settings_target}"', body)

        for page_source, body in (
            ("grok", grok_body),
            ("chatgpt", chatgpt_body),
            ("gemini", gemini_body),
            ("zhihu", zhihu_body),
            ("x", index_body),
            ("settings", settings_body),
            ("local-resources", browser_body),
            ("agent", agent_body),
        ):
            with self.subTest(page=page_source):
                dock_start = body.index('<nav class="sidebar-dock"')
                dock_end = body.index("</nav>", dock_start) + len("</nav>")
                dock_markup = body[dock_start:dock_end]
                self.assertEqual(dock_markup.count('data-cache-source-option='), 0)
                self.assertEqual(dock_markup.count('data-section-link='), 4)
                self.assertEqual(dock_markup.count('data-dock-section='), 5)
                self.assertLess(
                    dock_markup.index('data-dock-section="agent"'),
                    dock_markup.index('data-dock-section="cache"'),
                )
                self.assertLess(
                    dock_markup.index('data-dock-section="cache"'),
                    dock_markup.index('data-dock-section="local-resources"'),
                )
                self.assertLess(
                    dock_markup.index('data-dock-section="local-resources"'),
                    dock_markup.index('data-dock-section="beta"'),
                )
                self.assertLess(
                    dock_markup.index('data-dock-section="beta"'),
                    dock_markup.index('data-dock-section="settings"'),
                )
                self.assertIn('aria-label="Agent"', dock_markup)
                self.assertIn('class="icon dock-icon dock-icon-agent"', dock_markup)
                self.assertNotIn('class="dock-brand-icon"', dock_markup)
                self.assertIn('data-dock-section="cache"', dock_markup)
                self.assertIn('data-dock-section="local-resources"', dock_markup)
                self.assertIn('source=chatgpt', dock_markup)
                self.assertIn('data-dock-section="settings"', dock_markup)
                self.assertEqual(dock_markup.count('aria-current="page"'), 1)
                expected_cache_source = (
                    page_source
                    if page_source in {"x", "grok", "chatgpt", "gemini", "claude", "zhihu"}
                    else "chatgpt"
                )
                self.assertIn(f'href="/cache/{expected_cache_source}"', dock_markup)
                self.assertIn('href="/browser?view=text', dock_markup)
                self.assertIn('aria-label="Cache"', dock_markup)
                self.assertIn('data-tooltip="Cache"', dock_markup)
                self.assertIn('class="icon dock-icon dock-icon-cache"', dock_markup)
                self.assertIn('aria-label="Local resources"', dock_markup)
                self.assertIn('data-tooltip="Local resources"', dock_markup)
                self.assertNotIn('class="icon dock-icon dock-icon-chats"', dock_markup)
                self.assertNotIn('data-cache-source-menu', dock_markup)
                self.assertNotIn('sidebar-dock-cache-trigger', dock_markup)
                self.assertNotIn('sidebar-dock-cache-dropdown', dock_markup)
                self.assertNotIn('aria-haspopup', dock_markup)
                self.assertNotIn('aria-expanded', dock_markup)
                self.assertNotIn('class="browser-picker-option-icon"', dock_markup)
                self.assertIn(f'src="/static/sidebar.js?v={_asset_version_key("sidebar.js")}"', body)
                self.assertIn('src="/static/responsive.js?v=responsive-v1.0.0-codex.1"', body)
                self.assertIn(_asset_version_key("style.css"), body)
                self.assertIn("/static/images/sparkles.2.svg", dock_markup)
                self.assertIn('src="/static/theme-mode.js?v=theme-mode-v1.0.0-codex.1"', body)
                self.assertIn('id="global_theme_toggle"', body)
                self.assertIn('class="circular-icon-button global-quick-action-button global-theme-toggle"', body)
                self.assertIn('class="sidebar-dock-label"', dock_markup)
                self.assertNotIn("cachelikes:browser-sidebar-open", body)
                self.assertIn(f'waiting-modal.js?v={_asset_version_key("waiting-modal.js")}', body)
                self.assertIn('id="cache_wait_modal"', body)
                self.assertIn('class="workspace-modal-overlay cache-wait-modal"', body)
                self.assertIn('suggestion-loading-spinner workspace-modal-icon', body)

        sidebar_script = SIDEBAR_SCRIPT_PATH.read_text(encoding="utf-8")
        for fragment in (
            'const sidebarOverlayMedia = window.CACHELIKES_RESPONSIVE.media("sidebarOverlayMax");',
            "const shouldShowBackdrop = sidebarOverlayMedia.matches && isSidebarOpen;",
            'const dockLocationMemoryPrefix = "cachelikes:dock-location:v1:";',
            'const dockSections = new Set(["agent", "cache", "local-resources", "settings"]);',
            'const agentRoutePattern = /^\\/agent\\/(?:safari|edge|chrome)\\/(?:chatgpt|gemini|grok|claude)$/;',
            'const localResourceFilterNames = ["view", "source", "kind", "q", "sort", "session_view", "session_index", "media_view"];',
            'const cacheSectionPaths = new Set(["/cache/x", "/cache/grok", "/cache/grok_build", "/cache/chatgpt", "/cache/copilot", "/cache/gemini", "/cache/claude", "/cache/claude_code", "/cache/codex", "/cache/zhihu", ...openclawCacheSources.map((source) => `/cache/${source}`)]);',
            'const cacheSelectionPathPattern = /^\\/cache\\/(?:(x|grok|chatgpt|copilot|gemini|claude|zhihu)(?:\\/(text|media)\\/(safari|edge|chrome))?|claude_code|codex|grok_build|(?:chatgpt|gemini|claude|grok|zhipu|doubao|other|unknown)_openclaw)$/;',
            'if (targetUrl.pathname === "/browser") return "/cache/chatgpt";',
            'const legacyCachePathMap = new Map([',
            'window.sessionStorage.getItem(dockLocationMemoryKey(section))',
            'window.sessionStorage.setItem(dockLocationMemoryKey(section), normalizedLocation);',
            'sidebarDock.querySelectorAll("[data-dock-section], [data-section-link]")',
            'function dockSectionForLink(link) {',
            'function dockSectionForCurrentPath() {',
            'function syncDockActiveState() {',
            'link.setAttribute("aria-current", "page");',
            'link.removeAttribute("aria-current");',
            'document.querySelector(".browser-filter-form")',
            'return cacheSelectionPathPattern.test(normalizedPath) ? normalizedPath : "/cache/chatgpt";',
            'data-settings-category][aria-current="page"]',
            'localResourceFilterForm?.addEventListener("input", rememberCurrentDockLocation);',
            'sidebarDock?.addEventListener("click", (event) => {',
            'if (rememberedLocation) dockLink.href = rememberedLocation;',
        ):
            with self.subTest(fragment=fragment):
                self.assertIn(fragment, sidebar_script)

        self.assertNotIn("browserFilterNames", sidebar_script)
        self.assertNotIn('window.matchMedia("(max-width:', sidebar_script)
        for body, sidebar_title in (
            (index_body, "Cache"),
            (grok_body, "Cache"),
            (chatgpt_body, "Cache"),
            (gemini_body, "Chats"),
            (claude_body, "Chats"),
            (zhihu_body, "Cache"),
            (browser_body, "Local resources"),
            (settings_body, "Settings"),
            (agent_body, "Agent"),
        ):
            with self.subTest(sidebar_title=sidebar_title):
                hero_markup = f'<section class="hero" data-layout-role="sidebar-title">\n                <h1>{sidebar_title}</h1>\n            </section>'
                self.assertIn(hero_markup, body)
        for body in (index_body, grok_body, chatgpt_body, gemini_body, claude_body, zhihu_body):
            with self.subTest(session_page=body[:40]):
                self.assertIn('data-role="browser-session-spinner"', body)
                heading_start = body.index('<div class="section-heading">')
                heading_end = body.index('</div>', heading_start) + len('</div>')
                heading_markup = body[heading_start:heading_end]
                self.assertIn('data-cache-source-switcher', heading_markup)
                self.assertIn('data-cache-source-switcher-trigger', heading_markup)
                self.assertIn('class="trade-strategy-select form-select trade-strategy-trigger browser-session-trigger cache-source-switcher-trigger"', heading_markup)
                self.assertIn('aria-label="Switch cache source"', heading_markup)
                expected_source_options = len(CACHE_SOURCE_VIEWS)
                self.assertEqual(
                    heading_markup.count('data-cache-source-switcher-option='),
                    expected_source_options,
                )
                self.assertTrue(
                    any(
                        f'data-cache-source="{source}"' in body
                        for source in ("x", "grok", "chatgpt", "gemini", "claude", "zhihu")
                    )
                )
                expected_paths = (
                    "/cache/chatgpt/text/edge",
                    "/cache/claude/text/edge",
                    "/cache/gemini/text/edge",
                    "/cache/grok/text/edge",
                    "/cache/x/text/chrome",
                    "/cache/zhihu/text/edge",
                )
                for expected_path in expected_paths:
                    self.assertIn(f'data-cache-source-switcher-path="{expected_path}"', heading_markup)
                self.assertNotIn('<p class="section-kicker">Download</p>', heading_markup)
                self.assertNotIn('<select', heading_markup)
                self.assertIn('class="cache-phase-live-marker"', body)
                self.assertIn('role="status"', body)
                self.assertNotIn('id="activity"', body)
                self.assertNotIn('id="recent_events_pagination"', body)
                self.assertNotIn('id="cache_page_initial_state"', body)
                self.assertNotIn('class="local-store-pagination-indicator" aria-hidden="true"></span>', body)
                self.assertNotIn('class="events-page-button"', body)
                self.assertNotIn('class="events-page-indicator"', body)
        self.assertIn('data-section-link="local-resources"', browser_body)
        self.assertIn("Cached media browser", browser_body)
        self.assertIn('data-browser-source-filter', browser_body)
        self.assertEqual(browser_body.count('data-browser-source-filter-option='), 6)
        self.assertIn('browser-source-filter.js?v=browser-source-filter-v1.6.3-codex.0', browser_body)
        self.assertIn('class="trade-strategy-select form-select trade-strategy-trigger browser-source-filter-trigger"', browser_body)

        self.assertIn('class="trade-strategy-dropdown-option browser-source-filter-option', browser_body)
        self.assertNotIn('<p class="section-kicker">Local cache</p>', browser_body)
        self.assertNotIn('status-chip status-collecting">Manageable', browser_body)
        self.assertIn("--cache-source-mark: url('/static/images/x.svg')", browser_body)
        self.assertIn("--cache-source-mark: url('/static/images/grok.svg')", browser_body)
        self.assertIn("--cache-source-mark: url('/static/images/ChatGPT-Logo.svg')", browser_body)
        self.assertIn("--cache-source-mark: url('/static/images/claude.svg')", browser_body)
        self.assertIn('data-browser-source-filter-option="gemini"', browser_body)
        self.assertNotIn("Apply filters", browser_body)
        self.assertIn('id="status_progress_detail"', grok_body)
        self.assertIn("data.queued_tweets", cache_page_script)
        self.assertIn("data.processed_tweets", cache_page_script)
        self.assertIn("function setStatusValueIfChanged", cache_page_script)
        self.assertIn("element instanceof HTMLInputElement", cache_page_script)
        for fragment in (
            'const contentModeStorageKey = "cachelikes:browser-content-mode:v1";',
            'const projectPicker = document.querySelector("[data-chatgpt-project-picker]");',
            'fetch(`/api/agent/chatgpt-sources?${query.toString()}`',
            'query.set("refresh", "1")',
            'option.dataset.chatgptProjectUrl = url;',
            'option.dataset.chatgptProjectName = name;',
            'textContent = name || "All generated media";',
            'mediaConfig.hidden = normalizedMode === "text";',
            'event.preventDefault();',
            'contentModeInput.value = normalizedMode;',
        ):
            with self.subTest(chatgpt_page_fragment=fragment):
                self.assertIn(fragment, chatgpt_page_script)
        self.assertNotIn('id="reset_button"', grok_body)
        self.assertNotIn('id="reset_button"', settings_body)
        self.assertNotIn('id="reset_chatgpt_button"', settings_body)
        self.assertIn("<h2>Configuration center</h2>", settings_body)
        self.assertEqual(settings_body.count('class="workspace-kicker"'), 0)
        self.assertIn('name="chatgpt_startup_timeout_seconds"', settings_body)
        self.assertIn('name="chatgpt_scan_wait_seconds"', settings_body)
        self.assertIn('name="max_media_file_size_mib"', settings_body)
        self.assertIn('class="path-display-input"', settings_body)
        self.assertEqual(settings_body.count("path-display-input"), 7)
        self.assertNotIn('class="cache-common-config-scope"', settings_body)
        self.assertNotIn("All cache sources", settings_body)
        self.assertIn('data-number-max="8"', settings_body)
        self.assertIn("Max cached file size (MiB)", settings_body)
        self.assertIn('name="shadow_backup_enabled"', settings_body)
        self.assertIn('name="shadow_backup_auto_sync"', settings_body)
        self.assertIn('name="shadow_backup_mirror_deletions"', settings_body)
        self.assertIn('name="shadow_backup_destination"', settings_body)
        self.assertIn('id="shadow_backup_choose_destination"', settings_body)
        self.assertIn('class="shadow-backup-destination-control settings-directory-control settings-directory-control-readonly"', settings_body)
        self.assertIn('class="shadow-backup-destination-control settings-directory-control"', settings_body)
        self.assertIn('class="secondary-button settings-directory-choose-button shadow-backup-choose-button"', settings_body)
        self.assertEqual(settings_body.count('class="icon settings-directory-choose-icon"'), 5)
        self.assertNotIn("Choose folder…", settings_body)
        self.assertEqual(settings_body.count("data-settings-directory-picker"), 5)
        self.assertIn('data-shadow-backup-status-spinner', settings_body)
        self.assertIn('data-shadow-backup-status-copy', settings_body)
        self.assertNotIn('id="shadow_backup_phase"', settings_body)
        self.assertNotIn('class="sidebar-section anchor-section" id="settings"', settings_body)
        self.assertIn('formaction="/settings/shadow-backup/sync"', settings_body)
        self.assertEqual(settings_body.count('class="settings-action-package settings-callout-card-primary'), 2)
        self.assertNotIn("settings-tunnel-package", settings_body)
        self.assertNotIn("settings-tunnel.js", settings_body)
        self.assertNotIn('name="chatgpt_tunnel_id"', settings_body)
        self.assertNotIn('name="chatgpt_tunnel_api_key"', settings_body)
        self.assertIn('class="settings-action-package settings-callout-card-primary settings-agent-terminal-action"', settings_body)
        self.assertIn('class="settings-action-package settings-callout-card-primary shadow-backup-actions"', settings_body)
        self.assertIn('class="icon icon-settings-agent"', settings_body)
        self.assertIn('class="icon icon-settings-cloud"', settings_body)
        self.assertIn('data-agent-terminal-authorization-status aria-live="polite" hidden></span>', settings_body)
        self.assertIn('data-agent-terminal-authorization-button', settings_body)
        self.assertIn('class="settings-inline-button settings-inline-button-primary shadow-backup-sync-button"', settings_body)
        self.assertIn(
            f'shadow-backup-settings.js?v={_asset_version_key("shadow-backup-settings.js")}',
            settings_body,
        )
        self.assertIn('settings-directory-picker.js?v=settings-directory-picker-v2.2.1-codex.0', settings_body)
        self.assertNotIn("Reset Grok state", settings_body)
        self.assertNotIn("Reset ChatGPT state", settings_body)

    def test_cache_source_switcher_uses_one_complete_registry_on_every_cache_page(self) -> None:
        app = create_app()

        with app.test_client() as client:
            bodies = {
                source: client.get(f"/cache/{source}").get_data(as_text=True)
                for source in ("chatgpt", "gemini", "grok", "claude", "zhihu")
            }

        expected_options = ("chatgpt", "claude", "gemini", "grok", "x", "zhihu")
        expected_paths_by_page = {
            "chatgpt": (
                "/cache/chatgpt/text/edge",
                "/cache/claude/text/edge",
                "/cache/gemini/text/edge",
                "/cache/grok/text/edge",
                "/cache/x/text/chrome",
                "/cache/zhihu/text/edge",
            ),
            "gemini": (
                "/cache/chatgpt/text/edge",
                "/cache/claude/text/edge",
                "/cache/gemini/text/edge",
                "/cache/grok/text/edge",
                "/cache/x/text/chrome",
                "/cache/zhihu/text/edge",
            ),
            "grok": (
                "/cache/chatgpt/text/edge",
                "/cache/claude/text/edge",
                "/cache/gemini/text/edge",
                "/cache/grok/text/edge",
                "/cache/x/text/chrome",
                "/cache/zhihu/text/edge",
            ),
            "claude": (
                "/cache/chatgpt/text/edge",
                "/cache/claude/text/edge",
                "/cache/gemini/text/edge",
                "/cache/grok/text/edge",
                "/cache/x/text/chrome",
                "/cache/zhihu/text/edge",
            ),
            "zhihu": (
                "/cache/chatgpt/text/edge",
                "/cache/claude/text/edge",
                "/cache/gemini/text/edge",
                "/cache/grok/text/edge",
                "/cache/x/text/chrome",
                "/cache/zhihu/text/edge",
            ),
        }
        for page_source, body in bodies.items():
            with self.subTest(page_source=page_source):
                aside_start = body.index('<aside class="panel sidebar"')
                aside_end = body.index("</aside>", aside_start)
                aside = body[aside_start:aside_end]
                self.assertEqual(
                    [
                        option
                        for option in expected_options
                        if f'data-cache-source-switcher-option="{option}"' in aside
                    ],
                    list(expected_options),
                )
                for source in ("chatgpt", "claude", "gemini", "grok", "zhihu"):
                    option_start = aside.index(f'data-cache-source-switcher-option="{source}"')
                    option = aside[option_start:aside.index("</button>", option_start)]
                    self.assertIn('data-cache-source-text-available="true"', option)
                x_option_start = aside.index('data-cache-source-switcher-option="x"')
                x_option = aside[x_option_start:aside.index("</button>", x_option_start)]
                self.assertIn('data-cache-source-text-available="true"', x_option)
                for expected_path in expected_paths_by_page[page_source]:
                    self.assertIn(
                        f'data-cache-source-switcher-path="{expected_path}"',
                        aside,
                    )

    @pytest.mark.usefixtures("macos_host")
    def test_agent_control_plane_allows_private_lan_with_password(self) -> None:
        with patch(
            "app.core.computer_use_agent.load_computer_use_settings",
            return_value=ComputerUseSettings(
                browser="edge", platform="chatgpt", operating_system="macos"
            ),
        ):
            app = create_app()

        lan_environ = {"REMOTE_ADDR": "192.168.124.20"}
        lan_headers = {
            "Host": "192.168.124.10:8666",
            "Origin": "http://192.168.124.10:8666",
        }
        with patch.dict("os.environ", {"AGENTIC_CONTEXT_AGENT_PASSWORD": "195135"}):
            with app.test_client() as client:
                local_page = client.get("/agent", follow_redirects=True)
                local_status = client.get("/api/agent/status")
                removed_reveal = client.post("/api/agent/owner-token/reveal")
                lan_page = client.get(
                    "/agent",
                    headers=lan_headers,
                    environ_overrides=lan_environ,
                )
                lan_status = client.get(
                    "/api/agent/status",
                    headers=lan_headers,
                    environ_overrides=lan_environ,
                )
                locked_settings = client.get(
                    "/settings",
                    headers=lan_headers,
                    environ_overrides=lan_environ,
                )
                locked_cache_status = client.get(
                    "/api/zhihu/status",
                    headers=lan_headers,
                    environ_overrides=lan_environ,
                )
                wrong_unlock = client.post(
                    "/agent/unlock",
                    data={"password": "000000"},
                    headers=lan_headers,
                    environ_overrides=lan_environ,
                )
                correct_unlock = client.post(
                    "/agent/unlock",
                    data={"password": "195135"},
                    headers=lan_headers,
                    environ_overrides=lan_environ,
                )
                unlocked_lan_page = client.get(
                    "/agent",
                    follow_redirects=True,
                    headers=lan_headers,
                    environ_overrides=lan_environ,
                )
                unlocked_lan_status = client.get(
                    "/api/agent/status",
                    headers=lan_headers,
                    environ_overrides=lan_environ,
                )
                unlocked_settings = client.get(
                    "/settings",
                    headers=lan_headers,
                    environ_overrides=lan_environ,
                )
                remote_page = client.get(
                    "/agent",
                    environ_overrides={"REMOTE_ADDR": "192.0.2.1"},
                )
                remote_status = client.get(
                    "/api/agent/status",
                    environ_overrides={"REMOTE_ADDR": "192.0.2.1"},
                )
                rebound_host_page = client.get(
                    "/agent",
                    headers={"Host": "malicious.example"},
                )

        self.assertEqual(local_page.status_code, 200)
        self.assertEqual(local_status.status_code, 200)
        self.assertEqual(removed_reveal.status_code, 404)
        self.assertEqual(lan_page.status_code, 200)
        self.assertEqual(lan_status.status_code, 401)
        self.assertEqual(locked_settings.status_code, 302)
        self.assertEqual(locked_settings.headers["Location"], "/agent")
        self.assertEqual(locked_cache_status.status_code, 401)
        self.assertEqual(wrong_unlock.status_code, 401)
        self.assertEqual(correct_unlock.status_code, 303)
        self.assertEqual(correct_unlock.headers["Location"], "/agent/tunnel/chatgpt")
        self.assertIn("HttpOnly", correct_unlock.headers["Set-Cookie"])
        self.assertIn("SameSite=Strict", correct_unlock.headers["Set-Cookie"])
        self.assertEqual(unlocked_lan_page.status_code, 200)
        self.assertEqual(unlocked_lan_status.status_code, 200)
        self.assertEqual(unlocked_settings.status_code, 200)
        self.assertEqual(remote_page.status_code, 403)
        self.assertEqual(remote_status.status_code, 403)
        self.assertEqual(rebound_host_page.status_code, 403)
        locked_body = lan_page.get_data(as_text=True)
        close = BeautifulSoup(locked_body, "html.parser").select_one("a.workspace-modal-close")
        dock = BeautifulSoup(local_page.data, "html.parser").select_one('[data-dock-section="local-resources"]')
        self.assertEqual(close["aria-label"], "Back to Local resources")
        self.assertEqual(close["href"], dock["href"])
        self.assertEqual(close["href"], "/browser?view=text&source=chatgpt&kind=all&q=&sort=newest&session_view=1")
        self.assertIn('class="workspace-modal-dialog agent-access-dialog"', locked_body)
        self.assertIn('id="agent_access_password"', locked_body)
        self.assertEqual(locked_body.count('class="agent-access-slot"'), 6)
        self.assertNotIn("195135", locked_body)
        self.assertIn("no-store", lan_page.headers["Cache-Control"])
        self.assertEqual(lan_page.headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(lan_page.headers["X-Frame-Options"], "DENY")
        self.assertEqual(lan_page.headers["Referrer-Policy"], "same-origin")
        self.assertIn("frame-ancestors 'none'", lan_page.headers["Content-Security-Policy"])
        self.assertIn("The password is incorrect.", wrong_unlock.get_data(as_text=True))
        local_body = local_page.get_data(as_text=True)
        self.assertIn("Connect ChatGPT to this local project", local_body)
        self.assertNotIn('id="agent_phase_chip"', local_body)
        self.assertNotIn('class="agent-readiness"', local_body)
        self.assertNotIn("public tunnel, API key, or copied password", local_body)
        self.assertNotIn('data-agent-engine-kicker', local_body)
        self.assertNotIn('data-agent-engine-copy', local_body)
        self.assertNotIn("With thanks to", local_body)
        self.assertNotIn('class="agent-open-source-credit"', local_body)
        self.assertNotIn('class="trade-strategy-combobox agent-combobox agent-os-combobox"', local_body)
        self.assertNotIn('data-agent-terminal-authorization-button', local_body)
        self.assertNotIn('data-agent-terminal-authorization-status', local_body)
        self.assertIn('name="operating_system" value="macos" data-agent-prompt-os', local_body)
        self.assertIn('data-agent-combobox-option="safari"', local_body)
        self.assertNotIn('name="port"', local_body)
        self.assertIn('id="agent_project_path"', local_body)
        self.assertIn('class="text-input-control agent-monospace-input path-display-input"', local_body)
        self.assertIn('aria-describedby="agent_project_path_status"', local_body)
        self.assertIn('id="agent_project_path_status"', local_body)
        self.assertNotIn('aria-describedby="true"', local_body)
        self.assertIn('data-directory-field="agent_allowed_root"', local_body)
        self.assertIn('data-agent-project-name', local_body)
        self.assertIn(
            '<span class="field-label agent-project-label">Current project: <span data-agent-project-name>',
            local_body,
        )

        self.assertNotIn(
            '<span class="field-help" data-agent-project-name>',
            local_body,
        )
        self.assertNotIn('<span class="field-label">Local project</span>', local_body)
        project_name_position = local_body.index('data-agent-project-name')
        project_picker_position = local_body.index(
            'class="shadow-backup-destination-control settings-directory-control"'
        )
        self.assertLess(project_name_position, project_picker_position)
        self.assertNotIn('stop MCP before switching projects.', local_body)
        self.assertNotIn('id="agent_context_policy"', local_body)
        self.assertNotIn('class="secondary-button settings-directory-choose-button agent-runtime-log-open"', local_body)
        self.assertNotIn('class="shadow-backup-destination-control agent-runtime-log-control"', local_body)
        self.assertNotIn('class="icon agent-runtime-log-open-icon"', local_body)
        self.assertNotIn('<span class="field-label">Context package</span>', local_body)
        self.assertIn('class="agent-composer-shell"', local_body)
        self.assertIn('id="agent_response_output" lang="zh-CN"', local_body)
        self.assertIn('data-agent-project-name', local_body)
        self.assertNotIn('class="agent-composer-preview"', local_body)
        self.assertNotIn('data-agent-markdown-preview', local_body)
        self.assertIn('id="agent_ask_button"', local_body)
        self.assertNotIn('id="agent_stop_button"', local_body)
        self.assertNotIn("Stop request", local_body)
        self.assertNotIn('id="agent_mcp_url"', local_body)
        self.assertNotIn('<dt>Local MCP</dt>', local_body)
        self.assertNotIn('<span class="field-label">Workspace</span>', local_body)
        self.assertNotIn('<p class="workspace-kicker">Task</p>', local_body)
        self.assertNotIn('<p class="workspace-kicker">Live result</p>', local_body)
        self.assertIn('settings-directory-picker.js?v=settings-directory-picker-v2.2.1-codex.0', local_body)
        self.assertIn('browser-session-status.js?v=browser-session-status-v1.14.1-codex.0', local_body)
        self.assertIn('pagination-motion.js?v=pagination-motion-v1.1.0-codex.1', local_body)
        self.assertIn('vendor/katex/katex.min.css?v=katex-v0.18.7', local_body)
        self.assertIn(_asset_version_key("style.css"), local_body)
        self.assertIn('vendor/katex/katex.min.js?v=katex-v0.18.7', local_body)
        self.assertIn('vendor/katex/contrib/auto-render.min.js?v=katex-v0.18.7', local_body)
        self.assertIn('agent-sessions.css?v=1.9.1', local_body)
        self.assertIn('data-agent-new-session', local_body)
        self.assertIn('class="agent-new-session-icon" aria-hidden="true"', local_body)
        self.assertIn('agent-sidebar-trailing-control', local_body)
        self.assertIn('selection-list.css?v=selection-list-v1.0.1-codex.0', local_body)
        self.assertIn(f'computer-use-agent.js?v={_asset_version_key("computer-use-agent.js")}', local_body)
        onboarding_start = local_body.index('data-agent-tunnel-provider-panel="chatgpt"')
        onboarding_end = local_body.index(
            'data-agent-tunnel-provider-panel="gemini"', onboarding_start
        )
        onboarding_body = local_body[onboarding_start:onboarding_end]
        gemini_end = local_body.index('data-agent-tunnel-unsupported', onboarding_end)
        gemini_body = local_body[onboarding_end:gemini_end]
        self.assertIn('starting with tunnel_', onboarding_body)
        self.assertIn('sk-proj-••••••••', onboarding_body)
        self.assertIn(
            '<ol class="process-list agent-tunnel-onboarding-steps" role="list">',
            onboarding_body,
        )
        for step_number in range(1, 5):
            self.assertIn(
                '<span class="process-list-marker agent-tunnel-step-number" aria-hidden="true">'
                f'{step_number}</span>',
                onboarding_body,
            )
        self.assertEqual(
            onboarding_body.count('<h3 class="process-list-heading agent-tunnel-step-heading">'),
            4,
        )
        self.assertEqual(
            onboarding_body.count('data-process-continues'),
            3,
        )
        self.assertEqual(gemini_body.count('data-process-continues'), 3)
        guide_start = onboarding_body.index('<ul class="agent-tunnel-guide-list agent-tunnel-bullet-list ')
        guide_end = onboarding_body.index('</ul>', guide_start) + len('</ul>')
        guide_body = onboarding_body[guide_start:guide_end]
        self.assertEqual(guide_body.count('<li class="agent-tunnel-guide-item">'), 4)
        self.assertNotIn('agent-tunnel-guide-number', guide_body)
        detail_tags = re.findall(r'<details\b[^>]*>', guide_body)
        self.assertEqual(len(detail_tags), 4)
        self.assertTrue(
            all(
                re.search(r'class="[^"]*\bui-collapse\b[^"]*"', tag) is not None
                for tag in detail_tags
            )
        )
        self.assertTrue(
            all(re.search(r'\sopen(?:\s|>)', tag) is None for tag in detail_tags)
        )
        self.assertEqual(guide_body.count('<summary>'), 4)
        self.assertEqual(len(re.findall(r'<svg\b', guide_body)), 4)
        self.assertEqual(guide_body.count('data-agent-tunnel-guide-scroll'), 0)
        self.assertEqual(guide_body.count('role="region"'), 4)
        self.assertNotIn('tabindex="0"', guide_body)
        self.assertEqual(
            guide_body.count('aria-labelledby="agent_tunnel_guide_title_'),
            4,
        )
        guide_lower = guide_body.lower()
        for unsafe_markup in ('<img', '<image', '<foreignobject', 'data:image'):
            self.assertNotIn(unsafe_markup, guide_lower)
        self.assertNotIn('<circle', guide_lower)
        self.assertNotIn('guide-window', guide_body)
        self.assertEqual(guide_body.count('class="guide-card"'), 3)
        self.assertEqual(guide_body.count('viewBox="0 0 640 '), 4)
        guide_rects = re.findall(r'<rect\b[^>]*>', guide_body)
        self.assertTrue(guide_rects)
        self.assertTrue(all(re.search(r'\brx="10"', rect) for rect in guide_rects))
        self.assertIn('data-guide-expiration="never"', guide_body)
        self.assertIn('data-guide-selected="all"', guide_body)
        self.assertNotIn('Read + Use', guide_body)
        self.assertIsNone(re.search(r'tunnel_[A-Za-z0-9]{16,}', guide_body))
        self.assertIsNone(re.search(r'sk-proj-[A-Za-z0-9_-]{12,}', guide_body))
        self.assertIn('Create the ChatGPT plugin', onboarding_body)
        self.assertIn('Enable Developer mode', onboarding_body)
        self.assertIn('Create the AgenticContext plugin', onboarding_body)
        self.assertIn('href="https://chatgpt.com/plugins"', onboarding_body)
        self.assertIn('data-guide-selected="tunnel"', onboarding_body)
        self.assertIn('data-guide-auth="none"', onboarding_body)
        self.assertIn('Edit and copy the prompt', onboarding_body)
        self.assertIn('Complete the Tunnel credentials', onboarding_body)
        self.assertIn('data-agent-tunnel-kickoff-state="credentials"', onboarding_body)
        self.assertIn('<textarea id="agent_tunnel_kickoff"', onboarding_body)
        self.assertNotIn('After copying the prompt', onboarding_body)
        self.assertNotIn('After creation, allow all actions', onboarding_body)
        self.assertEqual(
            onboarding_body.count('class="secondary-button agent-tunnel-step-action"'),
            6,
        )
        self.assertNotIn('data-agent-tunnel-toggle', local_body)
        self.assertIn(
            'data-agent-tunnel-copy-label aria-live="polite">Copy this prompt</span>',
            onboarding_body,
        )
        self.assertNotIn('data-agent-tunnel-message', local_body)
        self.assertNotIn('data-agent-tunnel-activity', local_body)
        self.assertNotIn("Pick <strong>AgenticContext</strong> from ChatGPT", onboarding_body)
        self.assertIn('data-agent-compute-job', local_body)
        self.assertIn('data-agent-compute-job-stop', local_body)
        self.assertIn('data-agent-effort-field', local_body)
        self.assertNotIn('data-agent-effort-refresh', local_body)
        self.assertIn('name="chatgpt_effort"', local_body)
        self.assertIn('data-agent-browser-session', local_body)
        self.assertIn('data-browser-session-platform="chatgpt"', local_body)
        self.assertIn('data-browser-session-scope="agent"', local_body)
        self.assertIn('data-role="browser-session-account"', local_body)
        self.assertIn('data-browser-session-account-label="ChatGPT"', local_body)
        self.assertIn('data-agent-terminal-execution-status', local_body)
        self.assertIn('data-agent-terminal-execution-copy', local_body)
        self.assertIn('data-agent-terminal-execution-checkmark', local_body)
        terminal_execution = local_status.get_json()["runtime"]["terminal_execution"]
        expected_terminal_state = "ready" if terminal_execution["ready"] else "error"
        self.assertRegex(
            local_body,
            rf'data-agent-terminal-execution-checkmark\s+data-status-state="{expected_terminal_state}"',
        )
        self.assertIn(
            'class="browser-session-status-field-label">Terminal:</span>',
            local_body,
        )
        self.assertRegex(
            local_body,
            r'class="browser-session-status-field-value" '
            r'data-agent-terminal-execution-copy>(Granted|Not granted)</span>',
        )
        self.assertNotIn('>Terminal permission</span>', local_body)
        self.assertIn('data-agent-platform-input', local_body)
        self.assertIn('data-agent-combobox-option="gemini"', local_body)
        self.assertIn('data-agent-combobox-option="grok"', local_body)
        self.assertIn('data-agent-remote-label="Gemini 3.1 Pro"', local_body)
        self.assertIn('data-agent-remote-label="Auto"', local_body)
        self.assertIn('aria-label="Model: Best available"', local_body)
        self.assertIn('data-agent-combobox-label="GPT-5.6 Sol"', local_body)
        self.assertIn('ChatGPT · GPT-5.6 Sol', local_body)
        self.assertIn('Gemini · 3.1 Pro', local_body)
        self.assertIn('Grok · Build', local_body)
        self.assertIn('data-agent-combobox-option="safari"', local_body)
        self.assertIn('data-agent-heading', local_body)
        self.assertIn('data-agent-prompt-input', local_body)
        self.assertIn('data-agent-prompt-os', local_body)
        self.assertIn('data-agent-model-input', local_body)
        self.assertIn('data-agent-combobox-option="gpt-5.6-sol"', local_body)
        self.assertIn('data-agent-model-strength="100"', local_body)
        self.assertIn('GPT-5.6 Sol', local_body)
        self.assertIn('id="agent_activity_panel"', local_body)
        self.assertIn('id="agent_error_record"', local_body)
        self.assertIn('data-agent-error-record-content', local_body)
        self.assertIn('class="agent-doctor-technical-scroll"', local_body)
        self.assertNotIn('data-agent-llm-settings-link', local_body)
        self.assertNotIn('data-agent-provider-settings-label', local_body)
        self.assertNotIn('class="secondary-button agent-llm-settings-link"', local_body)
        self.assertNotIn(">Open ChatGPT settings</a>", local_body)
        self.assertNotIn("Open LLM settings", local_body)

        self.assertIn('class="agent-response-output"', local_body)
        self.assertIn('class="agent-response-question-header', local_body)
        self.assertIn('data-agent-response-question', local_body)
        self.assertIn('id="agent_response_question_header"', local_body)
        self.assertIn('data-browser-session-message-toggle', local_body)
        self.assertEqual(local_body.count('class="browser-session-message-toggle agent-response-overflow-toggle"'), 1)
        self.assertIn('class="agent-response-answer browser-media-prompt-markdown', local_body)
        self.assertIn('class="circular-icon-button global-quick-action-button agent-response-copy"', local_body)
        self.assertIn('data-agent-response-copy', local_body)
        self.assertIn('data-agent-response-copy-feedback', local_body)
        self.assertIn('aria-label="Copy answer"', local_body)
        self.assertIn('data-agent-response-answer-content', local_body)
        self.assertIn('data-agent-response-pagination', local_body)
        self.assertIn('class="browser-pagination local-store-pagination agent-response-pagination"', local_body)
        self.assertIn('browser-session-messages.js?v=browser-session-messages-v1.0.1-codex.1', local_body)
        self.assertNotIn('data-agent-web-only', local_body)
        self.assertNotIn("Starts a new root-level ChatGPT session for this task.", local_body)
        self.assertNotIn("Choose where this task continues; new session is the default.", local_body)
        self.assertIn('data-agent-combobox-spinner', local_body)
        self.assertIn('class="circular-icon-button browser-media-round-action browser-media-source-link agent-conversation-link"', local_body)
        self.assertIn('href="https://chatgpt.com/"', local_body)
        self.assertIn('data-agent-open-conversation', local_body)
        self.assertIn('data-agent-browser="edge"', local_body)
        self.assertIn('aria-label="Open ChatGPT in Edge"', local_body)
        self.assertIn('data-agent-conversation-link-label', local_body)
        self.assertIn('class="icon browser-media-source-link-icon"', local_body)
        self.assertNotIn("Local control plane for a signed-in ChatGPT web session", local_body)
        self.assertNotIn("third-party agent bridge", local_body)
        self.assertNotIn("Allowed workspace root", local_body)
        self.assertNotIn("Public HTTPS origin", onboarding_body)
        self.assertIn("Public HTTPS origin", gemini_body)
        self.assertIn(
            "Review this one OAuth callback locally.",
            gemini_body,
        )
        self.assertIn(
            'data-agent-gemini-authorization-url="/api/agent/tunnel/gemini/authorization"',
            local_body,
        )
        self.assertRegex(
            gemini_body,
            r'data-agent-gemini-authorization\b[^>]*\bhidden\b',
        )
        self.assertIn('data-agent-gemini-redirect-uri', gemini_body)
        self.assertIn('data-agent-gemini-redirect-host', gemini_body)
        self.assertIn('data-agent-gemini-authorization-expiry', gemini_body)
        self.assertIn(
            'data-agent-gemini-authorization-action="approve"',
            gemini_body,
        )
        self.assertIn(
            'data-agent-gemini-authorization-action="deny"',
            gemini_body,
        )
        self.assertIn('<span>Approve callback</span>', gemini_body)
        self.assertIn('<span>Deny</span>', gemini_body)
        self.assertNotIn('https://gemini.google.com/oauth/callback', gemini_body)
        self.assertNotIn("OAuth owner password", local_body)
        self.assertNotIn("agent_owner_token_reveal", local_body)
        self.assertNotIn("owner_token", json.dumps(local_status.get_json()))
        self.assertIn("runtime", local_status.get_json())
        self.assertIn("terminal_execution", local_status.get_json()["runtime"])
        self.assertNotIn("native", local_status.get_json())

        task_position = local_body.index("agent-task-card")
        response_position = local_body.index("agent-response-card")
        prompt_form_position = local_body.index('id="agent_prompt_form"')
        self.assertLess(task_position, response_position)
        self.assertLess(response_position, prompt_form_position)
        self.assertIn(
            '<article class="report-card workspace-article-card agent-task-card" data-agent-browser-task hidden>\n'
            '                    <article class="agent-response-card"',
            local_body,
        )

    def test_agent_lan_gate_fails_closed_without_a_configured_password(self) -> None:
        with patch(
            "app.core.computer_use_agent.load_computer_use_settings",
            return_value=ComputerUseSettings(browser="edge", platform="chatgpt"),
        ):
            app = create_app()

        headers = {
            "Host": "192.168.124.10:8666",
            "Origin": "http://192.168.124.10:8666",
        }
        environ = {"REMOTE_ADDR": "192.168.124.21"}
        with patch.dict(
            "os.environ",
            {
                "AGENTIC_CONTEXT_AGENT_PASSWORD": "",
                "CACHELIKES_AGENT_PASSWORD": "",
            },
        ):
            with app.test_client() as client:
                page = client.get("/agent", headers=headers, environ_overrides=environ)
                unlock = client.post(
                    "/agent/unlock",
                    data={"password": "195135"},
                    headers=headers,
                    environ_overrides=environ,
                )

        self.assertEqual(page.status_code, 503)
        self.assertEqual(unlock.status_code, 503)
        self.assertIn("LAN access is disabled.", page.get_data(as_text=True))

    def test_agent_lan_unlock_rate_limits_failed_passwords(self) -> None:
        with patch(
            "app.core.computer_use_agent.load_computer_use_settings",
            return_value=ComputerUseSettings(browser="edge", platform="chatgpt"),
        ):
            app = create_app()

        headers = {
            "Host": "192.168.124.10:8666",
            "Origin": "http://192.168.124.10:8666",
        }
        environ = {"REMOTE_ADDR": "192.168.124.22"}
        with patch.dict("os.environ", {"AGENTIC_CONTEXT_AGENT_PASSWORD": "246810"}):
            with app.test_client() as client:
                failures = [
                    client.post(
                        "/agent/unlock",
                        data={"password": "000000"},
                        headers=headers,
                        environ_overrides=environ,
                    )
                    for _ in range(5)
                ]
                limited = client.post(
                    "/agent/unlock",
                    data={"password": "246810"},
                    headers=headers,
                    environ_overrides=environ,
                )

        self.assertEqual([response.status_code for response in failures], [401] * 5)
        self.assertEqual(limited.status_code, 429)
        self.assertGreaterEqual(int(limited.headers["Retry-After"]), 1)

    def test_local_application_rejects_cross_site_browser_writes(self) -> None:
        app = create_app()

        with app.test_client() as client:
            mismatched_origin = client.post(
                "/settings",
                headers={"Origin": "https://malicious.example"},
            )
            cross_site = client.post(
                "/settings",
                headers={"Sec-Fetch-Site": "cross-site"},
            )
            malformed_origin = client.post(
                "/settings",
                headers={"Origin": "http://127.0.0.1:not-a-port"},
            )
            userinfo_origin = client.post(
                "/settings",
                headers={"Origin": "http://attacker@localhost"},
            )

        with app.test_request_context(
            "/agent",
            environ_overrides={"HTTP_HOST": "127.0.0.1:not-a-port"},
        ):
            malformed_host = app.full_dispatch_request()

        self.assertEqual(mismatched_origin.status_code, 403)
        self.assertEqual(cross_site.status_code, 403)
        self.assertEqual(malformed_origin.status_code, 403)
        self.assertEqual(userinfo_origin.status_code, 403)
        self.assertEqual(malformed_host.status_code, 403)

    def test_agent_browser_session_scope_uses_control_plane_gate_and_no_store(
        self,
    ) -> None:
        status_payload = {
            "platform": "chatgpt",
            "browser": "edge",
            "browser_label": "Edge",
            "logged_in": True,
            "can_download": False,
            "account_name": "ChatGPT account",
            "message": "Ready",
            "actual_model": "GPT-5.6 Sol",
            "thinking_effort": "Pro",
            "available_efforts": ["Instant", "Medium", "High", "Extra High", "Pro"],
            "effort_catalog_complete": True,
        }
        lan_environ = {"REMOTE_ADDR": "192.168.124.20"}
        lan_headers = {"Host": "192.168.124.10:8666"}

        with TemporaryDirectory() as raw_root:
            app = create_app(Path(raw_root) / "local_store")
            with patch(
                "app.web.agent_routes.probe_and_collect_chatgpt_sources",
                return_value=(status_payload, None),
            ) as probe:
                with app.test_client() as client:
                    locked_lan_response = client.get(
                        "/api/browser-session?platform=chatgpt&browser=edge&scope=agent",
                        headers=lan_headers,
                        environ_overrides=lan_environ,
                    )
                    disallowed_network_response = client.get(
                        "/api/browser-session?platform=chatgpt&browser=edge&scope=agent",
                        environ_overrides={"REMOTE_ADDR": "192.0.2.1"},
                    )
                    disallowed_host_response = client.get(
                        "/api/browser-session?platform=chatgpt&browser=edge&scope=agent",
                        headers={"Host": "malicious.example"},
                    )
                    probe.assert_not_called()

                    loopback_response = client.get(
                        "/api/browser-session?platform=chatgpt&browser=edge&scope=agent"
                    )

        self.assertEqual(locked_lan_response.status_code, 401)
        self.assertEqual(disallowed_network_response.status_code, 403)
        self.assertEqual(disallowed_host_response.status_code, 403)
        self.assertEqual(loopback_response.status_code, 200)
        loopback_payload = loopback_response.get_json()
        self.assertEqual(
            loopback_payload["available_efforts"],
            ["Instant", "Medium", "High", "Extra High", "Pro"],
        )
        self.assertTrue(loopback_payload["effort_catalog_complete"])
        self.assertNotIn("cache", loopback_payload)
        freshness = loopback_payload["browser_session_freshness"]
        self.assertEqual(freshness["kind"], "live_browser")
        self.assertEqual(freshness["cache_status"], "miss")
        self.assertTrue(freshness["cached_at"])
        self.assertGreaterEqual(freshness["age_seconds"], 0)
        self.assertIn("no-store", loopback_response.headers["Cache-Control"])
        self.assertEqual(loopback_response.headers["Pragma"], "no-cache")
        self.assertEqual(loopback_response.headers["Expires"], "0")
        probe.assert_called_once()

    def test_windows_active_agent_suppresses_browser_session_probe(self) -> None:
        with TemporaryDirectory() as raw_root:
            app = create_app(Path(raw_root) / "local_store")
            pool = app.extensions["agent_session_pool"]
            with patch("app.web.agent_routes.is_windows_host", return_value=True), patch.object(
                pool,
                "has_active_worker",
                return_value=True,
            ) as active, patch(
                "app.web.agent_routes.probe_and_collect_chatgpt_sources"
            ) as probe:
                with app.test_client() as client:
                    response = client.get(
                        "/api/browser-session?platform=chatgpt&browser=edge&scope=agent"
                    )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.get_json()["browser_session_freshness"]["cache_status"],
            "unprobed",
        )
        active.assert_called_once_with("edge")
        probe.assert_not_called()

    def test_macos_active_edge_agent_suppresses_browser_session_probe(self) -> None:
        with TemporaryDirectory() as raw_root:
            app = create_app(Path(raw_root) / "local_store")
            pool = app.extensions["agent_session_pool"]
            with patch("app.web.agent_routes.is_windows_host", return_value=False), patch(
                "app.web.agent_routes.is_macos_host",
                return_value=True,
            ), patch.object(
                pool,
                "has_active_worker",
                return_value=True,
            ) as active, patch(
                "app.web.agent_routes.probe_and_collect_chatgpt_sources"
            ) as probe:
                with app.test_client() as client:
                    response = client.get(
                        "/api/browser-session?platform=chatgpt&browser=edge&scope=agent"
                    )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.get_json()["browser_session_freshness"]["cache_status"],
            "unprobed",
        )
        active.assert_called_once_with("edge")
        probe.assert_not_called()

    def test_macos_active_chrome_agent_does_not_change_browser_session_probe(self) -> None:
        status_payload = {
            "platform": "chatgpt",
            "browser": "chrome",
            "browser_label": "Chrome",
            "logged_in": True,
            "can_download": True,
            "account_name": "ChatGPT account",
            "message": "Ready",
        }
        with TemporaryDirectory() as raw_root:
            app = create_app(Path(raw_root) / "local_store")
            pool = app.extensions["agent_session_pool"]
            with patch("app.web.agent_routes.is_windows_host", return_value=False), patch(
                "app.web.agent_routes.is_macos_host",
                return_value=True,
            ), patch.object(
                pool,
                "has_active_worker",
                side_effect=AssertionError("macOS Chrome must not use debug-browser probe suppression"),
            ) as active, patch(
                "app.web.agent_routes.probe_and_collect_chatgpt_sources",
                return_value=(status_payload, None),
            ) as probe:
                with app.test_client() as client:
                    response = client.get(
                        "/api/browser-session?platform=chatgpt&browser=chrome&scope=agent"
                    )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.get_json()["browser_session_freshness"]["kind"],
            "live_browser",
        )
        active.assert_not_called()
        probe.assert_called_once_with("chrome", ANY, silent=True)

    def test_macos_active_safari_agent_suppresses_browser_session_probe(self) -> None:
        with TemporaryDirectory() as raw_root:
            app = create_app(Path(raw_root) / "local_store")
            pool = app.extensions["agent_session_pool"]
            with patch("app.web.agent_routes.is_macos_host", return_value=True), patch.object(
                pool,
                "has_active_worker",
                return_value=True,
            ) as active, patch(
                "app.web.agent_routes.probe_and_collect_grok_sources"
            ) as probe:
                with app.test_client() as client:
                    response = client.get(
                        "/api/browser-session?platform=grok&browser=safari&scope=agent"
                    )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.get_json()["browser_session_freshness"]["cache_status"],
            "unprobed",
        )
        active.assert_called_once_with("safari")
        probe.assert_not_called()

    def test_active_safari_agent_blocks_non_agent_browser_session_probe(self) -> None:
        with TemporaryDirectory() as raw_root:
            app = create_app(Path(raw_root) / "local_store")
            pool = app.extensions["agent_session_pool"]
            with patch.object(
                pool,
                "has_active_worker",
                return_value=True,
            ) as active, patch("app.web.agent_routes.probe_browser_session") as probe:
                with app.test_client() as client:
                    response = client.get(
                        "/api/browser-session?platform=grok&browser=safari"
                    )

        self.assertEqual(response.status_code, 409)
        self.assertTrue(response.get_json()["busy"])
        self.assertIn("active Agent task", response.get_json()["message"])
        active.assert_called_once_with("safari")
        probe.assert_not_called()

    def test_active_safari_agent_blocks_cache_starts_before_workers_run(self) -> None:
        config = CrawlConfig(
            x_browser="safari",
            grok_browser="safari",
            chatgpt_browser="safari",
        )
        with TemporaryDirectory() as raw_root, patch(
            "app.web.config_store.load_saved_config",
            return_value=config,
        ), patch("app.web.config_store.save_config") as save:
            app = create_app(Path(raw_root) / "local_store")
            pool = app.extensions["agent_session_pool"]
            with patch.object(
                pool,
                "has_active_worker",
                return_value=True,
            ), patch(
                "app.core.service.CacheLikesService.start"
            ) as media_start, patch(
                "app.core.grok_history_service.GrokHistoryService.start"
            ) as grok_text_start, patch(
                "app.core.chatgpt_service.ChatGPTDownloadService.start"
            ) as chatgpt_start:
                with app.test_client() as client:
                    responses = (
                        client.post("/start"),
                        client.post(
                            "/cache/grok/text/start",
                            data={"cache_content_mode": "text"},
                        ),
                        client.post("/chatgpt/start"),
                    )

        for response in responses:
            self.assertEqual(response.status_code, 409)
            self.assertEqual(response.get_json()["code"], "safari_agent_busy")
        media_start.assert_not_called()
        grok_text_start.assert_not_called()
        chatgpt_start.assert_not_called()
        save.assert_not_called()

    def test_active_safari_agent_blocks_targeted_chatgpt_refresh(self) -> None:
        config = CrawlConfig(chatgpt_browser="safari")
        with TemporaryDirectory() as raw_root, patch(
            "app.web.config_store.load_saved_config",
            return_value=config,
        ):
            app = create_app(Path(raw_root) / "local_store")
            pool = app.extensions["agent_session_pool"]
            with patch.object(
                pool,
                "has_active_worker",
                return_value=True,
            ), patch.object(
                app.extensions["chatgpt_service"],
                "start",
            ) as start:
                response = app.test_client().post(
                    "/api/browser/chatgpt/session/refresh",
                    json={"conversation_url": "https://chatgpt.com/c/busy"},
                )

        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.get_json()["code"], "safari_agent_busy")
        start.assert_not_called()

    def test_active_safari_cache_blocks_agent_start_before_pool_admission(self) -> None:
        config = CrawlConfig(x_browser="safari")
        with TemporaryDirectory() as raw_root, patch(
            "app.web.config_store.load_saved_config",
            return_value=config,
        ):
            app = create_app(Path(raw_root) / "local_store")
            pool = app.extensions["agent_session_pool"]
            with patch(
                "app.core.service.CacheLikesService.is_running",
                return_value=True,
            ), patch.object(pool, "start") as start:
                response = app.test_client().post(
                    "/api/agent/ask",
                    json={
                        "prompt": "Do not submit",
                        "workspace_path": raw_root,
                        "operating_system": "macos",
                        "browser": "safari",
                        "platform": "grok",
                        "model": "grok-build",
                    },
                )

        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.get_json()["code"], "safari_cache_busy")
        start.assert_not_called()

    def test_safari_source_only_agent_request_is_rejected_before_admission(self) -> None:
        with TemporaryDirectory() as raw_root:
            app = create_app(Path(raw_root) / "local_store")
            agent_service = app.extensions["computer_use_agent_service"]
            with patch.object(agent_service, "_admission_guard") as admission:
                response = app.test_client().post(
                    "/api/agent/ask",
                    json={
                        "prompt": "Do not submit",
                        "workspace_path": raw_root,
                        "operating_system": "macos",
                        "browser": "safari",
                        "platform": "gemini",
                        "model": "gemini-3.1-pro",
                    },
                )

        self.assertEqual(response.status_code, 409)
        self.assertIn(
            "Safari can browse Gemini Recent sessions here",
            response.get_json()["error"],
        )
        admission.assert_not_called()

    def test_safari_claude_agent_request_passes_the_execution_gate(self) -> None:
        with TemporaryDirectory() as raw_root:
            app = create_app(Path(raw_root) / "local_store")
            agent_service = app.extensions["computer_use_agent_service"]
            with patch(
                "app.core.computer_use_agent.detect_host_operating_system",
                return_value="macos",
            ), patch.object(
                agent_service,
                "_admission_guard",
                side_effect=RuntimeError("Admission reached."),
            ) as admission:
                response = app.test_client().post(
                    "/api/agent/ask",
                    json={
                        "prompt": "Do not submit",
                        "workspace_path": raw_root,
                        "operating_system": "macos",
                        "browser": "safari",
                        "platform": "claude",
                        "model": "claude-auto",
                    },
                )

        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.get_json()["error"], "The Agent task could not be started. Check local diagnostics and try again.")
        self.assertNotIn("Admission reached.", response.get_data(as_text=True))
        admission.assert_called_once()

    def test_only_agent_gemini_readiness_prefers_the_initialized_debug_profile(self) -> None:
        status_payload = {
            "platform": "gemini",
            "browser": "edge",
            "browser_label": "Edge",
            "logged_in": True,
            "can_download": True,
            "account_name": "Google account",
            "message": "Ready",
        }
        with TemporaryDirectory() as raw_root:
            app = create_app(Path(raw_root) / "local_store")
            with patch(
                "app.web.agent_routes.probe_browser_session",
                return_value=status_payload,
            ) as probe, patch(
                "app.web.agent_routes.probe_and_collect_gemini_sources",
                return_value=(status_payload, {"recent_sessions": [], "projects": []}),
            ) as bootstrap:
                with app.test_client() as client:
                    agent_response = client.get(
                        "/api/browser-session?platform=gemini&browser=edge&scope=agent"
                    )
                    cache_response = client.get(
                        "/api/browser-session?platform=gemini&browser=edge"
                    )

        self.assertEqual(agent_response.status_code, 200)
        self.assertEqual(cache_response.status_code, 200)
        bootstrap.assert_called_once_with(
            "edge",
            ANY,
            silent=True,
        )
        self.assertEqual(probe.call_count, 1)
        self.assertEqual(
            probe.call_args.kwargs,
            {
                "silent": False,
                "prefer_initialized_debug_profile": False,
            },
        )

    def test_windows_active_agent_history_miss_returns_busy_without_collection(self) -> None:
        conversation_url = "https://chatgpt.com/c/windows-busy"
        with TemporaryDirectory() as raw_root:
            app = create_app(Path(raw_root) / "local_store")
            pool = app.extensions["agent_session_pool"]
            with patch("app.web.agent_routes.is_windows_host", return_value=True), patch.object(
                pool,
                "has_active_worker",
                return_value=True,
            ), patch(
                "app.web.agent_routes.fetch_chatgpt_conversation_history"
            ) as history:
                with app.test_client() as client:
                    response = client.get(
                        "/api/agent/chatgpt-session-history?browser=edge&conversation_url="
                        f"{conversation_url}"
                    )

        self.assertEqual(response.status_code, 409)
        self.assertIn("Agent task is running", response.get_json()["error"])
        history.assert_not_called()

    def test_macos_active_safari_agent_history_miss_returns_busy_without_collection(
        self,
    ) -> None:
        conversation_url = "https://grok.com/c/safari-busy"
        with TemporaryDirectory() as raw_root:
            app = create_app(Path(raw_root) / "local_store")
            pool = app.extensions["agent_session_pool"]
            with patch("app.web.agent_routes.is_macos_host", return_value=True), patch.object(
                pool,
                "has_active_worker",
                return_value=True,
            ), patch(
                "app.web.agent_routes.fetch_grok_conversation_history"
            ) as history:
                with app.test_client() as client:
                    response = client.get(
                        "/api/agent/grok-session-history?browser=safari&conversation_url="
                        f"{conversation_url}"
                    )

        self.assertEqual(response.status_code, 409)
        self.assertIn("Agent task is running", response.get_json()["error"])
        history.assert_not_called()

    def test_windows_active_agent_suppresses_explicit_source_refresh(self) -> None:
        with TemporaryDirectory() as raw_root:
            app = create_app(Path(raw_root) / "local_store")
            pool = app.extensions["agent_session_pool"]
            with patch("app.web.agent_routes.is_windows_host", return_value=True), patch.object(
                pool,
                "has_active_worker",
                return_value=True,
            ), patch("app.web.agent_routes.list_agent_sources") as sources:
                with app.test_client() as client:
                    response = client.get(
                        "/api/agent/sources?platform=grok&browser=edge&refresh=1"
                    )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["cache"]["status"], "unprobed")
        sources.assert_not_called()

    def test_windows_active_agent_serves_stale_empty_history_without_refresh(self) -> None:
        conversation_url = "https://chatgpt.com/c/windows-empty"
        cached_payload = {
            "conversation_url": conversation_url,
            "title": "Empty session",
            "history": [],
            "limit": 100,
        }
        with TemporaryDirectory() as raw_root:
            app = create_app(Path(raw_root) / "local_store")
            pool = app.extensions["agent_session_pool"]
            app.extensions["agent_source_cache"].store(
                platform="chatgpt",
                browser="edge",
                source_kind="session-history",
                project_url=conversation_url,
                payload=cached_payload,
                now=datetime(2000, 1, 1, tzinfo=timezone.utc),
            )
            with patch("app.web.agent_routes.is_windows_host", return_value=True), patch.object(
                pool,
                "has_active_worker",
                return_value=True,
            ), patch(
                "app.web.agent_routes.fetch_chatgpt_conversation_history"
            ) as history, patch(
                "app.core.agent_source_cache.AgentSourceCache._start_background_refresh_locked"
            ) as background_refresh:
                with app.test_client() as client:
                    response = client.get(
                        "/api/agent/chatgpt-session-history?browser=edge&conversation_url="
                        f"{conversation_url}&refresh=1"
                    )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["title"], "Empty session")
        self.assertEqual(response.get_json()["history"], [])
        self.assertEqual(response.get_json()["cache"]["status"], "stale")
        history.assert_not_called()
        background_refresh.assert_not_called()

    def test_tunnel_project_selection_is_local_exact_and_revision_guarded(self) -> None:
        """Expose local roots while selecting only registered ids with CAS."""
        with TemporaryDirectory() as raw_root:
            root = Path(raw_root)
            first = root / "project-a"
            second = root / "project-b"
            first.mkdir()
            second.mkdir()
            registry_path = root / "settings" / "tunnel-projects.json"
            registry_path.parent.mkdir()
            registry_path.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "projects": [
                            {"id": "alpha", "root": str(first), "writable": True},
                            {"id": "reference", "root": str(second), "writable": False},
                        ],
                    }
                ),
                encoding="utf-8",
            )
            app = create_app(
                root / "store",
                computer_use_settings_path=root / "settings" / "settings.json",
                computer_use_runtime_root=root / "runtime",
                tunnel_projects_path=registry_path,
                agent_external_operations_enabled=False,
            )
            with app.test_client() as client:
                page = client.get("/agent/tunnel/chatgpt")
                self.assertEqual(page.status_code, 200)
                rendered_page = page.get_data(as_text=True)
                self.assertNotIn('class="agent-tunnel-project-details"', rendered_page)
                self.assertNotIn('data-agent-tunnel-project-use=', rendered_page)
                self.assertNotIn('id="agent_tunnel_project_path_status"', rendered_page)
                self.assertIn("data-directory-picker-native", rendered_page)

                initial = client.get("/api/agent/tunnel/project").get_json()["project_context"]
                self.assertEqual(initial["revision"], 0)
                self.assertIsNone(initial["current"])
                self.assertEqual(initial["projects"][0]["root"], str(first.resolve()))
                self.assertEqual(initial["projects"][0]["access"], "Read and write")
                self.assertEqual(initial["projects"][1]["access"], "Read only")
                self.assertTrue(all(item["registered"] for item in initial["projects"]))
                self.assertEqual(initial["selected_project_ids"], ["alpha", "reference"])

                selected = client.post(
                    "/api/agent/tunnel/project",
                    json={"project_id": "alpha", "expected_revision": 0},
                )
                self.assertEqual(selected.status_code, 200)
                current = selected.get_json()["project_context"]
                self.assertEqual(current["current"]["id"], "alpha")
                self.assertEqual(current["revision"], 1)
                self.assertRegex(current["current"]["identity"], r"^[0-9a-f]{16}$")

                invalid_subset = client.post(
                    "/api/agent/tunnel/project",
                    json={
                        "project_id": "alpha",
                        "selected_project_ids": ["reference"],
                        "expected_revision": 1,
                    },
                )
                self.assertEqual(invalid_subset.status_code, 400)
                self.assertEqual(
                    app.extensions["tunnel_mcp_service"].selection_store.load().revision,
                    1,
                )

                service = app.extensions["tunnel_mcp_service"]
                rpc_status, rpc_body = service.handle(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "tools/call",
                        "params": {"name": "current_project", "arguments": {}},
                    },
                    {},
                )
                self.assertEqual(rpc_status, 200)
                discovered = rpc_body["result"]["structuredContent"]
                self.assertEqual(discovered["current_project"]["id"], "alpha")
                self.assertEqual(
                    discovered["current_project"]["identity"],
                    current["current"]["identity"],
                )
                self.assertEqual(discovered["selection"]["revision"], 1)
                self.assertNotIn(str(first.resolve()), json.dumps(discovered))
                self.assertNotIn(str(second.resolve()), json.dumps(discovered))

                stale = client.post(
                    "/api/agent/tunnel/project",
                    json={"project_id": "reference", "expected_revision": 0},
                )
                self.assertEqual(stale.status_code, 409)
                self.assertEqual(
                    app.extensions["tunnel_mcp_service"].selection_store.load().project_id,
                    "alpha",
                )
                injected = client.post(
                    "/api/agent/tunnel/project",
                    json={
                        "project_id": "reference",
                        "expected_revision": 1,
                        "root": str(second),
                    },
                )
                self.assertEqual(injected.status_code, 400)

                chosen = root / "chosen project"
                chosen.mkdir()
                registered = client.post(
                    "/api/agent/tunnel/project/register",
                    json={"path": str(chosen), "expected_revision": 1},
                )
                self.assertEqual(registered.status_code, 200)
                context = registered.get_json()["project_context"]
                self.assertEqual(context["current"]["id"], "chosen-project")
                self.assertEqual(context["current"]["access"], "Read and write")
                self.assertEqual(
                    context["selected_project_ids"], ["alpha", "reference", "chosen-project"]
                )
                saved = json.loads(registry_path.read_text(encoding="utf-8"))
                self.assertEqual(
                    saved["projects"][-1],
                    {"id": "chosen-project", "root": str(chosen.resolve()), "writable": True},
                )
                stale_root = root / "stale project"
                stale_root.mkdir()
                stale = client.post(
                    "/api/agent/tunnel/project/register",
                    json={"path": str(stale_root), "expected_revision": 1},
                )
                self.assertEqual(stale.status_code, 409)
                self.assertEqual(
                    len(json.loads(registry_path.read_text(encoding="utf-8"))["projects"]), 3
                )
                again = client.post(
                    "/api/agent/tunnel/project/register",
                    json={"path": str(chosen), "expected_revision": 2},
                )
                self.assertEqual(again.status_code, 200)
                self.assertEqual(
                    len(json.loads(registry_path.read_text(encoding="utf-8"))["projects"]), 3
                )
                nested = client.post(
                    "/api/agent/tunnel/project/register",
                    json={"path": str(first / "."), "expected_revision": 3},
                )
                self.assertEqual(nested.status_code, 200)
                (first / "inner").mkdir()
                overlapping = client.post(
                    "/api/agent/tunnel/project/register",
                    json={"path": str(first / "inner"), "expected_revision": 4},
                )
                self.assertEqual(overlapping.status_code, 400)

                service.selection_store.save(
                    "alpha", selected_project_ids=["alpha"], expected_revision=4
                )
                restored = client.get("/api/agent/tunnel/project").get_json()[
                    "project_context"
                ]
                self.assertEqual(
                    restored["selected_project_ids"],
                    ["alpha"],
                )
                self.assertEqual(
                    {item["id"]: item["selected"] for item in restored["projects"]},
                    {"alpha": True, "reference": False, "chosen-project": False},
                )

                later = root / "later project"
                later.mkdir()
                registered_later = client.post(
                    "/api/agent/tunnel/project/register",
                    json={"path": str(later), "expected_revision": 5},
                )
                self.assertEqual(registered_later.status_code, 200)
                self.assertEqual(
                    registered_later.get_json()["project_context"]["selected_project_ids"],
                    ["alpha", "later-project"],
                )

    def test_adding_the_implicit_git_root_creates_a_registered_tunnel_project(self) -> None:
        with TemporaryDirectory() as raw_root:
            root = Path(raw_root)
            repository = root / "solo"
            repository.mkdir()
            subprocess.run(
                ["git", "init", "-q", str(repository)],
                check=True,
                capture_output=True,
            )
            registry_path = root / "settings" / "tunnel-projects.json"
            app = create_app(
                root / "store",
                computer_use_settings_path=root / "settings" / "settings.json",
                computer_use_runtime_root=root / "runtime",
                tunnel_projects_path=registry_path,
                agent_external_operations_enabled=False,
            )
            app.extensions["computer_use_settings"].update(
                ComputerUseSettings(workspace_path=str(repository))
            )

            with app.test_client() as client:
                initial = client.get("/api/agent/tunnel/project").get_json()["project_context"]
                self.assertFalse(initial["registry_configured"])
                self.assertFalse(initial["current"]["registered"])

                response = client.post(
                    "/api/agent/tunnel/project/register",
                    json={"path": str(repository), "expected_revision": 0},
                )

                self.assertEqual(response.status_code, 200)
                context = response.get_json()["project_context"]
                self.assertTrue(context["registry_configured"])
                self.assertTrue(context["current"]["registered"])
                self.assertEqual(context["current"]["id"], "solo")
                self.assertEqual(context["selected_project_ids"], ["solo"])
                self.assertEqual(len(json.loads(registry_path.read_text())["projects"]), 1)

    def test_tunnel_registry_mutations_roll_back_when_selection_save_fails(self) -> None:
        """A failed second file write must not change the bridged project set."""
        with TemporaryDirectory() as raw_root:
            root = Path(raw_root)
            first = root / "alpha"
            second = root / "beta"
            first.mkdir()
            second.mkdir()
            registry_path = root / "settings" / "tunnel-projects.json"
            app = create_app(
                root / "store",
                computer_use_settings_path=root / "settings" / "settings.json",
                computer_use_runtime_root=root / "runtime",
                tunnel_projects_path=registry_path,
                agent_external_operations_enabled=False,
            )
            service = app.extensions["tunnel_mcp_service"]

            with patch.object(
                service.selection_store, "save", side_effect=OSError("sk-private-test-error"),
            ):
                with app.test_client() as client:
                    failed_add = client.post(
                        "/api/agent/tunnel/project/register",
                        json={"path": str(first), "expected_revision": 0},
                    )
            self.assertEqual(failed_add.status_code, 500)
            self.assertFalse(registry_path.exists())
            self.assertNotIn("sk-private-test-error", json.dumps(failed_add.get_json()))

            registry_path.parent.mkdir(parents=True, exist_ok=True)
            registry_path.write_text(
                json.dumps({
                    "schema_version": 1,
                    "projects": [
                        {"id": "alpha", "root": str(first), "writable": True},
                        {"id": "beta", "root": str(second), "writable": True},
                    ],
                }),
                encoding="utf-8",
            )
            original = registry_path.read_bytes()
            with patch.object(
                service.selection_store, "save", side_effect=OSError("sk-private-test-error"),
            ):
                with app.test_client() as client:
                    failed_remove = client.post(
                        "/api/agent/tunnel/project/unregister",
                        json={"project_id": "alpha", "expected_revision": 0},
                    )
            self.assertEqual(failed_remove.status_code, 500)
            self.assertEqual(registry_path.read_bytes(), original)
            self.assertNotIn("sk-private-test-error", json.dumps(failed_remove.get_json()))

    def test_concurrent_tunnel_registration_rechecks_revision_before_granting_access(self) -> None:
        """A stale window cannot register another root while a first save is pending."""
        from threading import Event, Thread

        with TemporaryDirectory() as raw_root:
            root = Path(raw_root)
            first = root / "alpha"
            second = root / "beta"
            first.mkdir()
            second.mkdir()
            registry_path = root / "settings" / "tunnel-projects.json"
            registry_path.parent.mkdir()
            registry_path.write_text(
                json.dumps({"schema_version": 1, "projects": []}), encoding="utf-8",
            )
            app = create_app(
                root / "store",
                computer_use_settings_path=root / "settings" / "settings.json",
                computer_use_runtime_root=root / "runtime",
                tunnel_projects_path=registry_path,
                agent_external_operations_enabled=False,
            )
            registry = app.extensions["tunnel_mcp_service"].registry
            original_register = registry.register
            first_registered = Event()
            release_first = Event()
            second_started = Event()
            second_done = Event()
            responses = {}

            def held_register(path, workspace_path=""):
                project = original_register(path, workspace_path)
                if path == str(first):
                    first_registered.set()
                    if not release_first.wait(5):
                        raise AssertionError("The first registration was not released.")
                return project

            def post_registration(name, path):
                if name == "second":
                    second_started.set()
                with app.test_client() as client:
                    responses[name] = client.post(
                        "/api/agent/tunnel/project/register",
                        json={"path": str(path), "expected_revision": 0},
                    )
                if name == "second":
                    second_done.set()

            with patch.object(registry, "register", side_effect=held_register):
                first_thread = Thread(target=post_registration, args=("first", first))
                second_thread = Thread(target=post_registration, args=("second", second))
                first_thread.start()
                try:
                    self.assertTrue(first_registered.wait(5))
                    second_thread.start()
                    self.assertTrue(second_started.wait(5))
                    self.assertFalse(second_done.wait(0.2))
                finally:
                    release_first.set()
                    first_thread.join(timeout=5)
                    if second_thread.ident is not None:
                        second_thread.join(timeout=5)

            self.assertFalse(first_thread.is_alive())
            self.assertFalse(second_thread.is_alive())
            self.assertEqual(responses["first"].status_code, 200)
            self.assertEqual(responses["second"].status_code, 409)
            self.assertEqual(
                [item["id"] for item in json.loads(registry_path.read_text())["projects"]],
                ["alpha"],
            )

    def test_independent_tunnel_apps_serialize_registry_rollback_and_registration(self) -> None:
        """One failed app transaction cannot undo another app's committed root."""
        from threading import Event, Thread

        with TemporaryDirectory() as raw_root:
            root = Path(raw_root)
            first = root / "alpha"
            second = root / "beta"
            first.mkdir()
            second.mkdir()
            registry_path = root / "settings" / "tunnel-projects.json"
            registry_path.parent.mkdir()
            registry_path.write_text(
                json.dumps({"schema_version": 1, "projects": []}), encoding="utf-8",
            )
            shared_settings_path = root / "settings" / "settings.json"
            apps = [
                create_app(
                    root / f"store-{index}",
                    computer_use_settings_path=shared_settings_path,
                    computer_use_runtime_root=root / f"runtime-{index}",
                    tunnel_projects_path=registry_path,
                    agent_external_operations_enabled=False,
                )
                for index in (1, 2)
            ]
            first_store = apps[0].extensions["tunnel_mcp_service"].selection_store
            first_save_started = Event()
            release_first_save = Event()
            second_started = Event()
            second_done = Event()
            responses = {}

            def fail_after_registry_write(*args, **kwargs):
                first_save_started.set()
                if not release_first_save.wait(5):
                    raise AssertionError("The first app was not released.")
                raise OSError("The selection file could not be saved.")

            def post_registration(name, app, path):
                if name == "second":
                    second_started.set()
                with app.test_client() as client:
                    responses[name] = client.post(
                        "/api/agent/tunnel/project/register",
                        json={"path": str(path), "expected_revision": 0},
                    )
                if name == "second":
                    second_done.set()

            with patch.object(first_store, "save", side_effect=fail_after_registry_write):
                first_thread = Thread(
                    target=post_registration,
                    args=("first", apps[0], first),
                )
                second_thread = Thread(
                    target=post_registration,
                    args=("second", apps[1], second),
                )
                first_thread.start()
                try:
                    self.assertTrue(first_save_started.wait(5))
                    second_thread.start()
                    self.assertTrue(second_started.wait(5))
                    self.assertFalse(second_done.wait(0.2))
                finally:
                    release_first_save.set()
                    first_thread.join(timeout=5)
                    if second_thread.ident is not None:
                        second_thread.join(timeout=5)

            self.assertFalse(first_thread.is_alive())
            self.assertFalse(second_thread.is_alive())
            self.assertEqual(responses["first"].status_code, 500)
            self.assertEqual(responses["second"].status_code, 200)
            self.assertEqual(
                [item["id"] for item in json.loads(registry_path.read_text())["projects"]],
                ["beta"],
            )
            self.assertEqual(first_store.load().revision, 1)
            lock_path = registry_path.with_name(f".{registry_path.name}.lock")
            self.assertTrue(lock_path.is_file())
            self.assertEqual(owner_only_problem(lock_path), "")
            if os.name == "posix":
                self.assertEqual(lock_path.stat().st_mode & 0o077, 0)

    def test_tunnel_project_change_reconnects_only_after_a_qualified_chatgpt_save(self) -> None:
        """A confirmed writable selection refreshes ChatGPT before the response."""
        from app.core.tunnel_credentials import TunnelCredentials, save_tunnel_credentials

        with TemporaryDirectory() as raw_root:
            root = Path(raw_root)
            first = root / "first"
            second = root / "second"
            for project_root in (first, second):
                project_root.mkdir()
            registry_path = root / "settings" / "tunnel-projects.json"
            registry_path.parent.mkdir()
            registry_path.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "projects": [
                            {"id": "alpha", "root": str(first), "writable": True},
                            {"id": "beta", "root": str(second), "writable": True},
                        ],
                    }
                ),
                encoding="utf-8",
            )
            credentials_path = root / "settings" / "tunnel-credentials.json"
            save_tunnel_credentials(
                TunnelCredentials("tunnel_" + "a" * 32, "sk-valid-test-key"),
                credentials_path,
            )
            app = create_app(
                root / "store",
                computer_use_settings_path=root / "settings" / "settings.json",
                computer_use_runtime_root=root / "runtime",
                tunnel_credentials_path=credentials_path,
                tunnel_projects_path=registry_path,
                agent_external_operations_enabled=False,
            )
            runtime = app.extensions["tunnel_runtime"]
            service = app.extensions["tunnel_mcp_service"]
            with patch.object(runtime, "connect") as reconnect, app.test_client() as client:
                selected = client.post(
                    "/api/agent/tunnel/project?platform=chatgpt",
                    json={"project_id": "alpha", "expected_revision": 0},
                )
                self.assertEqual(selected.status_code, 200)
                reconnect.assert_called_once_with()

                switched = client.post(
                    "/api/agent/tunnel/project?platform=chatgpt",
                    json={"project_id": "beta", "expected_revision": 1},
                )
                self.assertEqual(switched.status_code, 200)
                current = switched.get_json()["project_context"]["current"]
                self.assertEqual(current["id"], "beta")
                self.assertTrue(current["writable"])
                self.assertEqual(reconnect.call_count, 2)

                rpc_status, rpc_body = service.handle(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "tools/call",
                        "params": {
                            "name": "write_file",
                            "arguments": {
                                "project": "beta",
                                "project_identity": current["identity"],
                                "request_id": "auto-reconnect-write-0001",
                                "path": "created.txt",
                                "content": "ready\n",
                            },
                        },
                    },
                    {},
                )
                self.assertEqual(rpc_status, 200)
                self.assertFalse(rpc_body["result"]["isError"])
                self.assertEqual((second / "created.txt").read_text(), "ready\n")
                self.assertFalse((first / "created.txt").exists())

                repeated = client.post(
                    "/api/agent/tunnel/project?platform=chatgpt",
                    json={"project_id": "beta", "expected_revision": 2},
                )
                self.assertEqual(repeated.status_code, 200)
                self.assertEqual(reconnect.call_count, 2)

                narrowed = client.post(
                    "/api/agent/tunnel/project?platform=chatgpt",
                    json={
                        "project_id": "beta",
                        "selected_project_ids": ["beta"],
                        "expected_revision": 3,
                    },
                )
                self.assertEqual(narrowed.status_code, 200)
                self.assertEqual(
                    narrowed.get_json()["project_context"]["selected_project_ids"],
                    ["beta"],
                )
                self.assertEqual(reconnect.call_count, 2)

                stale = client.post(
                    "/api/agent/tunnel/project?platform=chatgpt",
                    json={"project_id": "alpha", "expected_revision": 1},
                )
                self.assertEqual(stale.status_code, 409)
                self.assertEqual(reconnect.call_count, 2)

                gemini = client.post(
                    "/api/agent/tunnel/project?platform=gemini",
                    json={"project_id": "alpha", "expected_revision": 4},
                )
                self.assertEqual(gemini.status_code, 200)
                self.assertEqual(reconnect.call_count, 2)

                third = root / "third"
                third.mkdir()
                registered = client.post(
                    "/api/agent/tunnel/project/register?platform=chatgpt",
                    json={"path": str(third), "expected_revision": 5},
                )
                self.assertEqual(registered.status_code, 200)
                self.assertEqual(registered.get_json()["project_context"]["current"]["id"], "third")
                self.assertEqual(reconnect.call_count, 3)

                removed = client.post(
                    "/api/agent/tunnel/project/unregister?platform=chatgpt",
                    json={"project_id": "third", "expected_revision": 6},
                )
                self.assertEqual(removed.status_code, 200)
                self.assertEqual(removed.get_json()["project_context"]["current"]["id"], "beta")
                self.assertEqual(reconnect.call_count, 3)

                save_tunnel_credentials(TunnelCredentials(), credentials_path)
                unqualified = client.post(
                    "/api/agent/tunnel/project?platform=chatgpt",
                    json={"project_id": "beta", "expected_revision": 7},
                )
                self.assertEqual(unqualified.status_code, 200)
                self.assertEqual(reconnect.call_count, 3)

                save_tunnel_credentials(
                    TunnelCredentials("tunnel_" + "a" * 32, "sk-valid-test-key"),
                    credentials_path,
                )
                reconnect.side_effect = RuntimeError("sk-private-error-must-not-leak")
                failed_reconnect = client.post(
                    "/api/agent/tunnel/project?platform=chatgpt",
                    json={"project_id": "alpha", "expected_revision": 8},
                )
                self.assertEqual(failed_reconnect.status_code, 200)
                failed_payload = failed_reconnect.get_json()
                self.assertEqual(failed_payload["project_context"]["current"]["id"], "alpha")
                self.assertEqual(failed_payload["project_context"]["revision"], 9)
                self.assertEqual(failed_payload["presentation"]["tone"], "error")
                self.assertIn("selection was saved", failed_payload["presentation"]["message"])
                self.assertNotIn("sk-private-error-must-not-leak", json.dumps(failed_payload))
                self.assertEqual(reconnect.call_count, 4)

                polled = client.get("/api/agent/tunnel/status?platform=chatgpt").get_json()
                self.assertEqual(polled["state"], "error")
                self.assertEqual(polled["project_context"]["current"]["id"], "alpha")
                self.assertEqual(polled["presentation"]["tone"], "error")

                fourth = root / "fourth"
                fourth.mkdir()
                failed_registration_reconnect = client.post(
                    "/api/agent/tunnel/project/register?platform=chatgpt",
                    json={"path": str(fourth), "expected_revision": 9},
                )
                self.assertEqual(failed_registration_reconnect.status_code, 200)
                registration_payload = failed_registration_reconnect.get_json()
                self.assertEqual(registration_payload["project_context"]["current"]["id"], "fourth")
                self.assertTrue(registration_payload["project_context"]["current"]["writable"])
                self.assertEqual(registration_payload["presentation"]["tone"], "error")
                self.assertEqual(reconnect.call_count, 5)

    def test_manual_tunnel_disconnect_survives_project_saves_until_connect(self) -> None:
        """Selection and registration respect a manual stop until explicit Connect."""
        from app.core.tunnel_credentials import TunnelCredentials, save_tunnel_credentials

        with TemporaryDirectory() as raw_root:
            root = Path(raw_root)
            first = root / "first"
            second = root / "second"
            third = root / "third"
            fourth = root / "fourth"
            for project_root in (first, second, third, fourth):
                project_root.mkdir()
            settings = root / "settings"
            settings.mkdir()
            registry_path = settings / "tunnel-projects.json"
            registry_path.write_text(
                json.dumps({
                    "schema_version": 1,
                    "projects": [
                        {"id": "alpha", "root": str(first), "writable": True},
                        {"id": "beta", "root": str(second), "writable": True},
                    ],
                }),
                encoding="utf-8",
            )
            credentials_path = settings / "tunnel-credentials.json"
            save_tunnel_credentials(
                TunnelCredentials("tunnel_" + "a" * 32, "sk-valid-test-key"),
                credentials_path,
            )
            app = create_app(
                root / "store",
                computer_use_settings_path=settings / "computer-use-agent.json",
                computer_use_runtime_root=root / "runtime",
                tunnel_credentials_path=credentials_path,
                tunnel_projects_path=registry_path,
                agent_external_operations_enabled=False,
            )
            runtime = app.extensions["tunnel_runtime"]
            with patch.object(runtime, "restart") as restart, app.test_client() as client:
                started = client.post("/api/agent/tunnel/connect")
                self.assertEqual(started.status_code, 200)
                self.assertTrue(started.get_json()["enabled"])
                self.assertEqual(restart.call_count, 1)

                stopped = client.post("/api/agent/tunnel/disconnect")
                self.assertEqual(stopped.status_code, 200)
                self.assertEqual(stopped.get_json()["state"], "disconnected")
                self.assertFalse(stopped.get_json()["enabled"])

                selected = client.post(
                    "/api/agent/tunnel/project?platform=chatgpt",
                    json={"project_id": "alpha", "expected_revision": 0},
                )
                self.assertEqual(selected.status_code, 200)
                self.assertEqual(selected.get_json()["project_context"]["current"]["id"], "alpha")
                self.assertEqual(selected.get_json()["state"], "disconnected")
                self.assertFalse(selected.get_json()["enabled"])

                registered = client.post(
                    "/api/agent/tunnel/project/register?platform=chatgpt",
                    json={"path": str(third), "expected_revision": 1},
                )
                self.assertEqual(registered.status_code, 200)
                self.assertEqual(registered.get_json()["project_context"]["current"]["id"], "third")
                self.assertEqual(registered.get_json()["state"], "disconnected")
                self.assertFalse(registered.get_json()["enabled"])
                self.assertEqual(restart.call_count, 1)

                resumed = client.post("/api/agent/tunnel/connect")
                self.assertEqual(resumed.status_code, 200)
                self.assertTrue(resumed.get_json()["enabled"])
                self.assertEqual(restart.call_count, 2)

                switched = client.post(
                    "/api/agent/tunnel/project?platform=chatgpt",
                    json={"project_id": "beta", "expected_revision": 2},
                )
                self.assertEqual(switched.status_code, 200)
                self.assertEqual(switched.get_json()["project_context"]["current"]["id"], "beta")
                self.assertTrue(switched.get_json()["enabled"])
                self.assertEqual(restart.call_count, 3)

                registered_again = client.post(
                    "/api/agent/tunnel/project/register?platform=chatgpt",
                    json={"path": str(fourth), "expected_revision": 3},
                )
                self.assertEqual(registered_again.status_code, 200)
                self.assertEqual(
                    registered_again.get_json()["project_context"]["current"]["id"],
                    "fourth",
                )
                self.assertTrue(registered_again.get_json()["enabled"])
                self.assertEqual(restart.call_count, 4)

    def test_superseded_tunnel_selection_and_registration_cannot_reconnect(self) -> None:
        """An older saved response cannot restart after a later save connects."""
        from threading import Event, Thread

        from app.core.tunnel_credentials import TunnelCredentials, save_tunnel_credentials

        for first_operation in ("select", "register"):
            with self.subTest(first_operation=first_operation), TemporaryDirectory() as raw_root:
                root = Path(raw_root)
                first = root / "alpha"
                second = root / "beta"
                first.mkdir()
                second.mkdir()
                settings = root / "settings"
                settings.mkdir()
                registry_path = settings / "tunnel-projects.json"
                registry_path.write_text(
                    json.dumps({
                        "schema_version": 1,
                        "projects": [
                            {"id": "alpha", "root": str(first), "writable": True},
                            {"id": "beta", "root": str(second), "writable": True},
                        ],
                    }),
                    encoding="utf-8",
                )
                credentials_path = settings / "tunnel-credentials.json"
                save_tunnel_credentials(
                    TunnelCredentials("tunnel_" + "a" * 32, "sk-valid-test-key"),
                    credentials_path,
                )
                app = create_app(
                    root / "store",
                    computer_use_settings_path=settings / "computer-use-agent.json",
                    computer_use_runtime_root=root / "runtime",
                    tunnel_credentials_path=credentials_path,
                    tunnel_projects_path=registry_path,
                    agent_external_operations_enabled=False,
                )
                service = app.extensions["tunnel_mcp_service"]
                service.selection_store.save("alpha", selected_project_ids=["alpha"])
                runtime = app.extensions["tunnel_runtime"]
                runtime._enabled = True
                runtime._set_state("ready", "Initial client is ready.")
                third = root / "third"
                third.mkdir()
                first_saved = Event()
                release_first = Event()
                first_responses = []
                reconnect_revisions = []
                original_reconnect = runtime.connect_or_fail_closed

                def gated_reconnect(*, expected_revision, current_revision):
                    if expected_revision == 2:
                        first_saved.set()
                        if not release_first.wait(5):
                            raise AssertionError("The older request was not released.")
                    return original_reconnect(
                        expected_revision=expected_revision,
                        current_revision=current_revision,
                    )

                def fake_connect():
                    reconnect_revisions.append(service.selection_store.load().revision)
                    if len(reconnect_revisions) != 1:
                        raise RuntimeError("A stale request tried to reconnect.")
                    runtime._enabled = True
                    runtime._generation += 1
                    runtime._set_state("ready", "Fresh client is ready.")

                def first_request():
                    with app.test_client() as client:
                        if first_operation == "select":
                            response = client.post(
                                "/api/agent/tunnel/project?platform=chatgpt",
                                json={
                                    "project_id": "beta",
                                    "selected_project_ids": ["alpha", "beta"],
                                    "expected_revision": 1,
                                },
                            )
                        else:
                            response = client.post(
                                "/api/agent/tunnel/project/register?platform=chatgpt",
                                json={"path": str(third), "expected_revision": 1},
                            )
                        first_responses.append(response)

                with (
                    patch.object(runtime, "connect", side_effect=fake_connect),
                    patch.object(runtime, "connect_or_fail_closed", side_effect=gated_reconnect),
                ):
                    first_thread = Thread(target=first_request)
                    first_thread.start()
                    try:
                        self.assertTrue(first_saved.wait(5))
                        later_project = "alpha" if first_operation == "select" else "beta"
                        with app.test_client() as client:
                            later = client.post(
                                "/api/agent/tunnel/project?platform=chatgpt",
                                json={
                                    "project_id": later_project,
                                    "selected_project_ids": [later_project],
                                    "expected_revision": 2,
                                },
                            )
                            self.assertEqual(later.status_code, 200)
                            self.assertEqual(
                                later.get_json()["project_context"]["current"]["id"],
                                later_project,
                            )
                    finally:
                        release_first.set()
                        first_thread.join(timeout=5)

                self.assertFalse(first_thread.is_alive())
                self.assertEqual(len(first_responses), 1)
                self.assertEqual(first_responses[0].status_code, 200)
                self.assertEqual(reconnect_revisions, [3])
                self.assertEqual(runtime.snapshot()["state"], "ready")
                self.assertEqual(service.selection_store.load().revision, 3)
                self.assertEqual(
                    first_responses[0].get_json()["project_context"]["current"]["id"],
                    later_project,
                )

    def test_tunnel_project_removal_revokes_mapping_and_preserves_folder(self) -> None:
        """Removing even the final mapping must not revive an implicit fallback."""
        with TemporaryDirectory() as raw_root:
            root = Path(raw_root)
            first = root / "first"
            second = root / "second"
            first.mkdir()
            second.mkdir()
            (first / "keep.txt").write_text("keep", encoding="utf-8")
            registry_path = root / "settings" / "tunnel-projects.json"
            registry_path.parent.mkdir()
            registry_path.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "projects": [
                            {"id": "alpha", "root": str(first), "writable": True},
                            {"id": "beta", "root": str(second), "writable": True},
                        ],
                    }
                ),
                encoding="utf-8",
            )
            app = create_app(
                root / "store",
                computer_use_settings_path=root / "settings" / "settings.json",
                computer_use_runtime_root=root / "runtime",
                tunnel_projects_path=registry_path,
                agent_external_operations_enabled=False,
            )
            with app.test_client() as client:
                selected = client.post(
                    "/api/agent/tunnel/project",
                    json={
                        "project_id": "alpha",
                        "selected_project_ids": ["alpha", "beta"],
                        "expected_revision": 0,
                    },
                )
                self.assertEqual(selected.status_code, 200)

                stale = client.post(
                    "/api/agent/tunnel/project/unregister",
                    json={
                        "project_id": "alpha",
                        "expected_revision": 0,
                    },
                )
                self.assertEqual(stale.status_code, 409)
                self.assertEqual(
                    len(json.loads(registry_path.read_text())["projects"]), 2
                )

                removed = client.post(
                    "/api/agent/tunnel/project/unregister",
                    json={
                        "project_id": "alpha",
                        "expected_revision": 1,
                    },
                )
                self.assertEqual(removed.status_code, 200)
                context = removed.get_json()["project_context"]
                self.assertEqual(context["revision"], 2)
                self.assertEqual(context["current"]["id"], "beta")
                self.assertEqual(context["selected_project_ids"], ["beta"])
                self.assertEqual([item["id"] for item in context["projects"]], ["beta"])
                self.assertTrue((first / "keep.txt").is_file())
                self.assertEqual(
                    len(json.loads(registry_path.read_text())["projects"]), 1
                )

                last = client.post(
                    "/api/agent/tunnel/project/unregister",
                    json={
                        "project_id": "beta",
                        "expected_revision": 2,
                    },
                )
                self.assertEqual(last.status_code, 200)
                context = last.get_json()["project_context"]
                self.assertEqual(context["revision"], 3)
                self.assertIsNone(context["current"])
                self.assertEqual(context["projects"], [])
                self.assertEqual(context["selected_project_ids"], [])
                self.assertEqual(context["problem"], "")
                self.assertEqual(json.loads(registry_path.read_text())["projects"], [])
                self.assertTrue(second.is_dir())
                self.assertEqual(
                    app.extensions["tunnel_mcp_service"].registry.projects(str(first)),
                    (),
                )

                restored = client.post(
                    "/api/agent/tunnel/project/register",
                    json={
                        "path": str(first),
                        "expected_revision": 3,
                    },
                )
                self.assertEqual(restored.status_code, 200)
                self.assertEqual(
                    restored.get_json()["project_context"]["current"]["id"],
                    "first",
                )

    def test_tunnel_same_credentials_trigger_recovery_and_writable_availability(self) -> None:
        """A deliberate re-save recovers the client and write access is truthful."""
        from app.core.tunnel_projects import TunnelProject, project_availability

        with TemporaryDirectory() as raw_root:
            root = Path(raw_root)
            credentials_path = root / "settings" / "tunnel-credentials.json"
            credentials_path.parent.mkdir()
            tunnel_id = "tunnel_" + "a" * 32
            credentials_path.write_text(
                json.dumps({"tunnel_id": tunnel_id, "api_key": "sk-valid-test-key"}),
                encoding="utf-8",
            )
            app = create_app(
                root / "store",
                computer_use_settings_path=root / "settings" / "settings.json",
                computer_use_runtime_root=root / "runtime",
                tunnel_credentials_path=credentials_path,
                agent_external_operations_enabled=False,
            )
            runtime = app.extensions["tunnel_runtime"]
            with patch.object(runtime, "request_restart") as restart:
                with app.test_client() as client:
                    response = client.post(
                        "/api/agent/tunnel/credentials",
                        json={"tunnel_id": tunnel_id, "api_key": ""},
                    )
                self.assertEqual(response.status_code, 200)
                restart.assert_called_once_with(delay=0.05)

            project_root = root / "writable-project"
            project_root.mkdir()
            project = TunnelProject("main", project_root.resolve(), True)
            with patch("app.core.tunnel_projects.os.access") as access:
                access.side_effect = lambda _path, mode: mode != 2
                self.assertIn("not writable", project_availability(project))

    def test_isolated_agent_app_injects_private_state_and_blocks_external_operations(
        self,
    ) -> None:
        """Keep an explicit E2E app from touching host browser or Agent state."""
        with TemporaryDirectory() as raw_root:
            root = Path(raw_root)
            workspace = root / "workspace"
            workspace.mkdir()
            settings_path = root / "settings" / "computer-use-agent.json"
            runtime_root = root / "computer-use-runtime"
            app = create_app(
                root / "local-store",
                computer_use_settings_path=settings_path,
                computer_use_runtime_root=runtime_root,
                agent_external_operations_enabled=False,
            )
            settings_store = app.extensions["computer_use_settings"]
            agent_service = app.extensions["computer_use_agent_service"]
            self.assertEqual(settings_store._settings_path, settings_path)
            self.assertEqual(agent_service._runtime_root, runtime_root)

            tunnel_service = app.extensions["tunnel_mcp_service"]
            tunnel_runtime = app.extensions["tunnel_runtime"]
            tunnel_root = runtime_root / "tunnel"
            self.assertEqual(
                app.extensions["tunnel_credentials_path"],
                settings_path.with_name("tunnel-credentials.json"),
            )
            self.assertEqual(
                app.extensions["tunnel_projects_path"],
                settings_path.with_name("tunnel-projects.json"),
            )
            self.assertEqual(app.extensions["tunnel_runtime_root"], tunnel_root)
            self.assertEqual(tunnel_service.registry.path, app.extensions["tunnel_projects_path"])
            self.assertEqual(
                tunnel_service.selection_store.path,
                settings_path.with_name("tunnel-selection.json"),
            )
            self.assertEqual(tunnel_service._checks.root, tunnel_root / "tunnel-checks")
            self.assertEqual(tunnel_service._journal._root, tunnel_root / "tunnel-requests")
            self.assertEqual(tunnel_runtime._state_root, tunnel_root)

            calls: list[str] = []

            def poison(*_args, **_kwargs):
                calls.append("external")
                raise AssertionError("An isolated Agent app must not perform an external operation.")

            with patch(
                "app.web.agent_routes.probe_and_collect_chatgpt_sources",
                side_effect=poison,
            ), patch("app.web.agent_routes.probe_browser_session", side_effect=poison), patch(
                "app.web.agent_routes.list_agent_sources",
                side_effect=poison,
            ), patch(
                "app.web.agent_routes.list_chatgpt_agent_sources",
                side_effect=poison,
            ), patch(
                "app.web.agent_routes.list_chatgpt_project_sessions",
                side_effect=poison,
            ), patch("app.web.agent_routes.list_agent_project_sessions", side_effect=poison), patch(
                "app.web.agent_routes.fetch_chatgpt_conversation_history",
                side_effect=poison,
            ), patch("app.web.agent_routes.open_agent_in_browser", side_effect=poison), patch(
                "app.web.agent_routes.launch_terminal_authorization",
                side_effect=poison,
            ), patch.object(agent_service, "start", side_effect=poison), patch.object(
                agent_service,
                "recover",
                side_effect=poison,
            ), patch.object(agent_service, "request_stop", side_effect=poison), patch.object(
                agent_service,
                "request_resume",
                side_effect=poison,
            ), patch.object(app.extensions["chatgpt_service"], "start", side_effect=poison):
                with app.test_client() as client:
                    preferences_response = client.post(
                        "/api/agent/preferences",
                        json={
                            "workspace_path": str(workspace),
                            "operating_system": "macos",
                            "browser": "edge",
                            "platform": "chatgpt",
                            "model": "gpt-5.6-sol",
                            "chatgpt_effort": "highest_available",
                        },
                    )
                    browser_session_response = client.get(
                        "/api/browser-session?platform=chatgpt&browser=edge&scope=agent"
                    )
                    default_browser_session_response = client.get(
                        "/api/browser-session?platform=x&browser=edge"
                    )
                    blocked_responses = (
                        client.post("/api/agent/doctor/recover", json={"action": "continue"}),
                        client.post("/api/agent/terminal-authorization", json={"operating_system": "macos"}),
                        client.post("/api/agent/open-conversation", json={}),
                        client.post("/api/agent/ask", json={"prompt": "Do not run."}),
                        client.get("/api/agent/chatgpt-sources?browser=edge"),
                        client.get("/api/agent/sources?platform=chatgpt&browser=edge"),
                        client.get(
                            "/api/agent/chatgpt-project-sessions?browser=edge&project_url=https://chatgpt.com/g/demo"
                        ),
                        client.get(
                            "/api/agent/project-sessions?platform=chatgpt&browser=edge&project_url=https://chatgpt.com/g/demo"
                        ),
                        client.get(
                            "/api/agent/chatgpt-session-history?browser=edge&conversation_url=https://chatgpt.com/c/demo"
                        ),
                        client.post("/api/agent/stop", json={}),
                        client.post("/api/agent/resume", json={}),
                        client.post(
                            "/api/browser/chatgpt/session/refresh",
                            json={"conversation_url": "https://chatgpt.com/c/demo"},
                        ),
                    )

            self.assertEqual(preferences_response.status_code, 200)
            self.assertTrue(settings_path.is_file())
            self.assertEqual(settings_store.settings.workspace_path, str(workspace.resolve()))
            self.assertEqual(browser_session_response.status_code, 200)
            browser_session_payload = browser_session_response.get_json()
            self.assertFalse(browser_session_payload["can_download"])
            self.assertEqual(
                browser_session_payload["browser_session_freshness"]["kind"],
                "disabled",
            )
            self.assertEqual(default_browser_session_response.status_code, 200)
            self.assertEqual(
                default_browser_session_response.get_json()["browser_session_freshness"]["kind"],
                "disabled",
            )
            self.assertEqual(len(blocked_responses), 12)
            for response in blocked_responses:
                self.assertEqual(response.status_code, 409)
                self.assertEqual(
                    response.get_json()["error"],
                    "External Agent operations are disabled for this isolated application.",
                )
            self.assertEqual(calls, [])

    def test_agent_browser_status_card_uses_compact_provider_and_terminal_rows(self) -> None:
        app = create_app()

        with app.test_client() as client:
            response = client.get("/agent", follow_redirects=True)

        self.assertEqual(response.status_code, 200)
        body = response.get_data(as_text=True)
        self.assertIn('class="browser-session-status-card browser-session-status-card-compact"', body)
        self.assertIn('data-browser-session-account-label="ChatGPT"', body)
        self.assertIn(
            'class="browser-session-status-field-label">Account:</span>',
            body,
        )
        self.assertIn(
            'class="browser-session-status-field-label">Terminal:</span>',
            body,
        )
        self.assertRegex(
            body,
            r'class="browser-session-status-field-value" '
            r'data-agent-terminal-execution-copy>(Granted|Not granted)</span>',
        )
        self.assertIn('data-agent-terminal-execution-checkmark', body)
        self.assertNotIn('>Terminal permission</span>', body)
        status_item_start = body.index(
            '<div class="browser-session-status-item">',
            body.index('data-role="browser-session-status"'),
        )
        status_item_end = body.index('</div>', status_item_start) + len('</div>')
        status_item = body[status_item_start:status_item_end]
        self.assertIn('data-role="browser-session-spinner"', status_item)
        self.assertIn('data-role="browser-session-account"', status_item)
        self.assertLess(
            status_item.index('data-role="browser-session-spinner"'),
            status_item.index('data-role="browser-session-account"'),
        )

    def test_agent_status_renders_safe_markdown_for_live_updates(self) -> None:
        app = create_app()
        agent_service = app.extensions["computer_use_agent_service"]
        snapshot = agent_service.snapshot()
        snapshot["response"] = "**Verified** <script>alert('x')</script>"
        snapshot["run_revision"] = 73
        snapshot["history"] = [
            {
                "prompt": "Inspect rendering",
                "response": "**History** <script>alert('history')</script>",
            }
        ]

        with patch.object(agent_service, "snapshot", return_value=snapshot):
            with app.test_client() as client:
                payload = client.get("/api/agent/status").get_json()

        response_html = payload["agent"]["response_html"]
        self.assertIn("<strong>Verified</strong>", response_html)
        self.assertNotIn("<script>", response_html)
        self.assertIn("&lt;script&gt;", response_html)
        history_html = payload["agent"]["history"][0]["response_html"]
        self.assertIn("<strong>History</strong>", history_html)
        self.assertNotIn("<script>", history_html)
        self.assertIn("&lt;script&gt;", history_html)
        self.assertEqual(payload["agent"]["run_revision"], 73)

    def test_agent_failed_session_delete_forwards_remote_absence_guard(self) -> None:
        app = create_app()
        pool = app.extensions["agent_session_pool"]
        with patch.object(
            pool,
            "dismiss_failed",
            return_value={
                "session_id": "a" * 32,
                "run_id": "run-" + "b" * 32,
                "conversation_url": "",
            },
        ) as dismiss:
            with app.test_client() as client:
                response = client.delete(
                    "/api/agent/session",
                    json={
                        "session_id": "a" * 32,
                        "conversation_url": "",
                        "remote_record_absent": True,
                    },
                )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.get_json()["deleted"])
        dismiss.assert_called_once_with(
            "a" * 32,
            expected_conversation_url="",
            remote_record_absent=True,
        )

    def test_agent_status_isolates_a_foreign_running_snapshot_for_the_requested_route(self) -> None:
        """Keep the polling API on the same privacy boundary as the rendered Agent page."""
        app = create_app()
        agent_service = app.extensions["computer_use_agent_service"]
        snapshot = agent_service.snapshot()
        snapshot.update(
            {
                "running": True,
                "phase": "running",
                "browser": "edge",
                "platform": "chatgpt",
                "workspace_path": "/tmp/foreign-agent-workspace",
                "prompt": "FOREIGN_STATUS_PROMPT_SENTINEL",
                "response": "FOREIGN_STATUS_RESPONSE_SENTINEL",
                "last_error": "FOREIGN_STATUS_ERROR_SENTINEL",
                "activity": [{"label": "FOREIGN_STATUS_ACTIVITY_SENTINEL"}],
                "history": [{"prompt": "FOREIGN_STATUS_HISTORY_SENTINEL"}],
                "run_id": "FOREIGN_STATUS_RUN_SENTINEL",
                "agentic_token_count": 1_234_567,
                "agentic_transcript_tokens": 765_432,
                "agentic_token_method": "utf8_quarter_estimate",
            }
        )

        with patch.object(agent_service, "snapshot", return_value=snapshot):
            with app.test_client() as client:
                response = client.get(
                    "/api/agent/status",
                    headers={
                        "X-CacheLikes-Agent-Browser": "edge",
                        "X-CacheLikes-Agent-Platform": "chatgpt",
                        "X-CacheLikes-Agent-Workspace": "/tmp/current-agent-workspace",
                    },
                )

        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        isolated_agent = json.dumps(payload["agent"], sort_keys=True)
        for sentinel in (
            "FOREIGN_STATUS_PROMPT_SENTINEL",
            "FOREIGN_STATUS_RESPONSE_SENTINEL",
            "FOREIGN_STATUS_ERROR_SENTINEL",
            "FOREIGN_STATUS_ACTIVITY_SENTINEL",
            "FOREIGN_STATUS_HISTORY_SENTINEL",
            "/tmp/foreign-agent-workspace",
        ):
            self.assertNotIn(sentinel, isolated_agent)
        self.assertEqual(payload["agent"]["run_id"], "")
        self.assertEqual(payload["agent"]["agentic_token_count"], 0)
        self.assertEqual(payload["agent"]["agentic_transcript_tokens"], 0)
        self.assertEqual(payload["agent"]["agentic_token_method"], "")
        self.assertEqual(
            payload["agent"]["stop_target_run_id"],
            "FOREIGN_STATUS_RUN_SENTINEL",
        )
        rendered_sessions = json.dumps(payload["sessions"], sort_keys=True)
        self.assertIn("FOREIGN_STATUS_RUN_SENTINEL", rendered_sessions)
        self.assertIn("/tmp/foreign-agent-workspace", rendered_sessions)
        self.assertTrue(payload["agent"]["running"])
        self.assertEqual(payload["agent"]["phase"], "running")
        self.assertIn("another project", payload["agent"]["message"])

    def test_agent_page_keeps_retry_context_without_exposing_error_traceback(self) -> None:
        app = create_app()
        agent_service = app.extensions["computer_use_agent_service"]
        snapshot = agent_service.snapshot()
        snapshot.update(
            {
                "last_error": "The selected provider tab navigated away from the newly created session.",
                "error_traceback": "Traceback (most recent call last):\nRuntimeError: <unsafe>",
                "message": "The selected provider tab navigated away from the newly created session.",
                "phase": "failed",
                "platform": "chatgpt",
                "prompt": "RETRY_PROMPT_SENTINEL",
                "browser": "edge",
                "workspace_path": app.extensions["computer_use_settings"].settings.workspace_path,
            }
        )

        with patch.object(agent_service, "snapshot", return_value=snapshot):
            with app.test_client() as client:
                body = client.get("/agent/edge/chatgpt").get_data(as_text=True)

        self.assertIn('<details class="agent-doctor-panel" id="agent_doctor_panel">', body)
        self.assertIn('<details class="agent-doctor-technical" id="agent_error_record">', body)
        self.assertIn('class="agent-doctor-technical-scroll"', body)
        self.assertIn('aria-label="Doctor technical details"', body)
        self.assertNotIn("Execution record", body)
        self.assertNotIn("Error details", body)
        self.assertIn('data-agent-error-record-content', body)
        self.assertNotIn("Traceback (most recent call last):", body)
        self.assertNotIn("RuntimeError: &lt;unsafe&gt;", body)
        self.assertIn("The Agent operation failed. Check local diagnostics and try again.", body)
        self.assertIn(
            'data-agent-prompt-input required>RETRY_PROMPT_SENTINEL</textarea>',
            body,
        )

    def test_agent_page_isolates_completed_snapshots_by_route_and_workspace(self) -> None:
        app = create_app()
        agent_service = app.extensions["computer_use_agent_service"]
        current_workspace = app.extensions["computer_use_settings"].settings.workspace_path
        snapshot = agent_service.snapshot()
        snapshot.update(
            {
                "activity": [
                    {
                        "status": "complete",
                        "label": "STALE_ACTIVITY_SENTINEL",
                        "detail": "Old ChatGPT activity",
                        "meta": "Earlier run",
                        "timestamp": "2026-09-02T08:00:00Z",
                    }
                ],
                "browser": "edge",
                "history": [
                    {
                        "prompt": "STALE_HISTORY_PROMPT_SENTINEL",
                        "response": "STALE_HISTORY_RESPONSE_SENTINEL",
                    }
                ],
                "message": "STALE_MESSAGE_SENTINEL",
                "phase": "finished",
                "platform": "chatgpt",
                "prompt": "STALE_PROMPT_SENTINEL",
                "response": "STALE_RESPONSE_SENTINEL",
                "last_error": "STALE_ERROR_SENTINEL",
                "error_traceback": "STALE_TRACEBACK_SENTINEL",
                "run_revision": 73,
                "running": False,
                "workspace_path": current_workspace,
            }
        )

        with patch.object(agent_service, "snapshot", return_value=snapshot):
            with app.test_client() as client:
                matching_body = client.get("/agent/edge/chatgpt").get_data(as_text=True)
                provider_mismatch = client.get("/agent/edge/grok").get_data(as_text=True)
                browser_mismatch = client.get("/agent/chrome/chatgpt").get_data(as_text=True)
                workspace_mismatch = dict(snapshot)
                workspace_mismatch["workspace_path"] = "/tmp/other-agent-workspace"
                with patch.object(agent_service, "snapshot", return_value=workspace_mismatch):
                    wrong_workspace_body = client.get("/agent/edge/chatgpt").get_data(as_text=True)

        self.assertIn("STALE_HISTORY_RESPONSE_SENTINEL", matching_body)
        self.assertIn("Earlier run · 16:00:00", matching_body)
        self.assertIn('data-agent-running="false"', matching_body)
        self.assertIn('data-agent-run-revision="73"', matching_body)
        self.assertIn(
            'data-agent-response-question>STALE_HISTORY_PROMPT_SENTINEL</h3>',
            matching_body,
        )
        self.assertIn('id="agent_activity_panel"', matching_body)
        self.assertNotIn(
            '<details class="agent-activity-panel" id="agent_activity_panel" open>',
            matching_body,
        )
        self.assertIn(
            'data-agent-prompt-input required></textarea>',
            matching_body,
        )
        self.assertNotIn(
            'data-agent-prompt-input required>STALE_PROMPT_SENTINEL</textarea>',
            matching_body,
        )
        for body in (provider_mismatch, browser_mismatch, wrong_workspace_body):
            with self.subTest(route_body=body[:80]):
                self.assertNotIn("STALE_ACTIVITY_SENTINEL", body)
                self.assertNotIn("STALE_HISTORY_PROMPT_SENTINEL", body)
                self.assertNotIn("STALE_HISTORY_RESPONSE_SENTINEL", body)
                self.assertNotIn("STALE_MESSAGE_SENTINEL", body)
                self.assertNotIn("STALE_PROMPT_SENTINEL", body)
                self.assertNotIn("STALE_RESPONSE_SENTINEL", body)
                self.assertNotIn("STALE_ERROR_SENTINEL", body)
                self.assertNotIn("STALE_TRACEBACK_SENTINEL", body)
                self.assertNotIn('id="agent_phase_chip"', body)
                self.assertNotIn('class="agent-readiness"', body)
                self.assertIn(
                    'data-agent-prompt-input required></textarea>',
                    body,
                )
                self.assertIn('data-agent-run-revision="0"', body)

    def test_agent_page_isolates_foreign_running_snapshot_but_keeps_stop_control(self) -> None:
        """Do not render another project's task data while preserving its stop affordance."""
        app = create_app()
        agent_service = app.extensions["computer_use_agent_service"]
        snapshot = agent_service.snapshot()
        snapshot.update(
            {
                "activity": [
                    {
                        "status": "running",
                        "label": "FOREIGN_ACTIVITY_SENTINEL",
                        "detail": "FOREIGN_ACTIVITY_DETAIL_SENTINEL",
                        "meta": "FOREIGN_ACTIVITY_META_SENTINEL",
                    }
                ],
                "browser": "edge",
                "error_traceback": "FOREIGN_TRACEBACK_SENTINEL",
                "history": [
                    {
                        "prompt": "FOREIGN_HISTORY_PROMPT_SENTINEL",
                        "response": "FOREIGN_HISTORY_RESPONSE_SENTINEL",
                    }
                ],
                "last_error": "FOREIGN_ERROR_SENTINEL",
                "message": "FOREIGN_MESSAGE_SENTINEL",
                "phase": "running",
                "platform": "chatgpt",
                "prompt": "FOREIGN_PROMPT_SENTINEL",
                "response": "FOREIGN_RESPONSE_SENTINEL",
                "run_id": "FOREIGN_RUN_ID_SENTINEL",
                "run_revision": 88,
                "running": True,
                "workspace_path": "/tmp/FOREIGN_WORKSPACE_PATH_SENTINEL",
            }
        )

        with patch.object(agent_service, "snapshot", return_value=snapshot):
            with app.test_client() as client:
                body = client.get("/agent/edge/chatgpt").get_data(as_text=True)

        self.assertIn('data-agent-running="true"', body)
        self.assertIn('data-agent-action="stop"', body)
        self.assertIn('aria-label="Stop Agent task"', body)
        self.assertIn(
            "An Agent task is running in another project. Stop remains available here.",
            body,
        )
        self.assertIn('data-agent-prompt-input required></textarea>', body)
        self.assertIn(
            '<details class="agent-activity-panel" id="agent_activity_panel" open>',
            body,
        )
        self.assertIn('<ol class="agent-activity-list" id="agent_activity_list">', body)
        self.assertIn('<details class="agent-doctor-technical" id="agent_error_record" hidden>', body)
        for sentinel in (
            "FOREIGN_ACTIVITY_SENTINEL",
            "FOREIGN_ACTIVITY_DETAIL_SENTINEL",
            "FOREIGN_ACTIVITY_META_SENTINEL",
            "FOREIGN_ERROR_SENTINEL",
            "FOREIGN_HISTORY_PROMPT_SENTINEL",
            "FOREIGN_HISTORY_RESPONSE_SENTINEL",
            "FOREIGN_MESSAGE_SENTINEL",
            "FOREIGN_PROMPT_SENTINEL",
            "FOREIGN_RESPONSE_SENTINEL",
            "FOREIGN_RUN_ID_SENTINEL",
            "FOREIGN_TRACEBACK_SENTINEL",
            "FOREIGN_WORKSPACE_PATH_SENTINEL",
        ):
            with self.subTest(sentinel=sentinel):
                self.assertNotIn(sentinel, body)

    def test_agent_project_picker_uses_the_shared_directory_route(self) -> None:
        with TemporaryDirectory() as raw_root:
            root = Path(raw_root) / "Existing Agent Project"
            child = root / "Selected Agent Project"
            child.mkdir(parents=True)
            app = create_app()
            with app.test_client() as client:
                response = client.post(
                    "/api/settings/directory",
                    json={
                        "field": "agent_allowed_root",
                        "path": str(root),
                        "recover_invalid": True,
                    },
                )

        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertEqual(payload["current_path"], str(root.resolve()))
        self.assertEqual(payload["parent_path"], str(root.parent.resolve()))
        self.assertEqual(
            payload["directories"],
            [
                {
                    "accessible": True,
                    "is_symlink": False,
                    "name": "Selected Agent Project",
                    "path": str(child.resolve()),
                    "reason": "",
                }
            ],
        )
        self.assertFalse(payload["recovered"])

    def test_agent_project_picker_syncs_runtime_workspace_and_project_name(self) -> None:
        script = COMPUTER_USE_AGENT_SCRIPT_PATH.read_text(encoding="utf-8")

        for fragment in (
            'workspacePath: promptForm.querySelector(\'input[name="workspace_path"]\')',
            'elements.projectPath?.addEventListener("input"',
            'elements.projectPath?.addEventListener("change"',
            'elements.workspacePath.value = normalizedPath',
            'elements.projectName.textContent = projectNameFromPath(normalizedPath)',
        ):
            with self.subTest(fragment=fragment):
                self.assertIn(fragment, script)

    def test_agent_preferences_persist_safari_grok_without_edge_fallback(self) -> None:
        with TemporaryDirectory() as raw_root:
            workspace = Path(raw_root) / "Selected Project"
            workspace.mkdir()
            initial_settings = ComputerUseSettings(workspace_path=str(workspace))
            with patch(
                "app.core.computer_use_agent.load_computer_use_settings",
                return_value=initial_settings,
            ):
                app = create_app()
                with patch(
                    "app.core.computer_use_agent.save_computer_use_settings"
                ) as save_computer_use_settings:
                    with app.test_client() as client:
                        response = client.post(
                            "/api/agent/preferences",
                            json={
                                "workspace_path": str(workspace),
                                "operating_system": "macos",
                                "browser": "safari",
                                "platform": "grok",
                                "model": "grok-build",
                            },
                        )
                        redirect_response = client.get("/agent")

        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertEqual(payload["settings"]["workspace_path"], str(workspace.resolve()))
        self.assertEqual(payload["settings"]["browser"], "safari")
        self.assertEqual(payload["settings"]["platform"], "grok")
        self.assertEqual(payload["settings"]["model"], "grok-build")
        self.assertEqual(redirect_response.status_code, 302)
        self.assertEqual(redirect_response.headers["Location"], "/agent/tunnel/grok")
        save_computer_use_settings.assert_called_once()

    def test_agent_terminal_authorization_route_is_local_and_platform_aware(self) -> None:
        app = create_app()
        opened = {
            "opened": True,
            "operating_system": "macos",
            "application": "Terminal",
            "destination": "System Settings > Privacy & Security > Full Disk Access",
            "message": "System Settings opened.",
        }

        with patch("app.web.agent_routes.launch_terminal_authorization", return_value=opened) as launch:
            with app.test_client() as client:
                response = client.post(
                    "/api/agent/terminal-authorization",
                    json={"operating_system": "macos"},
                )
                remote_response = client.post(
                    "/api/agent/terminal-authorization",
                    json={"operating_system": "macos"},
                    environ_overrides={"REMOTE_ADDR": "192.0.2.1"},
                )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), opened)
        self.assertEqual(remote_response.status_code, 403)
        launch.assert_called_once_with("macos")

    def test_browser_session_login_route_is_local_and_uses_canonical_selection(self) -> None:
        config = CrawlConfig(chrome_profile_directory="Profile 2")
        with patch("app.web.config_store.load_saved_config", return_value=config):
            app = create_app()
        opened = {
            "opened": True,
            "platform": "chatgpt",
            "browser": "edge",
            "application": "Microsoft Edge",
            "url": "https://chatgpt.com/",
            "background": False,
        }

        with patch("app.web.agent_routes.open_browser_for_login", return_value=opened) as open_login:
            with app.test_client() as client:
                response = client.post(
                    "/api/browser-session/open-login",
                    json={"platform": "chatgpt", "browser": "edge"},
                )
                remote_response = client.post(
                    "/api/browser-session/open-login",
                    json={"platform": "chatgpt", "browser": "edge"},
                    environ_overrides={"REMOTE_ADDR": "192.0.2.1"},
                )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), opened)
        self.assertEqual(remote_response.status_code, 403)
        open_login.assert_called_once_with(
            "chatgpt",
            "edge",
            config=config,
            use_debug_profile=not is_macos_host(),
        )

    def test_browser_session_login_route_shares_macos_edge_chatgpt_profile_with_cache(self) -> None:
        app = create_app()
        opened = {"opened": True}

        with (
            patch("app.web.agent_routes.is_macos_host", return_value=True),
            patch("app.core.browser_sessions.is_macos_host", return_value=True),
            patch("app.web.agent_routes.open_browser_for_login", return_value=opened) as open_login,
        ):
            with app.test_client() as client:
                cache_response = client.post(
                    "/api/browser-session/open-login",
                    json={"platform": "chatgpt", "browser": "edge"},
                )
                agent_response = client.post(
                    "/api/browser-session/open-login",
                    json={"platform": "chatgpt", "browser": "edge", "scope": "agent"},
                )
                other_provider_response = client.post(
                    "/api/browser-session/open-login",
                    json={"platform": "gemini", "browser": "edge", "scope": "agent"},
                )
                other_browser_response = client.post(
                    "/api/browser-session/open-login",
                    json={"platform": "chatgpt", "browser": "chrome", "scope": "agent"},
                )

        self.assertEqual(cache_response.status_code, 200)
        self.assertEqual(agent_response.status_code, 200)
        self.assertEqual(other_provider_response.status_code, 200)
        self.assertEqual(other_browser_response.status_code, 200)
        self.assertEqual(
            [call.kwargs["use_debug_profile"] for call in open_login.call_args_list],
            [False, False, True, True],
        )

    def test_browser_session_login_route_keeps_windows_agent_debug_profile(self) -> None:
        app = create_app()

        with (
            patch("app.web.agent_routes.is_macos_host", return_value=False),
            patch("app.core.browser_sessions.is_macos_host", return_value=False),
            patch(
                "app.web.agent_routes.open_browser_for_login",
                return_value={"opened": True},
            ) as open_login,
        ):
            with app.test_client() as client:
                response = client.post(
                    "/api/browser-session/open-login",
                    json={"platform": "chatgpt", "browser": "edge", "scope": "agent"},
                )

        self.assertEqual(response.status_code, 200)
        open_login.assert_called_once_with(
            "chatgpt", "edge", config=ANY, use_debug_profile=True
        )

    def test_browser_session_login_route_rejects_invalid_selection(self) -> None:
        app = create_app()

        with app.test_client() as client:
            invalid_platform = client.post(
                "/api/browser-session/open-login",
                json={"platform": "unknown", "browser": "edge"},
            )
            invalid_browser = client.post(
                "/api/browser-session/open-login",
                json={"platform": "chatgpt", "browser": "firefox"},
            )

        self.assertEqual(invalid_platform.status_code, 400)
        self.assertIn("Unsupported browser or platform", invalid_platform.get_json()["error"])
        self.assertEqual(invalid_browser.status_code, 400)
        self.assertIn("Unsupported browser or platform", invalid_browser.get_json()["error"])

    def test_browser_session_login_route_reports_handoff_failure_and_external_guard(self) -> None:
        app = create_app()
        with patch(
            "app.web.agent_routes.open_browser_for_login",
            side_effect=RuntimeError("Microsoft Edge could not be found on this host."),
        ) as open_login:
            with app.test_client() as client:
                failed = client.post(
                    "/api/browser-session/open-login",
                    json={"platform": "chatgpt", "browser": "edge"},
                )

        self.assertEqual(failed.status_code, 409)
        self.assertIn("could not be found", failed.get_json()["error"])
        open_login.assert_called_once_with(
            "chatgpt", "edge", config=ANY, use_debug_profile=ANY
        )

        isolated_app = create_app(agent_external_operations_enabled=False)
        with patch("app.web.agent_routes.open_browser_for_login") as isolated_open_login:
            with isolated_app.test_client() as client:
                disabled = client.post(
                    "/api/browser-session/open-login",
                    json={"platform": "chatgpt", "browser": "edge"},
                )

        self.assertEqual(disabled.status_code, 409)
        self.assertIn("External Agent operations are disabled", disabled.get_json()["error"])
        isolated_open_login.assert_not_called()

    def test_agent_browser_session_renders_the_explicit_login_action_contract(self) -> None:
        app = create_app()
        with app.test_client() as client:
            response = client.get("/agent/edge/chatgpt")

        body = response.get_data(as_text=True)
        script = BROWSER_SESSION_STATUS_SCRIPT_PATH.read_text(encoding="utf-8")
        self.assertEqual(response.status_code, 200)
        self.assertIn('data-role="browser-session-login"', body)
        self.assertIn('data-role="browser-session-login-message"', body)
        self.assertIn('data-role="browser-session-recheck"', body)
        for fragment in (
            "payload.logged_in === false",
            'fetch("/api/browser-session/open-login"',
            'body: JSON.stringify({platform: requestPlatform, browser: requestBrowser, scope})',
            'loginButton.textContent = payload.human_verification',
            '`Open ${browserLabel} to complete verification now`',
            '`Open ${browserLabel} to sign in`',
            'return "Complete verification now"',
            'cachedPayload?.human_verification && options.force !== true',
            "loginButton.hidden = true",
        ):
            with self.subTest(fragment=fragment):
                self.assertIn(fragment, script)

    @pytest.mark.usefixtures("macos_host")
    def test_cache_browser_session_offers_recheck_without_a_login_action(self) -> None:
        app = create_app()
        with app.test_client() as client:
            for source in ("chatgpt", "x", "grok", "claude"):
                for mode in ("text", "media"):
                    with self.subTest(source=source, mode=mode):
                        response = client.get(f"/cache/{source}/{mode}/safari")
                        body = response.get_data(as_text=True)
                        self.assertEqual(response.status_code, 200)
                        self.assertIn('data-role="browser-session-recheck"', body)
                        self.assertNotIn('data-role="browser-session-login"', body)
                        self.assertNotIn('data-role="browser-session-login-message"', body)

    def test_agent_conversation_route_opens_the_current_target_in_the_selected_browser(self) -> None:
        app = create_app()
        agent_service = app.extensions["computer_use_agent_service"]
        snapshot = agent_service.snapshot()
        snapshot["conversation_url"] = "https://chatgpt.com/c/current-session"
        snapshot["browser"] = "edge"
        opened = {
            "opened": True,
            "platform": "chatgpt",
            "browser": "edge",
            "application": "Microsoft Edge",
            "url": "https://chatgpt.com/c/current-session",
            "targeted_conversation": True,
            "background": True,
        }

        with patch.object(agent_service, "snapshot", return_value=snapshot):
            with patch(
                "app.web.agent_routes.open_agent_in_browser",
                return_value=opened,
            ) as open_browser:
                with app.test_client() as client:
                    response = client.post("/api/agent/open-conversation")
                    remote_response = client.post(
                        "/api/agent/open-conversation",
                        environ_overrides={"REMOTE_ADDR": "192.0.2.1"},
                    )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), opened)
        self.assertEqual(remote_response.status_code, 403)
        open_browser.assert_called_once_with(
            "chatgpt",
            "edge",
            "https://chatgpt.com/c/current-session",
            background=True,
            config=ANY,
        )

    def test_agent_sidebar_log_and_chat_composer_keep_runtime_targets_in_sync(self) -> None:
        script = COMPUTER_USE_AGENT_SCRIPT_PATH.read_text(encoding="utf-8")

        self.assertIn('elements.promptOs.value = selectedOs()', script)
        self.assertIn('elements.promptPlatform.value = selectedPlatform()', script)
        self.assertIn('elements.promptBrowser.value = selectedBrowser()', script)
        self.assertIn('elements.modelInput.value = selectedModel()', script)
        self.assertIn('elements.effortInput.value = selectedChatgptEffort()', script)
        self.assertIn('chatgpt_effort: selectedChatgptEffort()', script)
        self.assertIn('"X-CacheLikes-Agent-Browser": selectedBrowser()', script)
        self.assertIn('"X-CacheLikes-Agent-Platform": selectedPlatform()', script)
        self.assertIn('"X-CacheLikes-Agent-Workspace": String(elements.workspacePath?.value || "")', script)
        self.assertIn('syncModelOptionsForPlatform()', script)
        self.assertIn('syncChatgptEffortOptions()', script)
        self.assertIn('status?.effort_catalog_complete', script)
        self.assertIn('Array.isArray(values)', script)
        self.assertIn('status?.available_efforts', script)
        self.assertIn('CHATGPT_EFFORT_CATALOG_FRESHNESS', script)
        self.assertIn('"server_cache", new Set(["hit"])', script)
        self.assertIn('"stale_cache", new Set(["stale"])', script)
        self.assertIn('"client_cache", new Set(["miss", "refreshed", "hit", "stale"])', script)
        self.assertNotIn('Array.isArray(agent?.available_efforts)', script)
        self.assertNotIn('agent?.thinking_effort', script)
        self.assertIn('data-agent-effort-generated', script)
        self.assertIn('browserStatusController?.setPlatform?.(platform)', script)
        self.assertIn('platform: selectedPlatform()', script)
        self.assertIn('selectedValue(".agent-model-combobox", "")', script)
        self.assertIn('option.dataset.agentModelStrength', script)
        self.assertIn('syncPlatformState();', script)
        self.assertIn('selectedValue(".agent-browser-combobox", "edge")', script)
        self.assertIn('elements.ask.classList.toggle("is-stop", running)', script)
        self.assertIn('mutate("/api/agent/stop", {', script)
        self.assertIn('stop_target_session_id: String(', script)
        self.assertIn('stop_target_run_id: String(', script)
        self.assertIn('mutate("/api/agent/resume")', script)
        self.assertIn("CATALOG_TIMEOUT_MS = 240_000", script)
        self.assertIn('query.set("refresh", "1")', script)
        self.assertIn('automaticSourcesSuppressedAfterCompletion = true;', script)
        self.assertIn('&& !automaticSourcesSuppressedAfterCompletion', script)
        self.assertNotIn(
            'boundAgentSessionSignature = signature;\n        loadAgentSources({forceRefresh: true});',
            script,
        )
        self.assertIn('browserStatusController.refresh()', script)
        self.assertIn("Recent sessions timed out after 4 minutes.", script)
        self.assertIn("clearCatalogLoadingState", script)
        self.assertIn(
            'resizeTunnelKickoffPrompt(promptControl);',
            script,
        )
        self.assertIn('requestJson("/api/agent/open-conversation"', script)
        self.assertIn('elements.conversationLink.classList.toggle("is-traditional-handoff"', script)
        self.assertIn("agent?.traditional_handoff_available", script)
        self.assertIn('["failed", "interrupted"].includes(String(agent?.phase || ""))', script)
        self.assertNotIn('document.getElementById("agent_stop_button")', script)

    def test_gemini_tunnel_authorization_client_requires_an_explicit_decision(self) -> None:
        script = COMPUTER_USE_AGENT_SCRIPT_PATH.read_text(encoding="utf-8")

        for fragment in (
            'geminiAuthorization: document.querySelector("[data-agent-gemini-authorization]")',
            'geminiRedirectUri: document.querySelector("[data-agent-gemini-redirect-uri]")',
            'geminiRedirectHost: document.querySelector("[data-agent-gemini-redirect-host]")',
            'geminiAuthorizationExpiry: document.querySelector("[data-agent-gemini-authorization-expiry]")',
            'document.querySelectorAll("[data-agent-gemini-authorization-action]")',
            "function safeGeminiAuthorization(snapshot)",
            'const reviewId = typeof authorization.review_id === "string"',
            "function syncGeminiAuthorizationUi()",
            "async function decideGeminiAuthorization(action)",
            "body: JSON.stringify({action, review_id: reviewId})",
            "geminiAuthorization = emptyGeminiAuthorization();",
            "await refreshTunnelStatus();",
        ):
            with self.subTest(fragment=fragment):
                self.assertIn(fragment, script)

        copy_start = script.index("async function copyGeminiConnectionValue(button)")
        copy_end = script.index("async function decideGeminiAuthorization(action)", copy_start)
        copy_client = script[copy_start:copy_end]
        self.assertNotIn("decideGeminiAuthorization", copy_client)
        self.assertNotIn("agentGeminiAuthorizationUrl", copy_client)

    def test_agent_session_source_contract_is_explicit_and_not_persisted(self) -> None:
        app = create_app()
        agent_service = app.extensions["computer_use_agent_service"]
        with patch.object(agent_service, "start") as start:
            with app.test_client() as client:
                response = client.post(
                    "/api/agent/ask",
                    json={
                        "prompt": "Inspect fonts",
                        "workspace_path": str(Path(__file__).resolve().parents[1]),
                        "operating_system": "macos",
                        "browser": "safari",
                        "model": "gpt-5.6-sol",
                        "session_mode": "recent",
                        "conversation_url": "https://chatgpt.com/c/recent-session",
                        "project_url": "",
                        "session_title": "Font audit",
                        "read_only": True,
                    },
                )

        self.assertEqual(response.status_code, 202)
        start.assert_called_once()
        self.assertEqual(start.call_args.kwargs["session_mode"], "recent")
        self.assertEqual(start.call_args.kwargs["conversation_url"], "https://chatgpt.com/c/recent-session")
        self.assertEqual(start.call_args.kwargs["session_title"], "Font audit")
        self.assertEqual(start.call_args.kwargs["model"], "gpt-5.6-sol")
        self.assertTrue(start.call_args.kwargs["read_only"])

    def test_agent_page_exposes_session_source_controls(self) -> None:
        app = create_app()
        script = COMPUTER_USE_AGENT_SCRIPT_PATH.read_text(encoding="utf-8")

        with app.test_client() as client:
            body = client.get("/agent", follow_redirects=True).get_data(as_text=True)

        for fragment in (
            'data-agent-session-mode',
            'data-agent-session-list="projects"',
            'name="session_mode" value="new"',
            'name="conversation_url" value=""',
            'name="project_url" value=""',
            'name="session_title" value=""',
            _asset_version_key("computer-use-agent.js"),
            'data-agent-effort-field',
            'data-agent-effort-input',
            'data-agent-combobox-icon="/static/images/plus.circle.svg"',
            'src="/static/images/plus.circle.svg" alt="" data-agent-combobox-selected-icon',
            'data-agent-project-icon="/static/images/chatgpt-project-terminal.svg"',
            'src="/static/images/chatgpt-project-terminal.svg" alt="" data-agent-combobox-selected-icon',
            'data-agent-combobox-icon="/static/images/folder.fill.svg"',
            'src="/static/images/folder.fill.svg" alt="" aria-hidden="true">\n                                    <span class="trade-strategy-dropdown-text">Projects</span>',
            'id="agent_response_status" role="status" aria-live="polite"',
            'data-agent-response-status-dot',
            'suggestion-loading-spinner agent-response-status-spinner',
            'data-agent-response-status-copy',
        ):
            with self.subTest(fragment=fragment):
                self.assertIn(fragment, body)
        self.assertIn('function syncSessionModeTrigger()', script)
        self.assertIn('syncComboboxTriggerFromOption(combobox, option)', script)
        self.assertIn('window.localStorage.getItem(sessionSelectionCacheKey())', script)
        self.assertIn('function restoreRememberedSessionSelection()', script)
        self.assertIn('void restoreRememberedProjectSession(', script)
        self.assertIn('historyUrlKey(item.url) === historyUrlKey(project)', script)
        self.assertIn('g-p-[0-9a-f]{32}', script)
        self.assertIn("selectedOption?.dataset.agentComboboxLabel", script)
        self.assertIn('function verifiedChatgptEffortCatalog()', script)
        self.assertIn('const allowedCacheStatuses = CHATGPT_EFFORT_CATALOG_FRESHNESS.get(freshnessKind);', script)
        self.assertIn(
            'const workspacePath = String(agent?.workspace_path || "").trim();',
            script,
        )
        self.assertIn(
            'const selectedWorkspacePath = String(elements.workspacePath?.value || "").trim();',
            script,
        )
        self.assertIn("async function savePreferenceImmediately()", script)
        self.assertIn("await savePreferenceImmediately();", script)
        self.assertIn('if (selectedConnectionMode() === "tunnel") {', script)
        self.assertIn("await refreshTunnelStatus();", script)
        self.assertNotIn('data-agent-session-platforms="chatgpt"', body)
        self.assertNotIn('class="agent-readiness"', body)
        self.assertNotIn('id="agent_readiness_message"', body)
        self.assertNotIn("function setAgentReadiness", script)
        self.assertNotIn("agentReadinessCopy", script)
        self.assertNotIn("elements.readiness", script)

    def test_agent_page_fail_closed_effort_bootstrap_preserves_saved_preference(self) -> None:
        """Keep the first frame on the local policy until the live catalog is verified."""
        script = COMPUTER_USE_AGENT_SCRIPT_PATH.read_text(encoding="utf-8")
        with patch(
            "app.core.computer_use_agent.load_computer_use_settings",
            return_value=ComputerUseSettings(
                browser="edge",
                platform="chatgpt",
                chatgpt_effort="Medium",
            ),
        ):
            app = create_app()

        with app.test_client() as client:
            body = client.get("/agent/edge/chatgpt").get_data(as_text=True)

        self.assertIn(
            'name="chatgpt_effort" value="highest_available" '
            'data-agent-combobox-input data-agent-effort-input '
            'data-agent-effort-preference="Medium"',
            body,
        )
        self.assertIn(
            'const persistedPreference = String(input.dataset.agentEffortPreference || "").trim();',
            script,
        )

    def test_agent_page_exposes_a_collapsed_two_line_composer_control(self) -> None:
        app = create_app()
        script = COMPUTER_USE_AGENT_SCRIPT_PATH.read_text(encoding="utf-8")

        with app.test_client() as client:
            body = client.get("/agent", follow_redirects=True).get_data(as_text=True)

        for fragment in (
            'id="agent_prompt_input"',
            'rows="2"',
            'data-agent-composer-overflow-toggle',
            'aria-controls="agent_prompt_input"',
            'aria-expanded="false"',
            'aria-label="Expand question or task"',
            'browser-session-message-toggle-icon',
        ):
            with self.subTest(fragment=fragment):
                self.assertIn(fragment, body)
        self.assertNotIn(
            'local-store-pagination--floating agent-response-pagination',
            body,
        )
        self.assertIn("function setPromptExpanded(expanded)", script)
        self.assertIn("function promptCollapsedHeight()", script)

    def test_agent_page_exposes_the_four_web_provider_model_pairs(self) -> None:
        app = create_app()
        script = COMPUTER_USE_AGENT_SCRIPT_PATH.read_text(encoding="utf-8")

        with app.test_client() as client:
            body = client.get("/agent", follow_redirects=True).get_data(as_text=True)

        self.assertIn('<span class="field-label">Web service</span>', body)
        self.assertIn('class="browser-picker-option-icon" src="/static/images/ChatGPT-Logo.svg"', body)
        self.assertIn('data-agent-combobox-icon="/static/images/Google_Gemini_logo_2025_symbol.svg"', body)
        self.assertIn('data-agent-combobox-icon="/static/images/grok.svg"', body)
        self.assertIn('data-agent-combobox-icon="/static/images/claude.svg"', body)
        self.assertIn('class="browser-session-trigger-leading"', body)
        self.assertIn('data-browser-session-platform="chatgpt"', body)
        self.assertIn('data-agent-combobox-option="gpt-5.6-sol"', body)
        self.assertIn('data-agent-combobox-option="gemini-3.1-pro"', body)
        self.assertIn('data-agent-combobox-option="grok-build"', body)
        self.assertIn('data-agent-combobox-option="grok-auto"', body)
        self.assertIn('data-agent-combobox-option="claude-auto"', body)
        self.assertIn('placeholder="Do anything"', body)
        self.assertIn('elements.promptInput.placeholder = "Do anything"', script)

    @pytest.mark.usefixtures("macos_host")
    def test_agent_browser_alias_and_claude_route_render_the_shared_workspace(self) -> None:
        with patch(
            "app.core.computer_use_agent.load_computer_use_settings",
            return_value=ComputerUseSettings(
                browser="edge", platform="chatgpt", operating_system="macos"
            ),
        ):
            app = create_app()

        with app.test_client() as client:
            browser_alias = client.get("/agent/edge/")
            claude_page = client.get("/agent/edge/claude")
            safari_claude_page = client.get("/agent/safari/claude")

        self.assertEqual(browser_alias.status_code, 302)
        self.assertEqual(browser_alias.headers["Location"], "/agent/edge/chatgpt")
        self.assertEqual(claude_page.status_code, 200)
        claude_body = claude_page.get_data(as_text=True)
        self.assertIn("Claude Web Agent", claude_body)
        self.assertIn('data-agent-platform-home-url="https://claude.ai/new"', claude_body)
        self.assertEqual(safari_claude_page.status_code, 200)
        safari_claude_body = safari_claude_page.get_data(as_text=True)
        self.assertIn("Claude Web Agent", safari_claude_body)
        self.assertIn('name="browser" value="safari"', safari_claude_body)
        self.assertIn('data-browser-session-platform="claude"', safari_claude_body)

    def test_claude_agent_browser_bootstrap_reuses_one_status_and_source_payload(self) -> None:
        source_payload = {
            "platform": "claude",
            "recent_sessions": [],
            "projects": [],
            "limit": 20,
        }
        status_payload = {
            "platform": "claude",
            "browser": "edge",
            "browser_label": "Edge",
            "logged_in": True,
            "can_download": True,
            "account_name": "Claude account",
            "message": "Edge verified Claude.",
        }
        app = create_app()
        with patch(
            "app.web.agent_routes.probe_and_collect_claude_sources",
            return_value=(status_payload, source_payload),
        ) as probe:
            with app.test_client() as client:
                response = client.get(
                    "/api/browser-session?platform=claude&browser=edge&scope=agent"
                )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["agent_sources"], source_payload)
        probe.assert_called_once()

    def test_safari_gemini_and_claude_bootstrap_sources_report_execution_permission(self) -> None:
        providers = (
            (
                "gemini",
                "Gemini",
                "probe_and_collect_gemini_sources",
                "https://gemini.google.com/app/session-1",
                False,
            ),
            (
                "claude",
                "Claude",
                "probe_and_collect_claude_sources",
                "https://claude.ai/chat/session-1",
                True,
            ),
        )
        for platform, label, collector_name, session_url, executable in providers:
            with self.subTest(platform=platform), TemporaryDirectory() as raw_root:
                status_payload = {
                    "platform": platform,
                    "browser": "safari",
                    "browser_label": "Safari",
                    "logged_in": True,
                    "can_download": True,
                    "account_name": f"{label} account",
                    "message": f"Safari verified {label}.",
                }
                source_payload = {
                    "platform": platform,
                    "browser_label": "Safari",
                    "recent_sessions": [
                        {
                            "id": f"{platform}-session-1",
                            "title": f"{label} session",
                            "url": session_url,
                            "updated_at": "",
                        }
                    ],
                    "projects": [],
                    "limit": 20,
                }
                app = create_app(Path(raw_root) / "local_store")
                with patch(
                    f"app.web.agent_routes.{collector_name}",
                    return_value=(status_payload, source_payload),
                ) as collector, patch("app.web.agent_routes.probe_browser_session") as legacy_probe:
                    with app.test_client() as client:
                        response = client.get(
                            f"/api/browser-session?platform={platform}&browser=safari&scope=agent"
                        )

                self.assertEqual(response.status_code, 200)
                payload = response.get_json()
                self.assertEqual(payload["agent_sources"]["recent_sessions"][0]["url"], session_url)
                self.assertIs(payload["agent_execution_supported"], executable)
                if executable:
                    self.assertEqual(payload["agent_execution_message"], "")
                else:
                    self.assertIn(
                        f"Safari can browse {label} Recent sessions here",
                        payload["agent_execution_message"],
                    )
                collector.assert_called_once_with("safari", ANY, silent=True)
                legacy_probe.assert_not_called()

    def test_grok_agent_browser_bootstrap_uses_home_composer_and_reuses_sources(self) -> None:
        source_payload = {
            "platform": "grok",
            "recent_sessions": [{"id": "grok-1", "url": "https://grok.com/c/grok-1"}],
            "projects": [],
            "limit": 20,
        }
        status_payload = {
            "platform": "grok",
            "browser": "edge",
            "browser_label": "Edge",
            "logged_in": True,
            "can_download": True,
            "account_name": "Grok account",
            "message": "Edge verified Grok.",
        }
        app = create_app()
        with patch(
            "app.web.agent_routes.probe_and_collect_grok_sources",
            return_value=(status_payload, source_payload),
        ) as probe, patch("app.web.agent_routes.probe_browser_session") as legacy_probe:
            with app.test_client() as client:
                response = client.get(
                    "/api/browser-session?platform=grok&browser=edge&scope=agent"
                )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.get_json()["agent_sources"],
            {
                "platform": "grok",
                "recent_sessions": [
                    {
                        "id": "grok-1",
                        "title": "Untitled session",
                        "url": "https://grok.com/c/grok-1",
                        "updated_at": "",
                    }
                ],
                "projects": [],
                "limit": 20,
            },
        )
        probe.assert_called_once()
        legacy_probe.assert_not_called()

    def test_agent_preferences_accept_gemini_and_grok_model_choices(self) -> None:
        with TemporaryDirectory() as raw_root:
            workspace = Path(raw_root) / "Selected Project"
            workspace.mkdir()
            initial_settings = ComputerUseSettings(workspace_path=str(workspace))
            with patch(
                "app.core.computer_use_agent.load_computer_use_settings",
                return_value=initial_settings,
            ):
                app = create_app()
                with patch("app.core.computer_use_agent.save_computer_use_settings"):
                    with app.test_client() as client:
                        gemini_response = client.post(
                            "/api/agent/preferences",
                            json={
                                "workspace_path": str(workspace),
                                "operating_system": "macos",
                                "platform": "gemini",
                                "browser": "edge",
                                "model": "gemini-3.1-pro",
                            },
                        )
                        grok_response = client.post(
                            "/api/agent/preferences",
                            json={
                                "workspace_path": str(workspace),
                                "operating_system": "macos",
                                "platform": "grok",
                                "browser": "chrome",
                                "model": "grok-build",
                            },
                        )
                        safari_gemini_response = client.post(
                            "/api/agent/preferences",
                            json={
                                "workspace_path": str(workspace),
                                "operating_system": "macos",
                                "platform": "gemini",
                                "browser": "safari",
                                "model": "gemini-3.1-pro",
                            },
                        )
                        safari_claude_response = client.post(
                            "/api/agent/preferences",
                            json={
                                "workspace_path": str(workspace),
                                "operating_system": "macos",
                                "platform": "claude",
                                "browser": "safari",
                                "model": "claude-auto",
                            },
                        )
                        root_response = client.get("/agent")

        self.assertEqual(gemini_response.status_code, 200)
        self.assertEqual(gemini_response.get_json()["settings"]["model"], "gemini-3.1-pro")
        self.assertEqual(grok_response.status_code, 200)
        self.assertEqual(grok_response.get_json()["settings"]["platform"], "grok")
        self.assertEqual(grok_response.get_json()["settings"]["model"], "grok-build")
        self.assertEqual(safari_gemini_response.status_code, 200)
        self.assertEqual(safari_gemini_response.get_json()["settings"]["browser"], "safari")
        self.assertEqual(safari_gemini_response.get_json()["settings"]["platform"], "gemini")
        self.assertEqual(safari_claude_response.status_code, 200)
        self.assertEqual(safari_claude_response.get_json()["settings"]["browser"], "safari")
        self.assertEqual(safari_claude_response.get_json()["settings"]["platform"], "claude")
        self.assertEqual(root_response.status_code, 302)
        self.assertEqual(root_response.headers["Location"], "/agent/tunnel/claude")

    def test_agent_source_routes_are_loopback_only_and_delegate_selected_browser(self) -> None:
        with TemporaryDirectory() as raw_root:
            app = create_app(Path(raw_root) / "local_store")
            with patch("app.web.agent_routes.list_chatgpt_agent_sources", return_value={"recent_sessions": [], "projects": []}) as sources:
                with patch("app.web.agent_routes.list_chatgpt_project_sessions", return_value={"sessions": []}) as sessions:
                    with patch(
                        "app.web.agent_routes.fetch_chatgpt_conversation_history",
                        return_value={
                            "conversation_url": "https://chatgpt.com/c/demo-session",
                            "title": "Demo session",
                            "history": [
                                {
                                    "prompt": "Inspect the fonts.",
                                    "response": "The project uses Inter.",
                                    "started_at": "2026-08-14T01:01:00Z",
                                    "finished_at": "2026-08-14T01:02:00Z",
                                }
                            ],
                            "limit": 100,
                        },
                    ) as history:
                        with app.test_client() as client:
                            source_response = client.get("/api/agent/chatgpt-sources?browser=edge")
                            project_response = client.get(
                                "/api/agent/chatgpt-project-sessions?browser=edge&project_url=https://chatgpt.com/g/g-p-demo/project"
                            )
                            history_response = client.get(
                                "/api/agent/chatgpt-session-history?browser=edge&conversation_url=https://chatgpt.com/c/demo-session"
                            )
                            remote_response = client.get(
                                "/api/agent/chatgpt-sources?browser=edge",
                                environ_overrides={"REMOTE_ADDR": "192.0.2.1"},
                            )

        self.assertEqual(source_response.status_code, 200)
        self.assertEqual(project_response.status_code, 200)
        self.assertEqual(history_response.status_code, 200)
        self.assertEqual(remote_response.status_code, 403)
        self.assertEqual(source_response.get_json()["recent_sessions"], [])
        self.assertEqual(source_response.get_json()["cache"]["status"], "unprobed")
        sources.assert_not_called()
        sessions.assert_called_once()
        history.assert_called_once()
        self.assertIn("<p>The project uses Inter.</p>", history_response.get_json()["history"][0]["response_html"])

    def test_agent_provider_source_route_returns_an_unprobed_contract_without_browser_collection(self) -> None:
        payload = {
            "platform": "gemini",
            "browser_label": "Edge",
            "recent_sessions": [
                {
                    "id": "gemini-session",
                    "title": "Gemini task",
                    "url": "https://gemini.google.com/app/gemini-session",
                    "updated_at": "",
                }
            ],
            "projects": [],
            "limit": 20,
        }
        with TemporaryDirectory() as raw_root:
            app = create_app(Path(raw_root) / "local_store")
            with patch("app.web.agent_routes.list_agent_sources", return_value=payload) as sources:
                with app.test_client() as client:
                    response = client.get("/api/agent/sources?platform=gemini&browser=edge")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["platform"], "gemini")
        self.assertEqual(response.get_json()["recent_sessions"], [])
        self.assertEqual(response.get_json()["projects"], [])
        self.assertEqual(response.get_json()["limit"], 0)
        self.assertEqual(response.get_json()["cache"]["status"], "unprobed")
        sources.assert_not_called()

    def test_agent_browser_session_bootstrap_reuses_each_provider_cache_until_refresh(self) -> None:
        providers = (
            ("chatgpt", "ChatGPT", "probe_and_collect_chatgpt_sources"),
            ("gemini", "Gemini", "probe_and_collect_gemini_sources"),
            ("grok", "Grok", "probe_and_collect_grok_sources"),
            ("claude", "Claude", "probe_and_collect_claude_sources"),
        )

        for platform, platform_label, collector_name in providers:
            with self.subTest(platform=platform):
                conversation_prefix = {
                    "chatgpt": "https://chatgpt.com/c/",
                    "gemini": "https://gemini.google.com/app/",
                    "grok": "https://grok.com/c/",
                    "claude": "https://claude.ai/chat/",
                }[platform]
                first_session = {
                    "id": f"{platform}-first",
                    "title": "First session",
                    "url": f"{conversation_prefix}{platform}-first",
                    "updated_at": "",
                }
                refreshed_session = {
                    "id": f"{platform}-refreshed",
                    "title": "Refreshed session",
                    "url": f"{conversation_prefix}{platform}-refreshed",
                    "updated_at": "",
                }
                first_status_payload = {
                    "platform": platform,
                    "browser": "edge",
                    "browser_label": "Edge",
                    "logged_in": True,
                    "can_download": True,
                    "account_name": f"{platform_label} account",
                    "message": "Ready",
                }
                second_status_payload = {
                    **first_status_payload,
                    "message": "Refreshed",
                }
                first_source_payload = {
                    "platform": platform,
                    "browser_label": "Edge",
                    "recent_sessions": [first_session],
                    "projects": [],
                    "limit": 20,
                }
                second_source_payload = {
                    **first_source_payload,
                    "recent_sessions": [refreshed_session],
                }
                with TemporaryDirectory() as raw_root:
                    app = create_app(Path(raw_root) / "local_store")
                    with patch(
                        f"app.web.agent_routes.{collector_name}",
                        side_effect=[
                            (first_status_payload, first_source_payload),
                            (second_status_payload, second_source_payload),
                        ],
                    ) as bootstrap, patch("app.web.agent_routes.list_agent_sources") as sources:
                        with app.test_client() as client:
                            first_response = client.get(
                                f"/api/browser-session?platform={platform}&browser=edge&scope=agent"
                            )
                            cached_response = client.get(
                                f"/api/browser-session?platform={platform}&browser=edge&scope=agent"
                            )
                            refreshed_response = client.get(
                                f"/api/browser-session?platform={platform}&browser=edge&scope=agent&refresh=1"
                            )
                            catalog_response = client.get(
                                f"/api/agent/sources?platform={platform}&browser=edge"
                            )

                self.assertEqual(first_response.status_code, 200)
                first_payload = first_response.get_json()
                self.assertEqual(
                    first_payload["agent_sources"]["recent_sessions"],
                    [first_session],
                )
                self.assertNotIn("cache", first_payload)
                self.assertEqual(
                    first_payload["browser_session_freshness"]["kind"],
                    "live_browser",
                )
                self.assertEqual(
                    first_payload["browser_session_freshness"]["cache_status"],
                    "miss",
                )
                self.assertEqual(cached_response.status_code, 200)
                cached_payload = cached_response.get_json()
                self.assertEqual(cached_payload["message"], "Ready")
                self.assertEqual(
                    cached_payload["agent_sources"]["recent_sessions"],
                    [first_session],
                )
                self.assertEqual(
                    cached_payload["browser_session_freshness"]["kind"],
                    "server_cache",
                )
                self.assertEqual(
                    cached_payload["browser_session_freshness"]["cache_status"],
                    "hit",
                )
                self.assertEqual(refreshed_response.status_code, 200)
                refreshed_payload = refreshed_response.get_json()
                self.assertEqual(refreshed_payload["message"], "Refreshed")
                self.assertEqual(
                    refreshed_payload["agent_sources"]["recent_sessions"],
                    [refreshed_session],
                )
                self.assertEqual(
                    refreshed_payload["browser_session_freshness"]["kind"],
                    "live_browser",
                )
                self.assertEqual(
                    refreshed_payload["browser_session_freshness"]["cache_status"],
                    "refreshed",
                )
                self.assertEqual(catalog_response.status_code, 200)
                self.assertEqual(
                    catalog_response.get_json()["recent_sessions"],
                    [refreshed_session],
                )
                self.assertEqual(catalog_response.get_json()["cache"]["status"], "hit")
                self.assertEqual(bootstrap.call_count, 2)
                sources.assert_not_called()

    def test_agent_browser_session_serves_an_expired_catalog_without_reprobing(self) -> None:
        status_payload = {
            "platform": "chatgpt",
            "browser": "edge",
            "browser_label": "Edge",
            "logged_in": True,
            "can_download": True,
            "account_name": "ChatGPT account",
            "message": "Cached ready",
            "agent_sources": {
                "platform": "chatgpt",
                "recent_sessions": [{"id": "cached-session"}],
                "projects": [],
                "limit": 20,
            },
        }
        with TemporaryDirectory() as raw_root:
            app = create_app(Path(raw_root) / "local_store")
            app.extensions["agent_source_cache"].store(
                platform="chatgpt",
                browser="edge",
                source_kind="browser-session",
                project_url="capabilities-v3",
                payload=status_payload,
                now=datetime(2000, 1, 1, tzinfo=timezone.utc),
            )
            with patch("app.web.agent_routes.probe_and_collect_chatgpt_sources") as bootstrap:
                with app.test_client() as client:
                    response = client.get(
                        "/api/browser-session?platform=chatgpt&browser=edge&scope=agent"
                    )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["message"], "Cached ready")
        self.assertEqual(
            response.get_json()["browser_session_freshness"]["kind"],
            "stale_cache",
        )
        bootstrap.assert_not_called()

    def test_agent_browser_session_refresh_does_not_retain_sources_after_readiness_fails(self) -> None:
        ready_status_payload = {
            "platform": "chatgpt",
            "browser": "edge",
            "browser_label": "Edge",
            "logged_in": True,
            "can_download": True,
            "account_name": "ChatGPT account",
            "message": "Ready",
        }
        unavailable_status_payload = {
            **ready_status_payload,
            "logged_in": False,
            "can_download": False,
            "message": "Sign in to ChatGPT in Edge.",
        }
        source_payload = {
            "platform": "chatgpt",
            "browser_label": "Edge",
            "recent_sessions": [{"id": "recent-1"}],
            "projects": [],
            "limit": 20,
        }
        with TemporaryDirectory() as raw_root:
            app = create_app(Path(raw_root) / "local_store")
            with patch(
                "app.web.agent_routes.probe_and_collect_chatgpt_sources",
                side_effect=[
                    (ready_status_payload, source_payload),
                    (unavailable_status_payload, None),
                ],
            ) as bootstrap:
                with app.test_client() as client:
                    ready_response = client.get(
                        "/api/browser-session?platform=chatgpt&browser=edge&scope=agent"
                    )
                    refreshed_response = client.get(
                        "/api/browser-session?platform=chatgpt&browser=edge&scope=agent&refresh=1"
                    )

        self.assertEqual(ready_response.status_code, 200)
        self.assertIn("agent_sources", ready_response.get_json())
        self.assertEqual(refreshed_response.status_code, 200)
        self.assertFalse(refreshed_response.get_json()["can_download"])
        self.assertNotIn("agent_sources", refreshed_response.get_json())
        self.assertNotIn("agent_sources_error", refreshed_response.get_json())
        self.assertEqual(bootstrap.call_count, 2)

    def test_agent_provider_source_route_refreshes_when_requested_explicitly(self) -> None:
        first_session = {
            "id": "first-session",
            "title": "First session",
            "url": "https://gemini.google.com/app/first-session",
            "updated_at": "",
        }
        refreshed_session = {
            "id": "refreshed-session",
            "title": "Refreshed session",
            "url": "https://gemini.google.com/app/refreshed-session",
            "updated_at": "",
        }
        first_payload = {
            "platform": "gemini",
            "browser_label": "Edge",
            "recent_sessions": [first_session],
            "projects": [],
            "limit": 20,
        }
        refreshed_payload = {
            **first_payload,
            "recent_sessions": [refreshed_session],
        }
        with TemporaryDirectory() as raw_root:
            app = create_app(Path(raw_root) / "local_store")
            app.extensions["agent_source_cache"].store(
                platform="gemini",
                browser="edge",
                source_kind="sources",
                payload=first_payload,
                now=datetime(2000, 1, 1, tzinfo=timezone.utc),
            )
            with patch(
                "app.web.agent_routes.list_agent_sources",
                return_value=refreshed_payload,
            ) as sources:
                with app.test_client() as client:
                    passive_response = client.get("/api/agent/sources?platform=gemini&browser=edge")
                    automatic_refresh_response = client.get(
                        "/api/agent/sources?platform=gemini&browser=edge&refresh=1"
                    )

        self.assertEqual(passive_response.get_json()["recent_sessions"], [first_session])
        self.assertEqual(passive_response.get_json()["cache"]["status"], "stale")
        self.assertEqual(
            automatic_refresh_response.get_json()["recent_sessions"],
            [refreshed_session],
        )
        self.assertEqual(automatic_refresh_response.get_json()["cache"]["status"], "refreshed")
        sources.assert_called_once()

    def test_agent_source_route_filters_a_persisted_gemini_creation_alias(self) -> None:
        cached_payload = {
            "platform": "gemini",
            "browser_label": "Edge",
            "recent_sessions": [],
            "projects": [
                {
                    "id": "create",
                    "title": "New notebook",
                    "url": "https://gemini.google.com/app/create",
                    "updated_at": "",
                },
                {
                    "id": "notebook-1",
                    "title": "Research notebook",
                    "url": "https://gemini.google.com/app/notebook-1",
                    "updated_at": "",
                },
            ],
            "limit": 20,
        }
        with TemporaryDirectory() as raw_root:
            app = create_app(Path(raw_root) / "local_store")
            app.extensions["agent_source_cache"].store(
                platform="gemini",
                browser="edge",
                source_kind="sources",
                payload=cached_payload,
            )
            with patch("app.web.agent_routes.list_agent_sources") as sources:
                with app.test_client() as client:
                    response = client.get(
                        "/api/agent/sources?platform=gemini&browser=edge"
                    )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["cache"]["status"], "hit")
        self.assertEqual(
            response.get_json()["projects"],
            [
                {
                    "id": "notebook-1",
                    "title": "Research notebook",
                    "url": "https://gemini.google.com/app/notebook-1",
                    "updated_at": "",
                }
            ],
        )
        sources.assert_not_called()

    def test_agent_project_route_reuses_one_project_session_contract(self) -> None:
        project_url = "https://grok.com/project/project-1?tab=conversations"
        payload = {
            "platform": "grok",
            "project_url": project_url,
            "sessions": [
                {
                    "id": "grok-session",
                    "title": "Grok project task",
                    "url": "https://grok.com/project/project-1?chat=grok-session",
                    "updated_at": "",
                }
            ],
            "limit": 20,
        }
        with TemporaryDirectory() as raw_root:
            app = create_app(Path(raw_root) / "local_store")
            with patch("app.web.agent_routes.list_agent_project_sessions", return_value=payload) as sessions:
                with app.test_client() as client:
                    response = client.get(
                        "/api/agent/project-sessions?platform=grok&browser=edge&project_url="
                        "https://grok.com/project/project-1?tab=conversations"
                    )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["sessions"], payload["sessions"])
        self.assertEqual(response.get_json()["cache"]["status"], "miss")
        sessions.assert_called_once()
        self.assertEqual(sessions.call_args.args[:3], ("grok", "edge", project_url))

    def test_agent_project_routes_reject_invalid_urls_before_cache_lookup(self) -> None:
        project_id = "g-p-6a978edb95308191a53d2bb113154c10"
        legal_url = f"https://chatgpt.com/g/{project_id}-worthward/project"
        invalid_urls = (
            f"http://chatgpt.com/g/{project_id}-forged/project",
            f"https://attacker@chatgpt.com/g/{project_id}/project",
            f"https://chatgpt.com:444/g/{project_id}/project",
        )
        cached_payload = {
            "platform": "chatgpt",
            "project_url": legal_url,
            "sessions": [{"id": "must-not-leak"}],
            "limit": 20,
        }

        with TemporaryDirectory() as raw_root:
            app = create_app(Path(raw_root) / "local_store")
            app.extensions["agent_source_cache"].store(
                platform="chatgpt",
                browser="edge",
                source_kind="project-sessions",
                project_url=legal_url,
                payload=cached_payload,
            )
            with patch("app.web.agent_routes.list_chatgpt_project_sessions") as chatgpt_sessions, patch(
                "app.web.agent_routes.list_agent_project_sessions"
            ) as agent_sessions:
                with app.test_client() as client:
                    responses = []
                    for invalid_url in invalid_urls:
                        responses.append(
                            client.get(
                                "/api/agent/chatgpt-project-sessions",
                                query_string={
                                    "browser": "edge",
                                    "project_url": invalid_url,
                                },
                            )
                        )
                        responses.append(
                            client.get(
                                "/api/agent/project-sessions",
                                query_string={
                                    "platform": "chatgpt",
                                    "browser": "edge",
                                    "project_url": invalid_url,
                                },
                            )
                        )

        self.assertTrue(all(response.status_code == 409 for response in responses))
        self.assertTrue(
            all("valid" in response.get_json()["error"] for response in responses)
        )
        chatgpt_sessions.assert_not_called()
        agent_sessions.assert_not_called()

    def test_agent_project_route_refreshes_stale_sessions_on_explicit_request(self) -> None:
        project_url = "https://grok.com/project/project-1?tab=conversations"
        cached_payload = {
            "platform": "grok",
            "project_url": project_url,
            "sessions": [
                {
                    "id": "old-session",
                    "title": "Old title",
                    "url": "https://grok.com/project/project-1?chat=old-session",
                    "updated_at": "2026-08-13T10:00:00Z",
                }
            ],
            "limit": 20,
        }
        refreshed_payload = {
            **cached_payload,
            "sessions": [
                {
                    "id": "new-session",
                    "title": "Renamed session",
                    "url": "https://grok.com/project/project-1?chat=new-session",
                    "updated_at": "2026-09-02T01:00:00Z",
                }
            ],
        }
        with TemporaryDirectory() as raw_root:
            app = create_app(Path(raw_root) / "local_store")
            app.extensions["agent_source_cache"].store(
                platform="grok",
                browser="edge",
                source_kind="project-sessions",
                project_url=project_url,
                payload=cached_payload,
                now=datetime(2000, 1, 1, tzinfo=timezone.utc),
            )
            with patch(
                "app.web.agent_routes.list_agent_project_sessions",
                return_value=refreshed_payload,
            ) as sessions:
                with app.test_client() as client:
                    stale_response = client.get(
                        "/api/agent/project-sessions?platform=grok&browser=edge&project_url="
                        "https://grok.com/project/project-1?tab=conversations"
                    )
                    refreshed_response = client.get(
                        "/api/agent/project-sessions?platform=grok&browser=edge&refresh=1&project_url="
                        "https://grok.com/project/project-1?tab=conversations"
                    )

        self.assertEqual(stale_response.get_json()["sessions"][0]["id"], "old-session")
        self.assertEqual(stale_response.get_json()["cache"]["status"], "stale")
        self.assertEqual(refreshed_response.get_json()["sessions"][0]["id"], "new-session")
        self.assertEqual(refreshed_response.get_json()["cache"]["status"], "refreshed")
        sessions.assert_called_once()

    def test_agent_session_history_route_rejects_non_chatgpt_urls(self) -> None:
        app = create_app()

        with patch("app.web.agent_routes.fetch_chatgpt_conversation_history") as history:
            with app.test_client() as client:
                response = client.get(
                    "/api/agent/chatgpt-session-history?browser=edge&conversation_url=https://example.com/c/demo"
                )

        self.assertEqual(response.status_code, 400)
        history.assert_not_called()

    def test_agent_grok_session_history_route_renders_selected_project_session(self) -> None:
        conversation_url = "https://grok.com/project/project-1?chat=session-1"
        marker = (
            '<grok:render card_id="card-1" card_type="citation_card" '
            'type="render_inline_citation"><argument name="citation_id">81</argument>'
            '</grok:render>'
        )
        raw_response = f"核对证据。**「研究」Session 更新 — 结论**\n\nResult {marker}"
        payload = {
            "conversation_url": conversation_url,
            "title": "Renamed project session",
            "history": [{
                "prompt": "What changed?",
                "response": raw_response,
                "citations": [{
                    "card_id": "card-1",
                    "citation_id": "81",
                    "url": "https://www.example.com/evidence",
                    "label": "Example",
                }],
                "started_at": "2026-09-02T01:00:00Z",
                "finished_at": "2026-09-02T01:00:02Z",
            }],
            "limit": 100,
            "render_contract": "grok-inline-citations-v1",
        }
        with TemporaryDirectory() as raw_root:
            app = create_app(Path(raw_root) / "local_store")
            app.extensions["agent_source_cache"].store(
                platform="grok",
                browser="edge",
                source_kind="session-history",
                project_url=conversation_url,
                payload={"title": "Legacy", "history": []},
            )
            with patch(
                "app.web.agent_routes.fetch_grok_conversation_history",
                return_value=payload,
            ) as history:
                with app.test_client() as client:
                    response = client.get(
                        "/api/agent/grok-session-history?browser=edge&conversation_url="
                        "https://grok.com/project/project-1?chat=session-1"
                    )

        self.assertEqual(response.status_code, 200)
        response_payload = response.get_json()
        rendered_item = response_payload["history"][0]
        self.assertEqual(response_payload["title"], "Renamed project session")
        self.assertEqual(rendered_item["prompt"], "What changed?")
        self.assertEqual(rendered_item["response"], raw_response)
        self.assertNotIn("核对证据", rendered_item["response_html"])
        self.assertNotIn("grok:render", rendered_item["response_html"])
        self.assertIn('href="https://www.example.com/evidence"', rendered_item["response_html"])
        self.assertNotIn("grok:render", rendered_item["response_copy_text"])
        self.assertIn("[Example](https://www.example.com/evidence)", rendered_item["response_copy_text"])
        history.assert_called_once()

    def test_agent_client_loads_grok_session_history_before_rendering_ready_state(self) -> None:
        script = COMPUTER_USE_AGENT_SCRIPT_PATH.read_text(encoding="utf-8")

        for fragment in (
            'remoteSessionHistoryPlatform === selectedPlatform()',
            'platform === "grok" && isAgentConversationUrl(platform, selectedUrl)',
            '"/api/agent/grok-session-history"',
            'remoteSessionHistoryPlatform = platform',
            'Loading the selected ${selectedPlatformLabel()} session history…',
            'remoteSessionHistoryLoading = true',
            'render(lastPayload);\n\n        try {',
        ):
            with self.subTest(fragment=fragment):
                self.assertIn(fragment, script)

    def test_agent_client_uses_computer_use_readiness_activity_and_chat_keyboard_contract(self) -> None:
        script = COMPUTER_USE_AGENT_SCRIPT_PATH.read_text(encoding="utf-8")

        for fragment in (
            'const hostOperatingSystem = runtime.host_operating_system || ""',
            'if (hostOperatingSystem && selectedOs() !== hostOperatingSystem)',
            'if (!runtime.ready)',
            'lastBrowserStatus.can_download',
            'requestJson("/api/agent/preferences"',
            'let preferenceSaveInFlight = false;',
            'let pendingPreferencePayload = readStoredPendingPreferencePayload();',
            "restorePendingPreferenceSelection(pendingPreferencePayload)",
            'async function flushPreferenceSave()',
            'if (preferenceSaveInFlight || !pendingPreferencePayload) return;',
            'if (!pendingPreferencePayload) return;',
            'if (!failed || pendingIsNewer)',
            'selectedValue(".agent-os-combobox", elements.promptOs?.value || "macos")',
            'const sessionSourceChoice = trigger.closest(".agent-session-mode-combobox")',
            'trigger.disabled = !sessionSourceChoice',
            'event.key !== "Enter" || event.shiftKey || event.isComposing',
            "promptForm.requestSubmit()",
            "event.preventDefault();",
            "renderActivity(agent.activity, running, shouldCollapseActivity, runIdentity)",
            "function clearCompletedPromptIfUnchanged(agent, shouldClear)",
            'const completedPrompt = String(agent?.prompt || "");',
            "elements.promptInput.value !== completedPrompt",
            "let promptHasLocalDraft = false;",
            "let promptSubmissionPending = false;",
            "let pendingSubmissionPreviousRunIdentity = \"\";",
            "let pendingSubmissionPreviousRunRevision = 0;",
            "let pendingSubmissionPreviousRunStartedAt = \"\";",
            "function agentRunIdentity(agent)",
            "function agentRunRevision(agent)",
            "function agentRunStartedAt(agent)",
            "function runSupersedes(",
            "previousRevision,",
            'const hasPersistedAgent = Object.prototype.hasOwnProperty.call(nextPayload, "agent");',
            "if (incomingRunIsStale) return;\n        lastPayload = {...nextPayload, agent};",
            "function render(payload, {fromAsk = false} = {})",
            "const incomingRunIsStale = Boolean(lastRenderedAgentRunIdentity)",
            "const acknowledgedNewRun = fromAsk",
            "const pendingRunConfirmed = promptSubmissionPending",
            "const shouldCollapseActivity = finishedTransition;",
            'render(response, {fromAsk: url === "/api/agent/ask"});',
            "if (promptHasLocalDraft) return;",
            "elements.activityPanel.open = false;",
            "const finishedTransition = completedTransition",
            "function renderErrorRecord(agent)",
            "errorRecordContent.textContent = errorText",
            "elements.errorRecord.hidden = !errorText",
            "renderAgentResponse(agent)",
            "renderTerminalExecution(lastPayload.runtime)",
            'elements.terminalExecutionCheckmark.dataset.statusState = ready ? "ready" : "error"',
            "elements.terminalExecutionCheckmark.hidden = false",
            "function readinessState(payload)",
            'let browserStatusState = "cleared";',
            "function browserVerificationPending()",
            '["loading", "refreshing"].includes(browserStatusState)',
            'browserStatusState = String(state || "cleared")',
            'status = verificationPending ? "loading" : "failed"',
            "const readiness = readinessState(nextPayload);",
            "const message = sessionMessage",
            'elements.responseAnswer.innerHTML = entry?.response_html || ""',
            'const pageChanged = pageKey !== renderedResponsePageKey;',
            'const wasAtBottom = preserveScrollPosition',
            'else if (wasAtBottom) answer.scrollTop = answer.scrollHeight;',
            "buildAgentPaginationItems(totalPages, responseHistoryPage)",
            "function buildAgentPaginationRanges(firstPage, lastPage, chunkSize = 5)",
            "createAgentPaginationRangePicker(item, pagination)",
            "bindAgentPaginationRangeInteractions()",
            "agentPaginationRangeFocusRestore",
            'data-pagination-range-trigger',
            'data-pagination-range-menu',
            "paginationMotion?.capturePaginationAnimation(",
            "bindCompletedAgentSession(agent, completedTransition)",
            "function agentSnapshotMatchesSelection(agent)",
            "const persistedAgent = nextPayload.agent || {};",
            "const selectionMatchesAgent = agentSnapshotMatchesSelection(persistedAgent);",
            "const agent = selectionMatchesAgent",
            "isolatedForeignRunningAgent(persistedAgent)",
            "function applyAgentSources(payload)",
            "lastBrowserStatus?.agent_sources",
            "if (!forceRefresh && supportsBootstrap && bootstrappedSources)",
            "const hasBootstrap = Boolean(lastBrowserStatus?.agent_sources);",
            'let appliedBootstrapSignature = ""',
            "bootstrapSignature !== appliedBootstrapSignature",
            "sourceRequestId += 1",
            'const BOOTSTRAPPED_SOURCE_PLATFORMS = new Set(["chatgpt", "gemini", "grok", "claude"])',
            "function agentExecutionSupported()",
            "function agentExecutionBlockedMessage()",
            "void loadSelectedSessionHistory(session.url);",
            '"/api/agent/chatgpt-session-history"',
            "Loading the selected ${selectedPlatformLabel()} session history…",
            'statusMessageCopy: document.querySelector("[data-agent-response-status-copy]")',
            'statusDot: document.querySelector("[data-agent-response-status-dot]")',
            'statusSpinner: document.querySelector("[data-agent-response-status-spinner]")',
            'responseCopy: document.querySelector("[data-agent-response-copy]")',
            'responseCopyFeedback: document.querySelector("[data-agent-response-copy-feedback]")',
            "function renderResponseCopy(entry)",
            "function copyResponseTextFallback(value)",
            "navigator.clipboard?.writeText",
            'document.execCommand("copy")',
            'elements.responseCopy?.addEventListener("click", async () => {',
            "function responseStatusPresentation(agent, readiness)",
            "function formatElapsedDuration(startedAt)",
            "function runningResponseStatusCopy(agent, message)",
            "function renderResponseStatusCopy(presentation)",
            "summary.dataset.agentResponseStatusLeading = \"\"",
            "detail.dataset.agentResponseStatusDetail = \"\"",
            "function formatActivityTimestamp(timestamp)",
            "function activityMeta(event)",
            "responseStatusTimer",
            'timeZone: "Asia/Hong_Kong"',
            "function renderResponseStatus(agent, readiness)",
            "elements.statusSpinner.hidden = !presentation.loading",
            "setResponseStatusFallback(error.message)",
            "activityCloseAnimation.onfinish = finish;",
            "activityCloseAnimation?.cancel();",
            "remoteHistoryMatchesSelection()",
            'sessionTitleOverride = session.session_title || "";',
            "elements.activityList.scrollTop = elements.activityList.scrollHeight",
            "elements.responseOutput.hidden = !entry",
        ):
            with self.subTest(fragment=fragment):
                self.assertIn(fragment, script)
        self.assertNotIn("normalizeAgentSelection", script)

        self.assertNotIn("MCP runtime", script)
        self.assertNotIn("agent_phase_chip", script)

        copy_render_start = script.index("function renderResponseCopy(entry)")
        copy_render_end = script.index("function copyResponseTextFallback", copy_render_start)
        copy_render = script[copy_render_start:copy_render_end]
        self.assertIn(
            'responseCopyValue = typeof entry?.response_copy_text === "string"',
            copy_render,
        )
        self.assertIn('typeof entry?.response === "string" ? entry.response : ""', copy_render)
        self.assertNotIn("response_html", copy_render)
        self.assertIn("elements.responseCopy.hidden = !copyAvailable", copy_render)
        self.assertIn("elements.responseCopy.disabled = !copyAvailable", copy_render)

    def test_agent_settings_client_owns_host_detection_and_terminal_authorization(self) -> None:
        script = AGENT_SETTINGS_SCRIPT_PATH.read_text(encoding="utf-8")

        for fragment in (
            'document.querySelector("[data-agent-settings-operating-system]")',
            'document.querySelector("[data-agent-terminal-authorization-button]")',
            'document.querySelector("[data-agent-terminal-authorization-status]")',
            'operatingSystem.dataset.agentHostOperatingSystem',
            'operatingSystem.dispatchEvent(new Event("change", {bubbles: true}))',
            'fetch("/api/agent/terminal-authorization"',
        ):
            with self.subTest(fragment=fragment):
                self.assertIn(fragment, script)

    def test_chatgpt_cache_navigation_ignores_retired_agent_platform_query(self) -> None:
        app = create_app()

        with app.test_client() as client:
            response = client.get("/cache/chatgpt?agent_platform=gemini")
            agent_response = client.get("/agent", follow_redirects=True)

        self.assertEqual(response.status_code, 200)
        self.assertNotIn("Set-Cookie", response.headers)
        agent_body = agent_response.get_data(as_text=True)
        self.assertIn(f'name="operating_system" value="{ComputerUseSettings().operating_system}"', agent_body)
        self.assertNotIn("Gemini Agent", agent_body)

    def test_settings_directory_browser_rejects_non_loopback_requests(self) -> None:
        app = create_app()

        with app.test_client() as client:
            response = client.post(
                "/api/settings/directory",
                json={"field": "shadow_backup_destination", "path": "/tmp"},
                environ_base={"REMOTE_ADDR": "8.8.8.8"},
            )

        self.assertEqual(response.status_code, 403)
        self.assertIsNone(response.get_json(silent=True))

    def test_retired_native_shadow_backup_picker_fails_closed(self) -> None:
        app = create_app()

        with app.test_client() as client:
            response = client.post("/api/settings/shadow-backup/destination")

        self.assertEqual(response.status_code, 410)
        self.assertIn("in-page directory browser", response.get_json()["error"])

    def test_native_tunnel_picker_is_local_and_only_returns_chosen_path(self) -> None:
        app = create_app()
        selected = Path.home() / "Desktop" / "registered-project"
        with patch(
            "app.web.settings_routes.choose_native_directory",
            return_value=selected,
        ) as chooser:
            with app.test_client() as client:
                denied = client.post(
                    "/api/settings/directory/native",
                    json={"field": "tunnel_project_root"},
                    environ_base={"REMOTE_ADDR": "8.8.8.8"},
                )
                wrong_field = client.post(
                    "/api/settings/directory/native",
                    json={"field": "agent_allowed_root"},
                )
                chosen = client.post(
                    "/api/settings/directory/native",
                    json={"field": "tunnel_project_root", "path": str(Path.home())},
                )

        self.assertEqual(denied.status_code, 403)
        self.assertEqual(wrong_field.status_code, 400)
        self.assertEqual(chosen.status_code, 200)
        self.assertEqual(chosen.get_json(), {"cancelled": False, "path": str(selected)})
        chooser.assert_called_once_with(
            Path.home(), "Choose a registered Tunnel project folder"
        )

    def test_native_tunnel_picker_cancel_returns_no_path(self) -> None:
        app = create_app()
        with patch("app.web.settings_routes.choose_native_directory", return_value=None):
            with app.test_client() as client:
                response = client.post(
                    "/api/settings/directory/native",
                    json={"field": "tunnel_project_root"},
                )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {"cancelled": True, "path": ""})

    def test_shadow_backup_sync_redirects_back_to_cloud_category(self) -> None:
        app = create_app()
        shadow_backup_service = app.extensions["shadow_backup_service"]

        with patch.object(shadow_backup_service, "start") as start_sync:
            with app.test_client() as client:
                response = client.post("/settings/shadow-backup/sync")

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Location"], "/settings#settings-cloud")
        start_sync.assert_called_once()

    def test_settings_directory_picker_supports_registered_path_fields(self) -> None:
        with TemporaryDirectory() as raw_root:
            root = Path(raw_root) / "Chrome"
            selected_path = root / "User Data"
            selected_path.mkdir(parents=True)
            app = create_app()
            with app.test_client() as client:
                response = client.post(
                    "/api/settings/directory",
                    json={
                        "field": "chrome_user_data_dir",
                        "path": str(root),
                    },
                )
                unknown_response = client.post(
                    "/api/settings/directory",
                    json={"field": "unsupported_path"},
                )

        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertEqual(payload["current_path"], str(root.resolve()))
        self.assertEqual(payload["directories"][0]["path"], str(selected_path.resolve()))
        self.assertEqual(unknown_response.status_code, 400)

    def test_tunnel_directory_picker_starts_from_the_current_users_desktop(self) -> None:
        with TemporaryDirectory() as raw_home:
            desktop = Path(raw_home) / "Desktop"
            project = desktop / "project"
            project.mkdir(parents=True)
            app = create_app()
            with patch(
                "app.web.settings_routes.default_tunnel_browse_root",
                return_value=desktop,
            ):
                with app.test_client() as client:
                    response = client.post(
                        "/api/settings/directory",
                        json={"field": "tunnel_project_root"},
                    )

        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertEqual(payload["current_path"], str(desktop.resolve()))
        self.assertEqual(payload["directories"][0]["path"], str(project.resolve()))

    def test_settings_page_groups_controls_into_accessible_categories(self) -> None:
        app = create_app()

        with app.test_client() as client:
            response = client.get("/settings")

        body = response.get_data(as_text=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn('aria-label="Settings categories"', body)
        self.assertIn("<h2>Configuration center</h2>", body)
        self.assertEqual(body.count('class="workspace-kicker"'), 0)
        self.assertIn(
            'settings-navigation.js?v=settings-navigation-v1.2.0-codex.1',
            body,
        )
        self.assertIn('id="settings_form"', body)
        settings_form_start = body.index('id="settings_form"')
        settings_form_end = body.index("</form>", settings_form_start)
        self.assertGreater(settings_form_end, settings_form_start)
        for category in ("downloads", "llm", "agent", "cloud"):
            with self.subTest(category=category):
                self.assertIn(f'data-settings-category="{category}"', body)
                self.assertIn(f'data-settings-panel="{category}"', body)
                self.assertIn(f'id="settings-{category}"', body)

        self.assertNotIn("settings-maintenance", body)
        self.assertNotIn('class="danger-zone"', body)
        with app.test_client() as client:
            catalog = client.get("/settings/style-tokens").get_data(as_text=True)
        self.assertNotIn("settings-maintenance", catalog)

        script = SETTINGS_NAVIGATION_SCRIPT_PATH.read_text(encoding="utf-8")
        self.assertIn('new Map([["chatgpt", "llm"]])', script)
        self.assertIn('<span class="settings-category-nav-label">LLM settings</span>', body)
        self.assertIn('<span class="settings-category-nav-label">Browser &amp; accounts</span>', body)
        self.assertIn('<span class="settings-category-nav-label">Cache</span>', body)
        self.assertNotIn('<span class="settings-category-nav-label">Browser &amp; account</span>', body)
        self.assertNotIn('<span class="settings-category-nav-label">Downloads</span>', body)
        self.assertNotIn("Configure one category at a time.", body)
        self.assertNotIn("Control concurrency, file limits,", body)
        self.assertEqual(body.count("settings-agent-system-prompt"), 2)
        self.assertIn('id="settings_llm_heading">LLM settings</h3>', body)
        for field_name in (
            "gemini_max_conversations",
            "gemini_scroll_pause_seconds",
            "gemini_stale_round_limit",
        ):
            with self.subTest(llm_setting=field_name):
                self.assertIn(f'id="{field_name}"', body)
        for fragment in (
            'window.addEventListener("hashchange"',
            'link.setAttribute("aria-current", "page")',
            "panel.hidden = !isActive;",
            'window.CACHELIKES_RESPONSIVE.media("sidebarOverlayMax").matches',
            "window.setSidebarOpen?.(false, { animate: true });",
        ):
            with self.subTest(fragment=fragment):
                self.assertIn(fragment, script)

        directory_picker_script = SETTINGS_DIRECTORY_PICKER_SCRIPT_PATH.read_text(
            encoding="utf-8"
        )
        for fragment in (
            'document.querySelectorAll("[data-settings-directory-picker]")',
            '"/api/settings/directory",',
            "field: session.context.fieldName",
            "recover_invalid: Boolean(recoverInvalid)",
            "navigateToDirectory",
            "closeSession",
            'input.setAttribute("aria-invalid", "true")',
            "AbortController",
            "/api/settings/directory/validate",
            "Path validation timed out. Check the folder path and try again.",
        ):
            with self.subTest(directory_picker_fragment=fragment):
                self.assertIn(fragment, directory_picker_script)
        for forbidden_fragment in (
            "CacheWaitModal",
            "showDirectoryPicker",
            "webkitRelativePath",
            "PICKER_TIMEOUT_MS",
        ):
            with self.subTest(forbidden_directory_picker_fragment=forbidden_fragment):
                self.assertNotIn(forbidden_fragment, directory_picker_script)
        self.assertIn('role="dialog"', body)
        self.assertIn('data-settings-directory-browser', body)
        self.assertIn("Select current folder", body)

    def test_computer_use_settings_live_in_the_agent_category_and_persist(self) -> None:
        with patch(
            "app.core.computer_use_agent.load_computer_use_settings",
            return_value=ComputerUseSettings(),
        ):
            app = create_app()
            with patch("app.web.config_store.save_config"), patch(
                "app.core.computer_use_agent.save_computer_use_settings"
            ) as save_computer_use_settings:
                with app.test_client() as client:
                    settings_response = client.get("/settings")
                    save_response = client.post(
                        "/settings",
                        data={
                            "agent_operating_system": "macos",
                            "agent_context_limit_mib": "64",
                            "agent_max_turns": "50",
                            "agent_command_timeout_seconds": "240",
                            "agent_macos_system_prompt": "macOS controller prompt with bodycheck",
                            "agent_windows_system_prompt": "Windows PowerShell controller prompt",
                        },
                    )

        settings_body = settings_response.get_data(as_text=True)
        self.assertEqual(settings_response.status_code, 200)
        self.assertIn('data-settings-category="agent"', settings_body)
        self.assertIn('data-settings-panel="agent"', settings_body)
        self.assertIn('id="settings-agent"', settings_body)
        self.assertIn('name="agent_operating_system"', settings_body)
        self.assertIn('id="agent_operating_system"', settings_body)
        self.assertIn('aria-label="Operating system"', settings_body)
        self.assertIn('data-shared-select-auto', settings_body)
        self.assertIn('data-shared-select-kind="agent-operating-system"', settings_body)
        self.assertIn('<label class="field-title" for="agent_operating_system">', settings_body)
        self.assertIn('data-agent-settings-operating-system', settings_body)
        self.assertIn('data-agent-terminal-authorization-button', settings_body)
        self.assertIn('data-agent-terminal-authorization-status', settings_body)
        self.assertIn('agent-settings.js?v=agent-settings-v1.0.0-codex.1', settings_body)
        self.assertIn('select-controller.js?v=select-controller-v1.0.1', settings_body)
        self.assertIn('browser-filter-select.js?v=browser-filter-select-v1.2.1-codex.0', settings_body)
        self.assertLess(settings_body.index("select-controller.js"), settings_body.index("browser-filter-select.js"))
        self.assertLess(settings_body.index("browser-filter-select.js"), settings_body.index("agent-settings.js"))
        self.assertIn('name="agent_context_limit_mib"', settings_body)
        self.assertIn('name="agent_max_turns"', settings_body)
        self.assertIn('name="agent_max_turns" type="number" min="2" max="2048"', settings_body)
        self.assertIn('name="agent_command_timeout_seconds"', settings_body)
        self.assertIn('name="agent_macos_system_prompt"', settings_body)
        self.assertIn('name="agent_windows_system_prompt"', settings_body)
        self.assertIn("Computer Use Agent", settings_body)
        self.assertIn("2 million tokens", settings_body)
        self.assertNotIn("Public HTTPS origin", settings_body)
        self.assertNotIn('name="port"', settings_body)
        self.assertEqual(save_response.status_code, 302)
        save_computer_use_settings.assert_called_once()
        saved_agent_settings = save_computer_use_settings.call_args.args[0]
        self.assertEqual(saved_agent_settings.context_limit_mib, 64)
        self.assertEqual(saved_agent_settings.max_turns, 50)
        self.assertEqual(saved_agent_settings.command_timeout_seconds, 240)

    def test_sidebar_script_has_no_cache_source_menu_controls(self) -> None:
        script = SIDEBAR_SCRIPT_PATH.read_text(encoding="utf-8")

        forbidden_fragments = (
            "data-cache-source-menu",
            "sidebar-dock-cache-trigger",
            "positionCacheSourceDropdown",
            "setCacheSourceMenuOpen",
            "cacheSourceDropdown",
            "cacheSourceOptions",
        )

        for fragment in forbidden_fragments:
            with self.subTest(fragment=fragment):
                self.assertNotIn(fragment, script)

    def test_cache_source_heading_switcher_navigates_within_the_local_app(self) -> None:
        script = CACHE_PAGE_SCRIPT_PATH.read_text(encoding="utf-8")

        expected_fragments = (
            'document.querySelector("[data-cache-source-switcher]")',
            'cacheSourceSwitcher.querySelector("[data-cache-source-switcher-trigger]")',
            'cacheSourceSwitcher.querySelector("[data-cache-source-switcher-menu]")',
            'cacheSourceSwitcher.classList.toggle("is-cache-source-menu-open", isOpen)',
            'function syncCacheSourceSwitcherContentMode(mode)',
            'option.dataset.cacheSourceTextAvailable === "true"',
            'option.hidden = !isAvailable;',
            'function navigableOptions()',
            'option.dataset.cacheSourceSwitcherPath',
            "new URL(targetPath, window.location.origin)",
            "targetUrl.origin !== window.location.origin",
            "targetUrl.href === window.location.href",
            "window.location.assign(targetUrl.href)",
            'const normalizedActiveId = ["overview", sourceKey].includes(activeId)',
            '? "cache"',
        )

        for fragment in expected_fragments:
            with self.subTest(fragment=fragment):
                self.assertIn(fragment, script)

    def test_pagination_motion_reuses_capture_and_replay_animation_pattern(self) -> None:
        script = PAGINATION_MOTION_SCRIPT_PATH.read_text(encoding="utf-8")

        for fragment in (
            "function capturePaginationAnimation(",
            "function animatePaginationIndicator(",
            'indicator.style.transition = "none";',
            "void indicator.offsetWidth;",
            "window.requestAnimationFrame(() => {",
            'pagination.classList.add("is-animated", "is-animating");',
            "getPaginationMotionDurationMs(pagination)",
        ):
            with self.subTest(fragment=fragment):
                self.assertIn(fragment, script)

    def test_browser_pagination_surfaces_share_the_single_rendering_macro(self) -> None:
        browser_template = BROWSER_TEMPLATE_PATH.read_text(encoding="utf-8")
        pagination_template = PAGINATION_TEMPLATE_PATH.read_text(encoding="utf-8")

        self.assertIn('{% from "_pagination.html" import render_browser_pagination %}', browser_template)
        self.assertIn("render_browser_pagination(", browser_template)
        self.assertIn("{% if pagination_items %}", pagination_template)
        self.assertIn("local-store-pagination--floating is-animated", pagination_template)
        self.assertNotIn('media_page.total_pages > 1', browser_template)
        self.assertNotIn('text_page.total_pages > 1', browser_template)

    def test_cache_status_polling_preserves_optimistic_content_and_avoids_repeated_rendering(self) -> None:
        script = CACHE_PAGE_SCRIPT_PATH.read_text(encoding="utf-8")
        template = CACHE_PAGE_TEMPLATE_PATH.read_text(encoding="utf-8")

        for fragment in (
            'const statusPollIntervalMs = 3_000;',
            'if (nextSignature === lastRenderedStatusSignature && !statusRefreshFailed) return;',
            'if (!statusUrl || statusRefreshInFlight || document.hidden) return;',
            'document.addEventListener("visibilitychange", handleVisibilityChange);',
            'scheduleStatusRefresh();',
            'window.APP_DATES.dateTime(parsed)',
            'if (element.dataset.statusFormat === "datetime")',
            'formatDatetime(rawValue)',
            '"zhihu:downloaded_posts": "processed_tweets"',
            "const rawValue = resolveStatusFieldValue(element, data, fieldName);",
        ):
            with self.subTest(fragment=fragment):
                self.assertIn(fragment, script)

        self.assertNotIn("window.setInterval(refreshStatus", script)
        self.assertNotIn("\n    refreshStatus();\n", script)
        self.assertNotIn('data-status-format="datetime"', template)
        self.assertNotIn("format_datetime_label(snapshot.started_at)", template)
        self.assertNotIn("format_datetime_label(snapshot.finished_at)", template)

    def test_browser_status_reuses_fresh_cached_status_without_background_revalidation(self) -> None:
        script = BROWSER_SESSION_STATUS_SCRIPT_PATH.read_text(encoding="utf-8")

        for fragment in (
            'const SESSION_CACHE_TTL_MS = 300_000;',
            'const SESSION_STALE_MAX_AGE_MS = 1_800_000;',
            'const SESSION_REQUEST_TIMEOUT_MS = 240_000;',
            'const statusRequests = new Map();',
            'function requestBrowserStatus(platform, browserId, scope, options = {})',
            'const refresh = options.refresh === true;',
            'const requestKey = `${requestScope}:${platform}:${browserId}:${refresh ? "refresh" : "cached"}`;',
            'if (refresh) query.set("refresh", "1");',
            '() => controller.abort(),',
            '{cache: "no-store", signal: controller.signal}',
            'throw new Error("Browser session check timed out after 4 minutes.");',
            'async function load(browserId, options = {})',
            'const forceRefresh = options.force === true || requiresChatgptCapabilities;',
            'function setSelection(platformId, browserId)',
            'activeBrowser = nextBrowser;',
            'void load(nextBrowser);',
            'setSelection(platform, browserId);',
            'setSelection(platformId, activeBrowser);',
            'requestBrowserStatus(requestPlatform, activeBrowser, scope, {refresh: forceRefresh})',
            'let statusRequestRevision = 0;',
            'requestRevision !== statusRequestRevision',
            'function clientCachedPayload(payload, ageMs)',
            'kind: "client_cache",',
            'clientCachedPayload(cachedStatus.payload, cachedStatus.ageMs),',
            'if (!forceRefresh && cachedStatus && !requiresAgentBootstrap && cachedStatus.ageMs < SESSION_STALE_MAX_AGE_MS)',
            'if (cachedStatus.payload.can_download && cachedStatus.ageMs < SESSION_CACHE_TTL_MS) return;',
            'setRefreshingState(activeBrowser);',
            'return load(activeBrowser, {force: true});',
            'if (statusRequests.has(requestKey)) return statusRequests.get(requestKey);',
            'statusCard.setAttribute("aria-busy", "true");',
            'showStatusCheckmark(isReady ? "ready" : "error");',
            'function hideStatusCheckmark()',
            'if (statusSpinner) statusSpinner.hidden = false;',
            'activeBrowser !== browserId\n                    || platform !== requestPlatform\n                    || requestRevision !== statusRequestRevision',
            'const hideReadyMessage = statusCard?.dataset.browserSessionHideReadyMessage === "true";',
            'statusMessage.hidden = ((hideReadyMessage || statusCard.classList.contains("browser-session-status-card-compact")) && isReady) || !payload.message;',
        ):
            with self.subTest(fragment=fragment):
                self.assertIn(fragment, script)


    def test_browser_copy_control_reports_a_replayable_feedback_state(self) -> None:
        script = LOCAL_MEDIA_BROWSER_SCRIPT_PATH.read_text(encoding="utf-8")

        expected_fragments = (
            "const copyFeedbackTimers = new WeakMap();",
            "function setCopyFeedback(button, didCopy)",
            'button.classList.remove("is-copied", "is-copy-failed");',
            'button.classList.add(didCopy ? "is-copied" : "is-copy-failed");',
            'feedback.textContent = didCopy ? "Original URL copied." : "Unable to copy original URL.";',
        )

        for fragment in expected_fragments:
            with self.subTest(fragment=fragment):
                self.assertIn(fragment, script)

    def test_waiting_modal_describes_form_and_async_waits(self) -> None:
        script = WAITING_MODAL_SCRIPT_PATH.read_text(encoding="utf-8")
        spinner_asset = LOADING_SPINNER_ASSET_PATH.read_text(encoding="utf-8")

        for fragment in (
            "const activeWaits = new Map();",
            "function begin(options = {})",
            "window.CacheWaitModal = Object.freeze({ begin, show, hide });",
            'document.addEventListener("submit", (event) => {',
            'event.target.closest("a[data-wait-title], a[data-wait-copy]")',
            "Close waiting notification",
        ):
            with self.subTest(fragment=fragment):
                if fragment == "Close waiting notification":
                    self.assertIn(fragment, (Path(__file__).resolve().parents[1] / "app/web/templates/_waiting_modal.html").read_text(encoding="utf-8"))
                else:
                    self.assertIn(fragment, script)

        for fragment in (
            '<svg xmlns="http://www.w3.org/2000/svg"',
            'viewBox="0 0 24 24"',
            'stroke-linecap="round"',
        ):
            with self.subTest(spinner_fragment=fragment):
                self.assertIn(fragment, spinner_asset)

    def test_browser_search_lives_in_heading_and_exposes_local_recommendations(self) -> None:
        app = create_app()

        with app.test_client() as client:
            body = client.get("/browser?view=text&source=all&sort=newest&session_view=1").get_data(
                as_text=True
            )

        self.assertEqual(body.count('name="q"'), 1)
        self.assertIn('id="browser_filter_form"', body)
        self.assertIn('form="browser_filter_form"', body)
        self.assertGreater(body.index("data-browser-search"), body.index("</aside>"))
        self.assertIn("browser-search.css?v=browser-search-v1.4.7-codex.0", body)
        self.assertIn('type="module"', body)
        self.assertIn("browser-search.js?v=browser-search-v2.2.2-codex.0", body)
        self.assertIn("browser-session-messages.js?v=browser-session-messages-v1.0.1-codex.1", body)
        self.assertIn("browser-filter-select.js?v=browser-filter-select-v1.2.1-codex.0", body)
        self.assertLess(
            body.index("select-controller.js?v=select-controller-v1.0.1"),
            body.index("browser-filter-select.js"),
        )
        self.assertIn("data-browser-local-resources-header-actions", body)
        self.assertIn('class="icon browser-search-icon"', body)
        self.assertIn('placeholder="Search cached text"', body)
        self.assertNotIn("<span>Search</span>", body)

        search_script = BROWSER_SEARCH_SCRIPT_PATH.read_text(encoding="utf-8")
        for fragment in (
            'const storageKey = "cachelikes:browser-search-history:v1";',
            'import Fuse from "./vendor/fuse.min.mjs?v=fuse-js-v7.3.0";',
            "includeMatches: true",
            "tokenMatch: \"all\"",
            "useTokenSearch: true",
            "const fuzzyScoreThreshold = 0.2;",
            "function appendHighlightedText",
            'event.key === "ArrowDown"',
            'event.key === "Enter"',
            "function submitSearch",
            "submitSearch();",
            "form.requestSubmit();",
            "function parseServerCandidates",
            "function findLiteralMatches",
            "const literalMatches = findLiteralMatches(candidates, queryText);",
            'input.dataset.browserSearchGlobalScope !== "true"',
            "function applySearchScope",
            'for (const name of ["session", "session_page"])',
            'field.disabled = true;',
            'input.dataset.browserSearchScope === "answerer"',
            'const answererField = form.querySelector(\'[name="answerer"]\');',
            'input.dataset.browserSearchGlobalSubmitCopy',
        ):
            with self.subTest(search_script_fragment=fragment):
                self.assertIn(fragment, search_script)
        self.assertIn(
            '".browser-media-card-title, .browser-session-table-title, .browser-chat-message-title"',
            search_script,
        )
        self.assertNotIn('sourceField.value = "all"', search_script)

        source_filter_script = BROWSER_SOURCE_FILTER_SCRIPT_PATH.read_text(encoding="utf-8")
        for fragment in (
            "const sourceChanged = value !== input.value;",
            'for (const name of ["session", "session_page", "answerer", "project"])',
            "if (field) field.disabled = true;",
        ):
            with self.subTest(source_filter_script_fragment=fragment):
                self.assertIn(fragment, source_filter_script)

        filter_select_script = BROWSER_FILTER_SELECT_SCRIPT_PATH.read_text(encoding="utf-8")
        for fragment in (
            'const selectSelector = ".browser-filter-form select.form-select, select[data-shared-select-auto]";',
            'selectShell.dataset.sharedSelectField = "";',
            "nativeOption.defaultSelected = isSelected;",
            'select.addEventListener("shared-select:refresh", renderOptions);',
            "new MutationObserver((records) => {",
            "window.SHARED_SELECT_AUTO = Object.freeze({initialize: initializeSelect, refresh: refreshSelect});",
            'aria-haspopup", "listbox"',
            'className = "trade-strategy-dropdown browser-filter-select-dropdown"',
            'select.dispatchEvent(new Event("change", {bubbles: true}))',
            'window.SHARED_SELECT.createController',
            'controller.bindKeyboard()',
        ):
            with self.subTest(filter_select_script_fragment=fragment):
                self.assertIn(fragment, filter_select_script)

        search_style = BROWSER_SEARCH_STYLE_PATH.read_text(encoding="utf-8")
        self.assertIn(".browser-content-card {", search_style)
        self.assertIn("min-width: 0;", search_style)
        controls_layer_start = search_style.index(
            ".browser-session-controls-row:has(.browser-session-control-button:hover, .browser-session-control-button:focus-visible) {"
        )
        controls_layer_rule = search_style[
            controls_layer_start:search_style.index("\n}", controls_layer_start)
        ]
        self.assertIn("position: relative;", controls_layer_rule)
        self.assertIn("z-index: var(--layer-global-popover);", controls_layer_rule)
        self.assertIn(".browser-filter-select-dropdown .trade-strategy-dropdown-option {", search_style)
        self.assertIn("grid-template-columns: 16px minmax(0, 1fr);", search_style)
        self.assertIn(".browser-heading-copy {", search_style)
        for fragment in (
            "display: flex;",
            "align-items: center;",
            "min-height: var(--workspace-title-rail-control-height);",
        ):
            with self.subTest(heading_copy_fragment=fragment):
                self.assertIn(fragment, search_style)
        self.assertIn(".browser-heading-tools {", search_style)
        for fragment in (
            "display: flex;",
            "flex: 0 1 322px;",
            "width: min(322px, 34vw);",
            "border: 1px solid var(--theme-glass-border);",
            "background: var(--liquid-glass-background);",
            "background: var(--frosted-glass-background);",
            "background-clip: padding-box;",
            ".browser-search-control:focus-within {",
            "box-shadow: var(--glass-chip-shadow-hover);",
            "min-height: 32px;",
            "padding-block: 2px;",
            ".browser-summary-card .browser-heading-tools .browser-session-actions {",
            "transform: translateX(2px);",
            "@media (min-width: 901px)",
            ".browser-session-detail-actions--session {",
            "flex-wrap: nowrap;",
            ".browser-session-detail-actions--session > .browser-search-field {",
            "--browser-session-search-input-inline-size: 256px;",
            "flex: 0 1 calc(var(--browser-session-search-input-inline-size) + 2px);",
            "width: min(calc(var(--browser-session-search-input-inline-size) + 2px), 100%);",
            "@media (min-width: 601px) and (max-width: 900px) {",
            "flex: 0 1 var(--layout-control-width);",
            "width: min(100%, var(--layout-control-width));",
            ".browser-search-input::placeholder {",
        ):
            with self.subTest(search_style_fragment=fragment):
                self.assertIn(fragment, search_style)
        self.assertIn(".browser-local-resources-header-actions {", search_style)
        self.assertIn('mask: url("/static/images/magnifyingglass.svg") center/contain no-repeat;', search_style)
        self.assertIn("justify-content: flex-end;", search_style)
        self.assertIn(".browser-search-suggestion.is-active", search_style)
        self.assertIn(".browser-search-match", search_style)
        self.assertLess(FUSE_ASSET_PATH.stat().st_size, 1_000_000)
        self.assertIn("Fuse.js v7.3.0", FUSE_ASSET_PATH.read_text(encoding="utf-8")[:240])
        self.assertIn('viewBox="0 0 24.7656 24.6387"', MAGNIFYING_GLASS_ASSET_PATH.read_text(encoding="utf-8"))

        session_message_script = BROWSER_SESSION_MESSAGES_SCRIPT_PATH.read_text(encoding="utf-8")
        for fragment in (
            'document.querySelectorAll("[data-browser-session-message-toggle]")',
            'button.closest(".browser-session-table-message-shell")',
            'shell.classList.toggle("is-expanded", nextExpanded);',
            "source.scrollHeight > source.clientHeight + 1",
        ):
            with self.subTest(session_message_script_fragment=fragment):
                self.assertIn(fragment, session_message_script)

    def test_browser_text_search_keeps_session_scope_until_filter_is_removed(self) -> None:
        with TemporaryDirectory() as raw_root:
            root = Path(raw_root) / "local_store"
            history_path = root / "llm" / "gemini" / "history.parquet"
            write_parquet_rows_atomic(
                history_path,
                [
                    {
                        "schema_version": 1,
                        "platform": "gemini",
                        "conversation_id": "selected",
                        "conversation_url": "https://gemini.google.com/app/selected",
                        "conversation_title": "Selected session",
                        "message_key": "selected:0",
                        "turn_index": 0,
                        "message_index": 0,
                        "role": "user",
                        "author_label": "You",
                        "content_text": "Current session message",
                        "content_html": "",
                        "content_sha256": "selected-hash",
                        "source_links": [],
                        "model_label": "",
                        "first_seen_at": "2026-08-12T05:00:00Z",
                        "last_seen_at": "2026-08-12T05:00:00Z",
                    },
                    {
                        "schema_version": 1,
                        "platform": "gemini",
                        "conversation_id": "atour",
                        "conversation_url": "https://gemini.google.com/app/atour",
                        "conversation_title": "亚朵星球：体验驱动的睡眠专家",
                        "message_key": "atour:0",
                        "turn_index": 0,
                        "message_index": 0,
                        "role": "assistant",
                        "author_label": "Gemini",
                        "content_text": "A matching message in another session",
                        "content_html": "",
                        "content_sha256": "atour-hash",
                        "source_links": [],
                        "model_label": "",
                        "first_seen_at": "2026-08-11T05:00:00Z",
                        "last_seen_at": "2026-08-11T05:00:00Z",
                    },
                ],
                GEMINI_HISTORY_SCHEMA,
            )
            app = create_app(root)
            session_id = next(item.stable_id for item in query_chat_history(root, source="gemini", session_view=True).sessions if item.conversation_id == "selected")
            with app.test_client() as client:
                response = client.get(
                    f"/browser?view=text&source=gemini&sort=newest&session_view=1&session={session_id}&q=亚朵"
                )

                scoped_body = response.get_data(as_text=True)
                self.assertIn('data-browser-session-tag', scoped_body)
                self.assertIn('browser-session-detail-actions--session', scoped_body)
                self.assertNotIn('data-chat-message-id=', scoped_body)
                response = client.get("/browser?view=text&source=gemini&session_view=1&q=亚朵")

        body = response.get_data(as_text=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn("亚朵星球：体验驱动的睡眠专家", body)
        self.assertIn("browser-session-index-table", body)
        self.assertNotIn("browser-session-detail-actions--session", body)
        self.assertNotIn('name="session" value=', body)
        self.assertNotIn('data-chat-message-id=', body)
        self.assertIn('data-browser-search-global-scope="true"', body)
        self.assertIn('data-browser-search-submit-copy="Press Enter to search all cached text."', body)
        # The included sidebar's local variables must not empty the separate table menu.
        from app.web.local_resource_navigation import local_resource_source_context

        expected_sources = [
            source.key for source in local_resource_source_context()["local_resource_text_sources"]
        ]
        header_filter = body.split("data-browser-header-filter data-browser-source-filter", 1)[1]
        header_filter = header_filter.split("</form>", 1)[0]
        sidebar = re.search(r'<aside\b[^>]*id="browser_sidebar"[^>]*>(.*?)</aside>', body, re.S)
        self.assertIsNotNone(sidebar)
        header_sources = re.findall(r'data-browser-source-filter-option="([^"]+)"', header_filter)
        sidebar_sources = re.findall(r'data-browser-source-filter-option="([^"]+)"', sidebar[1])
        self.assertTrue(expected_sources)
        self.assertIn("claude", expected_sources)
        self.assertEqual(header_sources, expected_sources)
        self.assertEqual(header_sources, sidebar_sources)
        self.assertIn('id="browser_header_source_filter_option_claude"', header_filter)

    def test_browser_page_and_secure_media_route_use_isolated_cache(self) -> None:
        with TemporaryDirectory() as raw_root:
            root = Path(raw_root) / "local_store"
            image_path = root / "x" / "demo" / "image.jpg"
            video_path = root / "media" / "grok" / "clip.mp4"
            image_path.parent.mkdir(parents=True)
            video_path.parent.mkdir(parents=True)
            image_path.write_bytes(b"image")
            (image_path.parent / "image.info.json").write_text(
                '{"webpage_url":"https://x.com/demo/status/123"}',
                encoding="utf-8",
            )
            for index in range(24):
                (image_path.parent / f"extra-{index:02d}.jpg").write_bytes(b"extra-image")
            video_path.write_bytes(b"0123456789")
            outside_path = Path(raw_root) / "outside.mp4"
            outside_path.write_bytes(b"outside")
            link_path = root / "media" / "grok" / "outside.mp4"
            try:
                link_path.symlink_to(outside_path)
            except OSError as exc:
                self.skipTest(f"symlinks are unavailable: {exc}")

            app = create_app(root)
            with app.test_client() as client:
                browser_response = client.get("/browser?view=media", buffered=True)
                video_response = client.get(
                    "/browser/media/grok/clip.mp4",
                    headers={"Range": "bytes=0-3"}, buffered=True,
                )
                invalid_extension = client.get("/browser/media/grok/.grok_catalog.json", buffered=True)
                traversal = client.get("/browser/media/grok/%2e%2e/%2e%2e/outside.mp4", buffered=True)
                external_link = client.get("/browser/media/grok/outside.mp4", buffered=True)

            body = browser_response.get_data(as_text=True)
            self.assertEqual(browser_response.status_code, 200)
            self.assertIn("Cached media browser", body)
            self.assertNotIn("No cached media found.", body)
            self.assertNotIn(str(root), body)
            self.assertIn("/browser/media/grok/clip.mp4", body)
            self.assertNotIn("/browser/media/media/", body)
            self.assertIn(_asset_version_key("style.css"), body)
            self.assertIn("/static/images/photo.stack.svg", body)
            self.assertIn('pagination-motion.js?v=pagination-motion-v1.1.0-codex.1', body)
            self.assertIn(f'local-media-browser.js?v={_asset_version_key("local-media-browser.js")}', body)
            self.assertIn('data-media-source-link', body)
            self.assertIn('data-media-copy-source-url', body)
            self.assertIn('data-media-reveal', body)
            self.assertIn('class="icon browser-media-source-link-icon"', body)
            self.assertIn('class="icon browser-media-reveal-icon"', body)
            self.assertIn('class="browser-view-dock"', body)
            self.assertIn('data-browser-view="list"', body)
            self.assertIn('data-browser-view="grid"', body)
            self.assertIn('class="icon browser-view-icon browser-view-icon-list"', body)
            self.assertIn('class="icon browser-view-icon browser-view-icon-grid"', body)
            self.assertIn('class="browser-gallery" data-layout-role="content-grid" data-view="grid"', body)
            self.assertIn('Open original post', body)
            self.assertIn('https://x.com/demo/status/123', body)
            self.assertIn('class="local-store-pagination-indicator" aria-hidden="true"></span>', body)
            self.assertEqual(video_response.status_code, 206)
            self.assertEqual(video_response.headers["Content-Range"], "bytes 0-3/10")
            self.assertEqual(video_response.data, b"0123")
            self.assertEqual(invalid_extension.status_code, 404)
            self.assertEqual(traversal.status_code, 404)
            self.assertEqual(external_link.status_code, 404)

    def test_browser_content_mode_switches_to_cached_text_and_points_to_media(self) -> None:
        with TemporaryDirectory() as raw_root:
            root = Path(raw_root) / "local_store"
            history_path = root / "llm" / "gemini" / "history.parquet"
            conversation_url = "https://gemini.google.com/app/demo"
            write_parquet_rows_atomic(
                history_path,
                [
                    {
                        "schema_version": 1,
                        "platform": "gemini",
                        "conversation_id": "demo",
                        "conversation_url": conversation_url,
                        "conversation_title": "Demo conversation",
                        "message_key": "demo:0:user",
                        "turn_index": 0,
                        "message_index": 0,
                        "role": "user",
                        "author_label": "You",
                        "content_text": "A cached text message",
                        "content_html": "<p><strong>Rich</strong> cached text message</p>",
                        "content_sha256": "hash",
                        "source_links": [],
                        "model_label": "",
                        "first_seen_at": "2026-08-12T04:59:00Z",
                        "last_seen_at": "2026-08-12T05:00:00Z",
                    },
                    {
                        "schema_version": 1,
                        "platform": "gemini",
                        "conversation_id": "demo",
                        "conversation_url": conversation_url,
                        "conversation_title": "Demo conversation",
                        "message_key": "demo:0:assistant",
                        "turn_index": 0,
                        "message_index": 1,
                        "role": "assistant",
                        "author_label": "Gemini",
                        "content_text": '{"size":"1024x1792","n":1}',
                        "content_html": "",
                        "content_sha256": "hash-image",
                        "source_links": [],
                        "model_label": "",
                        "first_seen_at": "2026-08-12T05:00:00Z",
                        "last_seen_at": "2026-08-12T05:00:01Z",
                    },
                ],
                GEMINI_HISTORY_SCHEMA,
            )
            media_path = root / "media" / "chatgpt" / "Demo" / "image.png"
            media_path.parent.mkdir(parents=True)
            media_path.write_bytes(b"image")
            (media_path.parent / ".chatgpt_catalog.json").write_text(
                json.dumps(
                    {
                        "entries": {
                            "file-demo": {
                                "file_id": "file-demo",
                                "relative_path": "image.png",
                                "conversation_url": conversation_url,
                                "conversation_title": "Demo conversation",
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )

            app = create_app(root)
            with app.test_client() as client:
                text_response = client.get("/browser?source=gemini&view=text&session_view=1&sort=newest")
                session_id = query_chat_history(root, source="gemini", session_view=True).sessions[0].stable_id
                detail_response = client.get(
                    f"/browser?source=gemini&view=text&session_view=1&sort=newest&session={session_id}"
                )
                filtered_detail_response = client.get(
                    f"/browser?source=gemini&view=text&session_view=1&sort=newest&session={session_id}&q=Rich"
                )
                empty_detail_response = client.get(
                    f"/browser?source=gemini&view=text&session_view=1&sort=newest&session={session_id}&q=missing"
                )
                export_response = client.get(
                    f"/browser/session/{session_id}/export?source=gemini&sort=newest"
                )
                page_export_response = client.get(
                    f"/browser/session/{session_id}/export?source=gemini&sort=newest&page=1&scope=page"
                )
                media_response = client.get("/browser?view=media&media_id=media-placeholder")

        text_body = text_response.get_data(as_text=True)
        detail_body = detail_response.get_data(as_text=True)
        filtered_detail_body = filtered_detail_response.get_data(as_text=True)
        empty_detail_body = empty_detail_response.get_data(as_text=True)
        media_body = media_response.get_data(as_text=True)
        self.assertEqual(text_response.status_code, 200)
        self.assertIn('name="view" type="radio" value="text" checked', text_body)
        self.assertIn("Cached text browser", text_body)
        self.assertIn('browser-session-table', text_body)
        self.assertIn('browser-text-summary-card', text_body)
        self.assertNotIn("Sessions shown", text_body)
        self.assertNotIn("Messages shown", detail_body)
        self.assertNotIn("browser-session-detail-actions--session", text_body)
        self.assertIn("browser-session-detail-actions--session", detail_body)
        browser_template = BROWSER_TEMPLATE_PATH.read_text(encoding="utf-8")
        self.assertIn('class="workspace-header browser-workspace-header workspace-mobile-summary-shell" data-mobile-summary-fixed', browser_template)
        self.assertIn('class="report-card workspace-content-card browser-content-card', browser_template)
        self.assertIn('class="browser-content-toolbar"', browser_template)
        self.assertIn('class="browser-session-table-number"', browser_template)
        self.assertIn('class="browser-chat-role-mark"', browser_template)
        self.assertIn('class="browser-chat-message-links"', browser_template)
        self.assertIn('aria-label="Open source link {{ loop.index }}">Source {{ loop.index }}</a>', browser_template)
        self.assertIn('aria-label="Cached Gemini sessions"', text_body)
        self.assertIn("Session", text_body)
        self.assertIn("Session name", text_body)
        self.assertIn(">No.</th>", text_body)
        self.assertIn("Messages", text_body)
        self.assertIn("browser-session-source-mark", text_body)
        self.assertIn("Google_Gemini_logo_2025_symbol.svg", text_body)
        self.assertIn("browser-session-table-updated-link", text_body)
        self.assertIn('href="https://gemini.google.com/app/demo"', text_body)
        self.assertIn("/browser?view=text&amp;source=gemini", text_body)
        self.assertIn("browser-session-index-table", text_body)
        self.assertIn("session_page=1", text_body)
        self.assertIn("Back to all sessions", browser_template)
        self.assertIn("browser-session-neighbor-nav", browser_template)
        self.assertIn("browser-local-resources-header-actions", browser_template)
        self.assertIn("data-browser-session-message-toggle", browser_template)
        self.assertIn("browser-session-table-message-shell", browser_template)
        self.assertIn(
            'render_browser_message_time(message.last_seen_at)',
            browser_template,
        )
        self.assertIn("browser-session-message-time", browser_template)
        self.assertIn("browser-session-message-time-date", browser_template)
        self.assertIn("browser-session-message-time-clock", browser_template)
        self.assertIn("No matching messages found.", browser_template)
        self.assertEqual(detail_response.status_code, 200)
        self.assertIn("<strong>Rich</strong> cached text message", detail_body)
        self.assertEqual(filtered_detail_response.status_code, 200)
        self.assertIn("Demo conversation", filtered_detail_body)
        self.assertIn('class="local-store-pagination-host browser-chat-list"', filtered_detail_body)
        self.assertIn('class="browser-chat-message browser-chat-message--', filtered_detail_body)
        self.assertNotIn("browser-session-detail-table", filtered_detail_body)
        self.assertIn("browser-session-detail-actions--session", filtered_detail_body)
        self.assertIn("<strong>Rich</strong> cached text message", filtered_detail_body)
        self.assertEqual(filtered_detail_body.count('data-chat-message-id='), 1)
        self.assertEqual(empty_detail_response.status_code, 200)
        self.assertIn("No matching messages found.", empty_detail_body)
        self.assertNotIn("<strong>Rich</strong> cached text message", empty_detail_body)
        self.assertNotIn("data-browser-session-message-toggle", detail_body)
        self.assertIn('class="browser-chat-message-meta"', detail_body)
        self.assertIn("browser-session-actions", detail_body)
        self.assertNotIn('<p class="workspace-kicker">Session</p>', detail_body)
        self.assertNotIn('class="browser-session-detail-summary"', detail_body)
        self.assertIn("browser-session-actions-trigger", detail_body)
        self.assertIn('class="icon browser-session-safari-icon"', detail_body)
        self.assertNotIn("browser.safari.png", detail_body)
        self.assertIn("Open original in Safari", detail_body)
        self.assertIn("Export Markdown", detail_body)
        self.assertIn('data-browser-session-export-scope="all"', detail_body)
        self.assertIn("scope=all", detail_body)
        self.assertNotIn("browser-session-page-export-button", detail_body)
        self.assertIn("Refresh current page", detail_body)
        self.assertNotIn("Export current page results", detail_body)
        self.assertIn("browser-session-drawer-refresh-icon", detail_body)
        self.assertIn("data-browser-session-refresh-url", detail_body)
        self.assertEqual(detail_body.count("data-browser-session-actions-drawer"), 1)
        self.assertIn(f'browser-session-actions.js?v={_asset_version_key("browser-session-actions.js")}', detail_body)
        self.assertEqual(export_response.status_code, 200)
        self.assertEqual(export_response.mimetype, "text/markdown")
        self.assertIn('attachment; filename="Demo_conversation.md"', export_response.headers["Content-Disposition"])
        self.assertIn("# Demo conversation", export_response.get_data(as_text=True))
        self.assertEqual(page_export_response.status_code, 200)
        self.assertEqual(page_export_response.mimetype, "text/markdown")
        self.assertIn('attachment; filename="Demo_conversation_page_1.md"', page_export_response.headers["Content-Disposition"])
        self.assertIn("- Messages: 2", page_export_response.get_data(as_text=True))
        self.assertIn('class="browser-media-preview"', detail_body)
        self.assertIn('target="_blank"', detail_body)
        self.assertIn('/browser/media/chatgpt/Demo/image.png', detail_body)
        self.assertNotIn("Related media:", detail_body)
        self.assertNotIn('{"size":"1024x1792","n":1}', detail_body)
        self.assertNotIn("Open conversation", text_body)
        self.assertNotIn("Cached text conversations", text_body)
        self.assertNotIn("view=media&amp;media_id=media-", text_body)
        self.assertNotIn('class="browser-gallery"', text_body)
        self.assertEqual(media_response.status_code, 200)
        self.assertIn('name="view" type="radio" value="media" checked', media_body)
        self.assertNotIn('class="browser-pagination', text_body)
        self.assertNotIn('class="browser-pagination', media_body)

    def test_browser_chatgpt_detail_message_timestamp_has_two_rows(self) -> None:
        with TemporaryDirectory() as raw_root:
            root = Path(raw_root) / "local_store"
            history_path = root / "llm" / "chatgpt" / "history.parquet"
            write_parquet_rows_atomic(
                history_path,
                [
                    {
                        "schema_version": 1,
                        "platform": "chatgpt",
                        "conversation_id": "chatgpt-demo",
                        "conversation_url": "https://chatgpt.com/c/chatgpt-demo",
                        "conversation_title": "ChatGPT demo",
                        "message_key": "chatgpt-demo:0:user",
                        "turn_index": 0,
                        "message_index": 0,
                        "role": "user",
                        "author_label": "You",
                        "content_text": "A ChatGPT cached message",
                        "content_html": "",
                        "content_sha256": "chatgpt-demo-hash",
                        "source_links": [],
                        "model_label": "",
                        "first_seen_at": "2026-08-12T04:59:00Z",
                        "last_seen_at": "2026-08-12T05:00:00Z",
                    }
                ],
                CHATGPT_HISTORY_SCHEMA,
            )
            app = create_app(root)
            date_display = DateDisplayStore(root.parent / "date-display.json")
            app.extensions["date_display"] = date_display
            session_id = query_chat_history(
                root,
                source="chatgpt",
                session_view=True,
            ).sessions[0].stable_id
            with app.test_client() as client:
                response = client.get(
                    f"/browser?source=chatgpt&view=text&session_view=1&sort=newest&session={session_id}"
                )
                date_display.save(full="yyyy_mm_dd_cjk", compact="yyyy_mm_dd")
                custom_date_response = client.get(
                    f"/browser?source=chatgpt&view=text&session_view=1&sort=newest&session={session_id}"
                )
                custom_date_export = client.get(
                    f"/browser/session/{session_id}/export?source=chatgpt&sort=newest"
                )

        body = response.get_data(as_text=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn('class="browser-session-message-time"', body)
        self.assertIn(">12/08/2026</span>", body)
        self.assertIn(">13:00:00 (HKT)</span>", body)
        self.assertEqual(custom_date_response.status_code, 200)
        self.assertIn(">2026/08/12</span>", custom_date_response.get_data(as_text=True))
        self.assertEqual(custom_date_export.status_code, 200)
        self.assertIn(
            "### 1. You · 2026年08月12日 13:00:00 (HKT)", custom_date_export.get_data(as_text=True)
        )

    def test_browser_pagination_ellipses_render_accessible_range_menus(self) -> None:
        with TemporaryDirectory() as raw_root:
            root = Path(raw_root) / "local_store"
            app = create_app(root)
            media_page = LocalMediaPage(
                items=(),
                total_count=24 * 457,
                image_count=24 * 457,
                video_count=0,
                current_page=53,
                total_pages=457,
            )
            with (
                patch.object(LocalMediaCatalog, "snapshot", return_value=(object(),)),
                patch.object(LocalMediaCatalog, "query", return_value=media_page),
                app.test_client() as client,
            ):
                response = client.get("/browser?view=media&source=x&page=53")

        body = response.get_data(as_text=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn('data-pagination-ellipsis="leading"', body)
        self.assertIn('data-pagination-ellipsis="trailing"', body)
        self.assertIn('aria-label="Show earlier pages"', body)
        self.assertIn('aria-label="Show later pages"', body)
        self.assertIn('role="menuitem"', body)
        self.assertIn('data-pagination-range-start="1"', body)
        self.assertIn('>1-5</a>', body)
        self.assertIn('>46-50</a>', body)
        self.assertIn('>56-60</a>', body)
        self.assertIn('>446-450</a>', body)
        self.assertIn('>451-457</a>', body)

    def test_browser_card_uses_filename_metadata_and_binary_size_units(self) -> None:
        with TemporaryDirectory() as raw_root:
            root = Path(raw_root) / "local_store"
            media_path = root / "media" / "chatgpt" / "demo-project" / "img_file.png"
            media_path.parent.mkdir(parents=True)
            media_path.write_bytes(b"x" * 1_805_089)
            (media_path.parent / ".chatgpt_catalog.json").write_text(
                """{
                    "entries": {
                        "file-123": {
                            "file_id": "file-123",
                            "relative_path": "img_file.png",
                            "conversation_url": "https://chatgpt.com/c/demo-session",
                            "conversation_title": "A regular session",
                            "prompt_markdown": "**Frame the athlete** in profile.\\n\\n- Soft light\\n- Blue backdrop",
                            "first_seen_at": "2026-08-09T07:09:50Z"
                        }
                    }
                }""",
                encoding="utf-8",
            )
            app = create_app(root)
            with app.test_client() as client:
                response = client.get("/browser?view=media&source=chatgpt")

        body = response.get_data(as_text=True)
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("browser-media-card-topline", body)
        self.assertNotIn("browser-source-chip", body)
        self.assertNotIn("browser-media-type", body)
        self.assertIn('class="browser-media-card-title" title="img_file.png">img_file.png</span>', body)
        self.assertNotIn("browser-media-card-description", body)
        self.assertNotIn("Session name:</dt>", body)
        self.assertIn("foundation-metric-card", body)
        self.assertIn("Created on:</dt><dd>9 Aug 2026 15:09:50 (HKT)</dd>", body)
        self.assertIn("Size:</dt><dd>1.72 MiB</dd>", body)
        self.assertIn('class="browser-media-prompt"', body)
        self.assertIn('data-media-prompt-toggle', body)
        self.assertIn('class="icon browser-media-prompt-expand-icon"', body)
        self.assertIn('aria-expanded="false"', body)
        self.assertIn("<strong>Frame the athlete</strong>", body)
        self.assertIn("<li>Soft light</li>", body)
        self.assertNotIn('id="browser_prompt_dialog"', body)
        self.assertIn('browser-media-copy-source-url', body)
        self.assertIn('data-media-copy-feedback', body)
        self.assertIn('data-media-reveal', body)

    def test_browser_paginates_chatgpt_by_session_and_labels_the_latest_image(self) -> None:
        with TemporaryDirectory() as raw_root:
            root = Path(raw_root) / "local_store"
            project_dir = root / "media" / "chatgpt" / "demo-project"
            project_dir.mkdir(parents=True)
            for filename in ("new-old.png", "new-latest.png", "older-session.png"):
                (project_dir / filename).write_bytes(filename.encode("utf-8"))
            (project_dir / ".chatgpt_catalog.json").write_text(
                """{
                    "entries": {
                        "file-new-old": {
                            "file_id": "file-new-old",
                            "relative_path": "new-old.png",
                            "conversation_url": "https://chatgpt.com/c/new-session",
                            "conversation_title": "Newest session",
                            "created_at": "2026-08-08T08:00:00Z"
                        },
                        "file-new-latest": {
                            "file_id": "file-new-latest",
                            "relative_path": "new-latest.png",
                            "conversation_url": "https://chatgpt.com/c/new-session",
                            "conversation_title": "Newest session",
                            "created_at": "2026-08-10T09:00:00Z"
                        },
                        "file-older": {
                            "file_id": "file-older",
                            "relative_path": "older-session.png",
                            "conversation_url": "https://chatgpt.com/c/older-session",
                            "conversation_title": "Older session",
                            "created_at": "2026-08-09T10:00:00Z"
                        }
                    }
                }""",
                encoding="utf-8",
            )
            app = create_app(root)
            with app.test_client() as client:
                first_response = client.get("/browser?view=media&source=chatgpt&sort=oldest&page=1")
                second_response = client.get("/browser?view=media&source=chatgpt&sort=oldest&page=2")
                chronological_response = client.get(
                    "/browser?view=media&source=chatgpt&sort=newest&session_view=0&page=1"
                )

        first_body = first_response.get_data(as_text=True)
        second_body = second_response.get_data(as_text=True)
        chronological_body = chronological_response.get_data(as_text=True)
        self.assertEqual(first_response.status_code, 200)
        self.assertNotIn("Local media", first_body)
        self.assertNotIn("Browse cached media, remove unwanted resources", first_body)
        self.assertIn("Total resources", first_body)
        self.assertIn("Sessions", first_body)
        self.assertNotIn("Session resources", first_body)
        self.assertIn("Current session", first_body)
        self.assertIn("Newest session", first_body)
        self.assertIn('data-numeric-display-value="1">1</span> / <span data-numeric-display-value="2">2</span>', first_body)
        self.assertNotIn("resources in this session", first_body)
        self.assertNotIn("Latest image", first_body)
        self.assertIn("browser-session-controls-row", first_body)
        self.assertIn('class="circular-icon-button browser-session-control-button browser-session-view-button"', first_body)
        self.assertIn('aria-label="Session View"', first_body)
        self.assertIn('aria-pressed="true"', first_body)
        self.assertIn('class="icon browser-session-view-icon"', first_body)
        self.assertIn('id="browser_session_view_tooltip"', first_body)
        self.assertIn('class="browser-session-control-tooltip"', first_body)
        self.assertIn('role="tooltip"', first_body)
        self.assertIn('class="browser-session-control-tooltip-title">Session View</span>', first_body)
        self.assertIn("Browse every cached resource in the current ChatGPT session.", first_body)
        self.assertNotIn('class="status-chip browser-filter-chip">Session view</span>', first_body)
        self.assertIn("Refresh this session", first_body)
        self.assertIn('data-chatgpt-session-refresh', first_body)
        self.assertIn('data-chatgpt-session-label="Newest session"', first_body)
        self.assertIn('class="circular-icon-button browser-session-control-button browser-session-refresh-button"', first_body)
        self.assertIn('aria-label="Refresh this session"', first_body)
        self.assertIn('class="icon browser-session-refresh-icon"', first_body)
        self.assertIn('id="browser_session_refresh_tooltip"', first_body)
        self.assertIn('data-session-refresh-tooltip-title', first_body)
        self.assertIn('data-session-refresh-tooltip-copy', first_body)
        self.assertIn("Check this ChatGPT session for newly generated images.", first_body)
        self.assertNotIn('class="secondary-button"\n                                data-chatgpt-session-refresh', first_body)
        self.assertIn('data-chatgpt-session-refresh-banner', first_body)
        self.assertIn('data-session-refresh-dismiss', first_body)
        self.assertIn('role="status"', first_body)
        self.assertIn('aria-live="polite"', first_body)
        self.assertIn('data-chatgpt-session-url="https://chatgpt.com/c/new-session"', first_body)
        self.assertIn('aria-label="ChatGPT sessions"', first_body)
        self.assertIn('aria-label="Session 2"', first_body)
        self.assertIn("Image order in session", first_body)
        self.assertIn("new-old.png", first_body)
        self.assertIn("new-latest.png", first_body)
        self.assertNotIn("older-session.png", first_body)
        self.assertIn("Older session", second_body)
        self.assertIn('data-numeric-display-value="2">2</span> / <span data-numeric-display-value="2">2</span>', second_body)
        self.assertIn("older-session.png", second_body)
        self.assertNotIn("new-latest.png", second_body)
        self.assertIn('data-chatgpt-session-view', chronological_body)
        self.assertIn('aria-pressed="false"', chronological_body)
        self.assertIn("Sort order", chronological_body)
        self.assertNotIn("Image order in session", chronological_body)
        self.assertIn("new-latest.png", chronological_body)
        self.assertIn("older-session.png", chronological_body)
        self.assertIn("new-old.png", chronological_body)
        self.assertIn('name="session_view" value="0"', chronological_body)
        pagination_template = PAGINATION_TEMPLATE_PATH.read_text(encoding="utf-8")
        self.assertIn("session_view=('1' if filters.session_view else '0')", pagination_template)

        chronological_positions = [
            chronological_body.index(filename)
            for filename in ("new-latest.png", "older-session.png", "new-old.png")
        ]
        self.assertEqual(chronological_positions, sorted(chronological_positions))

    @staticmethod
    def _write_chatgpt_sessions(
        root: Path,
        sessions: dict[str, tuple[str, tuple[str, ...]]],
        sizes: dict[str, tuple[int, int]] | None = None,
    ) -> None:
        """Seed ChatGPT images as {conversation id: (title, filenames oldest to newest)}."""
        project_dir = root / "media" / "chatgpt" / "demo-project"
        project_dir.mkdir(parents=True)
        entries: dict[str, dict[str, str]] = {}
        for session_number, (conversation_id, (title, filenames)) in enumerate(sessions.items()):
            for image_number, filename in enumerate(filenames):
                (project_dir / filename).write_bytes(filename.encode("utf-8"))
                entries[f"file-{filename}"] = {
                    "file_id": f"file-{filename}",
                    "relative_path": filename,
                    "conversation_url": f"https://chatgpt.com/c/{conversation_id}",
                    "conversation_title": title,
                    "created_at": f"2026-08-{session_number + 1:02d}T{image_number + 1:02d}:00:00Z",
                }
                if sizes and filename in sizes:
                    width, height = sizes[filename]
                    entries[f"file-{filename}"].update({"width": width, "height": height})
        (project_dir / ".chatgpt_catalog.json").write_text(
            json.dumps({"entries": entries}),
            encoding="utf-8",
        )

    def test_browser_lists_chatgpt_sessions_with_only_their_latest_image_as_the_cover(self) -> None:
        with TemporaryDirectory() as raw_root:
            root = Path(raw_root) / "local_store"
            self._write_chatgpt_sessions(
                root,
                {
                    "older-session": ("Older session", ("older-only.png",)),
                    "new-session": ("Newest session", ("new-old.png", "new-middle.png", "new-latest.png")),
                },
                sizes={"new-latest.png": (1536, 1024)},
            )
            app = create_app(root)
            with app.test_client() as client:
                index_response = client.get(
                    "/browser?view=media&source=chatgpt&kind=all&q=&sort=newest&session_view=1&session_index=1"
                )
                oldest_response = client.get(
                    "/browser?view=media&source=chatgpt&sort=oldest&session_view=1&session_index=1"
                )
                detail_response = client.get("/browser?view=media&source=chatgpt&session_view=1")
                flat_response = client.get("/browser?view=media&source=chatgpt&session_view=0")
                other_source_response = client.get("/browser?view=media&source=x&session_index=1")
                text_response = client.get("/browser?view=text&source=chatgpt&session_view=1&session_index=1")

        index_body = index_response.get_data(as_text=True)
        self.assertEqual(index_response.status_code, 200)
        self.assertIn(
            'class="browser-gallery browser-session-gallery" data-layout-role="content-grid"\n                        data-view="grid"',
            index_body,
        )
        self.assertIn('data-gallery-list-label="ChatGPT sessions list"', index_body)
        # Covers use their own classes so the media gallery's list rules cannot resize them.
        self.assertIn('class="browser-session-cover" data-preview-shell', index_body)
        self.assertIn('class="browser-session-cover-media"', index_body)
        self.assertNotIn("browser-preview-media", index_body)
        # A catalog size reserves the uncropped cover's ratio before the image loads.
        cover_tags = dict(
            (match.group(1), match.group(0))
            for match in re.finditer(
                r'<img\s+class="browser-session-cover-media"[^>]*?data-media-src="[^"]*/([^"/]+)"[^>]*>',
                index_body,
            )
        )
        self.assertIn('width="1536" height="1024"', cover_tags["new-latest.png"])
        self.assertNotIn("width=", cover_tags["older-only.png"])
        self.assertNotIn("height=", cover_tags["older-only.png"])
        self.assertEqual(index_body.count("data-chatgpt-session-card"), 2)
        # Each session shows only its newest work, addressed by the same media URL as the gallery.
        self.assertIn('data-media-src="/browser/media/chatgpt/demo-project/new-latest.png"', index_body)
        self.assertIn('data-media-src="/browser/media/chatgpt/demo-project/older-only.png"', index_body)
        self.assertNotIn("new-old.png", index_body)
        self.assertNotIn("new-middle.png", index_body)
        self.assertLess(index_body.index('title="Newest session"'), index_body.index('title="Older session"'))
        self.assertIn('class="browser-session-card-count">3 images</span>', index_body)
        self.assertIn('class="browser-session-card-count">1 image</span>', index_body)
        self.assertIn('title="Latest image: 2 Aug 2026 11:00:00 (HKT)"', index_body)
        # A cover opens its session in the one-session-per-page view and remembers the index page.
        self.assertIn(
            'href="/browser?view=media&amp;source=chatgpt&amp;kind=all&amp;q=&amp;sort=newest'
            '&amp;session_view=1&amp;session=chatgpt:session:demo-project:new-session'
            '&amp;session_page=1&amp;page=1"',
            index_body,
        )
        self.assertIn("&amp;session=chatgpt:session:demo-project:older-session&amp;session_page=1&amp;page=2", index_body)
        self.assertIn('aria-label="ChatGPT session metrics"', index_body)
        self.assertIn('data-numeric-display-value="2">2</strong>', index_body)
        self.assertNotIn("Current session", index_body)
        self.assertNotIn("browser-session-refresh-button", index_body)
        self.assertNotIn("data-chatgpt-session-url", index_body)
        # The index has no redundant return link, and the sidebar keeps it across filter changes.
        self.assertNotIn("data-chatgpt-session-index", index_body)
        self.assertRegex(index_body, r'data-chatgpt-session-view\b[^>]*aria-pressed="false"')
        self.assertIn('name="session_index" value="1"', index_body)
        self.assertIn("<span>Session order</span>", index_body)
        self.assertIn('aria-label="Order ChatGPT sessions"', index_body)
        self.assertIn(">Session name</option>", index_body)
        self.assertNotIn("Image order in session", index_body)
        self.assertIn('data-browser-view="list"', index_body)
        self.assertIn('data-browser-view="grid"', index_body)
        # An index opened directly has no return origin to mark.
        self.assertNotIn("is-return-origin", index_body)
        self.assertNotIn("data-session-return-origin", index_body)

        oldest_body = oldest_response.get_data(as_text=True)
        self.assertLess(oldest_body.index('title="Older session"'), oldest_body.index('title="Newest session"'))

        # Each other ChatGPT Media state offers a native link into the index. A session
        # detail names the session it leaves so the index can mark it; the flat gallery has none.
        for body, label, origin in (
            (
                detail_response.get_data(as_text=True),
                "Back to all sessions",
                "&amp;session=chatgpt:session:demo-project:new-session",
            ),
            (flat_response.get_data(as_text=True), "All sessions", ""),
        ):
            self.assertNotIn("browser-session-gallery", body)
            self.assertNotIn('name="session_index"', body)
            match = re.search(
                r"<a\b[^>]*\bdata-chatgpt-session-index\b[^>]*>[^<]*</a>",
                body,
            )
            self.assertIsNotNone(match)
            link = match.group(0)
            self.assertIn('class="secondary-button browser-session-back-link"', link)
            self.assertIn(
                'href="/browser?view=media&amp;source=chatgpt&amp;kind=all&amp;q=&amp;sort=newest'
                f'&amp;session_view=1&amp;session_index=1{origin}"',
                link,
            )
            self.assertIn(f">{label}</a>", link)
            self.assertNotIn("aria-pressed", link)
            self.assertNotIn("data-chatgpt-session-index-url", body)
        self.assertIn('class="browser-media-card', detail_response.get_data(as_text=True))
        for body in (other_source_response.get_data(as_text=True), text_response.get_data(as_text=True)):
            self.assertNotIn("browser-session-gallery", body)
            self.assertNotIn("data-chatgpt-session-index", body)
            self.assertNotIn('name="session_index"', body)

    def test_browser_session_index_pagination_keeps_the_index_and_returns_to_its_page(self) -> None:
        with TemporaryDirectory() as raw_root:
            root = Path(raw_root) / "local_store"
            self._write_chatgpt_sessions(
                root,
                {
                    f"session-{index:02d}": (f"Session title {index:02d}", (f"image-{index:02d}.png",))
                    for index in range(1, 26)
                },
            )
            app = create_app(root)
            with app.test_client() as client:
                first_body = client.get(
                    "/browser?view=media&source=chatgpt&sort=newest&session_view=1&session_index=1"
                ).get_data(as_text=True)
                second_body = client.get(
                    "/browser?view=media&source=chatgpt&sort=newest&session_view=1&session_index=1&page=2"
                ).get_data(as_text=True)
                detail_body = client.get(
                    "/browser?view=media&source=chatgpt&sort=newest&session_view=1"
                    "&session=chatgpt:session:demo-project:session-01&session_page=2&page=25"
                ).get_data(as_text=True)
                # Returning names the session only; its own index page replaces the remembered one.
                returned_body = client.get(
                    "/browser?view=media&source=chatgpt&sort=newest&session_view=1&session_index=1"
                    "&session=chatgpt:session:demo-project:session-01"
                ).get_data(as_text=True)
                unknown_origin_body = client.get(
                    "/browser?view=media&source=chatgpt&sort=newest&session_view=1&session_index=1"
                    "&page=2&session=chatgpt:session:demo-project:missing"
                ).get_data(as_text=True)

        self.assertEqual(first_body.count("data-chatgpt-session-card"), 24)
        self.assertEqual(second_body.count("data-chatgpt-session-card"), 1)
        self.assertIn('aria-label="ChatGPT session pages"', first_body)
        self.assertIn(
            'href="/browser?view=media&amp;source=chatgpt&amp;kind=all&amp;q=&amp;sort=newest'
            '&amp;session_view=1&amp;session_index=1&amp;page=2"',
            first_body,
        )
        self.assertIn('data-numeric-display-value="25">25</strong>', first_body)
        # The oldest session is the 25th page of the one-session-per-page view.
        self.assertIn("&amp;session=chatgpt:session:demo-project:session-01&amp;session_page=2&amp;page=25", second_body)
        self.assertIn("Session title 01", detail_body)
        self.assertIn('data-numeric-display-value="25">25</span> / <span data-numeric-display-value="25">25</span>', detail_body)
        link = re.search(
            r"<a\b[^>]*\bdata-chatgpt-session-index\b[^>]*>Back to all sessions</a>",
            detail_body,
        )
        self.assertIsNotNone(link)
        self.assertIn(
            'href="/browser?view=media&amp;source=chatgpt&amp;kind=all&amp;q=&amp;sort=newest'
            '&amp;session_view=1&amp;session_index=1&amp;page=2'
            '&amp;session=chatgpt:session:demo-project:session-01"',
            link.group(0),
        )
        # The index opens on the origin's page and marks exactly that card.
        self.assertEqual(returned_body.count("data-chatgpt-session-card"), 1)
        self.assertIn(
            'class="browser-session-card workspace-article-card is-return-origin" data-chatgpt-session-card'
            ' data-session-key="chatgpt:session:demo-project:session-01" data-session-return-origin>',
            returned_body,
        )
        # A sidebar filter change starts from the first page again instead of re-targeting the origin.
        self.assertIn('name="session_index" value="1"', returned_body)
        self.assertNotIn('name="session" value=', returned_body)
        self.assertEqual(unknown_origin_body.count("data-chatgpt-session-card"), 1)
        self.assertNotIn("data-session-return-origin", unknown_origin_body)
        self.assertNotIn("data-session-return-origin", second_body)

    def test_media_scripts_switch_between_sessions_and_persist_the_index(self) -> None:
        media_script = LOCAL_MEDIA_BROWSER_SCRIPT_PATH.read_text(encoding="utf-8")
        sidebar_script = SIDEBAR_SCRIPT_PATH.read_text(encoding="utf-8")
        sidebar_filters = (SIDEBAR_SCRIPT_PATH.parent / "browser-sidebar-filters.js").read_text(
            encoding="utf-8"
        )
        pagination_template = PAGINATION_TEMPLATE_PATH.read_text(encoding="utf-8")

        for fragment in (
            # Leaving the index for the Session View, or for another content mode, drops it.
            'targetUrl.searchParams.delete("session_index");',
            "mediaGallery.dataset.galleryListLabel",
            "mediaGallery.dataset.galleryGridLabel",
        ):
            with self.subTest(fragment=fragment):
                self.assertIn(fragment, media_script)
        session_toggle = media_script.split('sessionViewButton?.addEventListener("click", () => {', 1)[1]
        session_toggle = session_toggle.split("\n    });", 1)[0]
        self.assertIn('targetUrl.searchParams.delete("session_index");', session_toggle)
        content_mode = sidebar_filters.split('if (mode !== "media") {', 1)[1].split("}", 1)[0]
        self.assertIn('targetUrl.searchParams.delete("session_index");', content_mode)
        self.assertIn('targetUrl.searchParams.delete("media_view");', content_mode)
        self.assertIn("filename='browser-sidebar-filters.js'", BROWSER_TEMPLATE_PATH.read_text(encoding="utf-8"))
        self.assertIn('"session_view", "session_index", "media_view"]', sidebar_script)
        self.assertEqual(pagination_template.count("session_index=('1' if filters.session_index else none)"), 2)

    def test_gemini_media_browser_keeps_source_and_excludes_chatgpt_sessions(self) -> None:
        with TemporaryDirectory() as raw_root:
            root = Path(raw_root) / "local_store"
            self._write_chatgpt_sessions(
                root,
                {
                    "new-session": ("Newest session", ("new-session.png",)),
                    "older-session": ("Older session", ("older-session.png",)),
                },
            )
            gemini_root = root / "media" / "gemini"
            gemini_root.mkdir(parents=True)
            gemini_content = b"verified-gemini-image"
            (gemini_root / "img_gemini.png").write_bytes(gemini_content)
            (gemini_root / "catalog.json").write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "assets": [
                            {
                                "asset_id": "gemini-image",
                                "relative_path": "img_gemini.png",
                                "media_kind": "image",
                                "conversation_url": "https://gemini.google.com/app/gemini-session",
                                "conversation_title": "Gemini example session",
                                "alt_text": "Gemini landscape",
                                "cached_at": "2026-09-29T00:00:00Z",
                                "content_bytes": len(gemini_content),
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            app = create_app(root)
            with app.test_client() as client:
                response = client.get("/browser?view=media&source=gemini&q=&sort=newest&session_view=1", buffered=True)
                video_response = client.get("/browser?view=media&source=gemini&kind=video", buffered=True)
                media_response = client.get("/browser/media/media/gemini/img_gemini.png", buffered=True)

        body = response.get_data(as_text=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn('name="view" type="radio" value="media" checked', body)
        self.assertIn("Cached media browser", body)
        self.assertIn('data-browser-source-filter-selected-label>Gemini</span>', body)
        self.assertIn('data-browser-source-filter-option="gemini"', body)
        self.assertIn('name="source" value="gemini"', body)
        self.assertIn("img_gemini.png", body)
        self.assertIn("https://gemini.google.com/app/gemini-session", body)
        self.assertEqual(body.count('data-media-id="'), 1)
        self.assertNotIn('aria-label="ChatGPT sessions"', body)
        self.assertNotIn("data-chatgpt-session-card", body)
        self.assertNotIn("new-session.png", body)
        self.assertNotIn("older-session.png", body)
        self.assertEqual(video_response.status_code, 200)
        video_body = video_response.get_data(as_text=True)
        self.assertIn('data-browser-source-filter-selected-label>Gemini</span>', video_body)
        self.assertNotIn('data-media-id="', video_body)
        self.assertEqual(media_response.status_code, 200)
        self.assertEqual(media_response.data, gemini_content)

    def test_theme_toggle_reuses_sibling_light_dark_behavior(self) -> None:
        script = THEME_MODE_SCRIPT_PATH.read_text(encoding="utf-8")

        for fragment in (
            'const storageKey = "cachelikes:theme-mode";',
            'document.documentElement.setAttribute("data-theme-override", preference);',
            'toggle.dataset.effectiveTheme = currentMode;',
            'toggle.setAttribute("aria-pressed", String(currentMode === "dark"));',
            'const nextMode = effectiveMode() === "dark" ? "light" : "dark";',
        ):
            self.assertIn(fragment, script)

    def test_format_media_size_uses_two_decimal_binary_units(self) -> None:
        self.assertEqual(format_media_size(1_024), "1.00 KiB")
        self.assertEqual(format_media_size(1_805_089), "1.72 MiB")
        self.assertEqual(format_media_size(1_024**3), "1.00 GiB")

    def test_browser_chat_bubbles_keep_message_metadata_and_unique_sources(self) -> None:
        conversation_url = "https://chatgpt.com/c/bubble-metadata"
        inline_url = "https://example.com/inline?a=1&b=2"
        metadata_url = "https://example.com/metadata-only"
        with TemporaryDirectory() as raw_root:
            root = Path(raw_root) / "local_store"
            rows = []
            for index, (content_text, content_html, source_links, timestamp) in enumerate(
                (
                    (f"Read [the source]({inline_url}).", "", [inline_url], ""),
                    (
                        "Rich text with sources",
                        '<p>Read <a href="https://example.com/inline?a=1&amp;b=2">the source</a>.</p>',
                        [inline_url, metadata_url],
                        "2026-09-26T05:00:00Z",
                    ),
                )
            ):
                rows.append(
                    {
                        "schema_version": 1,
                        "platform": "chatgpt",
                        "conversation_id": "bubble-metadata",
                        "conversation_url": conversation_url,
                        "conversation_title": "Session heading only",
                        "message_key": f"bubble-metadata:{index}",
                        "turn_index": index,
                        "message_index": index,
                        "role": "user" if index == 0 else "assistant",
                        "author_label": "You" if index == 0 else "ChatGPT",
                        "content_text": content_text,
                        "content_html": content_html,
                        "content_sha256": f"bubble-hash-{index}",
                        "source_links": source_links,
                        "model_label": "",
                        "first_seen_at": "",
                        "last_seen_at": timestamp,
                    }
                )
            write_parquet_rows_atomic(
                root / "llm" / "chatgpt" / "history.parquet",
                rows,
                CHATGPT_HISTORY_SCHEMA,
            )
            app = create_app(root)
            session_id = query_chat_history(root, source="chatgpt", session_view=True).sessions[0].stable_id
            with app.test_client() as client:
                detail = client.get(
                    f"/browser?source=chatgpt&view=text&session_view=1&session={session_id}"
                )
                combined = client.get("/browser?source=chatgpt&view=text&session_view=0")

        for response in (detail, combined):
            self.assertEqual(response.status_code, 200)
            bubbles = re.findall(
                r'<article\b[^>]*class="browser-chat-message [^"]*"[^>]*>(.*?)</article>',
                response.get_data(as_text=True),
                re.DOTALL,
            )
            self.assertEqual(len(bubbles), 2)
            for bubble in bubbles:
                self.assertNotIn("browser-chat-message-title", bubble)
                self.assertNotIn("Session heading only", bubble)
                self.assertNotIn("Unknown time", bubble)
                self.assertRegex(
                    bubble,
                    r'(?s)class="browser-chat-message-meta".*class="browser-chat-message-number '
                    r'investment-holdings-allocation-badge" aria-label="Message [12]"',
                )
                self.assertNotRegex(bubble, r">#[12]</span>")
                self.assertEqual(bubble.count('href="https://example.com/inline?a=1&amp;b=2"'), 1)
            self.assertEqual(sum('<time ' in bubble for bubble in bubbles), 1)
            self.assertEqual(sum('href="https://example.com/metadata-only"' in bubble for bubble in bubbles), 1)
        detail_bubbles = re.findall(r'<article\b[^>]*>(.*?)</article>', detail.get_data(as_text=True), re.DOTALL)
        self.assertEqual(sum('class="browser-chat-message-links"' in bubble for bubble in detail_bubbles), 1)
        self.assertNotIn("Open session</a>", detail.get_data(as_text=True))
        self.assertEqual(combined.get_data(as_text=True).count("Open session</a>"), 2)

    def test_cached_message_sources_deduplicate_only_displayed_links(self) -> None:
        inline_url = "https://example.com/source?a=1&b=2"
        other_url = "https://example.com/other"
        cases = (
            (f"[Inline]({inline_url})", "", (other_url,)),
            (inline_url, "", (inline_url, other_url)),
            (f"`[Code]({inline_url})`", "", (inline_url, other_url)),
            (
                f"[Markdown fallback]({inline_url})",
                '<p>Rich text without a link</p>',
                (inline_url, other_url),
            ),
            (
                "Fallback",
                '<a href="https://example.com/source?a=1&amp;b=2">Inline</a>',
                (other_url,),
            ),
            (
                "Fallback",
                '<script><a href="https://example.com/source?a=1&amp;b=2">Hidden</a></script>',
                (inline_url, other_url),
            ),
            (
                "Fallback",
                '<a href="https://example.com/source?a=1&amp;b=2"><svg>Icon</svg></a>',
                (inline_url, other_url),
            ),
            (
                "Fallback",
                '<a href="https://example.com/source?a=1&amp;b=2"> &nbsp;\n </a>',
                (inline_url, other_url),
            ),
            (
                f"[![Source image](https://example.com/image.png)]({inline_url})",
                "",
                (other_url,),
            ),
        )
        for content_text, content_html, expected in cases:
            with self.subTest(content_text=content_text, content_html=content_html):
                self.assertEqual(
                    cached_message_source_links(
                        (inline_url, other_url, other_url),
                        render_cached_message(content_text, content_html),
                    ),
                    expected,
                )

    def test_cached_message_sources_match_rendered_unicode_urls_without_losing_destinations(self) -> None:
        for source_link in (
            "https://zh.wikipedia.org/wiki/人工智能",
            "https://example.com/search?q=人工智能&language=中文#引用",
            "https://例子.中国/来源",
        ):
            with self.subTest(source_link=source_link):
                distinct_destination = source_link + "-different"
                rendered = render_cached_message(f"[Source]({source_link})")
                self.assertEqual(
                    cached_message_source_links((source_link, distinct_destination), rendered),
                    (distinct_destination,),
                )

    def test_prompt_markdown_renderer_escapes_embedded_html(self) -> None:
        rendered = str(render_prompt_markdown("**Safe** <script>alert('x')</script> 简体中文"))

        self.assertIn("<strong>Safe</strong>", rendered)
        self.assertNotIn("<script>", rendered)
        self.assertIn("&lt;script&gt;", rendered)
        self.assertIn("简体中文", rendered)
        self.assertNotIn("簡體中文", rendered)

    def test_prompt_markdown_renderer_supports_chatgpt_gfm_blocks(self) -> None:
        rendered = str(
            render_prompt_markdown(
                "| Check | Result |\n| --- | --- |\n| Font | **Pass** |\n\n~~old~~"
            )
        )

        self.assertIn("<table>", rendered)
        self.assertIn("<th>Check</th>", rendered)
        self.assertIn("<strong>Pass</strong>", rendered)
        self.assertIn("<s>old</s>", rendered)

    def test_cached_message_tables_share_the_agent_scroll_surface(self) -> None:
        markdown = "| Field | Value |\n| --- | --- |\n| Title | **Song** |"
        rich_html = (
            '<table><thead><tr><th>Field</th><th>Value</th></tr></thead>'
            '<tbody><tr><td>Title</td><td><script>unsafe()</script>Song</td></tr></tbody></table>'
        )

        for rendered in (
            str(render_cached_message(markdown)),
            str(render_cached_message("fallback", rich_html)),
        ):
            self.assertEqual(rendered.count('class="agent-markdown-table-shell"'), 1)
            self.assertIn('aria-label="Scrollable message table"', rendered)
            self.assertIn("<th>Field</th>", rendered)
            self.assertIn("<td>Title</td>", rendered)
            self.assertNotIn("<script>", rendered)
            self.assertNotIn("unsafe()", rendered)

    def test_cached_message_renderer_preserves_sanitized_rich_text(self) -> None:
        rendered = str(
            render_cached_message(
                "Fallback **text**",
                '<div><h3>Heading</h3><ol><li><b>Bold</b></li></ol>'
                '<script>alert(1)</script><a href="javascript:alert(2)">Unsafe</a>'
                '<a href="https://example.com">Safe link</a></div>',
            )
        )

        self.assertIn("<h3>Heading</h3>", rendered)
        self.assertIn("<ol><li><b>Bold</b></li></ol>", rendered)
        self.assertNotIn("alert", rendered)
        self.assertNotIn("javascript:", rendered)
        self.assertIn('href="https://example.com"', rendered)

    def test_cached_message_renderer_replaces_zhihu_images_without_remote_loads(self) -> None:
        source = (
            '<div class="RichContent"><div class="RichContent-inner">'
            '<span id="content"><span class="RichText ztext" itemprop="text">'
            '<p>Before</p><figure><noscript><img data-original-token="same" '
            'data-original="https://pic1.zhimg.com/remote.png"></noscript>'
            '<div><img data-original-token="same" '
            'data-original="https://pic1.zhimg.com/remote.png" '
            'onerror="alert(1)"></div><figcaption>Original caption</figcaption>'
            '</figure><p>After</p></span></span></div>'
            '<div class="ContentItem-actions"><button>Vote leak</button></div></div>'
        )

        rendered = str(
            render_cached_message(
                "Before\nAfter",
                source,
                replace_images=True,
            )
        )

        self.assertIn("<p>Before</p>", rendered)
        self.assertIn("<p>After</p>", rendered)
        self.assertIn("<figure>", rendered)
        self.assertIn("<figcaption>Original caption</figcaption>", rendered)
        self.assertIn('class="browser-zhihu-image-placeholder"', rendered)
        self.assertEqual(rendered.count('class="browser-zhihu-image-placeholder"'), 1)
        self.assertNotIn("pic1.zhimg.com", rendered)
        self.assertNotIn("onerror", rendered)
        self.assertNotIn("alert", rendered)
        self.assertNotIn("Vote leak", rendered)

    def test_browser_prompt_expands_inline_inside_its_media_card(self) -> None:
        script = LOCAL_MEDIA_BROWSER_SCRIPT_PATH.read_text(encoding="utf-8")

        for fragment in (
            'document.querySelectorAll("[data-media-prompt-toggle]")',
            'button.closest(".browser-media-prompt")',
            'prompt.classList.toggle("is-expanded", nextExpanded);',
            'button.setAttribute("aria-expanded", String(nextExpanded));',
        ):
            with self.subTest(fragment=fragment):
                self.assertIn(fragment, script)

        self.assertNotIn("promptDialog.showModal();", script)
        self.assertNotIn("promptDialogContent.replaceChildren(", script)

    def test_browser_pagination_range_menu_scrolls_only_when_content_overflows(self) -> None:
        script = LOCAL_MEDIA_BROWSER_SCRIPT_PATH.read_text(encoding="utf-8")

        for fragment in (
            'const naturalMenuHeight = paginationRangeMenuContentHeight(menu);',
            'menu.classList.toggle("is-scrollable", naturalMenuHeight > menu.clientHeight + 1);',
            'menu?.classList.remove("is-scrollable");',
        ):
            self.assertIn(fragment, script)

    def test_browser_prompt_hides_expand_control_when_default_copy_fits(self) -> None:
        script = LOCAL_MEDIA_BROWSER_SCRIPT_PATH.read_text(encoding="utf-8")

        for fragment in (
            "function updatePromptToggleVisibility()",
            "source.scrollHeight <= source.clientHeight + 1",
            "button.hidden = isFullyVisible;",
            'prompt.classList.toggle("is-fully-visible", isFullyVisible);',
            'button.getAttribute("aria-expanded") === "true"',
            'const promptResizeObserver = new ResizeObserver(',
            "document.fonts.ready.then(updatePromptToggleVisibility);",
        ):
            with self.subTest(fragment=fragment):
                self.assertIn(fragment, script)

    def test_browser_prompt_remarks_script_supports_persisted_tags(self) -> None:
        script = LOCAL_MEDIA_BROWSER_SCRIPT_PATH.read_text(encoding="utf-8")

        for fragment in (
            'const promptRemarkRemoveButtons = Array.from(document.querySelectorAll("[data-prompt-remark-remove]"));',
            'const datalist = document.querySelector("[data-prompt-remark-options]");',
            'function updatePromptRemarkOptions(options)',
            'function renderPromptRemarks(root, remarks)',
            'method: "POST"',
            'method: "DELETE"',
            'encodeURIComponent(promptId)',
            'if (event.key !== "Enter" || event.isComposing) return;',
            'const root = input.closest("[data-prompt-remarks]");',
            'addPromptRemark(root, input.value.trim());',
        ):
            with self.subTest(fragment=fragment):
                self.assertIn(fragment, script)

        self.assertNotIn("[data-prompt-remark-add]", script)

    def test_browser_reveal_control_posts_only_the_media_identifier(self) -> None:
        script = LOCAL_MEDIA_BROWSER_SCRIPT_PATH.read_text(encoding="utf-8")

        for fragment in (
            'document.querySelectorAll("[data-media-reveal]")',
            'button.closest("[data-media-id]")',
            '/reveal`, {',
            'method: "POST"',
            'setRevealFeedback(button, payload.file_manager);',
        ):
            with self.subTest(fragment=fragment):
                self.assertIn(fragment, script)

        self.assertNotIn("item.relative_path", script)

    def test_browser_view_dock_switches_and_remembers_media_layout(self) -> None:
        script = LOCAL_MEDIA_BROWSER_SCRIPT_PATH.read_text(encoding="utf-8")

        for fragment in (
            'document.querySelectorAll("[data-browser-view]")',
            'const mediaViewStorageKey = "cachelikes.browser.mediaView";',
            'mediaGallery.dataset.view = view;',
            'button.classList.toggle("is-active", isActive);',
            'button.setAttribute("aria-pressed", String(isActive));',
            'window.localStorage.setItem(mediaViewStorageKey, view);',
            'window.localStorage.getItem(mediaViewStorageKey);',
        ):
            with self.subTest(fragment=fragment):
                self.assertIn(fragment, script)

    def test_browser_content_mode_defaults_to_text_and_remembers_the_blue_segment(self) -> None:
        script = LOCAL_MEDIA_BROWSER_SCRIPT_PATH.with_name(
            "browser-sidebar-filters.js"
        ).read_text(encoding="utf-8")

        for fragment in (
            'const contentModeStorageKey = "cachelikes:browser-content-mode:v1";',
            'window.sessionStorage.getItem(contentModeStorageKey)',
            'window.sessionStorage.setItem(contentModeStorageKey, mode);',
            'if (currentUrl.pathname === navigationUrl.pathname',
            '&& !currentUrl.searchParams.has("view") && rememberedContentMode)',
            'if (event.target.form !== filterForm) return;',
            'const checkedContentMode = contentModeInputs.find((input) => input.checked)?.value || "text";',
            'rememberContentMode(event.target.value);',
            'function navigateToContentMode(mode) {',
            'const contentModeNavigationOptions = Object.freeze({',
            'function navigateWithWaitingModal(targetUrl, mode, options = contentModeNavigationOptions[mode]) {',
            'navigationWait = window.CacheWaitModal?.show(options);',
            'const formData = new FormData(filterForm);',
            'formData.set("view", mode);',
            'const selectedSource = String(formData.get("source") || "").trim().toLowerCase();',
            '["x", "chatgpt", "copilot", "codex", "claude", "claude_code", "gemini", "grok", "grok_build", "wechat", "zhihu"].includes(selectedSource)',
            'formData.set("source", "chatgpt");',
            'navigationWait?.finish();',
            'document.documentElement.setAttribute("aria-busy", "true");',
            'event.target.matches("select[name=\'answerer\'], select[name=\'project\'], select[name=\'account\'], select[name=\'chat_kind\']")',
            'for (const name of ["session", "session_page"])',
            'navigationFallbackTimer = window.setTimeout(commitNavigation, 120);',
            'window.requestAnimationFrame(() => {',
            'window.location.assign(targetUrl.toString());',
        ):
            with self.subTest(fragment=fragment):
                self.assertIn(fragment, script)

        self.assertNotIn("workspace.innerHTML", script)
        self.assertNotIn("replaceChildren", script)
        self.assertNotIn("navigation-skeleton", script)

        for name in ("browser.html", "wechat_contact_analysis.html"):
            template = BROWSER_TEMPLATE_PATH.with_name(name).read_text(encoding="utf-8")
            with self.subTest(template=name):
                self.assertLess(
                    template.index("filename='waiting-modal.js'"),
                    template.index("filename='browser-sidebar-filters.js'"),
                )
                self.assertLess(
                    template.index("filename='browser-sidebar-filters.js'"),
                    template.index("filename='wechat-contact-navigation.js'"),
                )

        from app.core.local_media_browser import normalize_browser_filters

        self.assertEqual(normalize_browser_filters(source="all")["view"], "text")
        self.assertEqual(normalize_browser_filters(source="all")["source"], "chatgpt")
        self.assertEqual(normalize_browser_filters()["source"], "chatgpt")
        self.assertEqual(normalize_browser_filters(source="all", view="media")["view"], "media")
        self.assertEqual(normalize_browser_filters(source="all", view="media")["source"], "all")
        self.assertEqual(normalize_browser_filters(source="all", view="prompts")["source"], "all")
        self.assertEqual(
            normalize_browser_filters(source="chatgpt", view="text", project="  project-id\x00  ")["project"],
            "project-id",
        )
        for source, view in (("gemini", "text"), ("chatgpt", "media"), ("chatgpt", "prompts")):
            with self.subTest(source=source, view=view):
                self.assertEqual(
                    normalize_browser_filters(source=source, view=view, project="project-id")["project"],
                    "",
                )
        self.assertEqual(
            normalize_browser_filters(
                source="zhihu",
                view="text",
                answerer="  肥肥猫  ",
            )["answerer"],
            "肥肥猫",
        )
        self.assertEqual(
            normalize_browser_filters(
                source="chatgpt",
                view="text",
                answerer="肥肥猫",
            )["answerer"],
            "",
        )
        self.assertTrue(
            normalize_browser_filters(
                source="zhihu",
                view="text",
                session_view="0",
            )["session_view"]
        )

        app = create_app()
        with app.test_client() as client:
            body = client.get(
                "/browser?view=text&source=all&q=&sort=newest&session_view=1"
            ).get_data(as_text=True)
        self.assertLess(body.index('id="browser_view_text"'), body.index('id="browser_view_media"'))
        self.assertLess(body.index('id="browser_view_media"'), body.index('id="browser_view_prompts"'))
        self.assertIn('data-option-count="3"', body)
        self.assertIn('data-segmented-active-index="0"', body)
        self.assertIn('name="source" value="chatgpt"', body)
        self.assertIn('aria-label="Source: ChatGPT Chat"', body)
        self.assertNotIn('data-browser-source-filter-option="all"', body)
        self.assertNotIn("All chats", body)
        self.assertIn('/browser?view=text&amp;source=chatgpt', body)

    def test_segmented_control_script_exposes_the_shared_layout_contract(self) -> None:
        script = SEGMENTED_CONTROL_SCRIPT_PATH.read_text(encoding="utf-8")

        for fragment in (
            'const selector = ".segmented-control[data-option-count], .range-mode-shell[data-option-count]";',
            'setAttributeIfChanged(shell, "data-option-count", String(optionCount));',
            'setAttributeIfChanged(shell, "data-segmented-active-index", String(activeIndex));',
            'setStylePropertyIfChanged(shell, "--segmented-option-count", String(optionCount));',
            'setStylePropertyIfChanged(shell, "--segmented-active-index", String(activeIndex));',
            'setAttributeIfChanged(option, "aria-checked", String(isActive));',
            "const includesSegmentedControl = records.some((record) => (",
            "Array.from(record.addedNodes).some((node) => (",
            "childList: true,",
            'window.CACHELIKES_SEGMENTED_CONTROLS = Object.freeze({sync, syncAll});',
        ):
            with self.subTest(fragment=fragment):
                self.assertIn(fragment, script)

        observer_options = script.split("observer.observe(document.body, {", 1)[1]
        self.assertIn("attributes: true", observer_options)
        self.assertIn('attributeFilter: ["hidden", "disabled"],', observer_options)
        self.assertNotIn('"data-option-count"', observer_options)
        self.assertNotIn('"data-segmented-active-index"', observer_options)
        self.assertNotIn('"style"', observer_options)

    def test_text_browser_omits_redundant_chatgpt_media_cache_entrypoint(self) -> None:
        app = create_app()

        with app.test_client() as client:
            all_text_body = client.get(
                "/browser?view=text&source=all&q=&sort=newest&session_view=1"
            ).get_data(as_text=True)
            chatgpt_text_body = client.get(
                "/browser?view=text&source=chatgpt&q=&sort=newest&session_view=1"
            ).get_data(as_text=True)
            gemini_text_body = client.get(
                "/browser?view=text&source=gemini&q=&sort=newest&session_view=1"
            ).get_data(as_text=True)
            media_body = client.get(
                "/browser?view=media&source=all&q=&sort=newest&session_view=1"
            ).get_data(as_text=True)

        for body in (all_text_body, chatgpt_text_body):
            self.assertNotIn("ChatGPT Media cache", body)
            self.assertNotIn("browser-chatgpt-media-link", body)
        self.assertNotIn('data-media-cache-path=', chatgpt_text_body)
        self.assertNotIn('data-media-cache-path=', all_text_body)
        self.assertNotIn("ChatGPT Media cache", gemini_text_body)
        self.assertIn('data-browser-source-filter-option="chatgpt"', media_body)

    def test_browser_session_refresh_starts_and_polls_one_chatgpt_session(self) -> None:
        script = LOCAL_MEDIA_BROWSER_SCRIPT_PATH.read_text(encoding="utf-8")

        for fragment in (
            'document.querySelector("[data-chatgpt-session-refresh]")',
            'fetch("/api/browser/chatgpt/session/refresh", {',
            'body: JSON.stringify({ conversation_url: conversationUrl })',
            'const statusUrl = startPayload.status_url || "/api/chatgpt/status";',
            'const initialResourceCount = Number(startPayload.resource_count) || 0;',
            'window.waitForSessionRefresh(statusUrl, signal, "ChatGPT session refresh")',
            '(Number(snapshot.downloaded_images) || 0) - initialResourceCount',
            'session_discovered: refreshSummary.discoveredImages',
            'session_cached: refreshSummary.cachedImages',
            'session_skipped: refreshSummary.skippedImages',
            'session_failed: refreshSummary.failedImages',
            'refreshedUrl.searchParams.set("session_updated", String(updatedCount));',
            'document.querySelector("[data-chatgpt-session-refresh-banner]")',
            'Added ${imageCountLabel(updatedCount)}',
            'Pulled ${imageCountLabel(updatedCount)} from ChatGPT session ${sessionLabel}',
            'Nothing new was pulled; the local media cache is unchanged.',
            'The ChatGPT image cache now contains',
            'window.history.replaceState({}, "", currentUrl.toString());',
            '"session",',
            'refreshedUrl.searchParams.set("refresh", "1");',
            'setSessionRefreshTooltip(',
            '"Refreshing this session",',
            '"Checking ChatGPT for newly generated images.",',
            'button.setAttribute("aria-label", "Refreshing session…");',
            '"Refresh this session",',
            '"Check this ChatGPT session for newly generated images.",',
        ):
            with self.subTest(fragment=fragment):
                self.assertIn(fragment, script)

        self.assertNotIn('button.textContent = "Refreshing session…";', script)
        self.assertNotIn("button.dataset.tooltip", script)

    def test_browser_session_refresh_route_uses_a_temporary_session_url(self) -> None:
        with TemporaryDirectory() as raw_root:
            root = Path(raw_root) / "local_store"
            project_dir = root / "media" / "chatgpt" / "demo-project"
            project_dir.mkdir(parents=True)
            media_path = project_dir / "img_file.png"
            media_path.write_bytes(b"chatgpt-image")
            conversation_url = "https://chatgpt.com/c/demo-session"
            (project_dir / ".chatgpt_catalog.json").write_text(
                """{
                    "entries": {
                        "file-123": {
                            "file_id": "file-123",
                            "relative_path": "img_file.png",
                            "conversation_url": "https://chatgpt.com/c/demo-session",
                            "conversation_title": "Demo session"
                        }
                    }
                }""",
                encoding="utf-8",
            )
            app = create_app(root)
            chatgpt_service = app.extensions["chatgpt_service"]
            with patch.object(chatgpt_service, "start") as start:
                with app.test_client() as client:
                    response = client.post(
                        "/api/browser/chatgpt/session/refresh",
                        json={"conversation_url": conversation_url},
                    )
                    invalid_response = client.post(
                        "/api/browser/chatgpt/session/refresh",
                        json={"conversation_url": "https://example.com/c/demo-session"},
                    )
                    uncataloged_response = client.post(
                        "/api/browser/chatgpt/session/refresh",
                        json={"conversation_url": "https://chatgpt.com/c/missing-session"},
                    )

        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.get_json()["session_key"], "demo-session")
        self.assertEqual(response.get_json()["resource_count"], 1)
        self.assertEqual(response.get_json()["status_url"], "/api/chatgpt/status")
        self.assertEqual(start.call_args_list[0].args[0].chatgpt_project_url, conversation_url)
        self.assertEqual(invalid_response.status_code, 400)
        self.assertEqual(uncataloged_response.status_code, 202)
        self.assertEqual(uncataloged_response.get_json()["session_key"], "missing-session")
        self.assertEqual(
            start.call_args_list[1].args[0].chatgpt_project_url,
            "https://chatgpt.com/c/missing-session",
        )

    def test_browser_reveal_route_resolves_local_media_and_rejects_remote_clients(self) -> None:
        with TemporaryDirectory() as raw_root:
            root = Path(raw_root) / "local_store"
            image_path = root / "x" / "demo" / "image.jpg"
            image_path.parent.mkdir(parents=True)
            image_path.write_bytes(b"image")
            stable_id = stable_media_id("x/demo/image.jpg")
            app = create_app(root)
            with patch("app.web.local_resource_routes.reveal_media_path") as reveal:
                with app.test_client() as client:
                    local_response = client.post(f"/api/browser/media/{stable_id}/reveal")
                    remote_response = client.post(
                        f"/api/browser/media/{stable_id}/reveal",
                        environ_overrides={"REMOTE_ADDR": "192.0.2.1"},
                    )
                    missing_response = client.post("/api/browser/media/missing/reveal")

        self.assertEqual(local_response.status_code, 200)
        self.assertEqual(local_response.get_json()["file_manager"], local_file_manager_label())
        reveal.assert_called_once_with(image_path.resolve())
        self.assertEqual(remote_response.status_code, 403)
        self.assertEqual(missing_response.status_code, 404)

    def test_cache_output_directory_route_opens_only_for_local_clients(self) -> None:
        with TemporaryDirectory() as raw_root:
            root = Path(raw_root) / "local_store"
            app = create_app(root)
            with patch("app.web.cache_routes.open_directory_path") as open_directory:
                with app.test_client() as client:
                    local_response = client.post("/api/cache/chatgpt/output-directory/open")
                    remote_response = client.post(
                        "/api/cache/chatgpt/output-directory/open",
                        environ_overrides={"REMOTE_ADDR": "192.0.2.1"},
                    )

        self.assertEqual(local_response.status_code, 200)
        self.assertEqual(local_response.get_json()["file_manager"], local_file_manager_label())
        open_directory.assert_called_once()
        self.assertEqual(remote_response.status_code, 403)

    def test_browser_delete_and_restore_routes_keep_a_preview(self) -> None:
        with TemporaryDirectory() as raw_root:
            root = Path(raw_root) / "local_store"
            image_path = root / "x" / "demo" / "image.jpg"
            image_path.parent.mkdir(parents=True)
            image_path.write_bytes(b"image")
            (image_path.parent / "image.info.json").write_text(
                '{"webpage_url":"https://x.com/demo/status/123", "display_id":"123"}',
                encoding="utf-8",
            )
            stable_id = stable_media_id("x/demo/image.jpg")
            app = create_app(root)
            with app.test_client() as client:
                delete_response = client.post(f"/api/browser/media/{stable_id}/delete")
                deleted_preview = client.get(f"/browser/deleted-preview/{stable_id}", buffered=True)
                deleted_browser = client.get("/browser?view=media", buffered=True)
                restore_response = client.post(f"/api/browser/media/{stable_id}/restore")
                restored_media = client.get("/browser/media/x/demo/image.jpg", buffered=True)

        self.assertEqual(delete_response.status_code, 200)
        self.assertFalse(image_path.exists())
        self.assertEqual(deleted_preview.status_code, 200)
        self.assertIn('data-deleted="true"', deleted_browser.get_data(as_text=True))
        self.assertEqual(restore_response.status_code, 200)
        self.assertEqual(restored_media.status_code, 200)

    def test_browser_remote_deletion_tag_is_independent_of_local_restore(self) -> None:
        with TemporaryDirectory() as raw_root:
            root = Path(raw_root) / "local_store"
            for name in ("reported", "other"):
                path = root / "x" / "demo" / "123" / f"{name}.jpg"
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(name.encode())
                path.with_suffix(".info.json").write_text(
                    json.dumps({"webpage_url": "https://x.com/demo/status/123"}),
                    encoding="utf-8",
                )
            stable_id = stable_media_id("x/demo/123/reported.jpg")
            catalog = LocalMediaCatalog(root)
            catalog.delete(stable_id)
            annotated = catalog.record_source_deletion(stable_id)
            self.assertTrue(annotated.is_deleted)
            self.assertTrue(annotated.source_deletion_reported_at)
            self.assertEqual(catalog.record_source_deletion(stable_id), annotated)

            with create_app(root).test_client() as client:
                for deleted in (True, False):
                    response = client.get("/browser?view=media&source=x")
                    self.assertEqual(response.status_code, 200)
                    page = BeautifulSoup(response.get_data(as_text=True), "html.parser")
                    card = page.select_one(f'article[data-media-id="{stable_id}"]')
                    self.assertIsNotNone(card)
                    self.assertEqual(card["data-deleted"], str(deleted).lower())
                    self.assertEqual(
                        card.select_one(".browser-prompt-tag-label").get_text(strip=True),
                        "Deleted remotely",
                    )
                    self.assertEqual(len(page.select(".browser-media-card .browser-prompt-tag")), 1)
                    if deleted:
                        restored = client.post(f"/api/browser/media/{stable_id}/restore")
                        self.assertEqual(restored.status_code, 200)

    def test_cache_reconciliation_skips_failed_snapshots(self) -> None:
        snapshot = {
            "running": False,
            "phase": "failed",
            "message": "Failure.",
            "account_name": "demo_user",
            "output_dir": "/tmp/live",
            "downloaded_posts": 0,
            "downloaded_tweets": 0,
            "downloaded_images": 0,
            "downloaded_videos": 0,
        }
        hydrated = TaskSnapshot(
            version="v-test",
            account_name="x",
            output_dir="/tmp/cache",
            downloaded_posts=542,
            downloaded_tweets=542,
            downloaded_images=0,
            downloaded_videos=542,
            message="Ready. Found existing cache: 542 posts, 0 images, 542 videos.",
        )

        reconciled = reconcile_cached_snapshot(snapshot, asdict(hydrated))

        self.assertEqual(reconciled["message"], "Failure.")
        self.assertEqual(reconciled["downloaded_posts"], 0)
        self.assertEqual(reconciled["downloaded_videos"], 0)
        self.assertEqual(reconciled["output_dir"], "/tmp/live")

    def test_cache_reconciliation_hydrates_finished_snapshots(self) -> None:
        snapshot = {
            "running": False,
            "phase": "finished",
            "message": "Finished.",
            "account_name": "",
            "output_dir": "",
            "downloaded_posts": 1,
            "downloaded_tweets": 1,
            "downloaded_images": 1,
            "downloaded_videos": 0,
            "discovered_images": 771,
        }
        hydrated = TaskSnapshot(
            version="v-test",
            account_name="x",
            output_dir="/tmp/cache",
            downloaded_posts=542,
            downloaded_tweets=542,
            downloaded_images=0,
            downloaded_videos=542,
            message="Ready. Found existing cache: 542 posts, 0 images, 542 videos.",
        )

        reconciled = reconcile_cached_snapshot(snapshot, asdict(hydrated))

        self.assertEqual(reconciled["message"], "Finished.")
        self.assertEqual(reconciled["discovered_images"], 771)
        self.assertEqual(reconciled["downloaded_posts"], 542)
        self.assertEqual(reconciled["downloaded_videos"], 542)
        self.assertEqual(reconciled["output_dir"], "/tmp/cache")

    def test_cache_reconciliation_preserves_targeted_session_discovery_count(self) -> None:
        snapshot = {
            "running": False,
            "phase": "finished",
            "message": "Finished one session.",
            "account_name": "",
            "output_dir": "",
            "downloaded_posts": 0,
            "downloaded_tweets": 0,
            "downloaded_images": 733,
            "downloaded_videos": 0,
            "discovered_images": 3,
        }
        hydrated = TaskSnapshot(
            version="v-test",
            account_name="ChatGPT",
            output_dir="/tmp/cache",
            downloaded_images=733,
            message="Ready. Found existing cache: 733 images.",
        )

        reconciled = reconcile_cached_snapshot(snapshot, asdict(hydrated))

        self.assertEqual(reconciled["message"], "Finished one session.")
        self.assertEqual(reconciled["discovered_images"], 3)
        self.assertEqual(reconciled["downloaded_images"], 733)


if __name__ == "__main__":
    unittest.main()


def test_grok_remembered_text_submission_cannot_start_media(tmp_path: Path) -> None:
    application = create_app(tmp_path / "local_store")
    with patch("app.core.grok_service.GrokDownloadService.start") as start, patch("app.core.grok_history_service.GrokHistoryService.start") as text_start:
        response = application.test_client().post("/cache/grok/start", data={"cache_content_mode": "text"})
    assert response.status_code == 302
    assert response.location == "/cache/grok/text/edge"
    text_start.assert_called_once()
    start.assert_not_called()


def test_cache_grok_url_includes_content_mode_and_safari(tmp_path: Path, macos_host) -> None:
    with patch("app.core.browser_sessions.is_macos_host", return_value=True):
        client = create_app(tmp_path / "local_store").test_client()
        safari = client.get("/cache/grok/text/safari")
        media = client.get("/cache/grok/media/safari")
        invalid_mode = client.get("/cache/grok/notes/safari")
        x_selected = client.get("/cache/x/text/safari")
        zhihu_safari = client.get("/cache/zhihu/text/safari")

    assert safari.status_code == 200
    body = safari.get_data(as_text=True)
    assert 'data-cache-source="grok"' in body
    assert 'data-cache-page-content-mode="text"' in body
    assert 'data-cache-browser="safari"' in body
    assert 'href="/cache/grok/text/safari"' in body
    assert 'href="/cache/grok/media/safari"' in body
    assert 'name="grok_browser"' in body
    assert 'value="safari"' in body
    assert media.status_code == 200
    assert 'data-cache-page-content-mode="media"' in media.get_data(as_text=True)
    assert invalid_mode.status_code == 404
    assert x_selected.status_code == 200
    assert zhihu_safari.status_code == 404


def test_claude_media_mode_has_separate_safari_worker_and_counters(tmp_path: Path, macos_host) -> None:
    application = create_app(tmp_path / "local_store")
    client = application.test_client()

    with patch("app.core.claude_history_service.ClaudeHistoryService.start") as start, patch(
        "app.web.config_store.save_config"
    ):
        response = client.post(
            "/cache/claude/start",
            data={"cache_content_mode": "media", "claude_browser": "safari"},
        )

    assert response.status_code == 302
    assert response.location == "/cache/claude/media/safari"
    assert start.call_args.kwargs == {"content_mode": "media"}
    assert start.call_args.args[0].claude_browser == "safari"

    body = client.get("/cache/claude/media/safari").get_data(as_text=True)
    media_status = client.get("/api/cache/claude/status?content_mode=media").get_json()
    text_status = client.get("/api/cache/claude/status?content_mode=text").get_json()

    assert 'data-cache-page-content-mode="media"' in body
    assert 'id="claude_media_cached"' in body
    assert "Other attachments and videos are not included." in body
    assert Path(media_status["output_dir"]).as_posix().endswith("/media/claude")
    assert Path(text_status["output_dir"]).as_posix().endswith("/llm/claude")


def test_local_resources_offers_x_text_and_claude_media_sources(tmp_path: Path) -> None:
    client = create_app(tmp_path / "local_store").test_client()

    text_body = client.get("/browser?view=text&source=x").get_data(as_text=True)
    media_body = client.get("/browser?view=media&source=claude").get_data(as_text=True)

    assert 'id="browser_source_filter_option_x"' in text_body
    assert 'id="browser_source_filter_option_claude"' in media_body
    assert 'data-browser-source-filter-input' in media_body
    assert 'value="claude"' in media_body


def test_chatgpt_text_counters_survive_app_recreation(tmp_path: Path) -> None:
    from app.core.chatgpt_downloader import ChatGPTHistoryStore

    root = tmp_path / "local_store"
    store = ChatGPTHistoryStore(root / "llm" / "chatgpt" / "history.parquet")
    store.replace_conversation("https://chatgpt.com/c/durable", {
        "mapping": {"user": {"message": {
            "author": {"role": "user"}, "content": {"parts": ["Durable message"]},
        }}},
    }, "2026-09-05T00:00:00Z")
    store.save()
    for _ in range(2):
        client = create_app(root).test_client()
        with patch("app.core.chatgpt_downloader.ChatGPTImageCatalog.build", side_effect=AssertionError("Text opened media")):
            status = client.get("/api/cache/chatgpt/status?content_mode=text").get_json()
        assert status["cached_sessions"] == 1
        assert status["cached_messages"] == 1
        body = client.get("/cache/chatgpt").get_data(as_text=True)
        assert 'data-chatgpt-metric-mode="text"' in body
        assert 'data-status-field="cached_messages"' in body


def test_grok_text_status_and_stop_use_the_history_runtime(tmp_path: Path) -> None:
    application = create_app(tmp_path / "local_store")
    history = application.extensions["grok_history_service"]
    history._state.update(running=True, phase="downloading", downloaded_tweets=17)
    client = application.test_client()
    status = client.get("/api/cache/grok/status?content_mode=text").get_json()
    assert status["running"] is True
    assert status["downloaded_tweets"] == 17
    body = client.get("/cache/grok").get_data(as_text=True)
    start_button = re.search(r'<button[^>]+id="start_button"[^>]*>', body).group(0)
    assert "hidden" not in start_button
    assert 'class="sidebar-form sidebar-form-start" hidden' in body
    assert client.get("/api/cache/grok/status?content_mode=media").get_json()["running"] is False
    with patch.object(history, "request_stop") as text_stop, patch(
        "app.core.grok_service.GrokDownloadService.request_stop"
    ) as media_stop:
        response = client.post("/cache/grok/stop", data={"cache_content_mode": "text"})
    assert response.status_code == 302
    text_stop.assert_called_once()
    media_stop.assert_not_called()


def test_all_text_cache_sources_dispatch_selected_browser(tmp_path: Path) -> None:
    application = create_app(tmp_path / "local_store")
    services = {
        "x": "app.core.service.CacheLikesService.start",
        "chatgpt": "app.core.chatgpt_service.ChatGPTDownloadService.start",
        "claude": "app.core.claude_history_service.ClaudeHistoryService.start",
        "gemini": "app.core.gemini_service.GeminiHistoryService.start",
        "grok": "app.core.grok_history_service.GrokHistoryService.start",
        "zhihu": "app.core.zhihu_history_service.ZhihuHistoryService.start",
    }
    for source, target in services.items():
        with patch(target) as start, patch("app.web.config_store.save_config"):
            response = application.test_client().post(
                f"/cache/{source}/start",
                data={"cache_content_mode": "text", f"{source}_browser": "edge"},
            )
        assert response.status_code == 302
        start.assert_called_once()
        assert getattr(start.call_args.args[0], f"{source}_browser") == "edge"
        if source in {"chatgpt", "x"}:
            assert start.call_args.kwargs == {"content_mode": "text"}
        elif source == "claude":
            assert start.call_args.kwargs == {"content_mode": "text"}
        elif source == "zhihu":
            assert start.call_args.kwargs == {"author_url": ""}


def test_safari_cache_route_requires_the_macos_browser_boundary(tmp_path, monkeypatch):
    from app.core import browser_sessions, config

    monkeypatch.setattr(config, "is_macos_host", lambda: False)
    monkeypatch.setattr(config, "is_windows_host", lambda: True)
    monkeypatch.setattr(browser_sessions, "is_macos_host", lambda: False)
    application = create_app(tmp_path / "store")
    client = application.test_client()

    assert client.get("/cache/claude/media/safari").status_code == 404
    assert client.get("/cache/claude/text/edge").status_code == 200
