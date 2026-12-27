# Test Suite

Test-suite version: `v1.14.1-codex.0`

The authoritative test workflow, coverage baseline, isolation contract, and CI behavior are
documented in [TESTING.md](TESTING.md). Use `./scripts/test.sh` and `./scripts/check.sh` on
macOS/Linux, or `.\scripts\test.ps1` and `.\scripts\check.ps1` on Windows.

## Coverage Map

This is a behavior map, not a claim of complete coverage or a current test-count baseline.

- `test_coverage_policy.py` and `test_quality_shards.py`: independent critical statement/branch
  floors, complete test partitions, fresh coverage, artifact and inventory integrity, and refusal
  of missing policies, required modules, or successful shard receipts.
- `test_browser_engine_smoke.py`: actual Chromium or explicitly selected WebKit rendering,
  keyboard menus, themes, and touch dismissal in simulated desktop/tablet/phone viewports.
- `test_chatgpt_history_preservation.py`, `test_llm_crash_recovery.py`,
  `test_wechat_exchange_crash_recovery.py`, and `test_wechat_exchange_startup.py`: dual-backend
  history protection, real process interruption, pinned coordinated publication recovery,
  unknown-drift refusal, and application restart before archive readers begin.

- `test_test_entrypoints.py` and `test_windows_entrypoints.py`: minimum Python version,
  interpreter arguments, safe marker selection, installer failures, pytest exit propagation,
  and rejection of absent or stale coverage reports. Native cases are platform-scoped.
- `test_documentation.py`: local Markdown navigation, reference links, image paths, repeated
  heading anchors, missing destinations, and portable treatment of shared references.
- `test_main.py`: application startup.
- `test_iphone_*.py`: USB runtime schemas, WDA setup/jobs, device locking, preview
  recovery, app selection, text continuation, and bounded screen operations through
  fakes. Runtime suites skip when POSIX locking is unavailable; they do not prove
  real-device signing or pairing.
- `test_iphone_routes.py`, `test_iphone_service.py`, `test_iphone_tunnel.py`, and
  `test_iphone_tunnel_service.py`: lazy platform gating, loopback and origin admission,
  request validation, runtime lifecycle, host-path sanitization, explicit ChatGPT
  grants, bearer admission, native images, revocation, and local-only recovery hints.
- `test_iphone_e2e.py`: three-mode navigation, setup feedback, preview orientation,
  gesture coordinates, typing drafts, explicit Tunnel access, and responsive layout
  in disposable browsers with every phone request intercepted.
- `test_core_architecture.py`: dependency direction, not file layout. Web reaches Core only
  through the five domain façades, Core never imports Web, `app/core/workspace/` never imports
  the Agent run loop, and the Tunnel modules reach a project only through `WorkspaceAccess`.
- `test_workspace_boundary.py`: behavior of the shared workspace boundary and the route split -
  path isolation, read-only refusal, read-receipt issuance, expiry and refresh, MCP response
  contracts, preserved URLs and reversible endpoints, application-instance isolation, and ordered
  idempotent shutdown.
- `test_agent_browser_transport.py`: the extracted host-browser transport, direct facade export,
  import independence from the Agent run loop, and compatibility wrapper injection seams.
- `test_config_and_state.py`, `test_state.py`, and `test_notice_banner.py`: configuration,
  state transitions, and notice behavior.
- `test_compute_jobs.py`, `test_agent_capability_registry.py`, `test_agent_event_chain.py`, and
  `test_agent_doctor.py`: durable jobs, capability contracts, event persistence, verification-debt
  diagnostics, and recovery.
- `test_agent_controller_hardening.py` and `test_agent_live_capabilities.py`: deterministic
  controller safety and capability behavior; a filename containing "live" is not a pytest marker.
- `test_agent_session_sources.py`, `test_chatgpt_agent_sources.py`, `test_agent_activity_e2e.py`, and
  `test_agent_sessions_e2e.py`: session discovery, source selection, Doctor ownership, and
  disposable-browser activity interactions.
- `test_chatgpt_downloader.py`, `test_gemini_downloader.py`, `test_grok_history.py`, and
  `test_claude_history.py`: provider parsing and persistence using isolated fixtures and fakes.
- `test_zhihu_answer_collection.py`: strict profile URL admission, normalized answer fields,
  bounded cursor validation, stable provider-gap proof, ID deduplication, and human-verification
  rejection for the collector shared by the formal Zhihu cache.
- `test_chat_history_browser.py`, `test_local_media_browser.py`, `test_prompt_store.py`, and
  `test_shadow_backup.py`: local resource browsing, prompts, recovery, and filesystem boundaries.
- `test_chatgpt_media_sessions_e2e.py` and the Sessions index cases in `test_local_media_browser.py`,
  `test_web_app.py`, and `test_style_tokens.py`: the ChatGPT Media Sessions index (one uncropped
  latest-image cover per session in grid or list layout), its Session View deep links, its
  state persistence, and the return origin that the index scrolls to and marks with the standard
  blue glow. `test_select_keyboard_e2e.py` also covers the opaque Local resources sidebar
  filter menus.
- `test_saved_prompts_e2e.py` and the media-prompt, removal, and duplicate cases in
  `test_prompt_store.py`: saving a prompt from a ChatGPT media card, the Saved prompts duplicate
  mark, and the row toggle that removes a saved prompt and saves it again.
  `test_browser_search_geometry_e2e.py` covers the header search width at each breakpoint.
