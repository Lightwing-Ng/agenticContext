# agenticContext

Documentation version: `v1.37.2-codex.0`

agenticContext is a local Flask web console for preserving and using AI context
across conversations, media, prompts, projects, and browser agents. It caches
media from the currently signed-in X account's Likes timeline, Grok's Files
library, and configured ChatGPT projects or sessions. From the local computer,
you can cache a single YouTube link as MP4 video or M4A audio.
Text caches cover ChatGPT Chat, Microsoft Copilot, Gemini, Grok, Claude Chat,
and Zhihu. Separate local
Claude Code and Codex sources preserve app and CLI conversations through
`Read local sessions`; source transcripts stay read only. It stores media and text
history locally and provides a browser for reviewing, deleting, and restoring
resources.

Preserved OpenClaw conversations have separate provider sources such as `ChatGPT OpenClaw`
and `Gemini OpenClaw`. Their private archive and parsed histories remain usable after
OpenClaw is removed. See [OpenClaw preservation](docs/OPENCLAW_MIGRATION.md).

Local resources also includes a text-only WeChat archive with account-scoped search,
private/group/unclassified conversations, and provenance-preserving text export.
Unconfirmed account sources stay independent, including overlapping exports. Human
messages use their own presentation and private SQLite index, separate from LLM histories.
See [WeChat archive import](docs/CACHE_HANDOFF.md#wechat-text-archives).

Its Agent workspace uses the selected authenticated Web session for ChatGPT, Gemini, Grok, or Claude.
The sidebar exposes one provider-neutral Project concept: ChatGPT Projects, Gemini Notebooks, and
Grok Projects, and Claude Projects are adapted behind the same Project selector and execution contract. It defaults to
a new root-level session, while the sidebar can join one of the 20 most recent sessions, start a
session in one of the 20 most recent Projects, or join one of a Project's 20 most recent sessions.
Gemini's Project-new mode is a receipt-isolated controller task on the selected Notebook route; the
provider route does not prove that Gemini created a distinct subconversation.
The selected Web provider supplies reasoning while a bounded local Computer Use controller
reads, changes, runs, and verifies only the selected project. This fallback uses no API,
command-line coding-agent runtime, MCP connection, or third-party agent bridge.
On macOS, ChatGPT, Grok, and Claude Agent tasks can execute through Safari without cloning a
Chromium profile. Safari Gemini remains a valid source-only route for account checks and Recent
sessions and Projects browsing, but full Gemini Agent execution requires Edge or Chrome.
Browser/provider/model preferences persist as selected; an unavailable choice fails closed instead
of triggering an Edge fallback. On macOS, Browser Jury also admits Safari for ChatGPT, Grok, and Gemini in one owned window
with one tab per juror; Claude remains optional and is unchecked by default.

The Agent sidebar also offers Jurors, a browser-only fact-checking jury. ChatGPT Latest
with Extra High, Grok Auto, and Gemini 3.1 Pro are selected by default; Claude remains
available but unchecked. Every selected account must be signed in. Each question owns exactly
one conversation per juror through independent research and subsequent cross-review rounds.
The jury requires explicit unanimous acceptance of one exact conclusion and automatically
continues only while the parsed material evidence state is changing. Stable disagreement,
wall-clock or durable-record safety boundaries, or an unavailable provider produces a visible
incomplete result. The current Web page sends no turn count. Agreement is not proof of truth.
See [Jury](docs/JURY.md) for the workflow, persistence, and verification contract.

The iPhone mode connects a USB iPhone through WebDriverAgent. It provides local setup,
a live screen, manual phone controls, an optional ChatGPT Tunnel grant, and a standalone
MCP server. Full Xcode and device signing are required on macOS; the iPhone surface is
unavailable on Windows without affecting the other workspaces. See
[iPhone control](docs/IPHONE.md) for first connection and day-to-day use.

Top-level application pages also publish a conservative OpenAI Site tools (WebMCP) adapter for
Agent Optimization. It exposes bounded capability discovery, current-page metadata, and allowlisted
same-origin navigation while keeping cached records, Cache lifecycle actions, Agent execution,
terminal authorization, and settings writes outside the v1 tool boundary. Browsers without Site
tools retain the complete human interface.

The optional Beta Dock section is a research playground with six experiments. Idea Collision,
Context Capsule, Question Radar, Memory Diff, Decision Wind Tunnel, and Mission Forge remain
deterministic browser-only tools that process explicit input and keep drafts in the current tab.
The `/cache/zhihu` source is the text-first Zhihu workflow: by default it caches every
answer found in the signed-in account's vote-up activity, while an optional answerer URL caches all
answers exposed for that profile. Formal rows are written to `local_store/llm/zhihu/history.sqlite3`
and appear in Local resources, where an answerer's detail page can pull that answerer's newest answers
from Zhihu in one click. The cache isolates the provider's answer-body node, preserves its
semantic HTML, and derives portable Markdown for the answerer's complete default export. Rich text
is sanitized again at render time; remote images are not downloaded or mounted, duplicate fallback
and lazy-loader nodes collapse to one local SVG placeholder at the original figure position. See
[Beta experiments](docs/BETA.md) and
[Cache handoff](docs/CACHE_HANDOFF.md) for their respective contracts.

## Visual Style Reference

This is a sibling project of `../worthward/app`. Its visual
language is the source of truth for shared application-shell, typography, surface,
control, and motion decisions. Read [STYLE_REFERENCE.md](docs/STYLE_REFERENCE.md) before
making any UI change.

This project starts a loopback-only web console on `http://127.0.0.1:8666`. LAN access is an
explicit opt-in through `AGENTIC_CONTEXT_HOST=0.0.0.0` or the private
`network-access.json` launch configuration described in [OPERATIONS.md](docs/OPERATIONS.md).
When LAN access is enabled, every
application route requires a signed browser session established with an explicitly configured,
six-ASCII-digit PIN from `AGENTIC_CONTEXT_AGENT_PASSWORD` or that private file; no password is
built in. The application uses its own `HttpOnly`, `SameSite=Strict` session cookie, so another
application on the same IP cannot overwrite it through a shared cookie name. This PIN gate and
cookie signing do not encrypt HTTP traffic. Host, Origin, and
cross-site request checks apply in addition to per-client unlock throttling. Do not expose the LAN
endpoint through port forwarding, a public tunnel, or a reverse proxy.

## Requirements

- macOS or Windows with a supported Python 3.13 or newer interpreter; the resolver prefers the
  host `python3` or the Windows `py -3` launcher when it is supported, then tries unversioned
  platform installations
- A signed-in session for browser-backed sources such as Microsoft Copilot. Browser options
  depend on the source and include Chrome and Edge on both platforms and Safari on macOS.
- A signed-in Chrome or Edge session for the Zhihu Cache source or the optional Beta archive;
  Safari is not supported for either Zhihu workflow
- Playwright Chromium for Chromium-backed X, Grok, and ChatGPT automation
- `yt-dlp` for X and YouTube media downloads. YouTube also requires FFmpeg and `ffprobe`.
  The optional dedicated YouTube runtime requires Node.js.
- An authenticated ChatGPT, Gemini, Grok, or Claude Web account for the optional Computer Use Agent
  workspace; macOS Safari supports ChatGPT, Grok, and Claude execution plus Gemini source-only
  browsing, while full Gemini execution requires Edge or Chrome

ChatGPT project caching uses up to three isolated Edge workers in parallel. The worker count is
bounded deliberately because each worker owns a separate authenticated browser context.

## Quick Start

```bash
./scripts/setup_python.sh
```

Then start the app from the built-in Terminal on macOS:

```bash
./scripts/run_app.sh
```

For an iCloud-backed checkout, keep the code, static assets, launch scripts, and selected
Python environment downloaded locally. Cached media may remain cloud-only and must not
block application startup. See [cloud storage and startup](docs/OPERATIONS.md#cloud-storage-and-startup).

On Windows, run the PowerShell entrypoint instead:

```powershell
.\scripts\setup_python.ps1
.\scripts\run_app.ps1
```

Set `AGENTIC_CONTEXT_SKIP_PLAYWRIGHT_INSTALL=1` only for an offline test-only dependency setup.
`AGENTIC_CONTEXT_PYTHON` is an explicit Python 3.13 or newer override intended primarily for CI or
local runtime compatibility.

When the host interpreter also serves unrelated applications with incompatible dependencies,
prepare a project-local environment and keep the override for setup, checks, and launch:

```bash
python3 -m venv .venv
export AGENTIC_CONTEXT_PYTHON="$PWD/.venv/bin/python"
./scripts/setup_python.sh
```

On Windows:

```powershell
py -3 -m venv .venv
$env:AGENTIC_CONTEXT_PYTHON = (Resolve-Path .venv\Scripts\python.exe)
.\scripts\setup_python.ps1
```

## Quality Checks

Run the offline suite, including disposable Chromium tests, with:

```bash
./scripts/test.sh
```

On Windows:

```powershell
.\scripts\test.ps1
```

Run the complete local quality gate with:

```bash
./scripts/check.sh
```

On Windows:

```powershell
.\scripts\check.ps1
```

The quality gate verifies installed requirement versions, dependency consistency, and known
vulnerabilities before it runs Ruff, local documentation link checks, JavaScript syntax checks,
the shared Agent Optimization Node contract, the Python suite with branch coverage, and disposable
Chromium browser flows. It is the same command executed by GitHub Actions.
The browser flow uses a clean context against an isolated local server; the suite never opens
an authenticated profile, downloads media, or writes to user-owned caches, the Beta archive, logs,
or settings.
The CI portability rules and failure-triage contract are documented in
[docs/TESTING.md](docs/TESTING.md#ci-portability-contract).

## Documentation

Start with the [documentation index](docs/README.md) to distinguish current contracts from dated evidence.

- [Cache handoff and operating runbook](docs/CACHE_HANDOFF.md)
- [Architecture guide](docs/ARCHITECTURE.md)
- [Testing guide](docs/TESTING.md)
- [Operations guide](docs/OPERATIONS.md)
- [Known operating constraints](docs/KNOWN_ISSUES.md)
- [ChatGPT Web Computer Use Agent](docs/COMPUTER_USE_AGENT.md)
- [OpenAI Site tools and Agent Optimization](docs/AGENT_OPTIMIZATION.md)
- [Beta experiments](docs/BETA.md)
- [Static-file numbered-copy housekeeping](docs/STATIC_FILE_HOUSEKEEPING.md)
- [Third-party notices](docs/THIRD_PARTY_NOTICES.md)
- [iPhone connection and control](docs/IPHONE.md)
- [Engineering and test contract](docs/AGENTS.md)
- [Test coverage map](docs/TEST_COVERAGE.md)

## Project Layout

- `main.py`: supported Python 3.13 or newer entrypoint
- `app/core/`: cache services, browser automation, downloaders, state, storage, and logging
- `app/web/`: Flask routes, templates, static assets, and the local-media browser
- `tests/`: deterministic unit and Flask integration coverage
- `scripts/`: supported setup, launch, test, and quality-gate commands
- `local_store/`: ignored user-owned media and formal text caches
- `logs/`: ignored structured local logs

## Notes

- The first run works best when normal Chrome windows are closed.
- The default Chrome profile path follows the host platform: macOS uses
  `~/Library/Application Support/Google/Chrome`, while Windows uses
  `%LOCALAPPDATA%\Google\Chrome\User Data`.
- X media downloads use `yt-dlp --cookies-from-browser` with the selected X browser and
  profile where applicable. YouTube requests are anonymous and use no browser cookies.
  Videos that require sign-in may be unavailable.
