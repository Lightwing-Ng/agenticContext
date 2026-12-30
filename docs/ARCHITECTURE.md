# Architecture guide

Documentation version: `v1.78.12-codex.0`

## Runtime flow

```text
scripts/run_app.sh or scripts/run_app.ps1
  -> Python 3.14 or newer runtime resolution
  -> main.py (reload supervisor: owns the listening socket, restarts the serving child)
  -> main.py (serving child, optional template auto-reload, HTTP debugger disabled)
  -> structured logging setup
  -> app.web.app.create_app()
  -> Flask routes and static UI
  -> app.core services, browser sessions, downloaders, and local catalogs
```

`main.py` is the only supported application entrypoint. The launchers and `main()` require Python
3.14 or newer. Direct execution checks the version before configuring caches or importing Flask.
The `app` package checks this minimum before importing Pillow. Standalone maintenance
commands that run independently of `app` enforce the same minimum before dispatch.
The detached tunnel check runner and iPhone setup worker check the minimum themselves
because launching their files directly bypasses package initialization. Standalone
benchmark and migration commands check the version before importing optional dependencies.
The application runs Flask in debug mode behind its own reload supervisor. The supervisor never builds
services, and it waits for the serving child's browser cleanup on reload, interrupt, and
termination instead of killing it as Werkzeug's stock supervisor does. See the debug mode
section of [OPERATIONS.md](OPERATIONS.md).
`create_app()` builds independent state containers for the X, Grok, and ChatGPT workflows,
registers the local-media browser, and serves the Flask routes.

## Core package boundary

The application layer imports `app.core` through domain façades instead of reaching into
every implementation module:

- `app/core/foundation/`: runtime configuration, logging, version, and task state.
- `app/core/compute_resources.py`, `app/core/compute_backend.py`,
  `app/core/compute_metrics.py`, and `app/core/compute_queue.py`: bounded local
  compute budgets, pure image-analysis execution, privacy-safe stage metrics, and
  deterministic backpressure/result publication. These modules do not receive
  browser contexts, authentication data, task locks, catalogs, or open file handles.
- `app/core/browser/`: browser descriptors, session probes, and provider-neutral X page identity.
- `app/core/storage/`: local media, chat history, and shadow-backup operations.
- `app/core/providers/`: X, Gemini, Grok, and ChatGPT workflows.
- `app/core/agent/`: Agent access control, source discovery, the platform catalog, the local
  action protocol, context-package assembly, browser launch transport, and Computer Use
  orchestration. It also exports the lazy iPhone service used by the Web layer.
- `app/core/iphone/`: the adapted iPhone Use runtime, WDA setup and USB lifecycle, device
  controller, preview, and stdio MCP server. `service.py` is the application adapter; its import
  and construction do not initialize the macOS runtime or contact a device.
- `app/core/workspace/`: the shared safety boundary for one selected project root - path
  admission, symbolic-link and file-identity checks, read receipts and expired-write refusal,
  the approved-command allow-list, bounded process output, and workspace evidence.

The original flat modules remain import-compatible during this migration. New application-layer
code should depend on the domain façades; provider and storage implementations may continue to
use their existing compatibility imports until each slice is moved. `browser.x_session` is a leaf
module: it owns X identity/readiness helpers so `browser_sessions` no longer needs an implicit
runtime import back into `scraper`.

One workspace root, one set of rules: the Browser Agent run loop and the Tunnel MCP server are two
callers of `app/core/workspace/`, never two copies of it. A non-Agent caller opens a project with
`open_workspace()` and receives `WorkspaceAccess`, so it cannot resolve an absolute path itself,
reach a mutable read-receipt store, or widen the approved-command list.

The intended dependency direction is:

```text
app.web route blueprints
  -> app.web composition root, presentation, and form parsing
     -> core domain façades
        -> core implementations (Agent run loop, providers, storage)
           -> app.core.workspace, foundation, browser leaves, and storage primitives
```

Core modules must not import `app.web`, templates, or frontend JavaScript. A domain façade should
export only the symbols needed by its caller and should not become a second implementation file.

The shared Settings and Agent directory controls use a page-owned folder browser instead of a
backend-native picker. `/api/settings/directory` accepts only registered directory-field identities,
requires loopback after the global trusted-network and same-origin request guards, and returns one
directory level: canonical current and parent paths, breadcrumbs, child-directory names, symlink
state, and accessibility state. It reads no file content and performs no persistence. The client
has one active dialog, aborts superseded or cancelled requests, rejects late responses by request
generation, and applies a selected path only after the existing validation endpoint succeeds.
That final field `change` remains the sole bridge into Settings persistence or Agent project
switching, so browsing does not widen `WorkspaceAccess`. Public Gemini Tunnel routing admits none
of these console paths.

`tests/test_core_architecture.py` enforces these directions rather than a file layout. It scans
`app/web` and `app/core` recursively, resolves relative imports to absolute module names, and checks
that every Web module reaches Core only through the five façades, that no Core module imports
`app.web`, that `app/core/workspace/` never imports the Agent run loop, and that the Tunnel modules
reach a project only through the published `WorkspaceAccess` surface. A Web module may depend on any
subset of the façades; the regression no longer freezes one module's exact façade list.

## Media metadata persistence

ChatGPT and Grok media catalogs, the Grok download manifest and work queue, and
the X media cache index use native row-based SQLite files. Their canonical names
retain the original stem with a `.sqlite3` extension. `media_sqlite.py` stores the
exact Arrow schema and provenance separately from typed SQL columns. Primary keys
identify a file, asset, media identity, or relative post directory; scalar indexes
support content hashes, paths, source conversations, and task status queries.

Hot catalog updates serialize only dirty keys. An atomic mixed upsert/delete
transaction handles visual deduplication, and queue claims use a status-and-attempt
compare-and-swap transaction. ChatGPT and X retain process-local fast indexes.
Grok also consults current persisted identities, hashes, and task state so resumed
operations use durable records. Disk-query benchmarks exclude existing memory hits
and do not measure complete download-loop throughput. Explicit snapshot replacement
remains for seeding, validated schema repair, and migration.

An absent canonical database permits a read-only legacy Parquet fallback. Existing
corrupt or incompatible SQLite state fails closed. First explicit writes can import
compatible legacy metadata but retain its original file. The X index inside the
LLM root remains in the separate compressed history format; filename similarity
does not allow either backend to overwrite the other format. Deleted-resource
records, saved prompts, and Agent discovery caches are outside this migration.

See [media SQLite storage](MEDIA_SQLITE_STORAGE.md) for the migration, benchmark,
storage-accounting, and rollback boundaries.

## LLM history persistence

`local_store/llm/<source>/history.sqlite3` is each provider's canonical text store.
Copilot's directory and coverage evidence use `legacy-catalog.sqlite3` and
`sync-state.sqlite3`; the LLM-root media index uses `.cache_catalog.sqlite3`.
`resource_persistence.py` dispatches neutral `read_resource_rows` and
`write_resource_rows_atomic` calls by format. A missing SQLite path may read its
legacy Parquet counterpart without creating or changing files. An existing invalid
SQLite store fails closed; it must not be replaced by a legacy fallback silently.
Media catalogs outside the LLM root, Agent discovery, and saved prompts retain their
existing formats and ownership boundaries.

`llm_sqlite.py` stores Zstandard-compressed Arrow IPC payloads in 32 buckets
selected by a stable SHA-256 of each conversation ID. Every payload includes an
explicit original row ordinal. The original ordinals and exact Arrow validation
schema preserve duplicates, provider-specific provenance, and complete export order. New writes
use storage format version 3; version 2 JSON payloads remain readable through the
same public APIs. `conversation_groups`
maps conversation IDs to `row_groups` through primary-key lookups. A detail or
message lookup decompresses its matching bucket and filters that bucket's rows.
`llm_history_index.py` derives compact compressed JSON session summaries for overview
navigation without decoding transcript bodies. Summary version 2 retains metadata
only and omits message-body previews. These summaries are projections, not another
source of truth.

The indexed browser path preserves the existing session, project, metadata overlay,
ordering, and pagination contracts. Text search and the dedicated Zhihu grouping
path still use full-history processing. Full exports necessarily decode the complete
archive. SQLite uses `DELETE` journal mode and `synchronous=FULL`, with transactional
updates to changed buckets. Snapshot callers still prepare all input rows; changed
global ordinals can cause additional buckets to be rewritten. This design targets
interactive local access and storage density; it does not claim optimal performance
for every workload. The LLM migration excludes both the WeChat archive
(`messaging/wechat/history.sqlite3`) and its separate live capture store
(`messaging/wechat_live/capture.sqlite3`).

The loopback recall summary reads one account from the live store. SQLite progress checks
and per-notice checks share a one-second budget. On timeout the route returns HTTP 503
without partial counts. The panel clears stale values and retries while the page is visible.

The offline Gemini Takeout importer uses the same typed SQLite payload and browser summaries.
Its preview distinguishes canonical SQLite authority from a read-only Parquet baseline;
publication compares both identities and retains an exact backup in the baseline's own format.
Version 2 import receipts bind both formats. Legacy version 1 receipts recover only their
original Parquet publication and never silently adopt an independently migrated SQLite file.
Fresh SQLite temporary files receive the verified owner-only POSIX mode or native Windows DACL
before transcript bytes are written.

## Application layers

- `app/core/config.py`: runtime defaults, persisted settings, paths, and input normalization.
- `app/core/state.py`: thread-safe task snapshots and cache-summary hydration.
- `app/core/service.py`: X Likes collection and yt-dlp orchestration.
- `app/core/cache_service_support.py`: provider-neutral Cache worker startup, queued and
  cooperative stop, logging context, bounded status errors, and post-task shadow-backup
  completion. Provider services retain their own pipelines, result handling, and user-facing copy.