- `test_job_lock.py`: cache job ownership and contention, per-resource lock files, and the
  maintenance lock that keeps a backup or history repair away from active tasks.
- `test_cache_task_coordinator.py`: concurrent admission by browser and store, the
  arrival-order queue, cancelling a queued task, cross-process refusal, deferred post-task
  backup, worker queue states, and real worker threads for X Media beside ChatGPT Text.
- `test_cache_concurrency_web.py`, `test_cache_activity.py`, `test_cache_activity_e2e.py`, and
  `test_cache_queue_e2e.py`: per-mode Start/Stop and status, queued tasks through the routes,
  the Safari account check while a Safari task runs, the task entry on every application page
  with its composer clearance, and the queued state on a Cache page.
- `test_safari_automation.py`: Safari automation protocol behavior through mocked boundaries.
- `test_web_app.py`, `test_style_tokens.py`, `test_style_token_registry.py`,
  `test_layout_anchor_contract.py`, and `test_style_alignment_e2e.py`: routes, design contracts,
  and rendered alignment.
- `test_agent_optimization.py`, `test_agent_optimization_browser.py`, and
  `test_agent_optimization.mjs`: Site tools contracts and disposable-browser registration.
- `test_beta_routes.py`, `test_beta_e2e.py`, and `test_beta_engines.mjs`: six-experiment catalog,
  default route, removed-route regression, module disablement, browser-only deterministic tools,
  bounded imports, session drafts, exports, and responsive behavior.
- `test_zhihu_history.py` and `test_zhihu_web.py`: signed-in vote-up filtering, optional answerer
  mode, cumulative formal Parquet persistence, link-only rich media, Edge login controls, exact
  single-character logo extraction, and Local resources readback without a live provider.
- `test_zhihu_answerer_refresh_e2e.py`, the answerer-update cases in `test_zhihu_web.py`, and the
  newest-answer cases in `test_zhihu_answer_collection.py` and `test_zhihu_history.py`: the Local
  resources `Update latest answers from Zhihu` action, its validated start route, bounded newest-first
  collection, polling, result banner, failure release, and expanded-drawer geometry over injected
  provider pages.
- `test_demo_flight_agentic_crud.py` checks controller CRUD, cold verification, and desktop and
  narrow Chromium rendering in a temporary copy of a synthetic flight atlas. The test verifies
  every allowlisted source digest again after teardown.

- `test_config*.py` and `test_state.py`: persisted settings, account-name safety, startup
  hydration, task state transitions, and event retention.
- `test_cache_catalog.py`: canonical X URLs, local-media classification, Parquet catalog
  recovery, cache claims, and per-account summaries.
- `test_downloader.py`: yt-dlp output classification, browser cookie arguments, and retry
  behavior.
- `test_scraper*.py` and `test_scraper_and_browser_sessions.py`: X handle discovery,
  timeline payload parsing, GraphQL request templates, and browser-session parsers.
- `test_grok_downloader*.py` and `test_grok_storage.py`: media signature validation,
  catalog deduplication, timestamp recovery, manifest recovery, and durable Grok queue
  transitions.
- `test_compute_backend.py`: bounded local image-analysis batches, resource limits, GPU/CPU
  recovery, deterministic result publication, metrics privacy, and parent streaming for oversized
  payloads.
- `test_service.py` and `test_services_and_web.py`: concurrent download orchestration,
  emergency-stop semantics, status summaries, Flask pages, APIs, settings, and reset routes.
- `test_logging_setup.py`: structured logging setup, JSON line output, file permissions,
  and credential redaction across messages, fields, exceptions, and stack traces.
- `test_runtime_isolation.py`: process-wide pytest runtime redirection and the Grok
  snapshot default-path regression.
- `test_responsive_contract.py`: shared CSS and JavaScript breakpoints, independent compact-content
  and sidebar-overlay boundaries, global hidden behavior, and bootstrap load order.
- `test_sidebar_e2e.py`: disposable Chromium coverage for target iPhone, iPad, and desktop
  viewports, touch dismissal, viewport transitions, horizontal overflow, toggle hit testing,
  and the runtime Chinese language-boundary contract that preserves source text.
- `test_computer_use_agent.py`: Web Computer Use Agent routing, provider/model contracts,
  context attachment, fenced JSON controller actions, project confinement, stop recovery,
  bodycheck gating, and managed browser-session lifecycle regressions.
- `test_agent_access_security.py` and `test_agent_source_cache.py`: Agent access authorization,
  source discovery isolation, cache freshness behavior, and protected Web session metadata flows.
- `test_scraper_and_browser_sessions.py`: managed browser-session creation, cleanup, isolation,
  and browser automation boundary regressions.

## Isolation Rules

`conftest.py` changes `HOME`, `AGENTIC_CONTEXT_RUNTIME_ROOT`, and `AGENTIC_CONTEXT_SETTINGS_PATH` before
application modules load. Filesystem tests use pytest temporary paths. The sidebar E2E suite uses
a clean disposable browser context against a local isolated Flask server. Authenticated browser
profiles, yt-dlp, X, Zhihu, Grok, remote network transport, user-owned local media, and the
user-owned Beta archive remains outside the test boundary.

Run the full suite with `./scripts/test.sh` on macOS/Linux or `.\scripts\test.ps1` on Windows.
