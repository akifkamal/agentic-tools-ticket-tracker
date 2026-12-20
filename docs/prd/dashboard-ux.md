# PRD: Dashboard usability, accessibility and simplicity

Status: shipped (plan in `docs/archive/plan-dashboard-ux.md`, 2026-11-23). Source: the front-end review of 2026-11-23 (items 1-18, 20-23;
item 19, "drop the terminal styling", is out of scope).

## Problem

The server dashboard (`server/app/templates/`) is consistent and compact, but:

- assistive technology reads the decorative shell prefixes, several colours fail WCAG AA, links are told apart
  by colour alone, and some facts live only in `title` tooltips;
- the ticket page never compares spend with the budget, and shows the admin form before the usage;
- there is no navigation beyond a muted line of links, and the estimates table has 15 columns;
- implementation terms ("decider", "pooled", "baseline", `0.231` errors) leak into the screens.

## Decisions (user, 2026-11-23)

- Keep the terminal look exactly: monospace, `--from`, `run ↵`, `cd ..`, `*`, window dots, blinking cursor.
  Accessibility is added behind it (accessible names), not by changing what sighted users see.
- Add a light theme that follows `prefers-color-scheme`.
- Destructive actions get a danger style and a confirmation in the dashboard's own modal dialog (not the browser's
  `confirm()`); without JavaScript they still submit.

## Requirements and acceptance criteria

Each criterion is pass/fail and, where it can be, checked by a test on the rendered HTML/CSS.

### A. Accessibility

- **A1 Decorative prefixes are silent.** Every CSS `content` that draws a prefix or bracket (`❯ `, `## `, `# `,
  `[`, `]`, `▸ `) uses the alt-text form `content: "…" / ""`. *Test:* every `content:` in `base.html` with a
  non-empty string has a ` / ""` alternative.
- **A2 Contrast.** All text colours meet 4.5:1 against `--bg`, `--panel`, `--panel-hover` and `--group`, in both themes; `--dim` is used
  only for decoration (prefixes, brackets, borders), never for readable text (the footer uses `--muted`).
  *Test:* a contrast check over the theme tokens (WCAG relative luminance) for `--text`, `--muted`, `--link`,
  `--accent`, `--ok`, `--bad`, `--warn`, `--neutral` on `--bg`, `--panel`, `--panel-hover` and `--group`, dark and light.
- **A3 Links are not colour-only.** Links inside tables, `.comment`, `.muted` and paragraph text are underlined;
  navigation links (topbar, `cd ..`) may stay plain.
- **A4 No tooltip-only facts.** A ticket's validation error, "late", the unpriced-call count and the column
  explanations of the estimates and models tables are in visible text (a cell, a footnote under the table, or a
  `<details>`). `title` may remain as a duplicate.
- **A5 Announced, labelled messages.** Success flashes render with `role="status"` and an "ok:" prefix, errors
  with `role="alert"` and an "error:" prefix, through one shared macro.
- **A6 Form help is linked.** Each hint is tied to its input with `aria-describedby`; instructions don't live only
  in placeholders; after a 400 the offending form's inputs carry `aria-invalid="true"`.
- **A7 Table structure.** Dashboard group rows use `<th scope="rowgroup" colspan=…>`, each project in its own `<tbody>`; no empty `<th>` (the
  estimates flag column is headed "Flags"); each data table has a `<caption>` (may be visually hidden with
  `.sr-only`); the chart canvas has `role="img"` and an `aria-label` naming what it shows.
- **A8 Accessible names for terminal labels.** The filter inputs have `aria-label`s ("From date", "To date",
  "Project", "Agent"), the `*` options `aria-label="all"`, `run ↵` `aria-label="Apply filters"`, `cd ..`
  `aria-label="Back to …"`. Visible text is unchanged.

### B. Ticket page

- **B1 Summary first.** A `<section id="summary">` directly under the heading shows lifetime spend (tokens, USD),
  the budget in force and the expected tokens, plus a progress bar of spend against each budget limit (USD and/or
  tokens) with its percentage. Over 100 % renders in `--bad`, 80-100 % in `--warn`. No budget → "no budget set";
  no estimate → "not yet scored". Lifetime totals ignore the date filter, and say "all time". The bar is a
  `<meter>` or has `role="progressbar"` with `aria-valuenow`/`aria-valuemax`. Over the limit the meter's `max` is
  the spend (`high` stays the limit), so the bar shows in the red region rather than clamped at the limit.
- **B2 Order.** Summary → usage (tiles and by model / user / day, for the date range) → estimate → estimate vs
  actual → pull requests → budget (status and history) → admin actions (admin budget form, hand-entered hours).
