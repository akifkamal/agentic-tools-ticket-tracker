# Plan: dashboard usability, accessibility and simplicity

Spec: `docs/prd/dashboard-ux.md` (criteria A1-E5). Earlier plans: `docs/archive/`.
Decided 2026-11-23: keep the terminal look as it is (accessible names go behind it), add a light theme that
follows the OS, and give destructive actions a danger style plus `confirm()`.

Tests: server `unittest`, in a new `server/tests/test_ui.py` (template/CSS checks with no DB, plus page checks in
the existing `EstimatesCase` style, gated on `TEST_DATABASE_URL`). The page tests need a Postgres. Use a
throwaway container, not the running `server-db-1`:
`docker run -d --rm --name tt-test-db -p 55432:5432 -e POSTGRES_PASSWORD=test postgres:16`, then
`cd server && TEST_DATABASE_URL=postgresql://postgres:test@localhost:55432/postgres .venv/Scripts/python -m unittest discover -s tests -t .`
Stop it at the end with `docker stop tt-test-db`.

Only server templates, `main.py` (filters, context), `queries.py` (one new query) and the tests change. JSON API
output and the client are untouched.

## Task 1: theme, base layout and shared CSS (A1, A2, A3, C1, C4, E3, E5) (done)

- `base.html` CSS:
  - every decorative `content:` gets the alt form (`content: "## " / "";`), including the badge brackets and `▸ `;
  - tokens: raise `--muted` until it reaches 4.5:1 on `--panel` (about `#8f8f8f`), and use `--muted` for the
    footer; check `--link`, `--warn` and the others the same way;
  - light palette under `@media (prefers-color-scheme: light)` (same token names; accent a darker green, link a
    darker cyan, so both reach 4.5:1 on white); `<meta name="color-scheme" content="dark light">`, and
    `theme-color` per scheme with `media`; replace the hard-coded `rgba(10,10,10,.92)`, `#0d0d0d`, `#000` and the
    tooltip colours with tokens;
  - underline links in `td`, `p`, `.comment`, `.muted` and `li` (`text-decoration: underline` with a thin offset);
  - new classes: `.sr-only`, `.stack` (the column form layout), `.row` (wrapped flex row), `.notice`,
    `.notice.ok`, `.notice.err`, `button.danger`, `.badge.info`, `.tile.primary` (bigger value), `.meter`,
    `.ext` (for the `↗` mark);
  - C4: `.table-wrap` gets `max-height: 70vh; overflow: auto`, so it becomes the scroll container its sticky `th`
    needs.
- `base.html` markup: the topbar path becomes `<nav aria-label="Breadcrumb">`. Pages fill a `crumbs` block with
  links (the last one with `aria-current="page"`). Add `settings` to the topbar on the right.
- Chart (`dashboard.html` script): take every colour from the tokens (it already reads `--accent` and the others).
  Tooltip colours come from `--panel`/`--text`.
- Tests (`test_ui.py`, no DB): read `base.html` and assert every `content: "<non-empty>"` has `/ ""`; parse the
  tokens of both palettes and assert 4.5:1 for each text token on `--bg` and `--panel` (WCAG relative luminance,
  done in the test).

## Task 2: shared macros and the settings pages (A5, A6, D1, D2, E1, E4) (done)

- `_macros.html`:
  - `flash(message, error)` renders `<p class="notice ok" role="status">ok: …</p>` and
    `<p class="notice err" role="alert">error: …</p>`;
  - `field(name, label, value, hint=None, invalid=False, **attrs)` renders a `<label>` with the input, a hint
    `<span id="{name}-hint">` linked by `aria-describedby`, and `aria-invalid="true"` when `invalid`;
  - `danger_form(action, label, confirm)`;
  - `ext(href, text, where="GitHub")` renders the link, then `<span class="ext" aria-hidden="true">↗</span>`, then
    `<span class="sr-only">(opens {where})</span>`.
- `base.html`: one small script. When a form has `data-busy` and is submitted, it disables the submit button and
  sets its text to "working…".
