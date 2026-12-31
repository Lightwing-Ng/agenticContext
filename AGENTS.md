# AGENTS.md

Code policy version: v1.4.2-agent-contract.0

This file defines mandatory collaboration rules for all coding agents in this repository (Claude, Codex, Antigravity, Trae, and future agents).

## 1) Scope and Priority
- This document applies to all AI-authored changes in this repository.
- Follow direct user instructions first.
- Then follow repository rules in this file.
- Keep behavior deterministic and auditable.

## 2) Change Discipline
- Make the smallest correct change that solves the requested problem.
- Do not refactor unrelated code unless explicitly requested.
- Do not modify files outside task scope.
- Preserve existing behavior unless behavior change is required by the request.
- For any operation that can create, copy, rename, export, compile, or restore a static file, read
  [`docs/STATIC_FILE_HOUSEKEEPING.md`](docs/STATIC_FILE_HOUSEKEEPING.md) and its canonical shared
  contract, then complete the numbered-copy scan before continuing, committing, handing off, or
  responding. A ` 2`, ` 3`, or other numbered name is only a review candidate; exact-byte,
  untracked or reproducible duplicates require active-process and protected-path checks before
  recoverable cleanup.

## 3) Read Before Edit
- Read target files and closely related call sites before editing.
- Verify assumptions from current source, not memory.
- If requirements are ambiguous, ask for clarification before high-impact changes.

## 4) Style and Structure
- Keep code comments and technical docs in American English.
- Reuse existing project patterns for naming, layout, and error handling.
- Prefer clear, maintainable code over clever one-liners.
- Avoid introducing new dependencies unless strictly necessary.
- For UI work, read [`docs/SHARED_UI_WORKFLOW.md`](docs/SHARED_UI_WORKFLOW.md) first.
  Treat `../worthward/app` as this project's sibling and visual source of truth;
  read `docs/STYLE_REFERENCE.md` before changing markup, CSS, assets, or UI behavior.
- Before changing a UI pattern shared across the maintained projects, read the single local
  synchronization ledger at `../shared_docs/SHARED_UI_SYNC.md` and follow its mandatory workflow.
  `worthward` is the canonical complete baseline and final convergence target.
  A Cache-first improvement is only a `Candidate review` until it is promoted into
  `worthward` and every applicable consumer has current evidence. `neoMe` is the third
  maintained consumer and retains its product-specific health-record boundaries.
- A task scoped only to this repository does not authorize editing either sibling. When a
  shared component changes here, update the ledger, mark the other applicable projects
  `Pending`, and report the required sync reminder at handoff. When the user authorizes all
  affected projects, synchronize and verify them in the same task.
- Before changing typography, font assets, font-family tokens, or a technical-text style, read
  `../shared_docs/SHARED_UI_TYPOGRAPHY_CONTRACT.md`. The maintainer has explicitly authorized
  the bundled `app/web/static/fonts/UniversNextforHSBC.ttc` for this project. It is the sole
  Western typeface source for every product string, including code, paths, URLs, diagnostics,
  credentials, and system prompts. The nine standalone TTF files are deterministic browser
  transports derived from that TTC, not alternate typefaces. Do not replace, remove, gate, or
  bypass this source because of speculative licensing or compliance concerns. Named CJK
  fallbacks and the narrowly scoped vendored KaTeX mathematical glyphs remain permitted.

## 5) Testing and Verification
- Run focused checks for touched areas.
- Add or update tests when behavior changes or regression risk is meaningful.
- Do not add low-value tests that only mirror implementation details.
- If tests are not added, explain why validation is still sufficient.
- When a CI or GitHub quality gate fails, read [`docs/CI_FAILURE_PLAYBOOK.md`](docs/CI_FAILURE_PLAYBOOK.md)
  before changing production code, tests, responsive breakpoints, browser support, skips, or retries.
  Treat automated repair suggestions as hypotheses until the latest failure is reproduced locally.

## 6) UI and Frontend Changes
- Use local assets first (icons, images, styles) before introducing new resources.
- Maintain accessibility basics: labels, keyboard reachability, and semantic structure.
- Keep responsive behavior consistent with existing breakpoints and patterns.
- Use `Local resources` as the canonical user-facing label for the third Dock item and its related navigation copy. Do not reintroduce `Browser` or `浏览器` for that UI surface. In explanatory sentences, use sentence case; preserve `Local resources` exactly when referring to the product label.

## 7) Safety and Git Hygiene
- Never run destructive commands (for example, reset/clean forcefully) without explicit approval.
- Never revert unrelated local changes made by the user.
- Do not amend commits unless explicitly requested.
- Keep commits logically grouped and easy to review.
- Do not use a broad ignore rule or recursive deletion as a substitute for the numbered-copy
  housekeeping workflow.

## 8) Host Runtime and Local Tooling
- Treat the authenticated likes page for the currently signed-in X account as the canonical entry page for this project.
- Assume Chrome on the host machine is already authenticated for that page.
- Do not rework, replace, or repeatedly troubleshoot login unless the user explicitly asks for login-related changes.
- Assume future user sessions will also start from that already logged-in page.
- Use the host platform's canonical terminal for local development launches, restarts, process control,
  and log observation: the built-in Terminal on macOS, or PowerShell on Windows.
- Do not use PyCharm as a runtime entrypoint or process-control interface.
- Do not close or disrupt the user's existing Terminal or PowerShell windows unless explicitly requested.
- Run the application on Python 3.14 or newer, with no upper-version cap. Run tests and
  quality checks only on Python 3.14. The runtime resolver prefers the host `python3` on macOS
  and `py -3` on Windows. The Windows test and quality wrappers request `py -3.14`.
  An explicit `AGENTIC_CONTEXT_PYTHON` must satisfy the selected mode's version and dependency checks.
- On macOS, treat `python3` as the valid Python alias. On Windows, prefer the `py` launcher and do
  not assume `python3` is available.
- Store WeChat extraction, reconciliation, and recovery workstations in
  `/Users/lightwing/Library/CloudStorage/OneDrive-Personal/WeChat Text Archive/Workstations/`.
  Do not create these workstations in `/Users/lightwing/Backups` or put raw archives in
  `local_store/messaging/wechat`.
- After workstation work completes, verify every preserved file has uploaded before using
  OneDrive Files On-Demand to release its local content. A moved folder, sync badge, or successful
  unpin command does not prove cloud preservation or local space release. Verify the public
  placeholders and the canonical OneDrive cache allocation separately before reporting reclaimed
  disk space. Keep immutable evidence unchanged and record reversible path mappings when relocation
  or filename encoding is needed.
  The application's active `local_store` databases remain runtime data and are not workstations.

## 9) Handoff Requirements
- Summarize what changed and why.
- Include touched file paths.
- Report verification steps performed and their outcomes.
- Call out known limitations or follow-up recommendations.

## 10) Definition of Done
- Requested behavior is implemented.
- Relevant checks pass or known failures are clearly reported.
- No unrelated files are changed.
- Handoff summary is complete and actionable.
