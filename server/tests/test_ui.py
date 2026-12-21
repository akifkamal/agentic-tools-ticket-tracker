"""Dashboard accessibility checks: the templates, their CSS and the shared macros (no DB), and the rendered pages
(need a Postgres at TEST_DATABASE_URL, see test_api)."""
import json
import re
import shutil
import subprocess
import tempfile
import unittest
import uuid
from datetime import date
from pathlib import Path

from jinja2 import Environment, FileSystemLoader

from app.main import (TEMPLATE_FILTERS, duration, error_pct, flow_summary, flow_view, shadow_status, source_label,
                      trend_chart)
from app import queries
from app.config import Settings
from app.main import create_app
from fastapi.testclient import TestClient
from tests.test_api import (RAW_TOKEN, SAME_ORIGIN, TEST_DB, EstimatesCase, SettingsCase, answers, body, section,
                            session, usage)
from tests.test_engine_models import ModelCase

TEMPLATES = Path(__file__).resolve().parents[1] / "app" / "templates"
BASE = (TEMPLATES / "base.html").read_text(encoding="utf-8")
# E4: every template is free of inline layout and colour styles.
CLEAN_TEMPLATES = sorted(p.name for p in TEMPLATES.glob("*.html"))

TEXT_TOKENS = ("--text", "--muted", "--link", "--accent", "--ok", "--bad", "--warn", "--neutral")
AGENT_TOKENS = ("--agent-claude", "--agent-codex", "--agent-opencode")


def tokens(block):
    """The `--name: #hex` pairs declared in a CSS block."""
    return dict(re.findall(r"(--[\w-]+):\s*(#[0-9a-fA-F]{6})\b", block))


def first_root(css):
    """The body of the first `:root… { … }` rule in css (`:root`, `:root[data-theme=…]`, `:root:not(…)`)."""
    m = re.search(r":root[^{]*\{([^}]*)\}", css)
    return m.group(1) if m else ""


def chosen_light():
    """The light tokens applied when the viewer picks light with the theme switch."""
    m = re.search(r':root\[data-theme="light"\]\s*\{([^}]*)\}', BASE)
    return tokens(m.group(1)) if m else {}


def palettes():
    dark = tokens(first_root(BASE))
    m = re.search(r"@media\s*\(prefers-color-scheme:\s*light\)\s*\{(.*?)\n  \}", BASE, re.S)
    light = tokens(first_root(m.group(1))) if m else {}
    return {"dark": dark, "light": light}


def luminance(hex_color):
    def channel(c):
        c /= 255
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4
    r, g, b = (int(hex_color[i:i + 2], 16) for i in (1, 3, 5))
    return 0.2126 * channel(r) + 0.7152 * channel(g) + 0.0722 * channel(b)