- `app/core/cache_task_coordinator.py` and `app/core/job_lock.py`: admission, the arrival-order
  queue, and cross-process exclusion for concurrent cache tasks; see
  [Cache task admission and queue](#cache-task-admission-and-queue).
- `app/core/grok_service.py` and `app/core/chatgpt_service.py`: background sync lifecycle and
  stop signaling. Each source registers one worker per content mode.
- `app/core/grok_history.py` and `app/core/grok_history_service.py`: authenticated Grok Text
  API traversal, normalized message persistence, and the independent Grok Text worker.
- `app/core/copilot_history.py`, `copilot_history_store.py`, `copilot_sync_state.py`,
  and `copilot_history_service.py`: authenticated Microsoft Copilot all-chats
  cursor traversal, ordered rendered transcript capture, isolated transactional SQLite persistence, and
  the text-only worker. Safari uses the existing exclusive browser lease. Unknown
  source times stay empty; failed, interrupted, or shorter captures cannot replace
  a prior session. An empty provider `syncState` establishes exhaustion of the
  current catalog; it cannot establish coverage of separate legacy Copilot or Bing
  history surfaces. Successful synchronization also requires every discovered
  session to be processed without failure.
  A separate `llm/copilot/sync-state.sqlite3` manifest keeps this evidence across
  restarts, without inferring completeness from the archive size. Missing legacy
  evidence remains unverified. Local resources consumes `llm/copilot/history.sqlite3`
  through the common history reader. The v1.43.1 real acceptance traversed two
  current-catalog pages containing 17 unique sessions, read two sessions with four
  messages, and was deliberately stopped. The durable 17-session, 74-message archive
  stayed unchanged. The additional source is the existing macOS Edge sidebar at
  `copilot.microsoft.com/chats/<short-id>`. Its 357 visible titles were preserved.
  Nineteen verified native HTTP catalog responses then supplied 377 physical records
  and 357 distinct provider IDs. `copilot_legacy_catalog.py` preserves these in a
  separate typed `llm/copilot/legacy-catalog.sqlite3`, including original observations
  and response hashes. Its metadata timestamps are not message dates; derived
  conversation URLs are explicitly labeled. Cached response enumeration does not
  prove current cursor exhaustion. Application v1.43.2 reads this evidence on sync
  and hydration: current-web collection continues, but it cannot claim full history
  while legacy coverage is unverified. An invalid saved catalog also remains partial.
  `copilot_legacy_recovery.py` provides an explicit, default-preview importer for
  validated native copied transcripts; it never manufactures messages from titles.
  No legacy message rows have been imported. The only retained nonempty native
  history response contains two messages for sidebar entry 1; eleven empty history
  responses are preserved as observations, not proof of deletion.
  A transport follow-up aligns only `eligibility`, `hostContext`, and
  `sessionID` from merged route `store` and successful query `storePatch` values with
  the observed frontend headers, including exact `X-Client-Eligibility` and
  `x-host-context` names. It reads no authentication tokens or cookies; real
  acceptance of that addition is pending. See [Cache handoff](CACHE_HANDOFF.md#live-acceptance-and-unresolved-legacy-coverage-21-oct-2026)
  for the evidence and preserved official exports.
- `app/core/zhihu_answers.py`: strict Zhihu profile normalization, authenticated same-origin API
  traversal, answer normalization, stable-snapshot verification, and the bounded newest-answer
  read shared by the formal cache.
- `app/core/zhihu_history.py` and `app/core/zhihu_history_service.py`: signed-in vote-up activity
  traversal, optional complete or newest-answer answerer collection, cumulative formal text-history
  persistence, and the ordinary Zhihu Cache worker.
- `app/core/codex_history.py` and `app/core/codex_history_service.py`: read-only local
  Codex transcript import and its independent text-only Cache worker. Explicit user
  and assistant message records are cumulatively merged into `llm/codex/history.sqlite3`;
  webpage ChatGPT history, browser sessions, and source transcripts remain separate.
- `app/core/scraper.py` and `app/core/browser_sessions.py`: X timeline discovery and browser
  session probing for Chrome, Edge, and Safari.
- `app/core/macos_applescript.py`: one lazy, process-local AppleScript worker shared by Safari
  reads and media transfers. Its AppKit activation policy prohibits Dock presentation and
  activation; the worker verifies the resulting policy instead of the setter's return value,
  because macOS 27 starts `osascript` prohibited and reports re-setting it as a failure. Anonymous pipes carry serialized, identified requests and bounded responses;
  the transport deadline covers writes and reads. Timeout or malformed output kills and reaps
  only this worker without replaying the request. The Safari layer retains its existing
  transient-error retry policy and disables retries for native input. Application exit closes
  the worker; browser-window ownership stays in `safari_automation.py`.
- `app/core/downloader.py`, `app/core/grok_downloader.py`, and
  `app/core/chatgpt_downloader.py`: source-specific cache acquisition, recovery state, and
  content validation.
- `app/core/chatgpt_history_merge.py`: pure preservation merges used by an explicitly
  guarded ChatGPT recovery store. Existing rows remain unchanged; conflicting bodies
  receive deterministic local variant keys. The adjacent `history-preservation.json`
  enables this mode, blocks title replacement, and fails closed on invalid guard data.
- `app/core/chatgpt_agent_sources.py`: authenticated browser-mediated catalogs of the 20 most
  recent root ChatGPT sessions, projects, and project sessions for the Agent sidebar. Its Agent
  bootstrap combines ChatGPT readiness and root-catalog collection in one owned Chromium or Safari
  context.
- `app/core/agent_session_sources.py`: the provider-neutral Agent session and Project adapter;
  it maps ChatGPT Projects, Gemini Notebooks, Grok Projects, and Claude Projects into one URL and
  source contract. Gemini, Grok, and Claude catalogs can collect through one owned Chromium or
  macOS Safari context. Safari Gemini is catalog-only; Claude source discovery reads rendered
  links only. All providers share the Parquet cache boundary.
- `app/core/agent_source_cache.py`: the shared typed Parquet catalog for Agent recent sessions,
  Projects, and Project sessions. Its cache key isolates provider, browser, source kind, and
  Project URL, while atomic replacement preserves the other providers' entries.
- `app/core/agent_access_security.py`: the Agent password resolver, constant-time password
  comparison, and loopback/private-network request boundary. Environment credentials override
  the validated private `network-access.json` beside local settings; `config.py` uses that same
  explicit file for the persisted LAN bind. It never enters `CrawlConfig` or settings API payloads.
  The Web gate uses an independent `agentic_context_session` cookie with `HttpOnly` and
  `SameSite=Strict`, and clears previous session content after successful authentication.
- `app/core/computer_use_agent.py`: the Agent run loop - selected ChatGPT, Gemini, Grok, or Claude
  Web session targets, runtime-discovered ChatGPT effort selection, confirmed interrupted-session
  continuation, and mandatory bodycheck ordering. It composes the slices below and keeps thin
  compatibility wrappers for the names it owned before they moved.
- `app/core/agent/platform_catalog.py`: which providers, models, browsers, and host URLs exist.
  This is data, so the domain facade reads it directly instead of loading the run loop.
- `app/core/agent/browser_transport.py`: host browser launch and login handoff, including Windows
  profile selection and project-debug-profile reuse. The Agent facade exports this transport
  directly without loading the run loop.
- `app/core/browser_executables.py`: neutral host executable discovery shared by the Agent
  transport, browser-session login, and project debug-browser launcher. Those callers depend on
  this leaf in one direction; the leaf imports neither browser orchestration nor the Agent package.
- `app/core/browser_host.py`: neutral macOS frontmost-application capture and conditional restore
  used by browser-session launch and the Agent run loop. `computer_use_agent` retains compatibility
  wrappers, while browser-session launch depends directly on this leaf without importing the run
  loop.
- `app/core/agent/action_protocol.py`: parsing one JSON controller action out of a model response
  and rendering one final action. Pure text transformation with no browser or workspace dependency.
- `app/core/agent/context_package.py`: bounded Markdown context assembly for a fresh conversation.
  It reads a `ContextPackageSettings` protocol, not the whole settings dataclass.
- `app/core/token_usage.py`: provider-neutral, cached token estimation shared by the Browser Agent
  and Tunnel activity reporting, without either side importing the other's orchestration runtime.
- `app/core/workspace/controller.py`: the action protocol executed inside one project root, plus
  the public `WorkspaceAccess` capability surface in `workspace/capabilities.py`. Anchored
  read-receipt deletion, project path confinement, and the approved-command policy live here,
  once, for both the Browser Agent and the Tunnel.
- `app/core/cache_catalog.py` and `app/core/local_media_browser.py`: durable local indexes,
  media discovery, secure path resolution, deletion tombstones, and restoration.
- `app/core/resource_persistence.py` and `app/core/history_rows.py`: ordered provider-specific
  validation schemas, format-aware persistence, and pure conversation-row partitioning, comparison, and
  deterministic ordering. Provider stores retain their distinct replace, merge, and save timing.
- `app/core/logging_setup.py`: process-wide JSON-line logging.
- `app/web/app.py`: the composition root. It configures Flask, builds the services, installs the
  application-wide request hooks and security headers, coordinates one idempotent shutdown, and
  registers the route blueprints. It contains no domain request handling.
- `app/web/agent_routes.py`, `tunnel_routes.py`, `jury_routes.py`, `cache_routes.py`,
  `iphone_routes.py`, `local_resource_routes.py`, and `settings_routes.py`: one blueprint per
  surface. Each receives a small typed context of the collaborators it actually uses.
- `app/web/presentation.py`: pure transformations from stored data into what a template or JSON
  response shows. `app/web/form_config.py` parses the shared configuration form, and
  `app/web/config_store.py` holds the one mutable crawl configuration the route modules share.
- `app/web/templates/` and `app/web/static/`: templates, style tokens, and first-party JavaScript.

Web routes may orchestrate core services and present serialized state. Core modules must not
depend on templates or browser DOM details. Source-specific automation belongs at a browser or
transport boundary, while durable cache and state rules stay in core modules.

## iPhone runtime

The `/iphone` page is the third Agent mode. `iphone_routes.py` requires the existing Agent
request gate, a loopback request, and enabled external operations before any device access.
`create_app()` injects one idle `IPhoneService` into that blueprint and the ChatGPT Tunnel.
The service constructs the vendored macOS runtime only on an admitted device call; merely
rendering the page or discovering the conditional Tunnel catalog does not probe a phone.

`app/core/iphone/` owns the WDA HTTP client, observation and action controller, preview, app
discovery, and explicit setup jobs. The local page and standalone stdio MCP server share the
private state directory and cross-process `operation.lock`; a Tunnel call uses the same service
and lock. Web application shutdown closes its owned preview/client without stopping an owned WDA
start job that another client may reuse. The Tunnel grant is process-local and resets on restart.
See [iPhone control](IPHONE.md) for setup and [the Tunnel extension](#secure-mcp-tunnel-coding-backend)
for the separate phone and project authority boundaries.

## Browser Jury

The Agent domain facade also exports `JuryService`. `jury.py` owns evidence-convergent, durable,
multi-provider deliberations, while `jury_browser.py` owns one authenticated browser conversation
per juror per question. Edge and Chrome admit all four providers. macOS Safari admits ChatGPT, Grok, and Gemini under one
shared Safari context with one task-owned window and one tab per juror, plus same-thread sequential
submission against each round's frozen evidence packet. Safari rejects Claude; Claude remains
optional on Edge and Chrome. A durable Safari ownership record prevents a restarted process from
opening another task window while the preceding window still exists or an earlier creation remains
transport-uncertain. Browser-owning services share one idempotent shutdown coordinator; Jury
shutdown closes admission and drains active account checks before returning. No Safari path falls
back to Edge. The Jury uses no workspace
controller or Terminal checks. Every review
pass consumes a frozen prior-pass packet; consensus requires explicit agreement on one exact
candidate, not merely matching labels. A deterministic parsed-evidence signature includes each
source URL and its stated support, while ignoring arbitrary candidate-ID churn. It ends stable
disagreement; monotonic wall-clock and serialized-record boundaries prevent an unbounded provider
run without a user-selected turn count. User Stop and internal browser shutdown use separate
signals, so one atomic terminal outcome cannot be overwritten during owned-context cleanup. See
[Jury](JURY.md) for persistence, session identity, failure handling, and verification.

## Optional Beta experiments

`app/web/beta.py` registers optional experiment pages from an immutable catalog.
`create_app(beta_enabled=False)` or `AGENTIC_CONTEXT_BETA_ENABLED=0` removes its routes and Dock
entry. `beta_experiments` selects a subset by ID; an empty subset removes the module. The default
catalog has six entries and `/beta` still renders the first, Idea Collision. The only shared
template change is its conditional Dock entry before Settings, including the fifth-slot active
indicator.

`beta.html` reuses the application shell and Settings navigation styles. Its CSS is scoped under
`.beta-page`. All six experiments are pure browser tools: their script lazily imports
`beta/engines.mjs`, processes only pasted text or explicit file imports, and stores draft fields
under `agenticcontext:beta:v1:draft:<experiment-id>` in `sessionStorage`. Their page routes remain
GET-only and have no service or durable-storage dependency.

## OpenAI Site tools and Agent Optimization boundary

The top-level human pages include `_agent_optimization.html` through the shared sidebar bootstrap.
The project adapter renders one registry-derived, project-convention manifest; the byte-identical
shared runtime in `app/web/static/agent-optimization.js` validates the manifest and conditionally
registers three OpenAI Site tools through `document.modelContext.registerTool`.

The v1 tools expose only bounded capability metadata, bounded current-page metadata, and navigation
to a manifest-owned same-origin route. They do not read cached records or settings values, invoke a
Cache lifecycle route, submit an Agent prompt, authorize a terminal command, or mutate persisted
data. The Agent password unlock template is outside the registration surface. If the WebMCP API is
absent or the page is inside an iframe, registration is a no-op and the normal UI remains complete.

The cross-project naming, schema, result envelope, effects, security, evaluation, and promotion
rules live in `/Users/lightwing/Desktop/shared_docs/SHARED_AGENT_OPTIMIZATION.md`. Project-specific routes and
evidence live in [AGENT_OPTIMIZATION.md](AGENT_OPTIMIZATION.md).

## Secure MCP Tunnel coding backend

`app/core/tunnel_mcp.py` owns the shared coding-backend MCP contract. The authenticated
provider paths are:

```text
ChatGPT -> OpenAI Secure MCP Tunnel -> loopback /mcp ---------+
                                                               |
Gemini -> public HTTPS -> OAuth 2.1 -> /mcp/gemini -----------+
                                                               v
  TunnelMcpService (provider attribution, closed-schema validation, project resolution)
  -> ProjectRegistry -> one registered project (id -> canonical root, writable flag)
  -> that project's WorkspaceAccess or read-only Git inspection
  -> confined filesystem, Git inspection, and approved checks
```

The OpenAI transport remains a supervised `tunnel-client` process with a per-start loopback
bearer. Gemini does not reuse the OpenAI Tunnel ID, API key, control plane, bearer, or process.
`app/core/gemini_tunnel.py` owns an independent private credential record and a minimal static
OAuth client authority with exact issuer, resource, scope, redirect URI, and PKCE S256 checks. The
record is enforced as mode `0600` on POSIX; a Windows deployment relies on and must verify the ACL
of the current user's settings directory.
The Gemini resource is the configured public origin plus `/mcp/gemini`. Its protected-resource
and authorization-server metadata are published on that same origin; Dynamic Client Registration
is intentionally not advertised, so Gemini's Advanced features fields receive the generated client
ID and secret. Provisioning that high-entropy pair into one chosen Custom App is the local
operator's explicit pre-authorization of the static confidential client. Authorization codes,
access tokens, and rotating refresh tokens are digest-tracked only in process memory, so a process
restart invalidates every outstanding grant without rotating the saved client credentials.

The public hostname is a second fail-closed request boundary, not public access to the Flask
console. Only the two protected-resource metadata paths, authorization-server metadata,
`/oauth/authorize`, `/oauth/token`, and `/mcp/gemini` are admitted when the exact configured Host
arrives from the loopback reverse proxy. Every other path on that Host returns 404. The local
Agent UI and its APIs retain the existing loopback/private-network and signed-session controls.
The reverse proxy is a separate mandatory boundary: it must forward only those six paths, set the
origin Host to the configured public hostname, and return its own 404 for every other path. This
prevents a Host-rewriting proxy mistake from turning a loopback request into public access to the
local control plane.
The client secret and signing key never enter templates, initial JSON, status snapshots, URLs, or
logs; the local copy endpoint releases one value only after an explicit authenticated click.
Copying the client secret does not authorize a callback. Instead, the first complete valid OAuth
request is held in process memory for 10 minutes and its exact callback URI is shown only in the
authenticated local Agent UI. Approve or Deny resolves that exact request; one approval is bound to
the complete client, resource, scope, PKCE challenge, redirect URI, and state values and is consumed
when one code is issued. The decision also carries an opaque per-request review identity, so a
stale UI cannot approve a replacement request after expiry or configuration rotation. No
undocumented consumer callback hostname is assumed. The first approved complete redirect URI is
then pinned for that process. OAuth and MCP request streams have
parser-enforced byte ceilings, including requests without a Content-Length header.

Gemini and ChatGPT share the 14 project tools documented in [OPERATIONS.md](OPERATIONS.md).
One discovers the current project and 13 require a project, including three that manage
durable checks. ChatGPT also exposes four read-only WeChat archive tools for a default total
of 18. Gemini cannot discover or call those four tools. Runtime selection remains server-side.
Callers do not select an adaptive or full-operator runtime and no public schema contains a runtime
selector. Tool names returned by `tools/list` are resolved by the same dispatcher table, so
removed compatibility names are neither advertised nor callable. Every call is validated against
its published closed schema before dispatch (`validate_closed_schema` in the capability
registry), so an undeclared or mistyped field fails instead of being ignored.

On macOS the local `/iphone` page can explicitly enable fifteen additional `pua_` tools for
ChatGPT. `TunnelMcpService` receives the same lazy `IPhoneService` used by that page. Its catalog
and instructions are queried without constructing a phone runtime or probing hardware. The grant
is off by default, lasts only for the current application process, and is checked together with
the external-operations switch on every catalog read and every call. Gemini never receives this
extension. Reconnect or refresh the ChatGPT tool catalog after changing the local switch; an older
cached catalog cannot bypass the execution-time grant check.

The phone is a separate host capability: enabling it neither selects a project nor grants file
access, and existing project identities, write grants, and controller checks remain unchanged.
Phone arguments follow the original closed iPhone schema and do not accept project or runtime
selectors. Calls first pass the existing ChatGPT bearer admission and then the local iPhone grant;
the shared runtime serializes phone actions through its existing `operation.lock`. Revocation
blocks subsequent admissions; an already admitted action may finish. Setup, signing, download,
build, start, and stop remain on the local page: `pua_setup` and `pua_doctor` are absent from this
catalog, and Tunnel READY forces `recover=false`. Callers verify READY before operating the phone
and use the local page for runtime recovery.

The service returns native MCP text and image blocks after removing host image paths. Screenshots
are not serialized into text or duplicated as structured output. Tunnel activity records the phone
tool, provider, timing, and success while keeping app queries, typed text, observations, and image
bytes out of activity targets and application logs. Text-token accounting uses the text blocks;
it does not estimate image tokens. Offline coverage is in `tests/test_iphone_tunnel.py`.

Authority boundary. `app/core/tunnel_projects.py` owns the project registry, which is the maximum
set of local projects and permissions available to either Tunnel provider. A project is an
identity (`[A-Za-z][A-Za-z0-9._-]{0,63}`, matched exactly) mapped to one canonical root and an
explicit `writable` flag; its authority fingerprint also binds the root directory's native
filesystem identity, so replacing a directory at the same path changes the project identity.
Identifiers are never interpreted as paths, and neither a page selection nor a directory's
location can grant write authority. The registry rejects overlapping roots, the filesystem root,
and the home folder, and a structurally invalid registry fails closed. A syntactically valid
registration whose root is temporarily absent remains in discovery as unavailable without hiding
other usable projects; resolution still refuses every filesystem action for that project until its
root exists and its native identity is bound. When no registry file exists, the Agent's selected
workspace is offered as one unregistered compatibility project only when it is itself a Git
work-tree root; a parent folder such as the Desktop never becomes an implicit project. This
fallback retains its existing writable authority, but the page does not present it as registered
or enable the kickoff prompt until the folder is explicitly registered.

The local Tunnel page checks every registered project by default. Its concise checkbox list
persists a preferred discovery subset and exactly one current project within that subset for the
task prompt. Both are stored separately from the registry with a monotonically increasing
compare-and-swap revision. Changing a checkbox changes discovery preference, not registry
authority or a project's write permission: an explicit call may still name any registered project,
and unregistering is the revocation action. An unavailable or removed current project does
not silently redirect an existing task to another registered project. Explicit removal of the
current registration chooses the next remaining registration as the new current project, with
availability checked before kickoff. The
`Add project folder` control retains the host-native folder chooser, starting at
`Path.home() / "Desktop"` when present or the current user's home directory otherwise. This
dynamic path is only a browsing start. Choosing a canonical path that exactly matches a registered
root makes it current; choosing a new nonoverlapping root registers it as writable and makes it
current. Existing registry permissions are unchanged.
Project registration, switching, removal, and rollback share an owner-only cross-process
file lock. MCP project resolution and current-project discovery take that lock for their
short registry reads, so tools cannot adopt a registration before its selection save commits.
Reconnection occurs after the transaction releases the lock.

The project-less, read-only `current_project` tool returns the current project's id, identity,
permission, availability, and selection revision, the checked ids in the
`selected_project_ids` field, and bounded records for the other registry-authorized projects;
it does not disclose host paths. `project_overview` resolves one explicit configured id and returns
its identity; every subsequent project-scoped tool requires both that id and the returned
`project_identity`, failing closed if the registry mapping or authority changed. A page selection
made later therefore cannot
silently redirect an existing task, while an explicit request may still consult another registered
read-only reference project. The ChatGPT onboarding prompt remains one precise template for the
project chosen in the inline selector. That selector changes the local kickoff target without
changing the server's current project. An explicit folder selection or registration retargets
the kickoff prompt only after the server confirms the current project, identity, and selection
revision; choosing the already-current folder also retargets a different local kickoff choice.
Background polls preserve a valid local target, and every retarget retains the editable task
body. During a server-side switch, the prompt structure remains visible and its copy/open
actions stay disabled until the confirmed prompt is ready. A
read-only project rejects every mutating tool before the filesystem is touched, and its workspace
access is also created read-only. Model paths must be project-relative; absolute and `~` paths are
refused before resolution, and the workspace confinement, symlink, ignored-directory, and
credential-file rules then apply to
the selected root. Each project keeps its own workspace binding, so read receipts, SHA-256 guards,
edit generations, and verification evidence never cross projects, and a re-registered or replaced
root rebinds a fresh workspace. A request that detects root replacement fails as `project_changed`;
it is never replayed automatically against the replacement. ChatGPT and Gemini are two
authenticated transports for the same local
operator authority: they intentionally share that project binding and serialize mutations under
the same per-project lock. Provider attribution is recorded on active and recent calls, but it is
not a model-supplied tool argument and never enters a public tool schema. The bounded
20-call history is independent of the cumulative call count. Gemini status computes a new
credential generation from its call-id and completed-call baselines: older records and calls
already active during rotation cannot supply current activity or token usage. An admission
check under the Gemini gateway lock rejects a rotated credential before each JSON-RPC
item, including notifications and malformed requests. POST body parse errors and size
errors, empty or oversized JSON-RPC batches, and the GET method response recheck the
same generation while producing their early responses. Metadata dispatch holds that
lock while producing its result; tool activity rechecks atomically at admission without
holding the lock during workspace execution. A revoked single item receives a bearer
challenge. If rotation occurs partway through a JSON-RPC batch, completed responses are
retained in a 200 batch response; valid remaining request IDs receive per-item unauthorized
errors, malformed remaining items receive invalid-request errors, valid notifications stay
silent, and no later item executes.
After the tokenizer becomes
available, `recent_usage` counts complete calls in a new recovery window; older unknown
records remain in the history but are excluded and identified by window metadata. A
recovered window with no completed calls stays unavailable rather than reporting zero.
The ChatGPT status also exposes `cumulative_usage`, which sums known completed tool-text
estimates independently of bounded history. The aggregate counts are atomically saved as an
owner-only JSON file in the Tunnel runtime root and restored across normal service restarts.
A neighboring owner-only file lock serializes independent service instances; each writer
rereads the saved aggregate and merges its unsaved calls before replacement, retaining the
higher validated baseline if a lower snapshot appeared on disk. The aggregate contains
no project identity, tool text, or credentials. Invalid or inaccessible
records are kept and make the metric unavailable rather than silently resetting it. A write
failure cannot fail a tool call and hides the unsaved total until a later save succeeds. The
UI can display a labeled lower bound when some calls cannot be estimated without dropping a
large completed call when that record leaves `recent_calls`. Gemini's credential-generation-
scoped `recent_usage` remains separate from this saved ChatGPT value.
Instruction discovery is project-scoped: `project_overview` lists
root instruction files and nested `AGENTS.md` files inside the project, excluding any nested
directory that is its own Git repository.

Git inspection. `app/core/tunnel_git.py` runs one trusted `git` executable directly with
`GIT_OPTIONAL_LOCKS=0`, no pager or color, `GIT_CEILING_DIRECTORIES` set to the root's parent
(so a non-Git project never inspects an enclosing repository), fsmonitor disabled, and
`--no-ext-diff --no-textconv` so repository configuration cannot run programs. Output is read
with a hard byte cap. `show_changes` returns path-scoped status and staged/unstaged stats while
withholding protected path names from every model-visible summary. When
`include_patch` is true, it returns the requested staged or unstaged unified patch under a
60,000-character response budget, reports truncation, and withholds credential and
controller-internal file segments. Untracked files remain visible in status; Git does not emit
a unified patch for them until they are tracked.

Verification. `run_check` uses the controller's bounded approved-command policy and runs no shell.
For a command that can exceed one MCP request, `start_check` launches the same approved command in
a bounded detached runner, `observe_check` retrieves status and bounded output, and `stop_check`
cancels it using recorded process identity. Durable metadata distinguishes running, terminal, and
unknown-after-restart outcomes, deduplicates a repeated start, and remains tied to the exact
project identity. A successful synchronous or observed background command counts as verification
only when its captured workspace fingerprint still matches; a command that changed the workspace,
or code changed after the check, does not count. Terminal reconciliation is persisted and ordered:
re-observing an older failed job cannot withdraw a newer pass, while a persisted successful job is
revalidated against the current fingerprint before it is reported as current. `review_changes` is
the non-mutating final gate and
requires current verification evidence after the latest edit or observed workspace change.
Approved checks are trusted project code, not a hermetic security sandbox: they execute as the
AgenticContext service account and can use that account's ambient filesystem and network access.
The MCP bridge confines command selection, arguments, working directory, output, duration, and
process cleanup, but operators must register only trusted projects and checks.

Concurrency. Mutations, synchronous checks, and final review for one project run under that
project's lock in arrival order, preserving edit-generation and verification ordering. Different
projects do not block each other. Read-only filesystem/Git observation and durable-check status do
not wait behind a long synchronous check; their filesystem results still carry hashes and explicit
partial-failure state instead of implying a stable snapshot.

The coding catalog is static for one Python process. The optional iPhone catalog follows
the explicit local grant described above. The server advertises `tools.listChanged=false`,
so clients must request the catalog again after a grant change. Source-level catalog changes
become live only after the AgenticContext service reloads that module; a Tunnel reconnect is
transport lifecycle only. For coding tools, transport-added routing metadata is ignored before
closed-schema validation and can never select the project or action; every other undeclared
argument is rejected. Phone tools validate their original closed schemas.
Clients that cache discovered tools must fetch a fresh `tools/list` after reconnecting to the
reloaded server; ChatGPT exposes that rescan through the app Refresh/Scan Tools action.
WebCodex Desktop, a DMG application, GUI helper processes, and desktop IPC are not on this
runtime path and are not required for any MCP coding operation.

## Agent capability and recovery boundary

`app/core/agent/capability_registry.py` is the single application registry for Agent Actions,
including their schemas and controller handler identifiers, bounded page observations, WebMCP
tools, and human-page navigation. Core execution resolves controller actions and observation names
through that registry, while the manifest adapter derives both public groups and WebMCP definitions
from it. This keeps browser discovery, local controller dispatch, and page-observation naming from
drifting into separate lists without granting WebMCP direct access to the Agent control plane.

`app/core/agent/browser_acceptance.py` owns the local Web-UI acceptance boundary. It starts a task-owned loopback-only static preview process on an OS-selected free port (or one explicitly requested non-protected port), rejects non-loopback, credentialed, file, and unowned-port targets, serves no sensitive/ignored path or symlink, launches a clean unauthenticated Chromium context with no user-data directory, blocks non-local browser requests, and verifies fixed desktop and narrow viewports. Evidence is bounded to declarative assertion results, bounded console/page errors, viewport metadata, and size-capped task-runtime screenshot/trace references. The controller closes only the owned browser/context/process tree and deletes incomplete task artifacts on Stop, timeout, assertion setup failure, or controller exception. The ordinary signed-in provider browser/profile path is intentionally not reused for this capability.

`app/core/agent/event_chain.py` owns the durable run-local event chain. The Agent service creates a
new `run_id`, persists `run.started`, and appends ordered action, observation, verification,
bodycheck, lifecycle/page observations, interruption, recovery, and terminal events. It stores
bounded metadata rather than prompt, provider response, source, command, or page content.
An Action executes only after its `action.requested` event is durably appended, and another provider
message is sent only after the resulting observation is durable. Provider exchanges add content-free
`prepared`, `commit_attempted`, `delivered`, `response_received`, `response_consumed`, and
`completed` checkpoints with a random exchange ID, sequence, and SHA-256 identities. Chromium
ChatGPT marks delivery only after the exact new user turn is visible in the same canonical
conversation. Other Chromium providers derive their visible turn-receipt marker from the exchange
ID, and the outbound digest covers the exact message including that marker. A failed `fsync`
degrades the chain and stops later side effects. The append boundary refuses a new event before the
bounded JSONL line limit, so one process cannot persist a chain that the next process will reject as
oversized. Unsupported or malformed delivery-checkpoint types degrade to `unknown` and disable
automatic continuation instead of breaking service startup.
`ComputerUseAgentService.doctor()` and the `/api/agent/doctor` routes consume the same chain summary
to offer an event timeline and explicit recovery actions. Recovery never retries the original
external prompt implicitly; a user-selected continuation may send only the fixed continuation
request after a persisted conversation-binding proof succeeds.

## Agent execution-session selection

The Agent execution selector persists a separate session ID for each browser/provider route.
An explicit `unknown_agent_session` status response recovers to `new` without submitting a prompt.
Route changes invalidate pending response epochs and restore only the target route's selection.
Unsent drafts for an unallocated new session remain in page memory, keyed by browser/provider
scope and execution session ID; changing routes restores that route's draft without sending it or
copying it into another route. When an existing task snapshot is displayed, a direct sidebar
browser or provider change carries the current unsent draft into the selected route so the source
selection cannot destroy text the user is still editing. Neither path submits the draft
automatically, and drafts are not persisted across a page reload.

Runtime preferences use a serialized, full-snapshot outbox rather than independent field writes.
Each same-tab browser session owns a sessionStorage-scoped client identifier and monotonic revision;
the newest unsent snapshot is
kept in same-tab session storage and replayed before the first status, browser-session, route, or
source request after reload. The backend ignores an older revision from the same client. A pending
snapshot is restored only when its operating system, browser, provider, workspace, and exact
provider-owned model still exist in the rendered option contract; an invalid or retired model is
discarded without changing hidden inputs or entering a retry loop. Page exit makes one best-effort
beacon or keepalive delivery, while a later document remains responsible for replaying an
unacknowledged snapshot. The revision gate is process-local and Duplicate Tab may copy both values,
so this is not a durable cross-tab transaction.

`AgentSessionPool.catalog()` and atomic admission share the same capacity predicate. The frontend
uses `can_start` to gate Ask, while the locked backend remains authoritative if capacity changes
between polling and submission. A worker with a recorded run cannot be reassigned to a different
browser or provider. A stale status snapshot can still lead to a legitimate HTTP 409; it is not
proof that the admission rules differ.
For an unallocated new session, the frontend presents `start_blocked_reason` as a visible Waiting
state and exposes the same reason through the disabled Ask control. The draft remains editable and
the ordinary status poll enables Ask after the admission condition clears.
Admission also gives overlapping workspace roots one write-capable owner. Directory identity,
resolved aliases, and conservative lexical parent/child roots participate in that decision. The
admitted root identity is fixed and handed through the worker to the controller before context or
browser startup. Each later admission refreshes an active root's ancestor device/inode chain against
that fixed root; a rebound, missing, or otherwise unverifiable active path blocks new writers.
Read-only sessions may run beside readers or one writer. Durable compute metadata records the same
root identity and is scanned under explicit bounds; an active overlapping job blocks another writer,
while malformed or unreadable job metadata fails admission closed. Read-only inspection remains
available.

## Durable compute-job boundary

`app/core/agent/compute_jobs.py` is a separate execution plane for 12-hour-class genetic,
evolutionary, Bayesian, and other local optimization workers. `job_start`, `job_status`, and
`job_stop` are registry-owned Agent Actions, but they do not pass through `run`, its 1,800-second
verification timeout, its allowlist, or its workspace fingerprint. The existing verification and
bodycheck gates remain authoritative for source edits.

A job starts only when `.agenticContext-compute.json` uniquely names a workspace-relative regular
Python entrypoint and pins its current SHA-256. The controller accepts no shell string or arbitrary
argument vector. It stable-reads the approved entrypoint and bounded JSON config, fsyncs those exact
bytes into a private staging directory, and atomically publishes the complete task-owned runtime
directory before spawning a worker. The worker revalidates both runtime snapshots and executes the
entrypoint snapshot through the fixed `--config`, `--job-runtime`, and optional `--resume` protocol.
It also strips the inherited environment to a small non-secret allowlist. Replacing the live source
after approval therefore cannot change the entrypoint bytes selected for that job.
On macOS, the detached optimizer is also launched through `/usr/bin/sandbox-exec` with `network*`
and `process-fork` denied, so approved code cannot open a download or other network socket and must
remain single-process. Thread-level concurrency remains available.
The Windows path does not currently apply an equivalent OS-level network-denying sandbox profile;
the worker runs with the current user's permissions.

Runtime metadata, progress, checkpoints, results, and rolling logs live below the external Agent
runtime root in `compute-jobs/<workspace-hash>/<job-id>/`; they never live in the selected source
workspace. A 128-bit unpredictable `job_id`, stable idempotency key, request fingerprint, PID birth
identity, and a one-active-job scan prevent ordinary duplicate submission and PID-reuse termination.
A persistent workspace-bucket lock covers reconciliation, idempotency and active-job admission,
staging, atomic publication, and directory fsync. It composes an in-process mutex with POSIX
`flock` or Windows `msvcrt` byte locking so independent manager instances cannot publish competing
jobs for the same workspace.
Launcher and worker updates use a cross-process metadata lock, monotonic revision, and an ownership
handshake so a stale launcher snapshot cannot overwrite a terminal worker result. A published
`starting` record without a committed PID remains fail-closed after its bounded handshake window;
it is not guessed stale while a detached worker may still exist. On startup or status inspection,
active records are reconciled with the live wrapper and child identities. Missing workers become
`interrupted` only after the child containment record is also clear, and jobs are never resubmitted
automatically.
While a job is active, the same Web controller refuses file mutations, deletion, and verification
commands. Read-only inspection and `bodycheck` remain available so the provider can report the
durable job ID and current state without waiting for a long optimizer to finish.

The detached worker owns the approved maximum runtime, capped at 24 hours, and remains alive after
the provider turn or browser session ends. Before its launch gate opens, the approved child enters a
Windows Job Object, a verified Linux cgroup v2, or the macOS no-fork sandbox and dedicated process
group. Linux refuses to execute the entrypoint when a writable cgroup v2 with `cgroup.kill` cannot be
created and verified; macOS refuses when `/usr/bin/sandbox-exec` is unavailable. A bounded scan for
the exact inherited job marker remains an anomaly detector, but it is not accepted as the
containment receipt because child code can replace its environment. Linux skips process environments
that the kernel denies permission to read; the verified cgroup and process-group boundaries remain
mandatory. A portable reader thread drains
output, and the worker publishes a terminal state only after the platform containment boundary is
proved empty. Timeout, explicit Stop, and an otherwise successful script that leaves descendants all
clear that containment first. On macOS, a job-scoped
`caffeinate -i -w <worker-pid>` assertion follows the worker rather than the Web Agent turn. It exits
with the worker and is also identity-checked during terminal-state reconciliation. The project does
not currently inhibit Windows idle sleep for the equivalent task. Windows Job Objects provide the
process-tree lifecycle boundary, but they do not provide the macOS network-denying sandbox. Service
exit deliberately does not stop an active compute job.

## Responsive application-shell contract

The browser shell has two independent responsive boundaries. Content enters its compact phone
layout at `600 px` and below. The sidebar enters a fixed overlay at `900 px` and below, which
covers current iPad portrait widths without forcing tablet content into the phone layout.

`style.css` publishes both semantic values as CSS custom properties. `responsive.js` reads those
tokens and is the only first-party JavaScript module allowed to construct width-based media
queries. The templates load it before the sidebar bootstrap, which applies the stored
`cachelikes:sidebar-open` session state or defaults a new overlay session to collapsed. The main
sidebar controller owns the open and collapsed classes, `aria-expanded`, sidebar inertness, and
the backdrop's `hidden`, `aria-hidden`, inert, and tab-index states.

In overlay mode, safe-area-aware fixed geometry keeps the sidebar and toggle inside the viewport.
The backdrop sits below the sidebar, dock, and toggle. A global `[hidden]` rule makes hidden state
authoritative over responsive display rules, while closed sidebar and backdrop states also disable
pointer events explicitly.

## Chinese language presentation boundary

Every document shell loads `language-rendering.js`. The boundary annotator never rewrites text
or Unicode code points; it only marks untagged Han-containing controls and dynamic content as
`lang="zh-CN"` so macOS and browser font selection use the intended Simplified Chinese context.

All source values remain byte-for-byte stable: form controls, URLs, `data-*` attributes, JSON,
code-like content, and explicitly tagged `lang` boundaries are untouched. This is a display
context fix for macOS glyph selection, not a Simplified-to-Traditional conversion layer.

## Source flows

### X Likes cache

```text
authenticated X browser session
  -> scraper collects canonical liked-post URLs
  -> CacheLikesService schedules bounded workers
  -> yt-dlp downloads media using the selected browser cookies
  -> local_store/x/ and its durable cache catalog
```

The service deduplicates URLs, respects a cooperative stop request, is admitted through the
shared cache task coordinator, and records the resulting summary in `TaskState`.

### Cache task admission and queue

```text
Start for one source and content mode
  -> CooperativeCacheWorker._start_worker -> CacheTaskCoordinator.submit
       resources: task:<source>:<mode>, browser:<id> when exclusive, store:<name> when shared
  -> every resource free  -> pass the gate, take one lock file per resource, start the thread
  -> a resource is busy   -> TaskState phase "queued"; arrival-order queue
  -> a task finishes      -> release its locks, start every queued task that is now unblocked
```

Every source and content mode is one task with its own `TaskState`, worker, and lock, so
X media and ChatGPT text, or the Text and Media modes of one source, are started, queued,
stopped, and reported independently. Tasks that need different resources run together. A
task whose resource is held waits behind its holder and behind earlier waiters for the same
resource, then starts without another request. Stop removes a queued task; a running task
still stops cooperatively.

Two kinds of resource are exclusive. Safari is one, because Safari automation leases a single
task-owned window; on Windows, Edge and Chrome are too, because a running browser locks its
cookies and tasks attach to one project profile over CDP. On macOS, Edge and Chrome tasks each
clone the profile and run together. The X liked-text history is a shared store: an X Text task
and a Safari X Media task both write it, so they take turns even in different browsers.

Each resource is also a `local_store/.cache_task.<resource>.lock` file, which keeps a second
application process off the same task, browser, or store. `local_store/.cache_task.lock` is
the gate: a starting task passes through it, and a maintenance step holds it for its whole
run and proceeds only when no resource lock is held. That step is a manual shadow backup or
the ChatGPT history cleanup command. A post-task shadow backup uses the same rule: it runs at
once when its task is the only one, and is otherwise deferred until the last task finishes. A
task submitted during a backup waits in the queue.

A targeted refresh from Local resources passes `allow_queue=False`: its page waits for the
result, so it is refused with the reason instead of waiting behind a long task.

### Grok media cache

```text
authenticated Grok browser session
  -> GrokDownloadService
  -> catalog, manifest, and work queue
  -> validated media files in local_store/media/grok/
```

The Grok downloader persists catalog, resumable download-manifest, and work-queue state. A
rebuild verifies local media rather than trusting filenames alone. Snapshot and reset helpers
resolve their default cache directory at call time so tests can safely redirect it.

### Grok Text cache

```text
authenticated Edge session cloned into an isolated Chromium context
  -> paginated /rest/app-chat/conversations API
  -> response-node tree and batched load-responses API
  -> GrokHistoryStore
  -> local_store/llm/grok/history.sqlite3
```

Grok Text is deliberately separate from the Grok media runtime. Conversation pagination
uses `nextPageToken` as the next request's `pageToken`; the visible sidebar is not a
complete history source. Each response ID is stable within its conversation, so the
store uses `<conversation-id>:<response-id>` as the message key and atomically replaces
one conversation at a time. See [CACHE_HANDOFF.md](CACHE_HANDOFF.md) for the operator
workflow and recovery rules.

### Formal Zhihu text cache

```text
selected Edge or Chrome profile cloned into an isolated Chromium context
  -> authenticated /api/v4/me identity check
  -> blank input: paginated MEMBER_VOTEUP_ANSWER activity targets
  -> answerer URL: paginated /api/v4/members/<token>/answers records
  -> isolated answer-body HTML, portable Markdown, and allowlisted source links
  -> cumulative transactional local_store/llm/zhihu/history.sqlite3 merge
  -> Local resources source=zhihu
```

The current-account endpoint is the authority for default-mode identity; no profile token is
hardcoded. Activity entries are filtered by exact verb and target type, then deduplicated by stable
answer ID. The collector validates every next cursor, bounds response/page/content volume, and
rechecks the first activity page before publication. Author mode uses the shared strict
complete-list pagination and provider-gap verification.

The formal liked-answer collector retains an excerpt and source link when an individual activity
target does not expose a body; one unavailable historical answer cannot discard an otherwise
complete cumulative run. The formal store uses the shared text-history logical columns with one
answer per conversation. `content_text` is a structure-preserving Markdown translation and
`content_html` is canonical semantic HTML selected from the narrowest supported provider answer-body
root. Reward, edit, vote, comment, and other page chrome never enter either field. Local resources
normalizes legacy rich rows again, then applies the shared HTML allowlist at the final render boundary.
Fallback and lazy-loader copies of one image inside a figure collapse to one single-line local SVG
placeholder; no provider image URL is assigned to a rendered media source, and no remote image
binary is downloaded. Original answer, question, answerer, embedded HTTP(S) anchors, and remote
Zhihu image URLs remain available in `source_links`.
Zhihu-only session indexes replace the generic message count with the literal answerer and omit the
redundant Source column, answer ID, Projects metric, and Clear filters action. The sidebar's
Answerer select is derived from unique cached author labels. The validated `answerer` query value
filters the message set before session aggregation, metrics, search, sorting, neighbor selection,
and pagination; non-Zhihu requests discard it. Each one-answer detail uses its literal author label
instead of Role and renders without the generic collapsed-message cap. Merges are cumulative across
default and answerer modes.

The answerer detail's `Update latest answers from Zhihu` action starts the same worker in a bounded
`author-latest` mode. `browser-session-actions.js` posts the session's cached profile URL to
`POST /api/browser/zhihu/answerer/refresh` in the Cache blueprint. The route applies the external-
operations and Safari-conflict guards, validates the URL with `normalize_zhihu_profile_url` through
the providers facade, and starts the shared `ZhihuHistoryService` with `author_url` and
`latest_only=True`; a running task or held cache lock returns HTTP 409. `sync_zhihu_history` then calls
`collect_zhihu_latest_answers`, which follows the newest-first cursor with the same validation, bounds,
and repeated-page rejection as the complete collector, but stops after the first page whose answers
are all already cached (the cache's answer IDs come from `ZhihuHistoryStore.answer_ids`). It ignores the
provider total, so it skips the newest-page recheck and gap enumeration, publishes no unavailable count,
and returns a cumulative-merge input rather than a snapshot; the merge, atomic save, and readback are
unchanged. The script polls `GET /api/zhihu/status`, reads `added`, `changed`, and
`available_answers` (the newest answers read) from the finished snapshot's `performance_metrics`, and
reloads the page with `answerer_*` query values that render a one-time banner before being removed
from the address bar. Only `added` leads the banner: a row Zhihu re-serves with different markup,
such as another image host, is counted as refreshed and qualifies the already-cached count. The
action is rendered only for Zhihu answerer details, so the shared session drawer keeps three actions
for every other source.

LLM text (ChatGPT, Gemini, Grok, and Claude) in Local resources reads as conversation cards
rather than a numbered table, both in a single-session detail and in the ungrouped message list.
Each card carries the role, message number, timestamp, and the complete rendered Markdown body
without the collapsed-message cap. Source links wrap as compact `Source N` chips in the card
footer, so a message with dozens of citations no longer stacks one link per row. The card list is
the text view's only scroll owner. Zhihu answers keep the answerer table described above.

### WeChat human-message archives

`wechat_archive.py` imports verified, gzip-compressed JSONL text archives into a private
SQLite snapshot at `local_store/messaging/wechat/history.sqlite3`. Format adapters normalize
native iOS and exported records. Verified account IDs must match their archive-directory hashes;
unconfirmed sources remain independent partitions. Conversation and message keys include the
source partition, so identical display names, peer IDs, or overlapping exports never merge.
Checksums, decoded sizes, and catalog row counts are verified before atomic publication.
The private `exclusions.json` sidecar beside the snapshot preserves user-directed source
exclusions across full imports. Matching partitions are skipped before reading source metadata
or payloads; their declared row counts remain part of catalog reconciliation. A malformed policy
fails closed and preserves the previous snapshot. Existing excluded records must be physically
removed from the current index as a separate, verified source-scoped correction.

The existing `query_chat_history` entrypoint dispatches WeChat to `wechat_history_browser.py`.
That adapter reuses the shared page/session/message contracts with optional messaging context.
Queries enforce account and conversation-type scope for both details and exports, and paginate
directly in read-only SQLite. Passive page reads never import archives or download media.
The saved-view reader runs one conversation worker and one list and search worker under a shared
task and result budget. Conversation timeline reads validate the requested scope and can
reuse completed global proofs. List pages recheck published conversation-count proofs before
and after reading. A successful Mac recovery bank validation writes an owner-private,
authenticated receipt for the exact bank, input identities, reader code, and runtime. An
unchanged receipt allows a restart to reuse the whole-bank proof. Conversation binding and
shadow checks still run at their original scope. The contact registry is checked once per
published file identity. A conversation search computes the matching IDs once for its rows,
pagination, and totals.
The Web layer continues to use the storage facade. Its Local resources source registry includes
WeChat without adding a Cache execution page or media/prompt source.

On macOS, a per-conversation refresh stages its recovery bank in the operating system's
private user temporary directory so desktop sync does not keep the candidate open. The
temporary directory must be on the archive volume. Publication still verifies the closed
candidate and current archive identities before an atomic replacement.

Native quoted app cards may retain a bounded `app_card_metadata` projection from
their own explicit embedded XML envelope. Only literal title, public-account
name, application name and their exact source paths are admitted; URLs, media
credentials and article bodies are excluded. This remains quote evidence under
the parent message's authenticated account, room and native-row identity. It does
not create an independently recovered original message or assert media availability.
An exact retained original must agree with the embedded card before labels merge.
Same-row parser repairs may add only missing card metadata, preserve the original
reply, reference identity and clocks, and retain the prior projection in the
existing semantic-revision journal.

`wechat_payments.py` retains bounded native payment-card copy and projects its type and
currency without asserting settlement, claim state, balances, or undocumented numeric units.
Ordinary, forwarded, and quoted payment envelopes share schema 1 display fields and exact
generated-text validation. Forwarded and quoted payments remain Type 49 references rather than
acquiring a plain-text Type 1 identity. Only explicit payment fields establish CNY or HKD;
bare yen/dollar symbols, missing currency, and conflicting markers remain unknown. A complete
regional provider tuple can identify a transfer carried under legacy subtype 2001 without
rewriting its stored red-packet-family schema or exported prefix. The payment-copy adapter
verifies the exact retained text before resolving known provider fields through the keyed
`ui_i18n.py` locale catalog. Simplified and Traditional Chinese provider labels share the
English UI copy; ordinary, forwarded, and quoted cards use the same adapter. Only complete,
field-scoped provider templates are localized. Amounts and participant names remain literal
parameters, and unknown currency is not reclassified. Memo and greeting fields remain literal,
including the greeting appended to a recognized notification. Translated provider duplicates
collapse without merging messages or discarding distinct freeform fields. The presentation
prefix follows the verified kind, including the regional transfer correction. Native sender,
time and IDs, independent account partitions, source observations, and raw exports remain.

Payment cards reuse the existing message and resource-row layout. The four currency-specific
glyphs are byte-identical Worthward SVGs; unknown currency uses neutral transfer/gift glyphs.
Cards expose no payment links, claim buttons, file access, or media downloads. Completeness
receipts count payment-message observations separately from financial transactions and distinguish
decoded payment coverage from still-compressed source frames of unknown subtype.

`wechat_shared_storage.py` provides optional exact-body interning for independently verified
native accounts in the same group or a reciprocal private conversation. Private scopes require
exactly two distinct verified owners, each recorded as the other conversation's native peer;
one-sided, self-chat, unclassified, and mixed-kind scopes are rejected. The original 14-column
`messages` interface becomes a
strictly validated SQL view over `message_storage` and immutable `shared_message_bodies`.
Every account observation retains its original ID, conversation, order, direction, sender,
timestamp, provenance, and quality flags. Identical body bytes and their casefolded search
prefix are stored once; account-specific search suffixes remain separate. Equal bodies do not
establish the same sending event. Different bodies, clocks, and missing records remain intact;
neither account is presumed to contain the other. Non-prefix search material stays inline.
Logical inserts remain inline until the next explicit compaction; updates detach only the
changed observation. Native/export append guards protect both physical tables and the logical
interface. Scoped logical row digests must remain equal before publication.

Disjoint scopes can share one staged publication. Batch validation rejects overlapping
conversation IDs before mutation, and a savepoint rolls every scope back together. Accounting
compares the selected physical inline text/search suffix bytes and the global pool before and
after, charging newly pooled bodies once. `incremental_payload_bytes_saved` is the actual
payload reduction for this run; legacy `payload_bytes_saved` remains a theoretical within-scope
comparison and must not be added across runs. Existing group-pool reuse by private records is
included without counting the previous group savings again.

`wechat_shared_storage_publish.py` stages same-volume APFS clones, verifies exact rollback
database hashes, rejects active journals or changed inputs, and publishes only after integrity
and logical-content checks. Already-current local resource/media pins may be rebound to the
identical logical history; stale, linked, or cloud-only indexes are preserved without upgrading
their status. Rollback copies and receipts are retained. Payload-byte reductions exclude
SQLite overhead, rollback retention, filesystem allocation, and any eventual VACUUM. No
filesystem space is reported reclaimed by this operation. Receipts separately record logical
file-size and allocated-byte observations; APFS clone block sharing prevents their sum from
proving a net volume-space benefit while rollback copies remain.

`wechat_contacts.py` supplies a standard contact object for every utterance through the separate,
read-only `contacts.sqlite3` sidecar. Canonical keys hash the exact native internal username,
namespace, and realm. OpenIM requires its application realm; unqualified observations remain
source-scoped. A contact denotes a WeChat identity, not an inferred real-world person. Account
owners and speakers share this identity vocabulary without merging the source-account partitions.
Nicknames, public aliases, account-specific remarks, and room display names remain versioned
observations with source, snapshot, owner, and room scope. The original message author label stays
unchanged. Representative global names do not establish a historical name-validity period.

`wechat_display_names.py` projects local viewing names from verified canonical contacts.
Its default account gate requires the exact native owner key, iOS partition hash,
and verified archive status. A corroborated export inherits the same viewing name
only when its exact owner/key matches an independently accepted native account row
in the current result. A nickname or source label never establishes that link.
Owner proof is independent of a local naming preference. The page adapter exposes
one dropdown option per proven canonical account key, preferring the native row
and its original label when no local alias exists. It retains every source row in `messaging.accounts`
for provenance and source counts. List and detail labels share the projection;
source labels, preferences, account identifiers, message keys, and database bytes
remain unchanged.

Account-option grouping also accepts independently corroborated export owners without
an iOS anchor. That narrow gate requires the exact full owner/key, an explicitly
corroborated status, and a valid non-iOS source partition and account identifier.
It does not authorize a local viewing alias or upgrade the export to native evidence.
The native source remains the preferred representative; equal-proof exports retain
their stable source ordering. The source-separated account rows and every complementary
message remain available through the shared account filter. Labels, suffixes, or raw
text length never establish identity or justify discarding a source.
The Account sources metric counts the selected account's retained source partitions,
not its single dropdown option, so a primary export and completion remain two sources.

The private schema-1 `messaging/wechat/display_names.json` preference also accepts
`hidden_account_sources`, an optional list of exact source partition IDs. This
affects only the account dropdown projection; it never creates an ingestion exclusion
or changes records, account identities, source counts, search, or exports. Invalid
visibility lists fail open without discarding valid viewing names. An old link to
a hidden source retains one selected, hidden, enabled native option so subsequent
form submissions preserve the source filter. The shared select adapter forwards
that hidden state to its menu and excludes it from keyboard candidates. A visible
source with the same proven account key remains selectable. Removing the preference
restores navigation without reimporting any data.

Sender bindings require native identifier evidence. Ambiguous export identifiers, database-local
numeric IDs, MD5 location hashes, and exporter placeholders are not global contact keys. Missing
identity produces a message-specific provisional object rather than one shared unknown person.
Optional per-message corroboration requires exact source/message scope, body SHA-256, timestamp,
and original record ID. Conflicting or stale evidence leaves the utterance unresolved. These
bindings identify a speaker without assigning an unknown export owner's account. Page reads batch
contact lookup, reuse neutral profiles, and bound displayed observations; `query_observations`
paginates the complete name history. Neither browsing nor identity enrichment rewrites messages.

Verified speaker names link to `/browser/wechat/contacts/<contact_id>` in the same tab.
`wechat_contact_analysis.py` aggregates only occurrences accepted by the existing sender
resolver, including scoped native/export identifiers and exact per-message proofs. Names alone
never establish a match. System notices and resource placeholders are excluded. Account keys,
conversations, original author labels, and source locators remain independent; overlapping
exports remain separate occurrences rather than being deduplicated by text.

Default conversation and contact views prefer a proven iPhone or iPad observation
over its matching HTML observation. `wechat_source_precedence.py` shares the
source-order rule between both projections: distinct, uniquely matched messages
inside one exact source second may have different device order. A cross-second
order inversion starts a separately verified run instead of rejecting every match
in the conversation. Each run retains its existing minimum corroborating anchors,
verified account, peer, author, exact body, clock, native event and ambiguity gates.
HTML-only messages and unresolved conflicts remain visible. No local message ID,
display name or text match alone establishes event identity.

Contact index v1.15 pins the shared precedence rule; conversation proof v1.6 pins
the same dependency. Previously complete v1.14 contact references can be replayed
without rescanning authors or discarding existing reviewed and forwarded links.
This applies to every contact and conversation using the shared projections,
including their default exports and source-message navigation. Source occurrences
remain available explicitly; neither raw archive rows nor original provenance is
deleted by the display preference.

An explicit same-person declaration in private `contact_merges.json` can aggregate
multiple verified platform contacts into one selected contact-analysis page. The
declaration records its user-confirmed authority, target, member contact IDs, and
confirmation receipt. It never rewrites native contacts, sender bindings, source
accounts, or message bodies. Native contact caches remain independent; a separate
person cache unions their reference metadata and existing evidence-backed statement
groups. Equal names, matching text, and unknown clocks do not establish additional
identity or event equivalence. The optional `wechat_contact_forwarded_copies.py`
operation groups text copies only when explicitly invoked for a reversible display
projection. Canonical contact-index construction does not invoke it; cache replay
restores its journal before rechecking strict packet, original-event, and reviewed
source proofs. The declaration digest and source revision pin that
cache, pagination, search, and CSV export. Old member-page links redirect to the
selected target while retaining the local conversation return destination.

Native quote references retain both observed author/chat field arrangements as
candidate hints. A room-valued `source_sender_id` with a native `source_chat_id`
can describe the replying author rather than the quoted author. Contact analysis
therefore requires a unique original server ID in the same verified source scope,
matching original text and a valid preceding native clock, before counting that
quote as a person's statement. The check also applies when the quote already has
a clock. Missing originals, ambiguous matches, and bounded recovery leave the
quotation in its source conversation but exclude its unverified personal claim.
Recovery budgets are independent per source conversation. Nested references use
their enclosing source conversation, never the receiving room. Source fields and
source clocks remain unchanged, and derived exclusions retain reversible reference
metadata. Contact indexes pin the embedded-parser and recovery versions; compatible
cache upgrades preserve accepted source references while rechecking quoted authors.
`test_wechat_contact_quote_roles.py`, `test_wechat_contact_quote_role_integration.py`,
and `test_wechat_group_quote_attribution.py` cover this boundary, including immutable
evidence, cache migration, and independent conversation budgets.

`wechat_forwarded_clock_batch.py` inventories retained HTML and iPad forwarding
packets, assesses every HTML packet with unavailable text-child times, and records
an explicit recovered or unresolved outcome. Discovery signatures contain ordered
child IDs, native authors, and exact body hashes; they are candidate hints, never
identity authority. Assessment validates source accounts, snapshots, native record
IDs, locators, packet rendering, and every corresponding text leaf. Explicit
nontext resource positions can explain gaps between HTML and native text positions.
All valid native copies must agree on child clocks before one native pointer is
selected. A missing timezone cannot reconcile contradictory explicit instants.

`wechat_forwarded_clocks.py` resolves the resulting body-free pointers from
`messaging/wechat/forwarded_clock_links.sqlite3`. Once present, this catalog is the
sole runtime authority, including when it is invalid or empty; the legacy JSON
registry is considered only when the SQLite catalog is absent. Publication binds
the complete assessment receipt's SHA-256 and the archive file identity. Runtime
revalidates the archive identity and exact pinned HTML/native bytes. Complete
opaque-ID packets with at least three text leaves and two authors can cross
receiving accounts, rooms, or delivery times under that assessment proof. Shorter
or single-author packets require matching verified receiving context; direct
threads require the same verified participant pair. Decimal ordinal child IDs
require the same receiving event, at least three text leaves, and multiple authors.
These rules recover child clocks without asserting a shared parent delivery event
or inventing the original conversation. Unsupported structures remain unresolved.

Only unavailable HTML child clocks use a native child's own valid clock, preserving
its known offset or unknown timezone. Parent clocks, literal HTML source clocks,
bodies, and source identities remain unchanged. Conversation cards, contact sorting,
contact CSV, session CSV, and Markdown expose the same recovered child time.
Session exports retain the original parent and attach the proved packet's source
children; CSV keeps its three columns and Markdown discloses recovery provenance.
Derived contact proofs retain native pointers and source hashes. Compatible cache
upgrades revalidate links, and withdrawing a link restores the original unavailable
HTML child time. A new archive publication requires a new inventory and assessment;
stale, conflicting, or unsupported evidence never supplies a parent-time fallback.
See [Operations](OPERATIONS.md#recover-html-forwarded-child-clocks) for the CLI workflow.

`wechat_forwarded_authors.py` recovers missing embedded author identifiers only from
hash-pinned, complete native transcript copies. The local `forwarded_author_links.json`
registry contains parent identifiers and source hashes, not another copy of message bodies.
Both receiving accounts, snapshots, record locators, ordered opaque child identifiers,
literal bodies, and each child's own second-level clock must validate. Packets require at
least three text children and two explicit authors; conflicts, nested packets, resources,
missing clocks, and nickname-only matches remain unresolved. Source sender fields and
clocks are immutable. Conversation cards expose a derived identity proof, while contact
indexes attach each recovered occurrence to its already accepted native statement group.
Withdrawing or invalidating the pointer removes only those derived occurrences during an
incremental cache upgrade. Table, search, person associations, and CSV reuse the same proof.

The first request queues one bounded background build. Its private `contact_activity/` SQLite
cache stores message IDs and ordering/source metadata, not another copy of chat text. Warm
pagination fetches only the selected primary-key messages, and search stays within those
verified IDs. History/contact file identities pin the cache, input journal sidecars fail closed,
and atomic publication rejects changed inputs. A source link resolves the message's actual
timeline page before returning to its original account and conversation.

Large archives share sender positions in `archive_senders.sqlite3` and `mac_senders.sqlite3`
under `contact_activity/`. Each lookup belongs to one immutable source publication and
contains no message bodies. It locates candidate rows for the normal identity and
embedded-author checks. Small archives can use direct lookups. The local contact page
and CSV also resolve verified supplemental text and the current Live snapshot at read
time. The read-only MCP tools stay within published archive sources and retain individual
source occurrences.

For supplemental replies, the reader checks only the selected replacements against
their exact upstream rows. iPad additions also require checking potential matches at
the same time. A local read can sign the selected IDs and row digests in the private
browser cache. Reuse requires matching candidate sets, archive inputs, reader code,
conversation identity, and original row digests. A miss falls back to the ordinary
timeline checks. MCP can read these receipts but never publishes them.

Each completed contact index records the conversations where its primary HTML and
native observations overlap. Changes to other conversation proofs leave the contact
and any confirmed person view usable. Replacing or withdrawing a relevant proof
restores the original group memberships before applying the current evidence. Source
changes, rule changes, and changes to confirmed associations still invalidate their
dependent views.

Pending contact pages render the shared waiting modal open in the initial HTML. They do not
send an HTTP Refresh header. `wechat-contact-analysis.js` keeps one modal token and polls the
same URL with `Accept: application/json`; pending replies contain status only. Ready/error
replies reuse `_wechat_contact_analysis_content.html`, and the client replaces that content once
after checking the request generation and exact contact scope. Shared numeric, table, and
pagination adapters settle the result before the modal closes. Page exit aborts requests and
ends the waiting state; late JSON responses cannot overwrite a later page. Dismissed waiting
notifications retain unsubmitted search text, selection, focus, and scroll across completion.

An unreadable, cloud-only, or invalid contact-association registry fails closed as an
actionable `503/error` response, using the existing error fragment and ending polling.
It must never masquerade as a queued build or silently omit person associations.
A registry identity race or active source journal remains a retryable `202/indexing`
response. The request does not hydrate configuration or source archives implicitly.

The analysis view reuses the standard shell, metrics, search, select, pagination, and fixed-header
table. `wechat-contact-navigation.js` merges a scoped return checkpoint into the existing browser
history entry. Back navigation restores the exact URL, nested chat scroll position, open source
disclosures, and focus without creating a new tab or merging unrelated history state.

Contact headings rank retained nickname evidence before remarks, aliases, and source labels;
hash-ordered observation pagination must not promote a raw username above a readable nickname.
Explicit display overrides remain authoritative, while native identity keys stay unchanged.

Proven redundant Excel and HTML plain-text observations may be retired through
`wechat_derived_redundancy.py`, `wechat_derived_retirement.py`, and
`wechat_derived_publication.py`. A source-pinned plan requires a literal native group ID,
independently verified author, exact body, compatible second-level clock, unique native
server event, and at least three order-consistent anchors. Names, local export IDs, and
clock/text equality alone never authorize retirement. Unknown export owners and timezones
remain unknown. Quoted, forwarded, system, financial-card, resource, and unmatched records
stay outside this plain-text rule.

Only the proven derived rows leave the active history. Compact `derived_message_aliases`
retain original IDs, locators, source metadata, uncertainty, and proof hashes without another
body copy; old browser source links resolve to the retained native occurrence. Native rows
and unrelated exports remain unchanged. APFS candidates use bounded transactions with
fresh space checks before every batch. Compressed scoped rollback records live in the
OneDrive workstation, rather than another full history archive. Publication verifies and
rebinds only already-current resource pins after indexed membership checks; stale or cold
sidecars remain explicitly unvalidated. Row retirement alone does not prove reclaimed disk
space and does not run a full-database vacuum.

`_wechat_browser.html` and `browser-messaging.css` reuse the existing table, select, card,
collapse, theme, and pagination primitives. Sent/received messages branch by direction, group
messages retain speaker identities, and uncertain direction/type stays explicit. Text is escaped
plain text. Source details preserve account, archive, peer/sender IDs, original locators, clock
limitations, and message IDs. Unknown export clocks never acquire an invented timezone.

HTML forwarded components also reuse the existing default-closed transcript and message-row
macros. `wechat_forwarded.py` accepts only the existing resolver's exact source-proof result,
matching raw/projected component trees, the MesLocalID namespace, and the persisted recursive
export envelope with its primary-text SHA-256. Mixed native declarations and inconsistent
content remain literal. Source labels, individual HTML clocks, verified contact objects, and
recorded component order survive the projection; unknown clocks remain unknown. Presentation
paths identify embedded rows without inventing canonical messages or an unavailable immediate
forwarding hierarchy. The original parent text, provenance, account partition, search, counts,
and exports remain authoritative and unchanged.

The optional `resource_references.sqlite3` sidecar adds native image, video, voice, sticker,
file, and unresolved app-message occurrences without rewriting the text archive. Its messages
and conversations follow the same indexed column contracts. Read-only timeline views combine
both stores before searching, counting, sorting, paginating, or exporting. Account partitions
remain authoritative, including resource-only conversations and unresolved native table-hash
buckets. The sidecar pins the text archive's file identity and partition fingerprint; a changed
archive requires an explicit rebuild, with a visible stale-index notice rather than a silent
claim that resources are absent.

`wechat_secondary_completions.py` owns a derived
`secondary_message_completions.sqlite3` catalog. Format adapters feed existing native
message contracts into reusable sender, quoted-resource, and invitation evidence
strategies. Resource replacements require an exact original event and independently
bound native account to agree on peer, server ID, type, and compatible clock facts.
Missing authors may be completed; known conflicting authors remain unresolved.
Same-owner system additions reuse the existing native bank projection and its real
source clock. Cross-account invitations require exact primary text anchors and retain
the source viewer, typed participant roles, original template, and both device clocks.
Display names do not establish identity.

`wechat_resource_snapshot_adapter.py` resolves three retained legacy receipt shapes
through the pinned resource catalog and existing primary snapshot metadata. Exact
snapshot/source IDs, metadata and database hashes, and native account paths must agree.
The adapter preserves successful declarations and explicitly linked aliases, rejects
ambiguous links, and creates no snapshot or cloud read. Incremental replay can skip an
already retained exact witness while checking novel observations for mutually known
reply, author, reference, type, and clock conflicts. Missing detail remains unknown;
viewer labels do not establish identity or contradict a literal reply.

The completion catalog joins the final accepted SQL timeline before paging, search,
counts, exports, and quoted-original lookup. Shared message and resource macros render
its normalized results. Replacements apply only while the complete original row still
matches; a newer upstream recovery row wins. Existing invitation server IDs prevent
duplicate additions. Source history, resource catalogs, and native account boundaries
remain unchanged. Reader and contact-index fingerprints include this derived catalog.

`wechat_completion_selection.py` shares bounded candidate selection across runtime
attachment, compaction, and reviewed quote reconciliation. Batches of up to 256 IDs
use indexed upstream filters before applying the same 14-column `IS` comparison.
Notice membership retains only matching ID or conversation/server-ID keys, preserving
SQLite type and NULL semantics. Global and scoped readers use this same path without
building full-body covering indexes over the entire upstream timeline.

Staging streams sealed packets and retains each verified packet in an explicitly
incomplete candidate until final input checks succeed. Publication verifies every
projection again under the global repair and recovery-bank leases, then uses an atomic
replacement with compare-and-swap checks. Review-only compaction uses the same
upstream precedence predicate for both clone-and-vacuum and streaming output. The
streaming path writes only active projections into a new private catalog and encodes
JSON while copying, limiting temporary storage. Both paths retain pruning evidence
and validate source and output proofs before marking a candidate complete.
An unchanged full-source proof can be reused only in the validating process, keyed
by the complete source identity and primary pins. A new process replays the source
proof; saved observations are not a persistent validation attestation.

Reviewed quote reconciliation can restore a prior projection only when an exact
SHA-bound decision manifest links the current candidate to that source generation.
The retained witness must regenerate the byte-identical prior projection and pass
the same known-fact and upstream precedence checks. Omitted quote details remain
unknown; contradictory known facts remain quarantined. Reconciliation keeps the
historical conflict ledger and a separate decision manifest. It never edits the
published timeline or preserved source packets. Proof schema versions remain stable
across implementation-only changes.

Derived catalog copies use `wechat_completion_clone.py`: macOS retains the existing
mandatory APFS clone policy. Linux and Windows copy only validated completion catalogs
through a bounded, hash-checked stream into a private file, then atomically claim an
absent destination with a hard link. Source/temporary identity checks prevent racing
replacement and cleanup from touching another file. This adapter does not change raw
archive, history, or recovery-bank copying. Derived-file flushing uses a writable
handle on Windows and retains POSIX file and directory durability checks.

Review compaction can encode derived JSON cells through
`wechat_completion_json_codec.py`. Its closed, length-bound and SHA-256-bound zlib
frame restores the exact original text before proof validation or SQL JSON access.
Existing plain TEXT and NULL cells retain their behavior; compressed, decoded, and
cache allocations stay bounded. This storage adapter does not reserialize evidence
or change its canonical proof hash.

`wechat_macos_bank_v4_reader.py` preserves read compatibility with retained schema-4
banks. It verifies the closed schema, journal-inclusive payload digest, native event
identity, linked revision chain, and the supported monotonic quote, forwarded, app-label, and quoted-app-label
completion reasons. Earlier schema-3 banks retain their existing path.
This adapter does not introduce a reparse writer or accept unknown revision reasons.

`wechat_wcdb_compat.py` delegates only a missing local compression backend to the existing
compatible-interpreter resolver and a fixed local worker. Bounded stdin/stdout transport,
time limits, native and decoded hashes, and a bounded cache preserve the decoder's
existing framing and dictionary requirements. Plain cells stay in process; unavailable
dictionaries and malformed frames remain explicit gaps.

An explicit `stage_resource_catalog_refresh()` can instead reprove an existing resident
catalog against the current archive without reopening native databases or media. It streams
exact preserved database receipts and local event signatures, including corroborating source
observations, through a disk-backed anchor table. Events already present in the primary are
excluded; conflicting evidence rejects the candidate. Resource-only conversations retain their
verified account and peer scope. The candidate remains unpublished until an operator preserves
the previous catalog, verifies input identities and integrity, and atomically replaces it.
This refresh covers the existing catalog, not previously unindexed device backups. Native
server ID `"0"` means unavailable; it never establishes an event match on its own.

`stage_native_media_supplement()` can add explicitly audited metadata from a resident native
database. It requires independent primary observations of the exact snapshot, account,
database path, native file ID, and database digest, then verifies the full source file and
rereads only the recorded metadata columns. Same-account HTML containers can retain those
native primary observations without changing their existing routing. Supplemental events
retain their actual native account scope. Positive server IDs require matching time, type,
direction, and peer before deduplication; unavailable server IDs require exact source-file
and local-row evidence. Type 50 remains an `Other message`, and opaque Type 49 remains an
`App message`. Recorded status fields do not assert delivery. The primary archive and media
payloads remain unchanged. Future full refreshes reprove these independent primary receipts.

`stage_extended_native_resource_revalidation()` provides a bounded alternative for an
explicit conversation set. It revalidates previous covered rows as well as newly selected
scopes, so extending one conversation cannot discard another conversation's newer metadata.
An optional metadata-only supplement must agree with the native account, preserved database
digest, complete preservation manifest, and an exact current native text witness. Sealed
reads recheck the witness and source receipts without reopening cloud inputs. Exact native
event matches share one placeholder; independently proven clock variants remain separate.
The explicit publication helper retains a rollback, checks source identities under the
maintenance lock, and atomically replaces only the derived fallback. A supplemented scope
also pins the canonical catalog identity before taking precedence for that conversation.
Neither ordinary browsing nor this refresh changes the primary text archive or reads media
payload files. The existing resource bubbles, SVGs, Finder actions, and CSV transport are reused.

Session notices use the selected conversation's verified source scope. An HTML session does
not inherit an unrelated native catalog failure, while its own media-index failures remain
visible. Native sessions and global views retain applicable resource-index warnings. This
presentation scope does not change the source dependencies used by export or navigation.
HTML media membership checks first probe selected candidate IDs through the input timeline's
indexed branches, then reuse a small temporary ID table for duplicate counts and pagination.
They retain global ID membership semantics without scanning unrelated shared-body messages.

`wechat_resource_index.py` reads preserved native message and file-metadata databases, never
the media payload files. Main text records and their corroborating source observations are
excluded from placeholder output. File classification needs a known app subtype or coherent
FileBrowse metadata, not merely native message type 49. Unavailable compressed metadata stays
an `App message`; its filename, sender, and file kind are not invented. Input file identities
are checked before atomic publication, and the private sidecar uses owner-only permissions.
Rebuild it explicitly with:

```bash
python3 scripts/index_wechat_resources.py /path/to/preserved/snapshot \
  --local-store local_store --report /path/to/resource-index-report.json
```

`wechat_mac_resources.py` matches exact native account usernames to modern Mac account
directories, or the legacy native MD5 directory locator. Display names never establish a
mapping. Resolution uses bounded, account-scoped filesystem metadata only: exact checksum-name
locations, explicitly weaker unique filename/size candidates, relevant conversation/month
folders, or a missing state. Symlink escapes and cloud-only entries are rejected without
hydration. Unknown files retain SVG placeholders. The loopback-only Finder POST accepts a
stored reference ID, reloads the pinned source scope, and resolves the destination again;
browser-provided paths are ignored. It reuses the existing native file-manager adapters and
the application's shared cross-origin request guard. Resolved Mac paths stay out of HTML
and JSON responses. No Mac database decryption or media decoding is performed.

The separate `wechat_mac_refresh` service updates one existing private or group
conversation from locally configured Mac database keys. A loopback-only POST accepts
only the canonical session ID; the server resolves its account and native peer and
returns an opaque background-job status URL. Page rendering exposes only eligibility,
never keys or native paths. Official accounts and unclassified conversations are not
refresh targets. Keys remain in the existing owner-private host registry.

The refresh reader authenticates SQLCipher pages and committed WAL frames from a
stable main/WAL group snapshot, then queries a memory-only SQLite database. It does
not acquire keys, attach to WeChat, automate its UI, or retain attachment binaries.
The main-file cap is 2 GiB, matching the cipher reader; WAL and SHM caps remain
64 MiB and 16 MiB. Snapshots that may exceed the former 1 GiB boundary require a
conservative working-memory estimate within one quarter of detected physical RAM.
The estimate includes possible WAL growth, buffer copies, SHM and 512 MiB of
overhead. Unknown capacity rejects large reads. This capacity policy does not
measure currently free memory. Each read is also bounded by its admitted file size.
For 4,096-byte pages, SQLite's fixed lock-byte page is number 262,145. The reader
preserves that main-file page only when all 4,096 bytes are zero, rejects nonzero
contents and WAL frames targeting the page, and authenticates every content page.
The source proof reports physical and authenticated counts separately; only this
case adds `lock_byte_page_count=1` and `authenticated_content_pages=true`, while
`authenticated_pages=false` records that the physical reserved page has no HMAC.
Full SQLite integrity checking remains mandatory. Recovery bank `v1.3.0-codex.0`
accepts this closed proof extension and preserves schema-3 compatibility with
`v1.2.0-codex.0`, `v1.2.1-codex.0` and `v1.2.2-codex.0` banks.
The fixed position follows SQLite's [lock-byte page format](https://www.sqlite.org/fileformat.html#the_lock_byte_page).
Account, peer and existing archive anchors must satisfy the canonical recovery-bank
proof contract. The reader requires one exact authenticated `Name2Id` owner row;
its local row ID is source-specific. Account-binding schema 1 retains its fixed
row-2 contract. New schema-2 bindings retain the exact current owner row and two
cross-peer primary Type 1 witnesses, including a sent message from that exact row.
Existing two-local-anchor scope binding remains supported. Refresh comparison
projects only the selected conversation and keeps strict target-proof validation.
An authenticated shard with insufficient independent account witnesses raises a
distinct source-local error. Refresh marks that shard unavailable, closes it and
continues other independently bound shards with partial coverage. Invalid timelines,
owner mappings, configuration or source drift, cryptographic failures and cancellation
still abort publication. No account proof or unrelated-body search is substituted.
Publication reuses the existing staged bank and all-input identity
checks under the canonical cross-process publication lock. Missing keys, unsupported
or undecodable sources, and source races remain explicit partial or failure states;
one readable shard never establishes complete account coverage.
A supported host without `compression.zstd` delegates the same pipeline to a local
Python 3.14 or newer worker that passes the backend and pipeline probes. Workers
cannot delegate again. The fixed module, server-owned root and canonical session ID
define the command. Keys and message bodies never enter arguments or the bounded,
allowlisted status transport. Parent EOF and explicit
cancellation reach the final publication guard.

### ChatGPT image cache

```text
configured ChatGPT project or conversation URL
  -> ChatGPTDownloadService
  -> bounded parallel conversation workers with isolated Edge contexts
  -> original-image discovery, download claims, and catalog validation
  -> local_store/media/chatgpt/<project-name>/
```

Up to three workers scan conversations and download original image payloads concurrently. Each
worker owns its Playwright context and recycles its page after a bounded number of conversations;
recoverable page failures receive one retry. Catalog claims and atomic writes prevent duplicate
workers from corrupting the local index. Only image payloads that pass signature validation are
retained. The project name is sanitized before it becomes a cache path.

macOS Safari admits one task context, so it replaces the isolated contexts with tabs of its one
task-owned window. A single worker owns that window and, for direct project-index downloads only,
opens up to two more tabs and lets every tab draw from one shared queue. Each `SafariPage` holds
its own transfer lock and its own in-page transfer slot, and every poll and slice carries the
token of the request that started it, so an abandoned fetch or a tab whose position shifted can
never supply another transfer's bytes. A tab that cannot be opened is released and the remaining
tabs finish the queue. Session scans and prompt backfill are unchanged and stay on the primary tab.
Images that were complete before the run are reported as one batch and do not trigger a catalog
recount each.

The local visual-signature and dimension stage is separate from browser and network work. At
ChatGPT sync startup, entries that need visual hydration are read into bounded immutable image
payload batches. File sizes are checked before each read, and the parent flushes an existing batch
before reading a file that would exceed the payload budget. A file larger than the budget, or one
that changes during the bounded read, is analyzed directly by the parent and never enters a payload
batch. This is a hard bound on queued input payload bytes, not a claim about decoded-image RSS.
Batches below 64 images use the existing synchronous CPU path; larger batches may use a conservative
process budget discovered from logical or reliable physical CPU counts and memory. Workers return
analysis envelopes only, and the catalog remains the sole durable commit owner. A GPU adapter is
optional and not installed by the base requirements; an injected adapter must return every expected
identity, otherwise the whole batch is discarded and recomputed on CPU. GPU workers never write
media, catalog, or Parquet state.

### Gemini Text cache (Safari path, macOS-only)

```text
selected authenticated Safari session
  -> one standard task-owned background window
  -> Gemini virtualized conversation navigation
  -> same-origin conversation pages in the same tab
  -> selected response, ancestry, and timestamp validation through the root turn
  -> transactional local_store/llm/gemini/history.sqlite3 commit
  -> native window close with Safari window-ID verification
```

The Safari-specific flow is macOS-only. Safari contexts are serialized across processes. The worker never reuses the user's
current window, never creates a replacement after the user closes the owned window,
and never leaves a hidden or blank reusable shell. Window creation, session probes, and
X likes collection share this context so failure paths still run exact-window cleanup.
The context restores the user's previous frontmost application after Safari window work,
and JavaScript execution is bounded by a macOS-only AppleScript timeout. Safari Text reads the
conversation RPC without navigating to individual chats. It verifies the complete selected
branch before writing new text. Existing rendered rows, Takeout variants, and their keys remain
intact. A verified interior gap uses new message keys and source-time ordering for
session detail. A stopped or incomplete page cannot publish a partial conversation.
Three consecutive unreadable conversations stop the run and preserve its discovery checkpoint.
An explicit Safari Text recheck binds the worker to the SHA-256 digest of that recent
checkpoint and refreshes every listed session. A terminal multi-page suffix with a
missing root can only receive a read-only result. Two page sizes must produce the
same selected chain, every visible turn must already be represented, and earlier
dated history must be present locally. The completion summary reports this limitation.
The Windows path uses the Edge/Chromium controller and does not use a Safari window or
AppleScript. Its approved `.ps1` verification paths run through PowerShell, and
`taskkill /T /F` is used for process-tree cleanup where applicable.

### Local-media browser

`LocalMediaCatalog` reads the X, Grok, and ChatGPT cache trees and returns safe relative paths to
the Flask application. The browser route allows only readable supported media below the configured
cache root. Deleting an item moves it to a recoverable hidden browser-trash area and records a
tombstone; restoring it moves the retained preview back to its original safe path.

ChatGPT Media offers three views over the same filtered snapshot, selected by `session_view` and
`session_index` (the latter applies only to `view=media&source=chatgpt`):

- All resources (`session_view=0`) is the flat gallery, sorted by absolute generation time.
- Session View (`session_view=1`) shows one whole session per page, its images ordered by the sort
  filter, with sessions themselves ordered by their newest image (`paginate_chatgpt_sessions`).
- Sessions (`session_index=1`) is an index of every session, 24 per page, in which each session
  contributes only its newest work as a cover (`paginate_chatgpt_session_index`). Each summary
  carries the session's title, image count, latest capture time, and `detail_page`. The cover
  prefers the newest image that is still tracked, then any newest work, and falls back to a deleted
  preview only when nothing else remains. `sort` orders the sessions by that cover's time or by
  title. A cover links to Session View with both `session=<page key>` and `page=<detail_page>`.
  `session_page` remembers the index page for the detail view's semantic
  `secondary-button browser-session-back-link` anchor labeled `Back to all sessions`.

The flat gallery uses the same anchor labeled `All sessions` to enter the index. The index
does not render a link to itself; Session View remains available there for reverse navigation.

Both session views group by `_chatgpt_session_page_key`, which is strict per project and
conversation, so a branch conversation is its own session. The List and Grid dock is client-side
state shared by the gallery and the index (`cachelikes.browser.mediaView`), and the Local resources
dock memory carries `session_index` alongside the other filter names.

### Web Computer Use Agent

```text
selected local project
  -> provider-neutral recent session/Project catalog
  -> new or selected signed-in ChatGPT, Gemini, Grok, or Claude Web conversation
  -> bounded Markdown context package
  -> one JSON controller action at a time
  -> confined local read/change/check
  -> compact observation returned to the same conversation
  -> current bodycheck
  -> final Markdown result
  -> on an Edge and ChatGPT failure with an exact conversation URL:
       failed state retained
       explicit user handoff may open the same conversation in traditional Edge
       local file actions and bodycheck remain unfinished
  -> on a persisted interrupted Edge and ChatGPT run with binding proof:
       explicit Doctor continuation reuses the same conversation
       recorded permissions and effort policy are retained; context is not uploaded again
```

The web model never receives direct process or filesystem authority. The local controller resolves
every path below the selected project, separates explicit file actions from a restricted command
layer, bounds turns and output, and rejects final completion after an edit until bodycheck passes.
For a production run, the controller records a complete workspace fingerprint before constructing
the context bundle and repeats it immediately afterward. Drift or an incomplete scan stops the run
before any browser context opens, so the submitted bundle and the initial local evidence share one
stable task boundary.
Controller actions travel in fenced `json` code blocks, and the browser reader prefers the literal
code-block text so Markdown rendering cannot consume source-code punctuation before parsing.
The provider adapter validates each official root session, Project, or Project session before the
task; the selection is run-scoped and the default remains a new root session.
Gemini 3.1 Pro and 3.8 Flash use the same controller, permissions, session binding,
verification, and bodycheck flow as ChatGPT. The shared provider model registry supplies both
local choices; Pro remains the default and Flash is an explicit selection. Before transferring
context or a prompt, the Gemini adapter verifies the exact versioned primary label in the
trigger-owned menu and both the selected class and a visible localized selected marker
(English, Simplified Chinese, or Traditional Chinese). Missing versions or incomplete proof
stop the run without substituting another model. The menu is closed after verification.
These are Gemini Web choices, so access depends on the signed-in browser account; no API key
or separate API execution path is introduced.

For Gemini, Project-new binds a fresh transfer receipt to the selected Notebook route but does not
claim an independent provider-side subconversation identity.
Source discovery is persisted separately from message history through a three-level read-through
path: process memory, the shared Parquet catalog, and the authenticated browser collector. The
`/agent` source routes reuse a 15-minute entry by default and coalesce concurrent explicit refreshes
by cache key. Expired passive reads retain the last known entry without starting a background
collector; a first Agent bootstrap cache miss performs one bounded check. Project-session selection
is an explicit later operation and may serve an expired keyed entry while one coalesced quiet refresh
runs. The visible Agent refresh control uses `refresh=1` for an explicit synchronous browser
re-check. A failed refresh falls back to the last known entry and marks the response as stale; no
remote conversation messages are written by this catalog.
The ChatGPT `/agent` status route performs the account probe, dynamic model and complete live effort discovery,
and root source collection together in one owned browser context, returns both catalogs to the
page, and seeds the same source cache through its explicit `store` path. This keeps the status,
first-run effort selector, and Recent sessions selection on one browser opening; Project-session
loading remains isolated by its canonical Project URL key.
The Grok bootstrap uses the same strict visible-composer and authenticated-conversations contract
in one owned browser context. Edge and Chrome use the existing isolated Chromium profile path;
macOS Safari uses `SafariContext` plus credentialed same-origin page requests, exports no cookies,
and closes only its task-owned window. The weaker Cache `/files` signal is never an Agent-readiness
substitute.
Selected Grok session history keeps provider provenance, display data, and copy text separate. The
raw assistant message remains unchanged for diagnostics, while the provider adapter decodes each
bounded JSON string in the `cardAttachmentsJson` array. An inline
citation becomes structured display metadata only when the message contains the corresponding
`type="render_inline_citation"` Grok element and its strict `card_id` match has
`cardType="citation_card"` plus an HTTP(S) URL. Unmatched, malformed, or non-HTTP(S) attachments
cannot create a link.
One narrow compatibility rule removes a single-line provider prelude immediately before an exact
bold `「…」Session 更新` heading because Grok's native final DOM omits that raw-message prefix. The
rule does not cross a line break, and the original response remains available as provenance.
The answer renderer still parses Markdown with provider HTML disabled. It replaces only recognized
Grok citation tokens with escaped application-owned markup after Markdown parsing; raw
`<grok:render>` is never admitted as executable HTML. Legacy history without structured citation
metadata falls back without fabricating a destination. The Grok session-history cache contract is
versioned independently, so an incompatible contract invalidates only Grok `session-history`
entries, not recent-session, Project, other-provider, or formal Grok Text history data.
Agent answers own their response typography and overflow behavior: third-level headings, citation
chips, and scroll-contained tables are scoped to the answer surface. Worthward has no equivalent
Agent answer surface, so these rules are a product-specific candidate rather than a synchronized
shared component.
The Agent-scoped browser-session status route uses that same cache. Passive polling reuses the
cached bootstrap, including a bounded negative result; an explicit `refresh=1`, `true`, or `yes`
requests a synchronous fresh result. If an older collector already owns that cache key, the forced
request waits for it to release the flight and then performs a new serialized collection instead
of accepting the older result as its refresh. The forced result is stored last, while frontend
request revisions prevent the older browser response from replacing it on screen.
On Windows, an active Agent worker suppresses every live source/history/bootstrap collector for
the same Edge or Chrome debug browser. A macOS Safari Agent applies the same cache-or-busy behavior
because every owned Safari window is serialized through one Apple Events context. A cached entry is
returned without background refresh; a history miss returns an observable busy response, while
bootstrap and catalog misses remain `unprobed`. macOS Edge and Chrome keep their existing
isolated-context behavior.
Agent bootstrap checks use quiet, task-independent browser contexts. Edge and Chrome checks use
Chromium; ChatGPT source checks remain non-headless because its Cloudflare challenge rejects
headless clones with HTTP 403. Safari catalog checks for all four providers use the serialized
macOS Apple Events context. Full Safari Agent execution covers ChatGPT, Grok, and Claude; Gemini is
catalog-only and the backend execution gate rejects it before task admission. Its canonical route
and persisted preference remain valid, Ask stays disabled, and the selection is not silently
rewritten to Edge. Safari Grok and Claude turns carry visible controller receipts read through the
atomic provider turn snapshot; Safari ChatGPT keeps its count-and-text contract. Safari Claude fills
its hydrated ProseMirror editor with one `insertText` command, verifies a paragraph readback,
activates Send inside the composer container with one trusted Return, and reads the current model
label without switching it. Safari Jury is separate: ChatGPT, Grok, and Gemini share one owned
window with one tab per juror.

Safari credentialed page requests reject cross-origin targets and redirects before reading a
response. WebKit service-worker responses may omit `Response.url`; that empty field is accepted only
because the request target was already proven same-origin, fetch uses `redirect: "error"`, and
`response.redirected` is false. Any nonempty response URL is parsed and revalidated against the
current origin.

Trusted Safari mutations bind one visible, enabled, center-hit-tested DOM node to an unpredictable
marker. Immediately before a single native Return event, AppleScript rechecks the exact owned
window, tab, URL, document focus, marker, hit target, and absence of Safari sheets or accessibility
dialogs. A transport error after input becomes an uncertain outcome and is never retried; a failure
proved to occur before input fails closed without a cleanup activation. Focus restoration proceeds
only while Safari, the owned window, the original tab, and its document still retain focus. Grok
model selection requires the provider's checked-state and closed-trigger readback. Safari Stop uses
the same one-shot boundary against one unique semantic Stop control and performs read-only
generation-state confirmation rather than repeating an uncertain native event.

The serialized Safari context is mutually exclusive across workflows: a running or queued Safari
Cache task blocks Agent admission, judged by the browser the task was started with rather than the
saved selection, and an active Safari Agent task makes Cache admission fail before another window
or collector is started. While a Safari Cache task runs, a Cache page's account check is answered
without opening Safari, so a probe cannot take the context between that task's pages. Passive Agent catalogs and history serve cached or explicit busy/
unprobed results while a Safari Agent owns the context.
On macOS, silent probes and executing
Edge or Chrome task clones the selected profile into one normal, non-offscreen task-owned window so the user can
choose to inspect it through macOS window management without an automatic full-display takeover.
The launcher restores the prior foreground app if the browser took focus; macOS controls any Stage Manager
grouping. Chromium suppresses browser prompts and cleans the task-owned profile on exit. Stale
cleanup is restricted to abandoned application-prefixed temporary directories older than 24 hours;
the user's normal browser profile and unrelated temporary paths are not modified.
On Windows, the controller uses PowerShell-compatible paths and trusted PowerShell execution for
approved `.ps1` scripts. The Windows path has no OS-level sandbox equivalent to macOS
`sandbox-exec`, and `taskkill /T /F` remains process-tree cleanup rather than sandbox isolation.
The first successful Windows debug-browser launch initializes a persistent project profile under
`local_store/agent_browser_profile/<browser>`. After that marker exists, Agent browser launches
restart or reuse that profile and attach over CDP instead of returning to the daily-browser clone. Every
CDP caller for one browser holds a process-local reentrant lock through context cleanup. Lock
acquisition is bounded to five seconds, and the Windows Agent session pool admits one task so a
second worker cannot appear active while waiting for the same rendered browser. Edge and Chrome
have independent locks. This coordination assumes the supported single application process; it
does not coordinate multiple WSGI processes. Ordinary Cache launches remain clone-first, and
macOS never enters this persistent CDP path.
Traditional failure handoff does not reuse that writable clone. It records only the normalized
official conversation URL for the browser selected by the failed run; a normal Edge window opens
only after the user invokes the handoff action. That remote ChatGPT page never receives local
filesystem authority.
An interrupted continuation is eligible only when the persisted run records a confirmed provider
conversation binding in addition to a valid Edge and ChatGPT target, workspace, operating system,
permission state, and effort policy. A process failure before the first confirmed binding therefore
cannot cause Doctor to send a continuation message to a merely selected recent-session URL.
Any non-idle delivery checkpoint or `action.requested` event without a durable observation disables
continuation, except an explicitly selected provider-turn timeout with an exact `delivered` receipt,
exchange ID, and outbound SHA-256. That narrow recovery starts a new local worker in the recorded
conversation and sends a fixed continuation cue without resending the prior controller message or
re-uploading context. Raw tracebacks remain available only as collapsed Technical details inside
Doctor. The service never replays a local Action or continues automatically.

## Data ownership

| Location | Owner and purpose | Git policy |
| --- | --- | --- |
| `local_store/` | User media, source catalogs, queues, manifests, and deletion previews | Ignored except `.gitkeep` |
| `local_store/prompt/` | Snapshot-backed saved prompts retaining source pointers for traceability; a media prompt without cached text history keeps a content-derived key | Ignored except `.gitkeep` |
| `local_store/llm/zhihu/history.sqlite3` | Formal Zhihu answer text, rich-text source, and source links indexed by Local resources | Ignored |
| `local_store/messaging/wechat/history.sqlite3` | Source-separated, text-only human-message index; no media payloads | Ignored |
| `local_store/messaging/wechat/resource_references.sqlite3` | Additive media/file reference metadata, source locators, and pinned archive identity; no payload copies | Ignored |
| `local_store/messaging/wechat/secondary_message_completions.sqlite3` | Reproducible, source-pinned sender, quote, and invitation completions with replayable evidence; no media payloads | Ignored |
| `local_store/messaging/wechat/contacts.sqlite3` | Native contact identities, scoped name observations, and pinned speaker corroboration | Ignored |
| `logs/` | Local structured JSON-line logs | Ignored except `.gitkeep` |
| Platform-native agenticContext settings path (`~/Library/Application Support/agenticContext/...` on macOS; `%APPDATA%\agenticContext\...` on Windows) | Device-local configuration | Outside the repository |
| `~/.local/share/iphone-use/` or an explicitly selected private iPhone state directory | WDA source/builds, USB dependencies, signing configuration, job logs, screenshots, and the shared operation lock | Outside Git checkouts; preserve across application updates |
| `app/`, `tests/`, `docs/`, `scripts/` | Versioned source, contracts, and checks | Committed |

`AGENTIC_CONTEXT_RUNTIME_ROOT` and `AGENTIC_CONTEXT_SETTINGS_PATH` are the current runtime-injection inputs. The runtime root owns `local_store/`. The legacy `CACHELIKES_RUNTIME_ROOT` and `CACHELIKES_SETTINGS_PATH` aliases remain accepted for existing launchers and test environments.
Production startup leaves them unset. Pytest sets both before imports so tests cannot resolve the
user-owned locations above.

The iPhone runtime separately resolves an explicit state directory, then `IPHONE_USE_STATE_DIR`,
then legacy `WDA_STATE_DIR`. With no override, it reuses `~/.local/share/iphone-use-wda/` only
when that directory contains `config.json` and the new default is absent. The Web factory's
explicit `computer_use_runtime_root` maps iPhone state to its `iphone/` child for isolated
applications. Tests pass temporary state and mocked transports; they must not initialize the
default device runtime or read its production state.

## Cross-workflow and safety invariants

- Each source and content mode is one cache task. Tasks run together unless they need the same
  exclusive browser or shared store; a task that does waits in the arrival-order queue.
- Safari admits one cache task at a time, and on Windows so do Edge and Chrome.
- A shadow backup or history repair never runs while a cache task holds a resource lock, and no
  cache task starts while one of them holds the gate.
- The shared `download_workers` setting is normalized to `1` through `8` at load, save, and direct
  configuration construction. Provider-specific browser limits remain stricter where required.
- Local compute process workers and in-flight image payload bytes are independently bounded; compute
  workers never share browser state or mutable persistence objects, and result queues apply backpressure.
- Account, project, and filename fragments are normalized before becoming local paths.
- File-serving routes reject traversal, symlink escape, hidden-state paths, unreadable files, and
  unsupported media extensions.
- Reset and browser deletion are data-changing operations. They must remain explicit user actions
  and must never be exercised against production data by the default suite.
- Browser automation starts from an already authenticated host session. It must not introduce a
  login-repair workflow without explicit product direction.
- Agent source context is an external data transfer to the selected Web provider account. The local UI
  discloses that boundary; tests never submit real project data or open authenticated profiles.
- The Flask server binds to loopback by default. Explicit LAN binding requires an explicitly
  configured six-ASCII-digit password and a signed unlock session for every application route;
  unsafe requests also require a matching same-origin `Origin`. Public, cross-site,
  host-rebinding, and malformed-host requests are rejected, and failed unlocks are rate limited.

## Testing boundary

Tests use pure functions, temporary directories, fakes, mocks, and Flask's `test_client()`.
They do not launch an authenticated browser, invoke yt-dlp, touch external services, or access
production cache, logs, settings, or browser profiles. See [TESTING.md](TESTING.md) for the
enforced quality gate and writing guidance. Zhihu fixtures inject the page-fetch boundary and a
temporary formal local store; default tests never contact Zhihu or open a signed-in profile.

### Execution session selection and admission

The Agent tab remembers execution IDs separately for each browser/provider route. Legacy unscoped
IDs are ignored. A typed `unknown_agent_session` status 404 resets only the current selection to
`new`; transport failures retain the selected worker and never retry a mutation. Route switches
invalidate in-flight status responses and restore only that route's remembered selection.
Existing workers reject starts for another browser/provider so their snapshots remain attributable.

When the selection is `new`, status uses `unique_active_session_id()` to show the sole running
worker. Zero or multiple running workers leave `new` without a target. For one running worker,
status supplies `stop_target_session_id` and `stop_target_run_id`. Stop remains available
across workspaces while the route hides unrelated conversation details. A stale Stop target
returns HTTP 409 with `stale_agent_stop_target`.

The status catalog exposes `can_start` and `start_blocked_reason` from the pool's shared capacity
rule, including active workers outside the current route. This is advisory capacity, not a slot
reservation: atomic admission still validates capacity and conversation ownership at submission.