- `main.py`: a `source_label` Jinja filter for shown source strings: `decider guess`/`decider` → `AI estimate`,
  `(pooled)` → `(all projects)`. Nothing else is renamed. Pass `invalid` (the failing form's name) to the
  template on a 400, next to `error`.
- Apply to `settings.html`, `project.html`, `_budget.html` and `_models.html`:
  - the flash macro;
  - the field macro (hints out of placeholders);
  - danger forms for "disable" and "remove token"; "retrain now" stays a normal button with `data-busy`;
  - models table: "Error" shows `±N %` (`exp(err) − 1`), with the raw value and the "median |log…|" explanation
    in a footnote under the table; `Compared with` goes through `source_label`;
  - no inline `display:flex` or `color:var(` styles left.
- Tests: no `style="…display:flex…"` or `color:var(` in any template; the settings page renders with
  `role="status"` after `?msg=budget-saved`; a bad rate gives a 400 page with `role="alert"` and
  `aria-invalid="true"` on that input; the project page has `class="danger"` with an `onsubmit` confirm on
  remove-token and disable. Update the existing assertions that matched old markup (for example
  `test_engine_models.py:214` checks for `color:var(--bad)`).

## Task 3: dashboard (A4, A7, A8, B3, C2, C3, C6, E2) (done)

- Filters: add `aria-label`s to the inputs and selects, `aria-label="all"` to the `*` options and
  `aria-label="Apply filters"` to `run ↵`. Visible text stays the same.
- Drop the muted settings line. The group row becomes
  `<th scope="rowgroup" colspan="5">repo · provider · N tickets · settings · estimates</th>` followed by the
  token and cost cells. Estimates is linked only for GitHub projects (`estimable`, which already exists in
  `main.py`, so pass it per project or put it on the row).
- Columns: Ticket, Title, Status, Sessions, Calls, Total tokens, Est. cost. The token breakdown columns are
  removed. Add a `<caption class="sr-only">`.
- Validation error: shown in the Status cell as muted text under the badge (still on `title` too). The unpriced
  marker becomes "+N unpriced".
- Ticket links carry `start`, `end`, `project` and `agent`. The title link is `ext()`.
- Cost and Tokens tiles get `.tile.primary`. Canvas gets `role="img"` and an `aria-label` that includes the top
  ticket and its cost.
- Tests: the dashboard HTML has no "Cache read" header, has `scope="rowgroup"`, a ticket link with `project=` and
  `agent=` when those filters are set, a visible validation error, and `role="img"`.

## Task 4: ticket page (A4, A6, B1, B2, B3, C6, E1) (done)

- `queries.ticket_lifetime(conn, ticket_id)`: `SUMS` over all of the ticket's usage, with no date or agent filter.
  Add it to `ticket_context` as `lifetime`.
- `<section id="summary">` under the heading:
  - spent (lifetime tokens, USD, "all time"), the budget in force (`budget_value`, plus the admin badge using
    `.badge.info`), and the expected tokens and suggested budget;
  - one `<meter>` per budget limit that is set (`value` = spent, `max` = limit, `low`/`high` at 80 %/100 % of
    the limit, and the % as text). The text colour is `--warn` at 80 % or more and `--bad` over 100 %;
  - otherwise "no budget set" / "not yet scored".
- Reorder the sections: summary, usage (the date-range tiles and tables), estimate, estimate vs actual, pull
  requests, budget (status, clients, history), then a final `<section id="admin">` holding the admin budget form
  and the hand-entered hours form.
  Done as `<section id="admin">` wrapping `<section id="admin-budget">` and `<section id="effort">`, since
  the tests' `section()` helper only reads sections without nested ones.
- B3:
  - both forms carry hidden `start`, `end`, `project` and `agent` inputs;
  - `set_effort` / `set_admin_budget` / `clear_admin_budget` read them, then build the redirect query and the
    400 context's `Filters` from them, instead of using `Filters.parse()`;
  - `cd ..` keeps all four filters.
- Wording: sources go through `source_label`. "baseline" → "first estimate". "late" shows its explanation as
  text. Flashes use the macro. Fields use the macro, so a 400 marks the bad input. "clear admin budget" becomes a
  danger form. PR and issue links use `ext()`.
- Tests:
  - the summary shows lifetime spend even when the date range excludes it;
  - meter values are right, with a `--warn`/`--bad` class at 80 %/120 %;
  - the section order (ids in order: summary, usage…, admin);
  - a 400 on the effort form keeps `start=` and marks `aria-invalid`;
  - the effort save redirect keeps `start`/`end`;
  - "AI estimate" is shown instead of "decider".

  Update the existing `TicketPageTest` assertions that depended on the old order or words.

## Task 5: estimates page (A4, A7, C3, C5, E1, E3) (done)

- Columns: Ticket, Title, Budget, Agent tier, Expected tokens, Agent cost, Net saving, Flags. Each row's last
  cell has a `<details><summary>more</summary>…</details>` holding human tier, implement h, review h, human
  cost, review cost, suggested budget and token source.
- `money()` gets a `quiet` form, which the table cells use: `—` when no hourly rate is set. The tile keeps the
  linked "set an hourly rate".
- The column explanations ("[admin] = set by the admin, locked on clients", "the percentile is named", "late =
  scored after work on the ticket started") move into a footnote `<p class="comment">` under the table. The
  "admin" badge becomes `.badge.info`. Add a `<caption class="sr-only">`.
- Tile labels: "Bucket accuracy" → "In predicted range", and "Actual ÷ expected" keeps its explanation line.
  Sources go through `source_label`. Title links use `ext()`. Unscored rows span the new column count.
- Tests: the estimates HTML has 8 headers, no empty `<th>`, and no repeated "set an hourly rate" in `<td>`s (it
  appears once, in the tile); the footnote text is present; `badge info` appears for an admin budget.

## Task 6: docs (done)

- `CLAUDE.md`: one line on the dashboard conventions (shared macros, `source_label`, theme tokens, no inline
  layout styles, the ticket summary uses lifetime totals).
- `gotchas.md`: the ticket summary is lifetime while the usage tables follow the date range. A11y checks live in
  `test_ui.py`.
- Mark `docs/prd/dashboard-ux.md` as shipped.

## Risks

- **Tests that match old markup or words** (`test_api.py`, `test_budgets.py`, `test_engine_models.py`). Each
  task updates the ones it breaks, and changes only the assertion, never the behaviour under test.
- **Light-theme contrast.** Picking the palette by eye will miss. The token test in Task 1 is the guard, and it
  covers both palettes.
- **Sticky headers.** `max-height` on `.table-wrap` adds a second scroll area on short screens. 70vh keeps it
  rare, and the page tables are short.
- **`<meter>` styling** varies by browser. The percentage text and colour carry the meaning, and the bar is
  extra.
- **`confirm()`.** The Chrome automation can't handle it, so live checks shouldn't click danger buttons.
- **Breadcrumb links for project pages** need the project id in every template that extends `base.html`. All
  of them already have `project` or `ticket` with ids.