def contrast(a, b):
    hi, lo = sorted((luminance(a), luminance(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


class ThemeTest(unittest.TestCase):
    def test_decorative_content_is_silent(self):
        # A1: screen readers skip the terminal prefixes and brackets. A rule may lead with a plain `content` as the
        # fallback for browsers without alt text, as long as its last `content` has the empty alternative.
        rules = [r for r in re.findall(r"\{([^{}]*)\}", BASE) if re.search(r'content:\s*"[^"]+"', r)]
        self.assertTrue(rules)
        for rule in rules:
            self.assertRegex(re.findall(r"content:[^;}]*", rule)[-1], r'/\s*""', rule)

    def test_text_tokens_reach_aa_contrast(self):
        # A2: every text colour reaches 4.5:1 on the page and panel backgrounds, and on the hovered and group rows
        # of tables, in both themes.
        for theme, palette in palettes().items():
            for bg in ("--bg", "--panel", "--panel-hover", "--group"):
                self.assertIn(bg, palette, theme)
                for token in TEXT_TOKENS:
                    self.assertIn(token, palette, f"{theme} {token}")
                    ratio = contrast(palette[token], palette[bg])
                    self.assertGreaterEqual(ratio, 4.5, f"{theme} {token} on {bg}: {ratio:.2f}")

    def test_agent_tokens_reach_non_text_contrast(self):
        # Activity flow A4: the agent colours are in every palette block (the two light ones still match, see
        # test_theme_switch) and reach 3:1 on --panel in both themes.
        for theme, palette in palettes().items():
            for token in AGENT_TOKENS:
                self.assertIn(token, palette, f"{theme} {token}")
                ratio = contrast(palette[token], palette["--panel"])
                self.assertGreaterEqual(ratio, 3, f"{theme} {token} on --panel: {ratio:.2f}")

    def test_light_theme_and_color_scheme_meta(self):
        # E5
        self.assertIn('<meta name="color-scheme" content="dark light">', BASE)
        self.assertIn("prefers-color-scheme: light", BASE)

    def test_theme_switch(self):
        # E5: the OS setting applies unless the viewer picks a theme; a pick overrides it both ways and uses the
        # same light palette as the OS setting.
        self.assertIn(':root:not([data-theme="dark"])', BASE)
        self.assertEqual(chosen_light(), palettes()["light"])
        self.assertTrue(chosen_light())
        self.assertRegex(BASE, r'<button[^>]*id="theme"[^>]*type="button"|<button[^>]*type="button"[^>]*id="theme"')
        # The pick is set before the first paint, and storage that throws (private mode) leaves the OS setting.
        head = BASE.split("</head>")[0]
        self.assertIn("localStorage", head)
        self.assertIn("try", head)
        self.assertIn("themechange", (TEMPLATES / "dashboard.html").read_text(encoding="utf-8"))

    def test_no_hard_coded_surface_colours(self):
        # E5: surfaces follow the tokens, so the light theme has no dark leftovers.
        css = re.sub(r":root\s*\{[^}]*\}", "", BASE.split("</style>")[0])  # the tokens themselves are fine
        for literal in ("rgba(10, 10, 10", "#0d0d0d", "#000;"):
            self.assertFalse(literal in css, literal)
        dashboard = (TEMPLATES / "dashboard.html").read_text(encoding="utf-8")
        self.assertNotIn('"#000"', dashboard)

    def test_sticky_header_scroll_container(self):
        # C4: the table wrapper scrolls vertically, so its sticky th has something to stick to.
        m = re.search(r"\.table-wrap\s*\{([^}]*)\}", BASE)
        self.assertIn("max-height", m.group(1))
        self.assertRegex(m.group(1), r"overflow:\s*auto")

    def test_links_in_headers_and_tiles_are_underlined(self):
        # A3: the dashboard's group-row repo link (a th) and the estimates tile's "set an hourly rate".
        rule = re.search(r"([^{}]*\btd a\b[^{}]*)\{[^}]*text-decoration:\s*underline", BASE).group(1)
        selectors = {s.strip() for s in rule.split(",")}
        for selector in ("th a", ".tile a"):
            self.assertIn(selector, selectors)

    def test_breadcrumb_nav(self):
        # C1
        self.assertRegex(BASE, r'<nav[^>]*aria-label="Breadcrumb"')
        self.assertIn("{% block crumbs %}", BASE)
        self.assertNotIn("{% block crumb %}", BASE)
        for page in TEMPLATES.glob("*.html"):
            text = page.read_text(encoding="utf-8")
            self.assertNotIn("{% block crumb %}", text, page.name)
            if "{% block crumbs %}" in text:
                self.assertIn('aria-current="page"', text, page.name)


def macros():
    env = Environment(loader=FileSystemLoader(str(TEMPLATES)), autoescape=True)
    env.filters.update(TEMPLATE_FILTERS)
    return env.get_template("_macros.html").module


def tag(page, name):
    """The <input> tag of the field `name`."""
    found = re.search(rf'<input[^>]*\bname="{name}"[^>]*>', page)
    assert found, f"no input {name}"
    return found.group(0)


class MarkupTest(unittest.TestCase):
    def test_no_inline_layout_or_colour_styles(self):
        # E4: layout and flash colours come from classes (.stack, .row, .notice).
        for name in CLEAN_TEMPLATES:
            text = (TEMPLATES / name).read_text(encoding="utf-8")
            for style in re.findall(r'style="([^"]*)"', text):
                self.assertNotIn("display:flex", style.replace(" ", ""), name)
                self.assertNotIn("color:var(", style.replace(" ", ""), name)

    def test_source_label(self):
        # E1: shown sources use plain terms; anything else is left as it is.
        self.assertEqual(source_label("decider guess"), "AI estimate")
        self.assertEqual(source_label("decider"), "AI estimate")
        self.assertEqual(source_label("history or decider guess"), "history or AI estimate")
        self.assertEqual(source_label("classifier v2 (pooled)"), "classifier v2 (all projects)")
        self.assertEqual(source_label("classifier v1 (project)"), "classifier v1 (project)")
        self.assertEqual(source_label("classifier v3 (project · claude-opus-4-5)"),
                         "classifier v3 (this repo · claude-opus-4-5)")
        self.assertEqual(source_label("history n=5 (project)"), "history n=5 (project)")
        self.assertEqual(source_label("history (12 tickets)"), "history (12 tickets)")
        self.assertIsNone(source_label(None))

    def test_error_pct(self):
        self.assertEqual(error_pct(0.25), "±28 %")
        self.assertEqual(error_pct(0.75), "±112 %")
        self.assertEqual(error_pct(0.0), "±0 %")

    def test_shadow_status(self):
        # Stage 6: a scope's stored shadow check of one kind, as the settings pages say it.
        from datetime import datetime, timezone
        check = {"n": 10, "error_classifier": 0.2, "error_baseline": 0.5, "win_share": 0.3, "live": False,
                 "live_since": None}
        self.assertEqual(shadow_status(None, 10, "tokens"), "recording, no finished tickets yet")
        self.assertEqual(shadow_status({**check, "n": 0, "error_classifier": None, "error_baseline": None,
                                        "win_share": None}, 10, "tokens"), "recording, no finished tickets yet")
        self.assertEqual(shadow_status({**check, "n": 3}, 10, "tokens"), "recording, 3 of 10 finished tickets")
        self.assertEqual(shadow_status(check, 10, "tokens"),
                         "recording, not ahead of history/AI estimate (errors ±22 % vs ±65 %, closer on 30 %)")
        self.assertEqual(shadow_status(check, 10, "review"),
                         "recording, not ahead of the AI estimate (errors ±22 % vs ±65 %, closer on 30 %)")
        since = datetime(2026, 12, 1, 9, 30, tzinfo=timezone.utc)
        self.assertEqual(shadow_status({**check, "win_share": 0.8, "live": True, "live_since": since}, 10, "tokens"),
                         "live since 2026-12-01 09:30 UTC (errors ±22 % vs ±65 %, closer on 80 %)")
        self.assertEqual(shadow_status({**check, "n": 10}, 20, "tokens"), "recording, 10 of 20 finished tickets")

    def test_duration(self):
        # T3: session time as hours and minutes.
        self.assertEqual(duration(3900), "1h 05m")
        self.assertEqual(duration(3600), "1h 00m")
        self.assertEqual(duration(26 * 3600 + 60), "26h 01m")
        self.assertEqual(duration(45 * 60 + 59), "45m")
        self.assertEqual(duration(60), "1m")
        self.assertEqual(duration(59.9), "<1m")
        self.assertEqual(duration(0), "<1m")
        self.assertEqual(duration(-300), "<1m")  # clock skew never shows a negative time
        self.assertEqual(duration(None), "—")
        self.assertIs(TEMPLATE_FILTERS["duration"], duration)

    def test_topbar_links_trends(self):
        # M1: dashboard (crumb) -> trends -> settings.
        self.assertRegex(BASE, r'<a class="nav" href="/trends">trends</a>\s*<a class="nav" href="/settings">settings</a>')


FLOW_JS = TEMPLATES / "_flow.js"


class FlowScriptTest(unittest.TestCase):
    """Activity flow P2-P6, A3: the panel's script (templates/_flow.js), checked as text; the animation itself is
    checked by hand in a browser."""

    def script(self):
        return FLOW_JS.read_text(encoding="utf-8")

    def test_dashboard_includes_the_script(self):
        dashboard = (TEMPLATES / "dashboard.html").read_text(encoding="utf-8")
        self.assertRegex(dashboard, r'<script>\s*\{% include "_flow.js" %\}\s*</script>')

    def test_reads_the_data_and_the_preferences(self):
        js = self.script()
        self.assertIn('getElementById("flow-data")', js)
        self.assertIn("prefers-reduced-motion", js)
        self.assertIn("prefers-color-scheme", js)
        self.assertIn('"themechange"', js)
        self.assertIn("ResizeObserver", js)
        self.assertIn("devicePixelRatio", js)

    def test_storage_is_wrapped_in_try(self):
        # Storage that throws (private mode, blocked site data) must not break the panel.
        js = self.script()
        lines = [line for line in js.splitlines() if "localStorage" in line]
        self.assertTrue(lines)
        for line in lines:
            self.assertRegex(line, r"try\s*\{.*localStorage", line)

    def test_labels_are_outlined_over_the_bands(self):
        # A label can sit on a band (the replay's fill), so it is stroked with the background to stay readable.
        js = self.script()
        self.assertIn("strokeText", js)
        self.assertIn("text(fit(label, room, !left), x, cy - 6, labelColor, size, align, weight, true);", js)

    def test_no_html_built_from_data(self):
        # Labels are user-controlled (user names, hosts, models): DOM nodes and textContent only.
        js = self.script()
        for sink in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write"):
            self.assertNotIn(sink, js)

    def test_plain_javascript(self):
        # No Jinja inside: the data comes from the flow-data element.
        js = self.script()
        for marker in ("{{", "{%", "{#"):
            self.assertNotIn(marker, js)

    def test_no_debug_hooks(self):
        js = self.script()
        self.assertNotIn("__dbg", js)
        self.assertNotIn("console.", js)

    def test_play_button_swaps_its_text(self):
        # P4: the button reads "play" or "pause"; aria-pressed on top of a changing name would contradict it.
        js = self.script()
        self.assertIn('playBtn.textContent = on ? "pause" : "play"', js)
        self.assertNotIn("aria-pressed", js)

    def test_known_agents_is_not_an_object_lookup(self):
        # An agent named "constructor" or "toString" must get the neutral colour, not an inherited property.
        js = self.script()
        self.assertRegex(js, r"KNOWN_AGENTS = new Set\(")
        self.assertIn("KNOWN_AGENTS.has(", js)

    def test_pointer_cancel_and_scrub_drag(self):
        # P4, P5: a cancelled pointer leaves no half-click; the scrubber follows playback after a drag.
        js = self.script()
        self.assertIn('cv.addEventListener("pointercancel"', js)
        for event in ("pointerdown", "pointerup", "pointercancel", "change"):
            self.assertIn(f'scrub.addEventListener("{event}"', js)
        self.assertNotIn("document.activeElement !== scrub", js)

    def test_labels_keep_full_contrast(self):
        # A dimmed node's label is drawn in --muted at full alpha: muted text at 0.8 alpha falls under 4.5:1 on
        # --panel (3.5:1 dark, 4.1:1 light), while the tokens themselves are checked at full strength above.
        js = self.script()
        self.assertNotIn("dimmed ? 0.8", js)
        self.assertIn("dimmed ? C.muted : C.text", js)

    def test_canvas_size_limits(self):
        # Very tall canvases (hundreds of tickets) at high pixel ratios stay inside browser canvas limits.
        js = self.script()
        self.assertIn("16384", js)
        self.assertIn("16e6", js)

    @unittest.skipUnless(shutil.which("node"), "node is not installed")
    def test_parses(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "flow.js"
            path.write_text(self.script(), encoding="utf-8")
            result = subprocess.run(["node", "--check", str(path)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)


def flow_node(id, tokens, **extra):
    return {"id": id, "label": id, "tokens": tokens, "cost": 0.0, "calls": 1, **extra}


class FlowViewTest(unittest.TestCase):
    """Activity flow A1 and the ticket links (D2): the canvas label and the nodes' urls, no DB."""

    def flow(self):
        return {"start": "2026-11-01", "end": "2026-11-30", "buckets": 240,
                "people": [flow_node("ann@a", 3000), flow_node("bob@b", 1500)],
                "agents": [flow_node("claude", 4500)],
                "models": [flow_node("claude-opus-5-5", 4500)],
                "tickets": [flow_node("17", 2500, label="acme/widgets #12", ticket_id=17),
                            flow_node("none", 2000, label="(no ticket)", ticket_id=None)],
                # ann: 2000 on (no ticket), 1000 on #12; bob: 1500 on #12
                "events": [[0, 0, 0, 0, 1, 2000, 0.0, 1], [3, 0, 0, 0, 0, 1000, 0.0, 1],
                           [5, 1, 0, 0, 0, 1500, 0.0, 1]]}

    def test_summary(self):
        self.assertEqual(flow_summary(self.flow()),
                         "Activity flow, 2026-11-01 to 2026-11-30: 2 people, 1 agent, 1 model, 1 ticket and "
                         "work without a ticket; biggest path ann@a → (no ticket), 2.0K tokens")

    def test_summary_sums_the_path_over_buckets(self):
        flow = self.flow()
        flow["events"].append([9, 1, 0, 0, 0, 600, 0.0, 1])  # bob on #12: 2100 in all, more than ann's 2000
        self.assertTrue(flow_summary(flow).endswith("; biggest path bob@b → acme/widgets #12, 2.1K tokens"))

    def test_summary_singular_and_empty(self):
        flow = self.flow()
        flow.update(people=flow["people"][:1], tickets=flow["tickets"][:1], events=[])
        self.assertEqual(flow_summary(flow),
                         "Activity flow, 2026-11-01 to 2026-11-30: 1 person, 1 agent, 1 model, 1 ticket")

    def test_summary_only_work_without_a_ticket(self):
        flow = self.flow()
        flow.update(tickets=flow["tickets"][1:], events=[])
        self.assertEqual(flow_summary(flow), "Activity flow, 2026-11-01 to 2026-11-30: 2 people, 1 agent, 1 model, "
                                             "work without a ticket")

    def test_view_adds_ticket_urls_and_summary(self):
        f = queries.Filters(date(2026, 11, 1), date(2026, 11, 30), 3, "claude")
        flow = flow_view(self.flow(), f)
        self.assertEqual(flow["tickets"][0]["url"],
                         "/tickets/17?start=2026-11-01&end=2026-11-30&project=3&agent=claude")
        self.assertIsNone(flow["tickets"][1]["url"])
        self.assertEqual(flow["summary"], flow_summary(self.flow()))


def trend_row(week, tickets=1, **values):
    row = {"week": week, "tickets": tickets}
    for metric in ("turns", "tokens", "sessions", "hours"):
        row[f"{metric}_p50"] = values.get(f"{metric}_p50", 1.0)
        row[f"{metric}_p75"] = values.get(f"{metric}_p75", 2.0)
    return row


class TrendChartTest(unittest.TestCase):
    """M3, M5: the chart's weeks are continuous, weeks without finished tickets are gaps (None)."""

    def test_weeks_fill_gaps_with_none(self):
        rows = [trend_row(date(2026, 10, 12), turns_p50=12.0, turns_p75=15.5, tokens_p50=2500.4),
                trend_row(date(2026, 10, 26), turns_p50=7.0, hours_p50=1.0833)]
        chart = trend_chart(rows, date(2026, 10, 8), date(2026, 11, 3))  # a Thursday to a Tuesday
        self.assertEqual(chart["weeks"], ["2026-10-05", "2026-10-12", "2026-10-19", "2026-10-26", "2026-11-02"])
        turns = chart["series"]["turns"]
        self.assertEqual(turns["p50"], [None, 12.0, None, 7.0, None])
        self.assertEqual(turns["p75"], [None, 15.5, None, 2.0, None])
        self.assertEqual(chart["series"]["tokens"]["p50"], [None, 2500, None, 1, None])
        self.assertEqual(chart["series"]["hours"]["p50"], [None, 1.0, None, 1.08, None])
        self.assertEqual(turns["summary"], "Median turns per finished ticket by week; "
                                           "first week (2026-10-12) 12, last week (2026-10-26) 7")
        self.assertIn("first week (2026-10-12) 2.5K", chart["series"]["tokens"]["summary"])
        self.assertIn("last week (2026-10-26) 1h 05m", chart["series"]["hours"]["summary"])

    def test_one_week(self):
        chart = trend_chart([trend_row(date(2026, 10, 12), sessions_p50=1.5)], date(2026, 10, 12),
                            date(2026, 10, 18))
        self.assertEqual(chart["weeks"], ["2026-10-12"])
        self.assertEqual(chart["series"]["sessions"]["summary"],
                         "Median sessions per finished ticket by week; week of 2026-10-12 1.5")

    def test_no_rows(self):
        chart = trend_chart([], date(2026, 10, 1), date(2026, 10, 31))
        self.assertEqual(len(chart["weeks"]), 5)
        self.assertTrue(all(v is None for v in chart["series"]["turns"]["p50"]))

    def test_flash_macro(self):
        # A5
        m = macros()
        self.assertEqual(str(m.flash("Saved.", None)).strip(), '<p class="notice ok" role="status">ok: Saved.</p>')
        self.assertEqual(str(m.flash(None, "<bad>")).strip(),
                         '<p class="notice err" role="alert">error: &lt;bad&gt;</p>')
        self.assertEqual(str(m.flash(None, None)).strip(), "")

    def test_field_macro(self):
        # A6: the hint is linked to its input, and a rejected input says so.
        html = str(macros().field("rate", "rate (USD)", "4.5", hint="blank: 3.00 applies", invalid=True,
                                  id="budget-rate", inputmode="decimal"))
        self.assertIn('<span class="comment" id="rate-hint">blank: 3.00 applies</span>', html)
        self.assertRegex(tag(html, "rate"), r'aria-describedby="rate-hint"')
        self.assertRegex(tag(html, "rate"), r'aria-invalid="true"')
        self.assertRegex(tag(html, "rate"), r'id="budget-rate"')
        self.assertRegex(tag(html, "rate"), r'value="4.5"')
        self.assertIn("<label>rate (USD)", html)
        plain = str(macros().field("rate", "rate", ""))
        self.assertNotIn("aria-invalid", plain)
        self.assertNotIn("aria-describedby", plain)

    def test_danger_form_macro(self):
        # D1: still submits without JavaScript; with it, asks first in the page's modal (base.html), not confirm().
        html = str(macros().danger_form("/x/delete", "remove token", "Remove the token?", {"enabled": 0}))
        self.assertRegex(html, r'<form method="post" action="/x/delete" data-confirm="Remove the token\?"'
                               r' data-confirm-label="remove token">')
        self.assertNotIn("onsubmit", html)
        self.assertIn('<button type="submit" class="danger">remove token</button>', html)
        self.assertIn('<input type="hidden" name="enabled" value="0">', html)

    def test_confirmation_is_a_modal_dialog(self):
        # The page's one <dialog>: labelled by its title, described by the message, cancel focused first.
        base = (TEMPLATES / "base.html").read_text(encoding="utf-8")
        dialog = re.search(r'<dialog id="confirm-dialog".*?</dialog>', base, re.S)
        self.assertIsNotNone(dialog)
        self.assertIn('aria-labelledby="confirm-title"', dialog.group(0))
        self.assertIn('aria-describedby="confirm-message"', dialog.group(0))
        self.assertRegex(dialog.group(0), r'<button[^>]*value="cancel"[^>]*autofocus')
        self.assertIn('class="danger"', dialog.group(0))
        self.assertIn("showModal()", base)
        # No native alert/confirm/prompt dialogs in the dashboard (window.confirm is the fallback without <dialog>).
        for path in TEMPLATES.glob("*"):
            text = path.read_text(encoding="utf-8")
            self.assertIsNone(re.search(r"(?<![\w.])(alert|confirm|prompt)\(", text), path.name)

    def test_ext_macro(self):
        # C6
        html = str(macros().ext("https://github.com/acme/widgets", "acme/widgets"))
        self.assertIn('<a href="https://github.com/acme/widgets">acme/widgets</a>', html)
        self.assertIn('<span class="ext" aria-hidden="true">↗</span>', html)
        self.assertIn('<span class="sr-only">(opens GitHub)</span>', html)

    def test_busy_script(self):
        # D2: a page restored from the back/forward cache gets its buttons back.
        self.assertIn("data-busy", BASE)
        self.assertIn("working…", BASE)
        script = re.search(r"<script>(.*?data-busy.*?)</script>", BASE, re.S).group(1)
        self.assertIn('addEventListener("pageshow"', script)
        self.assertIn("persisted", script)
        self.assertIn("disabled = false", script)

    def test_wording(self):
        # E1
        settings = (TEMPLATES / "settings.html").read_text(encoding="utf-8")
        self.assertIn("all-projects classifier models", settings)
        self.assertNotIn("pooled", settings)
        estimates = (TEMPLATES / "estimates.html").read_text(encoding="utf-8")
        self.assertIn("in the predicted token range", estimates)
        self.assertNotIn("bucket", estimates)


def uncaptioned(page):
    """The opening tags of the tables in `page` that don't start with a <caption>."""
    return re.findall(r"<table[^>]*>(?!\s*<caption)", page)


def back_link(page):
    """The `cd ..` link of a page."""
    found = re.search(r"<a [^>]*>cd \.\.</a>", page)
    assert found, "no cd .. link"
    return found.group(0)


@unittest.skipUnless(TEST_DB, "set TEST_DATABASE_URL to run the database tests")
class SettingsPagesTest(SettingsCase):
    def test_flash_is_announced(self):
        page = self.client.get("/settings?msg=budget-saved", auth=("u", "p")).text
        self.assertIn('<p class="notice ok" role="status">ok: Budgeting saved.</p>', page)
        page = self.client.get(f"/projects/{self.gh}/settings?msg=token-removed", auth=("u", "p")).text
        self.assertIn('role="status">ok: Token removed.', page)

    def test_bad_rate_marks_that_input(self):
        resp = self.client.post("/settings", data={"usd_per_mtok": "abc"}, auth=("u", "p"), headers=SAME_ORIGIN)
        self.assertEqual(resp.status_code, 400)
        self.assertIn('role="alert">error: The rate must be a number.', resp.text)
        self.assertIn('aria-invalid="true"', tag(resp.text, "usd_per_mtok"))
        for other in ("budget_model", "hourly_rate"):
            self.assertNotIn("aria-invalid", tag(resp.text, other))
        resp, _ = self.post(self.gh, "budget", {"hourly_rate": "20000"})
        self.assertEqual(resp.status_code, 400)
        self.assertIn('aria-invalid="true"', tag(resp.text, "hourly_rate"))
        self.assertNotIn("aria-invalid", tag(resp.text, "usd_per_mtok"))
        resp, _ = self.post(self.gh, "budget", {"budget_model": "m" * 201})
        self.assertIn('aria-invalid="true"', tag(resp.text, "budget_model"))

    def test_budget_400_keeps_every_section(self):
        # A 400 on a budgeting form shows the same page as the GET, models and projects included.
        resp = self.client.post("/settings", data={"usd_per_mtok": "abc"}, auth=("u", "p"), headers=SAME_ORIGIN)
        self.assertEqual(resp.status_code, 400)
        self.assertIn('<section id="models">', resp.text)
        self.assertIn(f'href="/projects/{self.other}/settings"', resp.text)
        resp, _ = self.post(self.gh, "budget", {"hourly_rate": "abc"})
        self.assertEqual(resp.status_code, 400)
        self.assertIn('<section id="models">', resp.text)

    def test_cd_links_are_named(self):
        # A8
        for path, label in (("/settings", "Back to the dashboard"),
                            (f"/projects/{self.gh}/settings", "Back to the acme/widgets dashboard"),
                            (f"/projects/{self.gh}/estimates", "Back to the acme/widgets dashboard")):
            page = self.client.get(path, auth=("u", "p")).text
            self.assertIn(f'aria-label="{label}"', back_link(page), path)

    def test_global_settings_lists_every_project(self):
        # C2: idle projects (no usage in the dashboard's range) still have a way to their settings.
        page = self.client.get("/settings", auth=("u", "p")).text
        for project in (self.gh, self.other):
            self.assertIn(f'href="/projects/{project}/settings"', page)
        self.assertIn(f'href="/projects/{self.gh}/estimates"', page)
        self.assertNotIn(f'href="/projects/{self.other}/estimates"', page)

    def test_hints_are_linked(self):
        for path in ("/settings", f"/projects/{self.gh}/settings"):
            page = self.client.get(path, auth=("u", "p")).text
            for name in ("budget_model", "usd_per_mtok", "hourly_rate"):
                self.assertIn(f'aria-describedby="{name}-hint"', tag(page, name), path)
                self.assertIn(f'id="{name}-hint"', page, path)
                self.assertNotIn("placeholder=", tag(page, name), path)
            self.assertIn('id="budget-model"', tag(page, "budget_model"))  # the prefill script finds them
            self.assertIn('id="budget-rate"', tag(page, "usd_per_mtok"))

    def test_bad_token_marks_the_token_input(self):
        resp, _ = self.post(self.gh, "token", {"token": ""})
        self.assertEqual(resp.status_code, 400)
        self.assertIn('aria-invalid="true"', tag(resp.text, "token"))
        self.assertIn("aria-label=", tag(resp.text, "token"))

    def test_danger_forms_confirm(self):
        # D1
        self.post(self.gh, "estimates", {"enabled": "1"})
        self.post(self.gh, "token", {"token": RAW_TOKEN})
        page = self.client.get(f"/projects/{self.gh}/settings", auth=("u", "p")).text
        for action in ("estimates", "token/delete"):
            form = re.search(rf'<form[^>]*action="/projects/{self.gh}/settings/{action}".*?</form>', page, re.S)
            self.assertIsNotNone(form, action)
            self.assertIn("data-confirm=", form.group(0), action)
            self.assertIn('class="danger"', form.group(0), action)
        self.post(self.gh, "estimates", {"enabled": "0"})
        page = self.client.get(f"/projects/{self.gh}/settings", auth=("u", "p")).text
        form = re.search(rf'<form[^>]*action="/projects/{self.gh}/settings/estimates".*?</form>', page, re.S)
        self.assertNotIn("data-confirm", form.group(0))  # enabling isn't destructive

    def test_settings_tabs(self):
        # T1: one tab bar of links on both settings pages, the current tab marked.
        for path, current in (("/settings", "/settings"), ("/settings/credentials", "/settings/credentials")):
            page = self.client.get(path, auth=("u", "p")).text
            nav = re.findall(r'<nav class="tabs" aria-label="settings sections">(.*?)</nav>', page, re.S)
            self.assertEqual(len(nav), 1, path)
            links = dict(re.findall(r'<a href="([^"]+)"([^>]*)>', nav[0]))
            self.assertEqual(set(links), {"/settings", "/settings/credentials"}, path)
            for href, attrs in links.items():
                self.assertEqual('aria-current="page"' in attrs, href == current, (path, href))
        page = self.client.get("/settings/credentials", auth=("u", "p")).text
        self.assertRegex(page, r'<a href="/">dashboard</a>/<a href="/settings">settings</a>/'
                               r'<a href="/settings/credentials" aria-current="page">credentials</a>')
        self.assertIn('aria-label="Back to settings"', back_link(page))
        self.assertRegex(page, r'<form[^>]*method="post" action="/settings/credentials"')
        self.assertIn('maxlength="64"', tag(page, "name"))

    def test_tabs_css_uses_tokens(self):
        rules = re.findall(r"\.tabs[^{]*\{([^}]*)\}", BASE)
        self.assertTrue(rules)
        self.assertNotRegex(" ".join(rules), r"#[0-9a-fA-F]{3}")

    def test_retrain_form_is_busy(self):
        # D2
        for path, action in (("/settings", "/settings/retrain"),
                             (f"/projects/{self.gh}/settings", f"/projects/{self.gh}/settings/retrain")):
            page = self.client.get(path, auth=("u", "p")).text
            self.assertRegex(page, rf'<form[^>]*action="{action}"[^>]*data-busy')


@unittest.skipUnless(TEST_DB, "set TEST_DATABASE_URL to run the database tests")
class DashboardPageTest(SettingsCase):
    """acme/widgets #12 (GitHub) and gitlab.com/team/app PROJ-7, both with usage on 2026-11-18."""
    PERIOD = {"start": "2026-11-01", "end": "2026-11-30"}

    def page(self, **params):
        return self.client.get("/", params={**self.PERIOD, **params}, auth=("u", "p")).text

    def group(self, page, repo):
        """The group row of `repo`."""
        found = re.search(rf'<tr class="group">(?:(?!</tr>).)*?{re.escape(repo)}.*?</tr>', page, re.S)
        self.assertIsNotNone(found, repo)
        return found.group(0)

    def test_narrow_table_with_row_groups(self):
        # C3, A7
        page = self.page()
        self.assertNotIn("Cache read", page)
        self.assertNotIn(">Input<", page)
        self.assertIn("<th>Ticket</th>", page)
        self.assertIn('<th class="num">Total tokens</th>', page)
        self.assertRegex(page, r'<caption class="sr-only">[^<]+</caption>')
        self.assertEqual(page.count('scope="rowgroup"'), 2)
        self.assertNotRegex(page, r"<th[^>]*>\s*</th>")

    def test_each_group_has_its_own_tbody(self):
        # A7: scope="rowgroup" covers only that project's rows; projects are grouped by id, not by repo name.
        with self.app.state.pool.connection() as conn:
            client_id = conn.execute("SELECT client_id FROM clients").fetchone()["client_id"]
            twin = conn.execute("INSERT INTO projects (provider, repo) VALUES ('gitlab', 'acme/widgets') "
                                "RETURNING project_id").fetchone()["project_id"]
            conn.execute("INSERT INTO usage (client_id, usage_id, session_id, agent, project_id, input_tokens, "
                         "cost_usd, recorded_at) VALUES (%s, 'tw1', 'stw', 'claude', %s, 10, 0.01, "
                         "'2026-11-18T10:00:00Z')", (client_id, twin))
        page = self.page()
        self.assertEqual(page.count('<tr class="group">'), 3)
        tbodies = re.findall(r"<tbody>(.*?)</tbody>", page, re.S)
        self.assertEqual(len(tbodies), 3)
        self.assertEqual(page.count("<tbody>"), 3)
        for tbody in tbodies:
            self.assertEqual(tbody.count('<tr class="group">'), 1)
            self.assertTrue(tbody.lstrip().startswith('<tr class="group">'), tbody)
        self.assertIn(f'href="/projects/{twin}/settings"', page)

    def test_bad_filters_are_422_not_500(self):
        # Dates or project ids that overflow are rejected like any other bad filter.
        for params in ({"end": "9999-12-31"}, {"start": "9999-12-31"}, {"project": "99999999999"},
                       {"project": "0"}, {"end": "0001-01-01"}):
            resp = self.client.get("/", params=params, auth=("u", "p"))
            self.assertEqual(resp.status_code, 422, params)

    def test_group_row_links(self):
        # C2, C6: the settings line is gone; each group row links its settings, GitHub ones also estimates.
        page = self.page()
        self.assertNotIn("settings: <a", page)
        gh, other = self.group(page, "acme/widgets"), self.group(page, "gitlab.com/team/app")
        self.assertIn(f'href="/projects/{self.gh}/settings"', gh)
        self.assertIn(f'href="/projects/{self.gh}/estimates"', gh)
        self.assertIn(f'href="/projects/{self.other}/settings"', other)
        self.assertNotIn("/estimates", other)
        self.assertIn('<span class="sr-only">(opens GitHub)</span>', gh)  # the repo link

    def test_ticket_links_keep_the_filters(self):
        # B3
        page = self.page(project=str(self.gh), agent="claude")
        link = re.search(r'<a href="(/tickets/\d+\?[^"]*)"', page).group(1)
        for part in ("start=2026-11-01", "end=2026-11-30", f"project={self.gh}", "agent=claude"):
            self.assertIn(part, link)
        ticket = self.client.get(link.replace("&amp;", "&"), auth=("u", "p"))
        self.assertEqual(ticket.status_code, 200)

    def test_validation_error_and_unpriced_are_visible(self):
        # A4
        with self.app.state.pool.connection() as conn:
            conn.execute("UPDATE tickets SET validation_status = 'unverified', validation_error = 'rate limited'")
        self.sync(body(str(uuid.uuid4()), sessions=[session("s5", "12")], usage=[usage("u9", "s5", "12", cost=None)]))
        page = self.page()
        self.assertRegex(page, r'<span class="badge unverified" title="rate limited">unverified</span>\s*'
                               r'<div class="muted wrap">rate limited</div>')
        self.assertIn("+1 unpriced", page)

    def test_filters_have_accessible_names(self):
        # A8: the terminal labels stay visible.
        page = self.page()
        self.assertRegex(page, r'--from <input[^>]*aria-label="From date"')
        self.assertRegex(page, r'--to <input[^>]*aria-label="To date"')
        self.assertRegex(page, r'<select name="project" aria-label="Project">')
        self.assertRegex(page, r'<select name="agent" aria-label="Agent">')
        self.assertEqual(page.count('<option value="" aria-label="all">*</option>'), 2)
        self.assertIn('<button type="submit" aria-label="Apply filters">run ↵</button>', page)

    def test_turns_column_and_tile(self):
        # T1, T2: #12 has two sessions (3 + 4 turns) and a subagent session whose turns are left out.
        self.sync(body(str(uuid.uuid4()),
                       sessions=[dict(session("s3", "12"), turns=3), dict(session("s4", "12"), turns=4),
                                 dict(session("s5", "12"), turns=9, parent_id="s3")],
                       usage=[usage("u3", "s3", "12"), usage("u4", "s4", "12"),
                              dict(usage("u5", "s5", "12"), is_subagent=1)]))
        page = self.page()
        self.assertRegex(page, r'<th class="num">Sessions</th><th class="num">Turns</th><th class="num">Calls</th>')
        row = re.search(r'<tr>\s*<td><a href="/tickets/\d+\?[^"]*">#12</a>.*?</tr>', page, re.S).group(0)
        nums = re.findall(r'<td class="num">([^<]*)', row)
        self.assertEqual(nums[:3], ["4", "9", "4"])  # sessions (incl. s1 and the subagent), turns (2 + 3 + 4), calls
        self.assertEqual(page.count('colspan="6"'), 2)  # the group rows still line up
        self.assertNotIn('colspan="5"', page)
        self.assertRegex(page, r'<div class="label">Model calls</div><div class="value">5</div></div>\s*'
                               r'<div class="panel tile"><div class="label">Turns</div><div class="value">11</div>')

    def waste_a_slice(self):
        """#12 gets a second session (2.0K tokens, $0.50) marked wasted: 4.0K tokens, 2.0K useful; 6.0K in all."""
        self.sync(body(str(uuid.uuid4()), sessions=[session("s3", "12")], usage=[usage("u3", "s3", "12")]))
        with self.app.state.pool.connection() as conn:
            conn.execute("UPDATE usage SET wasted = true WHERE usage_id = 'u3'")

    def test_useful_tokens_column(self):
        # R1: Useful tokens right after Total tokens, in the ticket rows and the group rows; colspans line up.
        self.waste_a_slice()
        page = self.page()
        self.assertRegex(page, r'<th class="num">Total tokens</th><th class="num">Useful tokens</th>'
                               r'<th class="num">Est. cost</th>')
        head = re.search(r"<thead>.*?</thead>", page[page.index("tickets by project"):], re.S).group(0)
        columns = len(re.findall(r"<th[ >]", head))
        row = re.search(r'<tr>\s*<td><a href="/tickets/\d+\?[^"]*">#12</a>.*?</tr>', page, re.S).group(0)
        self.assertEqual(re.findall(r'<td class="num">([^<]*)', row)[3:5], ["4.0K", "2.0K"])
        self.assertEqual(len(re.findall(r"<td[ >]", row)), columns)
        for repo, nums in (("acme/widgets", ["4.0K", "2.0K", "$1.00"]), ("gitlab.com/team/app", ["2.0K", "2.0K", "$0.50"])):
            group = self.group(page, repo)
            self.assertEqual(re.findall(r'<td class="num">([^<]*)', group), nums, repo)
            span = int(re.search(r'colspan="(\d+)"', group).group(1))
            self.assertEqual(span + len(re.findall(r"<td[ >]", group)), columns, repo)

    def test_wasted_tile(self):
        # R1: shown only when something in the range is wasted, with its cost and share of the tokens.
        self.assertNotIn('<div class="label">Wasted</div>', self.page())
        self.waste_a_slice()
        page = self.page()
        self.assertRegex(page, r'<div class="panel tile"><div class="label">Wasted</div><div class="value">2.0K</div>\s*'
                               r'<div class="muted">\$0.50 · 33 % of tokens · 4.0K useful</div></div>')
        self.assertLess(page.index('<div class="label">Tokens</div>'), page.index('<div class="label">Wasted</div>'))
        self.assertNotIn('<div class="label">Wasted</div>', self.page(start="2026-10-01", end="2026-10-31"))

    def test_chart_and_tiles(self):
        # A7, E2
        page = self.page()
        canvas = re.search(r'<canvas id="costChart"[^>]*>', page).group(0)
        self.assertIn('role="img"', canvas)
        self.assertRegex(canvas, r'aria-label="[^"]*acme/widgets #12[^"]*\$0\.50')
        self.assertEqual(page.count('class="panel tile primary"'), 2)
        self.assertRegex(page, r'class="panel tile primary"><div class="label">Estimated cost')

    def flow_panel(self, page):
        """The activity flow panel: from its heading to the next h2."""
        found = re.search(r"<h2>activity flow</h2>(.*?)<h2>", page, re.S)
        self.assertIsNotNone(found)
        return found.group(1)

    def test_activity_flow_panel(self):
        # Activity flow P1, P2, A1, A2: between the tiles and the cost chart, with labelled controls.
        page = self.page()
        self.assertLess(page.index('class="tiles"'), page.index("<h2>activity flow</h2>"))
        self.assertLess(page.index("<h2>activity flow</h2>"), page.index("<h2>cost by ticket"))
        panel = self.flow_panel(page)
        canvas = re.search(r'<canvas id="flowChart"[^>]*>', panel).group(0)
        self.assertIn('role="img"', canvas)
        self.assertIn('aria-label="Activity flow, 2026-11-01 to 2026-11-30: 1 person, 1 agent, 1 model, '
                      '2 tickets; biggest path dev@laptop → ', canvas)
        self.assertRegex(panel, r'<div class="flow-scroll">\s*<canvas id="flowChart"')
        self.assertRegex(panel, r'<button type="button" id="flow-play"[^>]*>play</button>')
        speed = re.search(r'<select id="flow-speed"[^>]*>(.*?)</select>', panel, re.S)
        self.assertIn('aria-label="Replay speed"', speed.group(0))
        self.assertEqual(re.findall(r"<option[^>]*>([^<]*)</option>", speed.group(1)), ["0.5×", "1×", "3×"])
        self.assertIn('<option value="1" selected>1×</option>', speed.group(1))
        self.assertRegex(panel, r'<input type="range" id="flow-scrub"[^>]*aria-label="Replay position"')
        self.assertIn('<span class="flow-date">2026-11-01</span>', panel)
        self.assertIn('<span class="flow-date">2026-11-30</span>', panel)
        self.assertIn('id="flow-clock"', panel)
        top = re.search(r'<label[^>]*>top N people\s*<input type="number" id="flow-top"[^>]*>', panel)
        self.assertIsNotNone(top)
        self.assertIn('min="1"', top.group(0))
        self.assertIn('max="1"', top.group(0))
        self.assertIn('value="1"', top.group(0))
        self.assertRegex(panel, r'<a id="flow-open"[^>]*hidden')
        self.assertIn('<span class="swatch agent-claude" aria-hidden="true"></span>claude', panel)
        table = re.search(r'<details[^>]*>.*?<table[^>]*>\s*<caption class="sr-only">([^<]+)</caption>(.*?)</table>',
                          panel, re.S)
        self.assertIn("per person, agent and model", table.group(1))
        for kind, name in (("person", "dev@laptop"), ("agent", "claude"), ("model", "claude-opus-5-5")):
            self.assertRegex(table.group(2), rf'<td>{kind}</td>\s*<td>{re.escape(name)}</td>\s*'
                                             r'<td class="num">2</td>\s*<td class="num">4.0K</td>\s*'
                                             r'<td class="num">\$1.00</td>')
        self.assertEqual(uncaptioned(page), [])

    def test_activity_flow_data(self):
        # D3: the data is embedded; ticket links keep the filters.
        page = self.page(project=str(self.gh), agent="claude")
        data = re.search(r'<script type="application/json" id="flow-data">(.*?)</script>', page, re.S)
        flow = json.loads(data.group(1))
        self.assertEqual([t["label"] for t in flow["tickets"]], ["acme/widgets #12"])
        with self.app.state.pool.connection() as conn:
            ticket_id = conn.execute("SELECT ticket_id FROM tickets WHERE ticket = '#12'").fetchone()["ticket_id"]
        self.assertEqual(flow["tickets"][0]["url"],
                         f"/tickets/{ticket_id}?start=2026-11-01&end=2026-11-30&project={self.gh}&agent=claude")
        self.assertTrue(flow["summary"].startswith("Activity flow"))
        self.assertEqual(sum(e[5] for e in flow["events"]), 2000)
        self.assertIn('document.getElementById("flow-data")', page)  # the panel's script

    def test_top_people_default_is_at_most_ten(self):
        # P2: the default is min(10, people); the max is the number of people. Past ten, the table folds the
        # rest into "other", as the graph does by default.
        for i in range(11):
            payload = body(str(uuid.uuid4()), sessions=[session(f"q{i}", "12")],
                           usage=[usage(f"qu{i}", f"q{i}", "12")])
            payload["client"]["user"] = f"user{i}"
            self.sync(payload)
        panel = self.flow_panel(self.page())
        top = re.search(r'<input type="number" id="flow-top"[^>]*>', panel).group(0)
        self.assertIn('max="12"', top)
        self.assertIn('value="10"', top)
        self.assertRegex(panel, r'<td>person</td>\s*<td>other \(2\)</td>\s*<td class="num">2</td>')

    def test_no_flow_panel_without_usage(self):
        page = self.page(start="2025-01-01", end="2025-01-31")
        self.assertNotIn("activity flow", page)
        self.assertNotIn("flowChart", page)
        self.assertNotIn("flow-data", page)


@unittest.skipUnless(TEST_DB, "set TEST_DATABASE_URL to run the database tests")
class TrendsPageTest(SettingsCase):
    """#12 (acme/widgets) finished on 2026-10-14: one session, 2 turns, 5 minutes, 2000 tokens."""
    PERIOD = {"start": "2026-10-01", "end": "2026-10-31"}

    def setUp(self):
        super().setUp()
        with self.app.state.pool.connection() as conn:
            conn.execute("UPDATE usage SET recorded_at = '2026-10-14T10:00:00Z' WHERE usage_id = 'u1'")

    def page(self, **params):
        resp = self.client.get("/trends", params={**self.PERIOD, **params}, auth=("u", "p"))
        self.assertEqual(resp.status_code, 200)
        return resp.text

    def test_charts_tiles_and_table(self):
        # M1, M4, M5, M6
        page = self.page()
        self.assertIn('<a href="/trends" aria-current="page">trends</a>', page)
        self.assertIn("2026-10-01 → 2026-10-31", page)
        tiles = dict(re.findall(r'<div class="label">([^<]+)</div><div class="value">([^<]+)</div>', page))
        self.assertEqual(tiles["Finished tickets"], "1")
        self.assertEqual(tiles["Median turns"], "2")
        self.assertEqual(tiles["Median tokens"], "2.0K")
        self.assertEqual(tiles["Median sessions"], "1")
        self.assertEqual(tiles["Median session time"], "5m")
        canvases = re.findall(r"<canvas[^>]*>", page)
        self.assertEqual(len(canvases), 4)
        for canvas, name in zip(canvases, ("turns", "tokens", "sessions", "session time")):
            self.assertIn('role="img"', canvas)
            self.assertIn(f'aria-label="Median {name} per finished ticket by week; week of 2026-10-12', canvas)
        self.assertIn("cdnjs.cloudflare.com/ajax/libs/Chart.js/4.4.1/chart.umd.min.js", page)
        self.assertIn("themechange", page)
        self.assertIn("spanGaps: false", page)
        self.assertIn("borderDash", page)
        self.assertEqual(uncaptioned(page), [])
        self.assertRegex(page, r'<caption class="sr-only">[^<]+</caption>')
        row = re.search(r"<tr>\s*<td>2026-10-12</td>.*?</tr>", page, re.S).group(0)
        self.assertEqual(re.findall(r'<td class="num">([^<]*)', row),
                         ["1", "2", "2", "2.0K", "2.0K", "1", "1", "5m", "5m"])
        self.assertNotIn("2026-10-19</td>", page)  # weeks without finished tickets have no row

    def test_filters(self):
        # M2: from/to/project, no agent; a project without finished tickets is empty.
        page = self.page()
        self.assertRegex(page, r'--from <input[^>]*aria-label="From date"')
        self.assertRegex(page, r'--to <input[^>]*aria-label="To date"')
        self.assertRegex(page, r'<select name="project" aria-label="Project">')
        self.assertNotIn('name="agent"', page)
        self.assertIn('<button type="submit" aria-label="Apply filters">run ↵</button>', page)
        self.assertIn("no finished tickets in this period", self.page(project=str(self.other)))

    def test_empty_state_has_no_chart_script(self):
        # M7
        page = self.page(start="2026-09-01", end="2026-09-30")
        self.assertIn('<p class="comment">no finished tickets in this period</p>', page)
        self.assertNotIn("<canvas", page)
        self.assertNotIn("<table", page)
        self.assertNotRegex(page, r"<script src=[^>]*chart")

    def test_default_range_is_12_weeks(self):
        resp = self.client.get("/trends", auth=("u", "p"))
        self.assertEqual(resp.status_code, 200)
        start, end = re.search(r"(\d{4}-\d\d-\d\d) → (\d{4}-\d\d-\d\d)", resp.text).groups()
        self.assertEqual((date.fromisoformat(end) - date.fromisoformat(start)).days, 83)

    def test_bad_filters_are_422(self):
        # Ranges over TREND_MAX_DAYS are refused: the page draws one point per week.
        for params in ({"start": "nope"}, {"end": "9999-12-31"}, {"project": "x"}, {"project": "0"},
                       {"start": "0001-01-01", "end": "9999-12-25"}):
            resp = self.client.get("/trends", params=params, auth=("u", "p"))
            self.assertEqual(resp.status_code, 422, params)

    def test_range_ending_near_date_max(self):
        # The week list stops at the end without stepping past date.max.
        resp = self.client.get("/trends", params={"start": "9999-12-27", "end": "9999-12-30"}, auth=("u", "p"))
        self.assertEqual(resp.status_code, 200)

    def test_needs_login(self):
        resp = self.client.get("/trends", follow_redirects=False)
        self.assertEqual((resp.status_code, resp.headers["location"]), (303, "/login?next=%2Ftrends"))


@unittest.skipUnless(TEST_DB, "set TEST_DATABASE_URL to run the database tests")
class ModelsTableTest(ModelCase):
    def test_errors_show_as_percent_with_footnote(self):
        # E1, A4 (a repo × model scope's row)
        self.save()
        page = self.client.get(f"/projects/{self.gh}/settings", auth=("u", "p")).text
        models = re.search(r'<section id="models">.*?</section>', page, re.S).group(0)
        row = re.search(r"<tr data-model=.*?</tr>", models, re.S).group(0)
        self.assertIn("±28 %", row)
        self.assertIn("±112 %", row)
        self.assertNotIn("0.250", row)
        self.assertIn("history or AI estimate", row)
        self.assertNotIn("decider", models)
        note = re.search(r'</table>.*?<p class="comment">(error = .*?)</p>', models, re.S)  # under the table
        self.assertIsNotNone(note)
        self.assertIn("median |log(expected ÷ actual)| on the held-out tickets", note.group(1))
        self.assertIn("0.250", note.group(1))
        self.assertIn("0.750", note.group(1))


@unittest.skipUnless(TEST_DB, "set TEST_DATABASE_URL to run the database tests")
class TicketPageUxTest(EstimatesCase):
    """acme/widgets #12 has one call (2.0K tokens, $0.50) on 2026-11-18."""
    OCTOBER = {"start": "2026-10-01", "end": "2026-10-31"}

    def setUp(self):
        super().setUp()
        self.ticket = self.sql("SELECT ticket_id FROM tickets WHERE ticket = '#12'")["ticket_id"]

    def page(self, ticket_id=None, **params):
        resp = self.client.get(f"/tickets/{ticket_id or self.ticket}", params=params, auth=("u", "p"))
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.text

    def set_admin(self, usd=None, tokens=None):
        with self.app.state.pool.connection() as conn:
            queries.set_admin_budget(conn, self.ticket, usd, tokens, "u")

    def meter(self, summary, kind):
        """(level class, the <meter>'s attributes, the whole meter block) of the `kind` limit."""
        found = re.search(rf'<div class="meter( \w+)?" data-kind="{kind}">\s*<meter([^>]*)>.*?</div>', summary, re.S)
        self.assertIsNotNone(found, kind)
        return (found.group(1) or "").strip(), dict(re.findall(r'(\w+)="([^"]*)"', found.group(2))), found.group(0)

    def test_summary_is_lifetime(self):
        # B1: the date range excludes the only call; the summary still counts it.
        page = self.page(**self.OCTOBER)
        summary = section(page, "summary")
        self.assertIsNotNone(summary)
        for text in ("2.0K", "$0.50", "all time", "no budget set", "not yet scored"):
            self.assertIn(text, summary)
        self.assertIn("no usage in this period", section(page, "usage"))
        self.assertNotIn("<meter", summary)

    def test_summary_wasted_only_when_some_is(self):
        # U3: useful and wasted tokens and cost next to the totals, all time, only once something is wasted.
        self.assertNotIn("Wasted", section(self.page(), "summary"))
        self.sync(body(str(uuid.uuid4()), sessions=[session("s3", "12")],
                       usage=[usage("u3", "s3", "12", tokens=500, cost=0.25)]))
        self.sql("UPDATE usage SET wasted = true WHERE usage_id = 'u3'")
        summary = section(self.page(**self.OCTOBER), "summary")
        self.assertRegex(summary, r'<div class="panel tile"><div class="label">Wasted</div><div class="value">1.0K</div>\s*'
                                  r'<div class="muted">\$0.25 · 33 % of tokens · 2.0K useful · all time</div></div>')

    def test_summary_turns_sessions_and_time(self):
        # T3: lifetime turns, top-level sessions and session time; the usage tiles show the range's turns.
        self.sql("UPDATE sessions SET last_seen_at = started_at + interval '65 minutes' WHERE session_id = 's1'")
        page = self.page(**self.OCTOBER)
        summary = section(page, "summary")
        self.assertRegex(summary, r'<div class="label">Turns</div><div class="value">2</div>\s*'
                                  r'<div class="muted">1 session \(subagents not counted\) · 1h 05m session time · all time</div>')
        self.assertRegex(section(page, "usage"), r'<div class="label">Turns</div><div class="value">0</div>')
        usage_tiles = section(self.page(start="2026-11-01", end="2026-11-30"), "usage")
        self.assertRegex(usage_tiles, r'<div class="label">Turns</div><div class="value">2</div>')

    def test_summary_meters(self):
        # B1: one meter per limit, warn at 80 % or more, bad over 100 %.
        self.set_admin(usd=0.6, tokens=1600)
        summary = section(self.page(), "summary")
        self.assertIn('<span class="badge info">admin</span>', summary)
        level, attrs, html = self.meter(summary, "usd")
        self.assertEqual(level, "warn")
        self.assertEqual((float(attrs["value"]), float(attrs["max"])), (0.5, 0.6))
        self.assertAlmostEqual(float(attrs["low"]), 0.48)
        self.assertAlmostEqual(float(attrs["high"]), 0.6)
        self.assertIn("83 %", html)
        level, attrs, html = self.meter(summary, "tokens")
        self.assertEqual(level, "bad")
        # Over the limit, max grows to the spend so the value sits past `high` (red) instead of being clamped.
        self.assertEqual((attrs["value"], attrs["max"], attrs["high"]), ("2000", "2000", "1600"))
        self.assertAlmostEqual(float(attrs["low"]), 1280)
        self.assertIn("125 %", html)
        self.set_admin(tokens=10_000)
        summary = section(self.page(), "summary")
        self.assertNotIn('data-kind="usd"', summary)
        self.assertEqual(self.meter(summary, "tokens")[0], "")

    def test_unpriced_lifetime_calls_are_noted(self):
        self.sync(body(str(uuid.uuid4()), sessions=[session("s5", "12")], usage=[usage("u9", "s5", "12", cost=None)]))
        self.set_admin(usd=5.0)
        self.assertIn("1 unpriced call", section(self.page(), "summary"))

    def test_summary_estimate(self):
        self.score(self.ticket, answers())
        page = self.page()
        summary = section(page, "summary")
        for text in ("447.2K", "668.7K", "AI estimate"):
            self.assertIn(text, summary)
        self.assertNotIn("decider", page)

    def test_section_order(self):
        # B2
        ticket_id = self.finished(500_000)
        self.pr(ticket_id, 5, 6, 2, 3, 100, 20)
        ids = re.findall(r'<section id="([\w-]+)"', self.page(ticket_id))
        self.assertEqual(ids, ["summary", "usage", "sessions", "estimate", "actual", "prs", "budget", "admin",
                               "admin-budget", "effort"])

    def test_cd_and_forms_keep_the_filters(self):
        # B3
        params = {**self.OCTOBER, "project": str(self.gh), "agent": "claude"}
        page = self.page(**params)
        back = re.search(r'<a href="(/\?[^"]*)"[^>]*>cd \.\.</a>', page).group(1)
        for part in ("start=2026-10-01", "end=2026-10-31", f"project={self.gh}", "agent=claude"):
            self.assertIn(part, back)
        for action in ("effort", "budget"):
            form = re.search(rf'<form[^>]*action="/tickets/{self.ticket}/{action}".*?</form>', page, re.S).group(0)
            for name, value in params.items():
                self.assertIn(f'<input type="hidden" name="{name}" value="{value}">', form, action)

    def test_effort_400_keeps_the_range_and_marks_the_input(self):
        resp = self.client.post(f"/tickets/{self.ticket}/effort", auth=("u", "p"), headers=SAME_ORIGIN,
                                data={"review_hours": "2", "by_hand_hours": "abc", **self.OCTOBER})
        self.assertEqual(resp.status_code, 400)
        self.assertIn('role="alert">error: Hours by hand', resp.text)
        self.assertIn('<input type="hidden" name="start" value="2026-10-01">', section(resp.text, "effort"))
        self.assertIn("2026-10-01 → 2026-10-31", resp.text)
        self.assertIn('aria-invalid="true"', tag(resp.text, "by_hand_hours"))
        self.assertNotIn("aria-invalid", tag(resp.text, "review_hours"))
        self.assertIn('aria-describedby="review_hours-hint"', tag(resp.text, "review_hours"))
        self.assertNotIn("placeholder=", tag(resp.text, "review_hours"))

    def test_bad_filters_in_a_post_fall_back(self):
        resp = self.client.post(f"/tickets/{self.ticket}/effort", auth=("u", "p"), headers=SAME_ORIGIN,
                                data={"review_hours": "abc", "start": "nope", "project": "x"})
        self.assertEqual(resp.status_code, 400)
        resp = self.client.post(f"/tickets/{self.ticket}/effort", auth=("u", "p"), headers=SAME_ORIGIN,
                                data={"review_hours": "1", "start": "nope"}, follow_redirects=False)
        self.assertEqual(resp.status_code, 303)

    def test_overflowing_filters_in_a_post_fall_back(self):
        for hidden in ({"end": "9999-12-31"}, {"project": "99999999999"}):
            resp = self.client.post(f"/tickets/{self.ticket}/effort", auth=("u", "p"), headers=SAME_ORIGIN,
                                    data={"review_hours": "1", **hidden}, follow_redirects=False)
            self.assertEqual(resp.status_code, 303, hidden)
            self.assertNotIn("9999", resp.headers["location"])
            resp = self.client.post(f"/tickets/{self.ticket}/effort", auth=("u", "p"), headers=SAME_ORIGIN,
                                    data={"review_hours": "abc", **hidden})
            self.assertEqual(resp.status_code, 400, hidden)

    def test_admin_budget_400_marks_inputs(self):
        resp = self.client.post(f"/tickets/{self.ticket}/budget", auth=("u", "p"), headers=SAME_ORIGIN,
                                data={"budget_usd": "abc", "budget_tokens": "7"})
        self.assertEqual(resp.status_code, 400)
        self.assertIn('aria-invalid="true"', tag(resp.text, "budget_usd"))
        self.assertNotIn("aria-invalid", tag(resp.text, "budget_tokens"))
        resp = self.client.post(f"/tickets/{self.ticket}/budget", auth=("u", "p"), headers=SAME_ORIGIN, data={})
        self.assertEqual(resp.status_code, 400)
        for name in ("budget_usd", "budget_tokens"):
            self.assertIn('aria-invalid="true"', tag(resp.text, name))

    def test_saves_redirect_with_the_range(self):
        key = {"client_id": str(self.client_id), "session_id": "s1", "from_ticket_id": str(self.ticket),
               "current_ticket_id": str(self.ticket)}
        for action, data in (("effort", {"review_hours": "1"}), ("budget", {"budget_usd": "5"}),
                             ("budget/clear", {}), ("slices/wasted", {**key, "wasted": "1"}),
                             ("slices/reassign", {**key, "ticket": "40"})):
            resp = self.client.post(f"/tickets/{self.ticket}/{action}", auth=("u", "p"), headers=SAME_ORIGIN,
                                    data={**data, **self.OCTOBER, "agent": "claude"}, follow_redirects=False)
            self.assertEqual(resp.status_code, 303, action)
            location = resp.headers["location"]
            self.assertTrue(location.startswith(f"/tickets/{self.ticket}?msg="), location)
            for part in ("start=2026-10-01", "end=2026-10-31", "agent=claude"):
                self.assertIn(part, location, action)

    def test_wording_and_links(self):
        # E1, E3, C6, D1, A4
        self.sql("UPDATE tickets SET url = 'https://github.com/acme/widgets/issues/12' WHERE ticket_id = %s",
                 self.ticket)
        self.score(self.ticket, answers(), late=True)
        self.set_admin(usd=5.0)
        page = self.page()
        estimate = section(page, "estimate")
        self.assertIn("AI estimate", estimate)
        self.assertIn("scored after work began", estimate)
        self.assertIn('<span class="badge info">set by admin</span>', section(page, "budget"))
        admin = section(page, "admin-budget")
        form = re.search(rf'<form[^>]*action="/tickets/{self.ticket}/budget/clear".*?</form>', admin, re.S).group(0)
        self.assertIn('class="danger"', form)
        self.assertRegex(form, r'data-confirm="[^"]*next sync[^"]*"')
        self.assertIn('<input type="hidden" name="start"', form)
        self.assertRegex(page, r'<h1>\s*<a href="https://github.com/acme/widgets/issues/12">#12</a>'
                               r'<span class="ext" aria-hidden="true">')

    def test_finished_ticket_says_first_estimate(self):
        ticket_id = self.finished(500_000)
        self.pr(ticket_id, 5, 6, 2, 3, 100, 20)
        self.sql("UPDATE projects SET web_url = 'https://github.com/acme/widgets' WHERE project_id = %s", self.gh)
        page = self.page(ticket_id)
        self.assertIn("first estimate", section(page, "actual"))
        self.assertNotIn("baseline", page)
        self.assertIn('<span class="sr-only">(opens GitHub)</span>', section(page, "prs"))


@unittest.skipUnless(TEST_DB, "set TEST_DATABASE_URL to run the database tests")
class EstimatesPageUxTest(EstimatesCase):
    HEADERS = ["Ticket", "Title", "Budget", "Agent tier", "Expected tokens", "Agent cost", "Net saving", "Flags"]

    def setUp(self):
        super().setUp()
        self.scored = self.issue("Scored")
        self.score(self.scored, answers(), late=True)
        self.unscored = self.issue("Unscored")

    def table(self, page):
        return re.search(r"<table>.*?</table>", page, re.S).group(0)

    def test_narrow_table(self):
        # C3, A7
        table = self.table(self.page())
        headers = [re.sub(r"<[^>]+>", "", h).strip() for h in re.findall(r"<th(?:\s[^>]*)?>(.*?)</th>", table, re.S)]
        self.assertEqual(headers, self.HEADERS)
        self.assertRegex(table, r'<caption class="sr-only">[^<]+</caption>')
        unscored = self.row(table, self.unscored)
        spans = [int(n) for n in re.findall(r'colspan="(\d+)"', unscored)]
        self.assertEqual(unscored.count("<td") - len(spans) + sum(spans), len(self.HEADERS))

    def test_details_per_scored_row(self):
        # C3, A4, E1: the rest of the estimate sits in the Flags cell, with plain source names.
        row = self.row(self.page(), self.scored)
        flags = re.search(r"<td[^>]*>((?:(?!<td).)*)</td>\s*</tr>", row, re.S).group(1)
        self.assertIn(">late<", flags)
        details = re.search(r"<details[^>]*><summary>more</summary>(.*?)</details>", flags, re.S)
        self.assertIsNotNone(details)
        for text in ("Human tier", "2 (70%)", "Implement", "2.5", "Review", "Human cost", "Review cost",
                     "Suggested budget", "668.7K", "(p75)", "Token source", "AI estimate"):
            self.assertIn(text, details.group(1))
        self.assertNotIn("decider", row)
        self.assertNotIn("<details", self.row(self.page(), self.unscored))

    def test_one_hourly_rate_prompt(self):
        # C5
        page = self.page()
        self.assertEqual(page.count("set an hourly rate"), 1)
        for cell in re.findall(r"<td(?:\s[^>]*)?>.*?</td>", page, re.S):
            self.assertNotIn("set an hourly rate", cell)
        self.set_budget(hourly=100.0)
        self.assertIn("$250.00", self.row(self.page(), self.scored))

    def test_footnote_tiles_and_badges(self):
        # A4, E1, E3, C6
        self.sql("UPDATE tickets SET url = 'https://github.com/acme/widgets/issues/7' WHERE ticket_id = %s",
                 self.scored)
        with self.app.state.pool.connection() as conn:
            queries.set_admin_budget(conn, self.scored, 5.0, None, "u")
        page = self.page()
        note = re.search(r'</table>\s*</div>\s*<p class="comment">(.*?)</p>', page, re.S)
        self.assertIsNotNone(note)
        for text in ("[admin] = set by the admin, locked on clients", "pN = the percentile of the estimate",
                     "late = scored after work on the ticket started"):
            self.assertIn(text, note.group(1))
        self.assertIn('<span class="badge info">admin</span>', self.row(page, self.scored))
        self.assertIn("In predicted range", page)
        self.assertNotIn("Bucket accuracy", page)
        self.assertIn("Actual ÷ expected", page)
        self.assertIn('<span class="sr-only">(opens GitHub)</span>', self.row(page, self.scored))
        self.assertRegex(page, r'<b aria-current="true">net saving</b>')

    def test_error_row_uses_a_class(self):
        self.score(self.unscored, error="decider down")
        self.assertIn('<span class="bad">last error: decider down</span>', self.row(self.page(), self.unscored))


@unittest.skipUnless(TEST_DB, "set TEST_DATABASE_URL to run the database tests")
class TableCaptionTest(ModelCase):
    """A7: every data table on every page has a caption."""

    def setUp(self):
        super().setUp()
        self.save()
        self.save(project_id=None)
        self.sql("""UPDATE projects SET scan_status = '{"scored": 3, "late": 1, "skipped": 0}' WHERE project_id = %s""",
                 self.gh)
        self.done = self.finished(500_000)
        self.pr(self.done, 5, 6, 2, 3, 100, 20)
        with self.app.state.pool.connection() as conn:
            queries.set_admin_budget(conn, self.done, 5.0, None, "u")
        self.score(self.issue("Scored"), answers())

    def pages(self):
        return {path: self.client.get(path, auth=("u", "p")) for path in (
            f"/tickets/{self.done}", f"/projects/{self.gh}/settings", "/settings", "/settings/credentials",
            f"/projects/{self.gh}/estimates", "/?start=2026-11-01&end=2026-11-30", "/trends")}

    def test_every_table_has_a_caption(self):
        pages = self.pages()
        for path, resp in pages.items():
            self.assertEqual(resp.status_code, 200, path)
            self.assertIn("<table", resp.text, path)
            self.assertEqual(uncaptioned(resp.text), [], path)
        captions = re.findall(r'<caption class="sr-only">([^<]+)</caption>', pages[f"/tickets/{self.done}"].text)
        for name in ("by model", "by user", "by day", "Sessions", "Pull requests", "Budget history"):
            self.assertTrue(any(name in c for c in captions), (name, captions))
        captions = re.findall(r'<caption class="sr-only">([^<]+)</caption>', pages["/settings/credentials"].text)
        self.assertEqual(captions, ["API keys", "Clients"])


@unittest.skipUnless(TEST_DB, "set TEST_DATABASE_URL to run the database tests")
class ReadOnlyTableCaptionTest(TableCaptionTest):
    password = None

    def test_every_table_has_a_caption(self):
        for path in (f"/projects/{self.gh}/settings", "/settings", "/settings/credentials"):
            resp = self.client.get(path)
            self.assertEqual(resp.status_code, 200, path)
            self.assertNotIn("<form", resp.text, path)
            self.assertGreaterEqual(resp.text.count("<table"), 2, path)  # the budget table and the models
            self.assertEqual(uncaptioned(resp.text), [], path)


LOGOUT_FORM = re.compile(r'<form[^>]*method="post" action="/logout"[^>]*>\s*<button[^>]*class="theme"[^>]*>logout</button>')


class LoginPageTest(unittest.TestCase):
    """The login page (docs/prd/dashboard-login.md L1, L6, O2); no database needed."""

    def setUp(self):
        self.client = TestClient(create_app(Settings(api_keys={"k1": "alice"}, dashboard_user="u",
                                                     dashboard_password="p")))

    def test_fields_labels_and_autocomplete(self):
        page = self.client.get("/login", params={"next": "/settings"}).text
        self.assertRegex(page, r'<form[^>]*method="post"[^>]*action="/login"')
        self.assertIn("<label>user", page)
        self.assertIn("<label>password", page)
        self.assertRegex(tag(page, "user"), r'autocomplete="username"')
        self.assertRegex(tag(page, "password"), r'type="password"')
        self.assertRegex(tag(page, "password"), r'autocomplete="current-password"')
        self.assertNotIn("aria-invalid", page)
        self.assertRegex(page, r'<nav[^>]*aria-label="Breadcrumb">.*<a href="/login" aria-current="page">login</a>')
        self.assertRegex(page, r'<button type="submit">[^<]*log in')
        self.assertEqual(uncaptioned(page), [])
        self.assertNotIn("<table", page)

    def test_no_nav_links_or_logout(self):
        page = self.client.get("/login").text
        self.assertNotIn('href="/trends"', page)
        self.assertNotIn('href="/settings"', page)
        self.assertNotIn('action="/logout"', page)
        self.assertIn('id="theme"', page)  # the theme switch stays

    def test_error_marks_both_inputs(self):
        page = self.client.post("/login", data={"user": "u", "password": "x"}, headers=SAME_ORIGIN).text
        self.assertIn('<p class="notice err" role="alert">error: wrong user or password</p>', page)
        self.assertRegex(tag(page, "user"), r'aria-invalid="true"')
        self.assertRegex(tag(page, "password"), r'aria-invalid="true"')

    def test_flash_is_announced(self):
        page = self.client.get("/login", params={"msg": "logged-out"}).text
        self.assertIn('<p class="notice ok" role="status">ok: Logged out.</p>', page)
        self.assertNotIn("notice", self.client.get("/login", params={"msg": "nope"}).text.split("<main>")[1].split("</main>")[0])

    def test_logout_button_style(self):
        # O2: the logout button sits after the nav links and looks like the theme switch.
        self.assertRegex(BASE, re.compile(r'href="/settings">settings</a>.*action="/logout".*id="theme"', re.S))
        self.assertRegex(BASE, LOGOUT_FORM)


@unittest.skipUnless(TEST_DB, "set TEST_DATABASE_URL to run the database tests")
class LogoutButtonTest(SettingsCase):
    """O2: the topbar's logout button is shown only for a cookie login."""

    def test_cookie_login_shows_logout(self):
        resp = self.client.post("/login", data={"user": "u", "password": "p", "next": "/settings"},
                                headers=SAME_ORIGIN, follow_redirects=False)
        self.assertEqual(resp.status_code, 303)
        for path in ("/settings", "/", f"/projects/{self.gh}/settings", "/trends"):
            page = self.client.get(path)
            self.assertEqual(page.status_code, 200, path)
            self.assertRegex(page.text, LOGOUT_FORM, path)
            self.assertIn('href="/trends"', page.text, path)
        self.client.post("/logout", headers=SAME_ORIGIN)
        self.assertEqual(self.client.get("/settings", follow_redirects=False).status_code, 303)

    def test_basic_auth_has_no_logout(self):
        page = self.client.get("/settings", auth=("u", "p"))
        self.assertEqual(page.status_code, 200)
        self.assertNotIn('action="/logout"', page.text)


@unittest.skipUnless(TEST_DB, "set TEST_DATABASE_URL to run the database tests")
class ReadOnlyLogoutButtonTest(SettingsCase):
    password = None

    def test_no_password_has_no_logout(self):
        page = self.client.get("/settings")
        self.assertEqual(page.status_code, 200)
        self.assertNotIn('action="/logout"', page.text)
        self.assertNotIn('href="/login"', page.text)


if __name__ == "__main__":
    unittest.main()