- **B3 Filters survive.** The ticket page's `cd ..` keeps `start`, `end`, `project`, `agent`; the dashboard's
  ticket links pass all four; after a save or a 400 on the ticket page, the date range stays as it was (the
  forms carry it in hidden fields and the redirect includes it).

### C. Navigation and layout

- **C1 Clickable breadcrumb.** Each segment of the topbar path is a link to its page (the last one is
  `aria-current="page"`), inside a `<nav aria-label="Breadcrumb">`.
- **C2 Project pages are reachable.** The topbar has links to `dashboard`, `settings`; the dashboard group row of
  a project links to its settings and (for GitHub projects) estimates. The muted per-project settings line on the
  dashboard is removed.
- **C3 Narrower tables.** Dashboard: Ticket, Title, Status, Sessions, Turns, Calls, Total tokens, Est. cost (the
  token breakdown stays on the ticket page; Turns counts top-level sessions only, see `delivery-trends.md`). Estimates: Ticket, Title, Budget, Agent tier, Expected tokens, Agent cost,
  Net saving, Flags; the remaining figures are in a per-row `<details>` ("more") or on the ticket page.
- **C3a Activity flow panel** (added 2026-11-24, `activity-flow.md`). Between the tiles and "cost by ticket", only
  when the range has usage: the people → agents → models → tickets graph, its replay controls, and a `<details>`
  table with the same figures (A4/A7: nothing chart-only).
- **C4 Sticky headers work.** Long tables keep their header row visible while scrolling (the scroll container
  is the table wrapper, with a max height, or the wrapper no longer clips vertically).
- **C5 One hourly-rate prompt.** When no hourly rate is set, the estimates table cells show `—`; the hourly rate
  tile alone says "set an hourly rate" (linked).
- **C6 External links marked.** Links leaving the dashboard (GitHub issue, repo, PR) end in `↗` (aria-hidden) and
  have visually hidden "(opens GitHub)" text; the internal ticket link is the first cell.

### D. Actions

- **D1 Danger actions.** "remove token", "clear admin budget" and "disable" render with `class="danger"` (red
  outline, red fill on hover) and a confirmation naming the consequence (the text sits in `data-confirm`, so it is
  escaped like any attribute). The confirmation is `base.html`'s `<dialog id="confirm-dialog">`, opened with
  `showModal()` (labelled by its title, described by the message, "cancel" focused first, Escape cancels) with an
  action button labelled `data-confirm-label`; confirming re-submits the form with `requestSubmit()`. No template
  calls the native `alert()`, `confirm()` or `prompt()` itself (tested); only a browser without `<dialog>` support
  falls back to `window.confirm`. Without JavaScript the form submits.
- **D2 Busy state.** Any form with `data-busy` disables its submit button and sets its text to "working…" on
  submit; "retrain now" uses it. A page restored from the back/forward cache re-enables those buttons.

### E. Wording and simplicity

- **E1 Plain terms on screen.** Shown labels translate the internals: `decider` → "AI estimate", `pooled` → "all
  projects", `late` → "late (scored after work began)" in the footnote, "baseline" → "first estimate",
  "bucket accuracy" → "in predicted range". Model errors show as "±N %" (`exp(error) − 1`, rounded) with the raw
  value in the footnote. API values (`/api/v1/*`) are unchanged.
- **E2 Tile weight.** On the dashboard, Estimated cost and Tokens are larger than the other tiles.
- **E3 Badge meaning.** "admin" uses a new `.badge.info` (link colour), not the warning colour.
- **E4 No inline layout styles.** Templates use classes (`.stack`, `.notice`, `.row`) instead of repeated
  `style="display:flex…"` and flash colours. *Test:* no `style=` attribute containing `display:flex` or
  `color:var(` in the templates.
- **E5 Light theme.** Under `prefers-color-scheme: light` the tokens switch to a light palette and
  `<meta name="color-scheme" content="dark light">`; the chart reads its colours from the tokens at load.
  A topbar switch (`theme: auto / dark / light`, added on the user's request 2026-11-23) overrides the OS setting
  via `data-theme` on `<html>`. The choice is kept in `localStorage`, applied before the first paint, and ignored
  when storage is unavailable. The chart redraws on the `themechange` event.

## Out of scope

- Item 19: renaming the terminal labels or dropping the window dots/cursor.
- New data, endpoints or JSON API changes, beyond the lifetime totals query for B1.
- Client (`scripts/ticket_tracker.py`) messages.
