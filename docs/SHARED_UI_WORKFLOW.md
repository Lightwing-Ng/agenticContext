# Shared UI workflow

Documentation version: `v1.4.12-codex.0`

## Live frosted surfaces

Follow [Live frosted surfaces](../../shared_docs/SHARED_UI_LAYOUT_CONTRACT.md#live-frosted-surfaces)
in layout contract v1.24.2. Paint a filtered parent on a separate layer when its
popover must sample the page. Use `tests/test_popover_glass_e2e.py` and
`tests/test_scrollable_table_glass_e2e.py` to verify color transmission and
loss of fine detail against a control with filtering disabled.

Touch WebKit uses the shared 97% safety tint for cards, menus, the sidebar,
and notifications. Keep the original backdrop filters enabled. At up to 900px,
opening the drawer dismisses any portaled workspace filter and makes only the
workspace inert. The global waiting dialog must still own taps above the drawer,
its toggle, and notices. Run `AGENTIC_CONTEXT_SMOKE_BROWSER=webkit ./scripts/test.sh
tests/test_browser_engine_smoke.py` and repeat with Chromium. These tests use
simulated touch viewports and check stripe contrast, safe areas, and hit targets.

## Shared spring motion

The central layout contract v1.24.2 delegates finite accelerated motion to
`../../shared_docs/SHARED_UI_MOTION_CONTRACT.md` v1.0.0. AgenticContext defines the
shared `--motion-spring-080` CSS sample in `style.css` and resolves its finite
motion aliases through that one token. The reference spring uses mass 1,
stiffness 180, damping ratio 0.80, and a 620ms sample interval.

`disclosure-motion.js` carries the current velocity into a reversal. The Style
tokens `resizer.js` samples pointer release velocity and settles only its visual
handle layer; the split width remains clamped. At a hard edge that handle also
stretches along the drag axis and compresses across it. Sidebar title and iPhone
gesture feedback read the computed spring token. The collapsing desktop title
caps its samples at the final rail to keep at least 12px clear of the toggle.
The toggle retains the complete spring. Continuous loading rotation,
steady skeleton travel, and Reduced Motion remain separate from finite spring
travel. Browser acceptance should sample slow and fast releases at both bounds,
reversal, cancellation, and the resting geometry.

## Shared pagination range selection

The central layout contract v1.24.2 defines an inclusive range destination as
`clamp(current_page, range_start, range_end)`. Text, Media, and Prompts link
targets and Agent conversation history buttons apply that rule for pointer and
keyboard activation. Closed range menus use native `hidden` so keyboard traversal
skips their options immediately. Escape returns focus to the trigger without
reopening the menu. The functional number stepper buttons remain accessible.

## Global notice hit area

At widths through 1080px, the centered global notice ends at the 90px top
offset. Its existing 28px upward entry starts at 62px, clearing the 44px
sidebar and theme hit regions. Stacked notices share that top offset and add
88px per banner. The Chromium touch regression samples the entry animation,
then taps both sidebar states, the theme action, and the dismiss control.

The Agent sidebar keeps its full-height glass shell and fixed Dock. Its inner
scrollport clips controls above the Dock and lets the last session row scroll
into an unobstructed position before activation.

## Shared continuous corners

Rounded-rectangle surfaces use `--corner-shape-continuous: squircle` with their
existing border-radius values. The token is defined once in `style.css` and reused
by cards, sidebar, modal, dropdown, table shell and clipped header, notice,
preview, and small Badge adapters. Circular actions, avatars, status dots, and
true pill controls retain round geometry. Unsupported browsers keep their
existing border-radius shape and layout dimensions. Pseudo-elements that inherit
a surface radius must inherit its corner shape too. Check these layers with their
menu open, including the table header with only its top corners rounded.
`tests/test_workspace_content_grid_e2e.py` scans visible surfaces at 390, 834,
and 1,512 CSS pixels. `tests/test_popover_glass_e2e.py` checks active menu layers.

## Shared Circular icon button

The standard Circular icon button is 32px at every viewport width with an
unchanged 18px glyph. Anchor and title-rail geometry consume the size token
rather than independent offsets. Isolated global and sidebar buttons expose a
transparent 44px coarse-pointer hit region without enlarging the painted circle
or its layout box. Do not expand hit regions in adjacent control groups where
they would overlap.

## Shared select keyboard adapter

`app/web/static/select-controller.js` v1.0.1 is vendored byte-for-byte from
Worthward's `app/web/static/assets/js/select-controller.js`. The keyboard
contract is owned by the sibling's `docs/SHARED_UI_WORKFLOW.md`.
`browser-filter-select.js` is the standard single-value adapter for Local resources
filters and explicitly marked `select[data-shared-select-auto]` consumers, including
the Settings operating-system field. It keeps the native select authoritative,
generates the shared trigger and listbox, and owns rendering, pointer dismissal,
native synchronization, and the explicit `SHARED_SELECT_AUTO.refresh(select)`
boundary for programmatic option replacement or value assignment. The controller
owns DOM focus and keyboard navigation. Both entrypoints also import the controller
when a cached template lacks its script tag, before upgrading the original controls.
The standard menu uses the approved Worthward Period `62%` theme-background surface
with its `56%`-to-`16%` highlight gradient, without changing the translucent trigger.
Shared chevrons point right while closed and down while open through `-90deg` and
`0deg` rotation tokens; Reduced Motion makes the transition immediate.

`browser-source-filter.js` and product-specific model, browser-session, source, and
searchable pickers reuse shared visual tokens or the keyboard controller but remain
explicit adapters. They are not standard-select migrations unless they implement the
complete standard single-value contract. Escape is consumed by the nested select so
it cannot close an enclosing overlay. ArrowUp, ArrowDown, Home, and End focus an
enabled option without committing; Enter or Space commits once, Escape restores the
trigger, and Tab keeps native traversal.

Run `node --test tests/test_select_controller.mjs`,
`./scripts/test.sh tests/test_web_app.py tests/test_style_tokens.py`, and
`./scripts/test.sh tests/test_select_keyboard_e2e.py` for focused validation.

This is the short entrypoint for shared visual and interaction work. The only
long-form synchronization state lives in:

`/Users/lightwing/Desktop/shared_docs/SHARED_UI_SYNC.md`

The mandatory three-project typography policy lives in:

`/Users/lightwing/Desktop/shared_docs/SHARED_UI_TYPOGRAPHY_CONTRACT.md`

For new or modified task progress, follow the
[shared task progress contract](../../shared_docs/SHARED_UI_LAYOUT_CONTRACT.md#task-progress-and-completion)
and its required boundary regressions.

## Read order

1. Read this file.
2. Read the shared typography contract.
3. Read the central ledger's `Fast path for agents` section and the matching row.
4. Read `docs/STYLE_REFERENCE.md` and inspect the named implementation in
   `/Users/lightwing/Desktop/worthward` before editing agenticContext. Inspect
   `/Users/lightwing/Desktop/neoMe` when the shared component also exists there.

## Contract

- `worthward` is the canonical complete baseline and the final convergence target.
- agenticContext is an adapter: reuse the sibling's tokens, structure,
  states, responsive behavior, and accessibility contract while preserving local
  routes and product-specific markup.
- `neoMe` is the third shared-style consumer. Reuse applicable tokens and components
  while preserving its health-record routes and privacy boundary.
- Typography is not a local adaptation. All three projects follow the central
  Univers Next for HSBC contract, including technical text; do not introduce a
  platform Western stack or a separate monospace family during convergence.
- A Cache-first improvement is a `Candidate review`, not a finished synchronization.
  Inspect and promote it into `worthward`, then verify every applicable consumer,
  before the ledger can say `Synchronized`.
- If only this repository is authorized, do not edit either sibling. Set the ledger
  row to `Pending` and include the exact sync reminder in the handoff.
- Never declare parity from source text, one green test, or visual similarity alone.

## Verification minimum

For a shared UI change, preserve unrelated dirty files and record the component row,
paths, versions or commit, invariant, focused checks, and live route evidence. Run
the smallest relevant AgenticContext tests first, then focused checks in every
applicable sibling. For a visual or interaction change, verify the production DOM at
desktop and narrow widths in every project that exposes the component.
Use the row's named test files rather than rerunning unrelated suites.

Typical AgenticContext-focused command:

```bash
./scripts/test.sh tests/test_style_tokens.py tests/test_web_app.py
```

On Windows:

```powershell
.\scripts\test.ps1 tests/test_style_tokens.py tests/test_web_app.py
```

Before handoff, report the exact commands, pass/fail counts, live verification, and
any unrelated failures. Update the central ledger only after the evidence exists.

## Symbol reference

Use the [Vibe symbol guide](vibe-symbols/README.md) to look up control
states, design candidates and source locations. Reserve IDs are proposals.
The running interface continues to use its existing assets.
