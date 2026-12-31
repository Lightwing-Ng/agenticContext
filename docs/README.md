# Documentation index

Documentation version: `v1.1.3-codex.0`

Use the current contracts below for implementation and operation. Dated evidence records describe
the checkout and environment observed at that time; they do not establish current behavior.

## Current contracts

| Need | Authoritative local entrypoint |
| --- | --- |
| Install, launch, and understand the project | [Repository README](../README.md) |
| Repository collaboration rules | [Root AGENTS.md](../AGENTS.md) and [engineering contract](AGENTS.md) |
| Runtime, services, and persistence boundaries | [Architecture](ARCHITECTURE.md) |
| Tests, marker selection, coverage, and CI | [Testing guide](TESTING.md) |
| Find tests for a behavior | [Test coverage map](TEST_COVERAGE.md) |
| Diagnose a failed quality gate | [CI failure playbook](CI_FAILURE_PLAYBOOK.md) |
| Operate the local application | [Operations](OPERATIONS.md) |
| Cache routes, source behavior, and recovery | [Cache runbook](CACHE_HANDOFF.md) |
| Media metadata migration, benchmarks, and rollback | [Media SQLite storage](MEDIA_SQLITE_STORAGE.md) |
| Preserve OpenClaw history and review removal readiness | [OpenClaw migration](OPENCLAW_MIGRATION.md) |
| Import Gemini Takeout and protect recovered history | [Gemini import guide](GEMINI_TAKEOUT_IMPORT.md) |
| Refresh a scoped Mac WeChat conversation with configured keys | [Mac WeChat refresh](WECHAT_MAC_REFRESH.md) |
| Exchange a WeChat conversation dataset with reviewed import | [WeChat dataset exchange](WECHAT_EXCHANGE.md) |
| Agent execution and browser boundaries | [Computer Use Agent](COMPUTER_USE_AGENT.md) |
| Connect and control a USB iPhone locally or through ChatGPT Tunnel | [iPhone control](IPHONE.md) |
| ChatGPT Agent Cloudflare on macOS Edge | [ChatGPT Agent Cloudflare lessons](CHATGPT_AGENT_CLOUDFLARE.md) |
| Site tools and automated verification | [Agent Optimization](AGENT_OPTIMIZATION.md) |
| UI authority and sibling synchronization | [Style reference](STYLE_REFERENCE.md) and [UI workflow](SHARED_UI_WORKFLOW.md) |
| Find a control, symbol or design alternative | [Vibe symbol guide](vibe-symbols/README.md) |
| Numbered-copy review and protected data | [Static-file housekeeping](STATIC_FILE_HOUSEKEEPING.md) |
| Operating limitations and prior repairs | [Known issues](KNOWN_ISSUES.md) |
| Bundled third-party material | [Third-party notices](THIRD_PARTY_NOTICES.md) |

## Dated evidence

- [ChatGPT Agent Cloudflare lessons](CHATGPT_AGENT_CLOUDFLARE.md)
- [Local documentation and test-system audit](DOCUMENTATION_TEST_AUDIT.md)
- [Test and CI history](TEST_HISTORY.md)
- [Cache Text audit](CACHE_TEXT_AUDIT_REVIEW.md)
- [Cache panel validation](CACHE_PANEL_LAYOUT_VALIDATION.md)
- [Account button validation](ACCOUNT_BUTTON_VALIDATION.md)

Some operational guides retain dated source-specific counts and incident examples. Preserve their
dates when citing them. Record new validation with its command, interpreter, operating system,
checkout boundary, and result; distinguish focused tests, complete gates, disposable browser
checks, and authenticated live checks.

## Maintenance

Update the document that owns the changed behavior, then link to it instead of repeating the full
contract. Keep runnable examples independent of a workstation-specific Python minor-version path.
The runtime requires Python 3.14 or newer. Tests and quality checks use only Python 3.14.
Preserve the observed interpreter versions in dated evidence.
Both quality gates check repository-local Markdown navigation through `scripts/check_docs.py`.
Shared cross-repository references are reported separately and must be read locally when the
applicable collaboration rule requires them.
