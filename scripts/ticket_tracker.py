#!/usr/bin/env python3
"""Ticket Tracker: per-ticket token and budget accounting for coding agents.

One SQLite database, shared by every supported agent:

  * Claude Code  - plugin hooks (SessionStart, UserPromptSubmit, Stop, SubagentStop, SessionEnd)
  * Codex        - plugin hooks (same protocol, plus PostModelRequest for token usage)
  * OpenCode     - the server/TUI plugin in ../opencode, which calls `opencode-event`

Standard library only. Every hook entry point swallows its own errors so a
tracker failure can never break the agent session.
"""
from __future__ import annotations

import argparse
import datetime as dt
import getpass
import glob
import json
import os
import re
import socket
import sqlite3
import subprocess
import sys
import urllib.error
import urllib.request
import uuid
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
TAG = "[ticket-tracker]"
NO_TICKET = "UNTRACKED"

DEFAULT_CONFIG = {
    # Accepted ticket formats when the user answers the "which ticket?" question.
    "ticket_pattern": r"^(?:[A-Za-z][A-Za-z0-9_]*-\d+|#?\d+)$",
    # Block work until a ticket is chosen ("none" is always accepted as an explicit opt-out).
    "require_ticket": True,
    # Budget given to a ticket the first time it is seen, if the user doesn't set one.
    "default_budget_usd": None,
    "default_budget_tokens": None,
    # Show a budget update after every N completed turns (0 disables periodic updates).
    "report_every_turns": 3,
    # Always show an update when a ticket's consumption first crosses one of these percentages.
    "alert_thresholds": [50, 75, 90, 100],
    # From this share of the budget on, every model request is told how much is left and asked to work economically.
    "budget_guidance_pct": 50,
    # From this share on, the model must confirm large pieces of work with the user before starting them.
    "budget_confirm_pct": 75,
    # At 100%, block new prompts and stop the agent mid-turn until the budget is raised or the user types
    # "continue anyway". Without it, the model is only told to wrap up.
    "hard_budget": False,
    # Central server that collects usage from every client (see ../server). Unset disables syncing.
    "sync_url": None,
    "sync_api_key": None,
    # Hooks start a background sync at most this often (-1: never; run `sync` yourself or from a scheduler).
    "sync_interval_seconds": 60,
}


# --------------------------------------------------------------------------- config & storage

def data_dir() -> Path:
    root = os.environ.get("TICKET_TRACKER_HOME") or str(Path.home() / ".ticket-tracker")
    path = Path(root)
    path.mkdir(parents=True, exist_ok=True)
    return path


def load_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    cfg_file = data_dir() / "config.json"
    if cfg_file.exists():
        try:
            cfg.update(json.loads(cfg_file.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            pass
    env_map = {
        "TICKET_TRACKER_PATTERN": ("ticket_pattern", str),
        "TICKET_TRACKER_REQUIRE": ("require_ticket", lambda v: v.lower() not in ("0", "false", "no")),
        "TICKET_TRACKER_DEFAULT_BUDGET_USD": ("default_budget_usd", float),
        "TICKET_TRACKER_DEFAULT_BUDGET_TOKENS": ("default_budget_tokens", int),
        "TICKET_TRACKER_REPORT_EVERY": ("report_every_turns", int),
        "TICKET_TRACKER_THRESHOLDS": ("alert_thresholds", lambda v: [int(x) for x in v.split(",") if x.strip()]),
        "TICKET_TRACKER_GUIDANCE_PCT": ("budget_guidance_pct", int),
        "TICKET_TRACKER_CONFIRM_PCT": ("budget_confirm_pct", int),
        "TICKET_TRACKER_HARD_BUDGET": ("hard_budget", lambda v: v.lower() not in ("0", "false", "no")),
        "TICKET_TRACKER_SYNC_URL": ("sync_url", str),
        "TICKET_TRACKER_SYNC_KEY": ("sync_api_key", str),
        "TICKET_TRACKER_SYNC_INTERVAL": ("sync_interval_seconds", int),
    }
    for env, (key, conv) in env_map.items():
        if os.environ.get(env):
            try:
                cfg[key] = conv(os.environ[env])
            except ValueError:
                pass
    return cfg


SCHEMA = """
CREATE TABLE IF NOT EXISTS tickets (
    ticket          TEXT PRIMARY KEY,
    budget_usd      REAL,
    budget_tokens   INTEGER,
    last_alert_pct  INTEGER NOT NULL DEFAULT 0,
    created_at      TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
    session_id       TEXT PRIMARY KEY,
    agent            TEXT NOT NULL,
    ticket           TEXT,
    model            TEXT,
    cwd              TEXT,
    transcript_path  TEXT,
    started_at       TEXT NOT NULL,
    last_seen_at     TEXT NOT NULL,
    ended_at         TEXT,
    turns            INTEGER NOT NULL DEFAULT 0,
    parent_id        TEXT
);
CREATE TABLE IF NOT EXISTS ticket_assignments (
    session_id   TEXT NOT NULL,
    ticket       TEXT NOT NULL,
    assigned_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS usage (
    usage_id             TEXT PRIMARY KEY,
    session_id           TEXT NOT NULL,
    agent                TEXT NOT NULL,
    ticket               TEXT,
    model                TEXT,
    input_tokens         INTEGER NOT NULL DEFAULT 0,
    output_tokens        INTEGER NOT NULL DEFAULT 0,
    cache_read_tokens    INTEGER NOT NULL DEFAULT 0,
    cache_write_tokens   INTEGER NOT NULL DEFAULT 0,
    reasoning_tokens     INTEGER NOT NULL DEFAULT 0,
    cost_usd             REAL,
    cost_source          TEXT,
    is_subagent          INTEGER NOT NULL DEFAULT 0,
    recorded_at          TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS usage_ticket ON usage(ticket);
CREATE INDEX IF NOT EXISTS usage_session ON usage(session_id);
CREATE TABLE IF NOT EXISTS transcript_offsets (
    path    TEXT PRIMARY KEY,
    offset  INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS kv (
    key    TEXT PRIMARY KEY,
    value  TEXT
);
"""

MIGRATIONS = [
    ("sessions", "parent_id", "TEXT"),
    ("sessions", "repo_remote", "TEXT"),       # git remote of cwd, resolved by `sync` ('' = none)
    ("tickets", "title", "TEXT"),              # issue title, as validated by the sync server
    # A usage row is pending sync while rev > synced_rev; every change bumps rev.
    ("usage", "rev", "INTEGER NOT NULL DEFAULT 1"),
    ("usage", "synced_rev", "INTEGER NOT NULL DEFAULT 0"),
]


def now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def connect() -> sqlite3.Connection:
    db_path = os.environ.get("TICKET_TRACKER_DB") or str(data_dir() / "usage.db")
    conn = sqlite3.connect(db_path, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(SCHEMA)
    # Columns added after the first release; older databases get them here.
    for table, column, decl in MIGRATIONS:
        columns = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
        if column not in columns:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")
    return conn


# --------------------------------------------------------------------------- pricing

_PRICING_CACHE: dict | None = None


def load_pricing() -> dict:
    """Bundled pricing.json, overridden per model by <data dir>/pricing.json."""
    global _PRICING_CACHE
    if _PRICING_CACHE is None:
        table: dict = {}
        for path in (SCRIPT_DIR / "pricing.json", data_dir() / "pricing.json"):
            try:
                table.update(json.loads(path.read_text(encoding="utf-8")).get("models", {}))
            except (OSError, ValueError):
                pass
        _PRICING_CACHE = table
    return _PRICING_CACHE


def normalize_model(model: str | None) -> str:
    m = (model or "").strip().lower()
    m = m.split("/")[-1]                      # "anthropic/claude-opus-5-5" -> "claude-opus-5-5"
    m = re.sub(r"\[.*?\]$", "", m)            # "claude-opus-5-5[1m]"
    m = re.sub(r"[-@]\d{8}$", "", m)          # dated snapshots
    m = re.sub(r"^(anthropic\.|us\.anthropic\.|eu\.anthropic\.)", "", m)
    return m


def price_for(model: str | None) -> dict | None:
    name = normalize_model(model)
    best = None
    for key, price in load_pricing().items():
        if name.startswith(key.lower()) and (best is None or len(key) > len(best[0])):
            best = (key, price)
    return best[1] if best else None


def compute_cost(model, input_t, output_t, cache_read, cache_write_5m, cache_write_1h=0, speed=None):
    price = price_for(model)
    if not price:
        return None
    per = 1_000_000
    inp = price["input"]
    cost = (
        input_t * inp
        + output_t * price["output"]
        + cache_read * price.get("cache_read", inp * 0.1)
        + cache_write_5m * price.get("cache_write_5m", inp * 1.25)
        + cache_write_1h * price.get("cache_write_1h", inp * 2.0)
    ) / per
    if speed == "fast":
        cost *= price.get("fast_multiplier", 2.0)
    return cost


# --------------------------------------------------------------------------- sessions & tickets

def ensure_session(conn, session_id, agent, model=None, cwd=None, transcript_path=None, parent_id=None):
    ts = now()
    conn.execute(
        """INSERT INTO sessions(session_id, agent, model, cwd, transcript_path, started_at, last_seen_at, parent_id)
           VALUES (?,?,?,?,?,?,?,?)
           ON CONFLICT(session_id) DO UPDATE SET
             model = COALESCE(excluded.model, sessions.model),
             cwd = COALESCE(excluded.cwd, sessions.cwd),
             transcript_path = COALESCE(excluded.transcript_path, sessions.transcript_path),
             parent_id = COALESCE(sessions.parent_id, excluded.parent_id),
             last_seen_at = excluded.last_seen_at""",
        (session_id, agent, model or None, cwd or None, transcript_path or None, ts, ts, parent_id or None),
    )


def get_session(conn, session_id):
    return conn.execute("SELECT * FROM sessions WHERE session_id=?", (session_id,)).fetchone()


def ensure_ticket(conn, ticket, cfg):
    conn.execute(
        "INSERT OR IGNORE INTO tickets(ticket, budget_usd, budget_tokens, created_at) VALUES (?,?,?,?)",
        (ticket, cfg.get("default_budget_usd"), cfg.get("default_budget_tokens"), now()),
    )


def assign_ticket(conn, session_id, ticket, cfg):
    ensure_ticket(conn, ticket, cfg)
    # last_seen_at too, so the next sync sends the session with its new ticket.
    conn.execute("UPDATE sessions SET ticket=?, last_seen_at=? WHERE session_id=?", (ticket, now(), session_id))
    conn.execute("INSERT INTO ticket_assignments VALUES (?,?,?)", (session_id, ticket, now()))
    # Usage recorded before a ticket was chosen belongs to the ticket chosen first.
    conn.execute("UPDATE usage SET ticket=?, rev=rev+1 WHERE session_id=? AND ticket IS NULL", (ticket, session_id))
    # Subagent sessions spawned before the ticket was chosen work for the same ticket.
    for child in conn.execute("SELECT session_id FROM sessions WHERE parent_id=? AND ticket IS NULL",
                              (session_id,)).fetchall():
        assign_ticket(conn, child["session_id"], ticket, cfg)


def inherit_parent_ticket(conn, session_id, cfg):
    """A subagent session works for its parent's ticket and is never asked for one itself."""
    sess = get_session(conn, session_id)
    if not sess or sess["ticket"] or not sess["parent_id"]:
        return
    parent = get_session(conn, sess["parent_id"])
    if parent and parent["ticket"]:
        assign_ticket(conn, session_id, parent["ticket"], cfg)


def previous_ticket(conn, agent, cwd, exclude_session):
    row = conn.execute(
        """SELECT ticket FROM sessions WHERE ticket IS NOT NULL AND session_id<>? AND agent=?
           AND (cwd=? OR ? IS NULL) ORDER BY last_seen_at DESC LIMIT 1""",
        (exclude_session, agent, cwd, cwd),
    ).fetchone()
    return row["ticket"] if row else None


def parse_budget(text: str):
    """'50', '$50', '50usd' -> (50.0, None); '2M tokens', '500k tok' -> (None, 2000000)."""
    t = text.strip().lower().replace(",", "")
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([km]?)\s*(tokens?|tok|t)", t)
    if m:
        mult = {"": 1, "k": 1_000, "m": 1_000_000}[m.group(2)]
        return None, int(float(m.group(1)) * mult)
    m = re.fullmatch(r"\$?\s*(\d+(?:\.\d+)?)\s*(usd|\$|dollars?)?", t)
    if m:
        return float(m.group(1)), None
    raise ValueError(f"Can't read budget '{text}'. Try 'budget 50' (USD) or 'budget 2M tokens'.")


def set_budget(conn, ticket, usd=None, tokens=None, cfg=None):
    ensure_ticket(conn, ticket, cfg or load_config())
    if usd is not None:
        conn.execute("UPDATE tickets SET budget_usd=?, last_alert_pct=0 WHERE ticket=?", (usd, ticket))
    if tokens is not None:
        conn.execute("UPDATE tickets SET budget_tokens=?, last_alert_pct=0 WHERE ticket=?", (tokens, ticket))
    # "continue anyway" was for the old budget.
    conn.execute("DELETE FROM kv WHERE key=?", (_override_key(ticket),))


# --------------------------------------------------------------------------- usage recording

def record_usage(conn, usage_id, session_id, agent, model, input_t=0, output_t=0, cache_read=0,
                 cache_write=0, reasoning=0, cost=None, cost_source=None, is_subagent=False):
    sess = get_session(conn, session_id)
    ticket = sess["ticket"] if sess else None
    if cost is None:
        cost = compute_cost(model, input_t, output_t, cache_read, cache_write)
        cost_source = "pricing" if cost is not None else None
    conn.execute(
        """INSERT INTO usage(usage_id, session_id, agent, ticket, model, input_tokens, output_tokens,
               cache_read_tokens, cache_write_tokens, reasoning_tokens, cost_usd, cost_source, is_subagent, recorded_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(usage_id) DO UPDATE SET
               rev=usage.rev + 1,
               input_tokens=MAX(usage.input_tokens, excluded.input_tokens),
               output_tokens=MAX(usage.output_tokens, excluded.output_tokens),
               cache_read_tokens=MAX(usage.cache_read_tokens, excluded.cache_read_tokens),
               cache_write_tokens=MAX(usage.cache_write_tokens, excluded.cache_write_tokens),
               reasoning_tokens=MAX(usage.reasoning_tokens, excluded.reasoning_tokens),
               cost_usd=CASE WHEN usage.cost_usd IS NULL THEN excluded.cost_usd
                             WHEN excluded.cost_usd IS NULL THEN usage.cost_usd
                             ELSE MAX(usage.cost_usd, excluded.cost_usd) END""",
        (usage_id, session_id, agent, ticket, model, int(input_t), int(output_t), int(cache_read),
         int(cache_write), int(reasoning), cost, cost_source, int(bool(is_subagent)), now()),
    )
    if model:
        conn.execute("UPDATE sessions SET model=? WHERE session_id=?", (model, session_id))


def _read_new_lines(conn, path: str):
    """Yield complete JSONL lines appended since the last call for this file."""
    row = conn.execute("SELECT offset FROM transcript_offsets WHERE path=?", (path,)).fetchone()
    offset = row["offset"] if row else 0
    try:
        size = os.path.getsize(path)
    except OSError:
        return
    if size < offset:  # file was rewritten
        offset = 0
    with open(path, "rb") as fh:
        fh.seek(offset)
        chunk = fh.read()
    end = chunk.rfind(b"\n")
    if end < 0:
        return
    conn.execute(
        "INSERT INTO transcript_offsets(path, offset) VALUES (?,?) ON CONFLICT(path) DO UPDATE SET offset=excluded.offset",
        (path, offset + end + 1),
    )
    for raw in chunk[: end + 1].splitlines():
        if raw.strip():
            try:
                yield json.loads(raw)
            except ValueError:
                continue


def ingest_claude_transcript(conn, session_id, transcript_path):
    if not transcript_path or not os.path.exists(transcript_path):
        return
    files = [(transcript_path, False)]
    sub_dir = os.path.join(os.path.splitext(transcript_path)[0], "subagents")
    files += [(p, True) for p in sorted(glob.glob(os.path.join(sub_dir, "*.jsonl")))]
    for path, is_sub in files:
        for entry in _read_new_lines(conn, path):
            if entry.get("type") != "assistant":
                continue
            msg = entry.get("message") or {}
            usage = msg.get("usage") or {}
            model = msg.get("model")
            if not usage or not msg.get("id") or model in (None, "<synthetic>"):
                continue
            cc = usage.get("cache_creation") or {}
            write_1h = int(cc.get("ephemeral_1h_input_tokens") or 0)
            write_total = int(usage.get("cache_creation_input_tokens") or 0)
            write_5m = int(cc.get("ephemeral_5m_input_tokens") or max(write_total - write_1h, 0))
            inp = int(usage.get("input_tokens") or 0)
            out = int(usage.get("output_tokens") or 0)
            read = int(usage.get("cache_read_input_tokens") or 0)
            thinking = int((usage.get("output_tokens_details") or {}).get("thinking_tokens") or 0)
            cost = compute_cost(model, inp, out, read, write_5m, write_1h, usage.get("speed"))
            # One API message is written as several transcript lines (one per content block);
            # keying on message id + request id keeps it counted once.
            usage_id = f"claude:{msg['id']}:{entry.get('requestId', '')}"
            record_usage(conn, usage_id, session_id, "claude", model, inp, out, read, write_total,
                         thinking, cost, "pricing" if cost is not None else None,
                         is_sub or bool(entry.get("isSidechain")))


def _codex_usage_fields(u: dict):
    # OpenAI semantics: input_tokens includes cached input; output_tokens includes reasoning.
    inp = int(u.get("input_tokens") or 0)
    cached = int(u.get("cached_input_tokens") or u.get("cache_read_input_tokens") or 0)
    out = int(u.get("output_tokens") or 0)
    reasoning = int(u.get("reasoning_output_tokens") or u.get("reasoning_tokens") or 0)
    return max(inp - cached, 0), out, cached, reasoning


def record_codex_model_request(conn, payload):
    usage = payload.get("token_usage")
    if not isinstance(usage, dict):
        return
    inp, out, cached, reasoning = _codex_usage_fields(usage)
    session_id = payload["session_id"]
    # Keyed by turn so retried PostModelRequest events for the same turn don't double count.
    turn_key = payload.get("turn_id") or uuid.uuid4().hex
    record_usage(conn, f"codex:{session_id}:{turn_key}", session_id, "codex",
                 payload.get("model"), inp, out, cached, 0, reasoning)
    conn.execute("INSERT OR REPLACE INTO kv VALUES (?, '1')", (f"codex-live:{session_id}",))


def ingest_codex_rollout(conn, session_id, transcript_path):
    """Fallback for Codex builds whose PostModelRequest carries no token_usage."""
    if conn.execute("SELECT 1 FROM kv WHERE key=?", (f"codex-live:{session_id}",)).fetchone():
        return
    if not transcript_path or not os.path.exists(transcript_path):
        return
    model_key = f"codex-model:{session_id}"
    row = conn.execute("SELECT value FROM kv WHERE key=?", (model_key,)).fetchone()
    model = row["value"] if row else None
    for entry in _read_new_lines(conn, transcript_path):
        payload = entry.get("payload") or {}
        if entry.get("type") == "turn_context" and payload.get("model"):
            model = payload["model"]
            conn.execute("INSERT OR REPLACE INTO kv VALUES (?,?)", (model_key, model))
        elif entry.get("type") == "event_msg" and payload.get("type") == "token_count":
            info = payload.get("info") or {}
            last, total = info.get("last_token_usage"), info.get("total_token_usage") or {}
            if not isinstance(last, dict):
                continue
            inp, out, cached, reasoning = _codex_usage_fields(last)
            # The cumulative total identifies each usage update, so repeated events count once.
            usage_id = f"codex-rollout:{session_id}:{total.get('total_tokens', uuid.uuid4().hex)}"
            record_usage(conn, usage_id, session_id, "codex", model, inp, out, cached, 0, reasoning)


def ingest(conn, agent, session_id, transcript_path):
    if agent == "claude":
        ingest_claude_transcript(conn, session_id, transcript_path)
    elif agent == "codex":
        ingest_codex_rollout(conn, session_id, transcript_path)


# --------------------------------------------------------------------------- reporting

def fmt_tokens(n) -> str:
    n = int(n or 0)
    if n >= 1_000_000:
        return f"{n / 1_000_000:.2f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}K"
    return str(n)


def ticket_totals(conn, ticket, session_id=None):
    where, args = "ticket=?", [ticket]
    if session_id:
        where += " AND session_id=?"
        args.append(session_id)
    row = conn.execute(
        f"""SELECT COUNT(*) AS calls,
                   COALESCE(SUM(input_tokens),0) AS input, COALESCE(SUM(output_tokens),0) AS output,
                   COALESCE(SUM(cache_read_tokens),0) AS cache_read, COALESCE(SUM(cache_write_tokens),0) AS cache_write,
                   COALESCE(SUM(cost_usd),0) AS cost,
                   SUM(CASE WHEN cost_usd IS NULL THEN 1 ELSE 0 END) AS unpriced
            FROM usage WHERE {where}""",
        args,
    ).fetchone()
    totals = dict(row)
    totals["all_input"] = totals["input"] + totals["cache_read"] + totals["cache_write"]
    totals["tokens"] = totals["all_input"] + totals["output"]
    return totals


def by_model(conn, ticket):
    return conn.execute(
        """SELECT COALESCE(model,'?') AS model, agent, COUNT(*) AS calls,
                  SUM(input_tokens+cache_read_tokens+cache_write_tokens) AS input,
                  SUM(output_tokens) AS output, COALESCE(SUM(cost_usd),0) AS cost
           FROM usage WHERE ticket=? GROUP BY model, agent ORDER BY cost DESC""",
        (ticket,),
    ).fetchall()


def budget_pct(ticket_row, totals):
    pcts = []
    if ticket_row and ticket_row["budget_usd"]:
        pcts.append(100.0 * totals["cost"] / ticket_row["budget_usd"])
    if ticket_row and ticket_row["budget_tokens"]:
        pcts.append(100.0 * totals["tokens"] / ticket_row["budget_tokens"])
    return max(pcts) if pcts else None


def status_line(conn, session_id) -> str:
    sess = get_session(conn, session_id)
    if not sess or not sess["ticket"]:
        return f"{TAG} No ticket set for this session."
    ticket = sess["ticket"]
    trow = conn.execute("SELECT * FROM tickets WHERE ticket=?", (ticket,)).fetchone()
    t = ticket_totals(conn, ticket)
    s = ticket_totals(conn, ticket, session_id)
    parts = [f"{TAG} {ticket}:"]
    if trow and trow["budget_usd"]:
        parts.append(f"${t['cost']:.2f} of ${trow['budget_usd']:.2f} ({100 * t['cost'] / trow['budget_usd']:.1f}%)")
    else:
        parts.append(f"${t['cost']:.2f} spent")
    if trow and trow["budget_tokens"]:
        parts.append(f"| {fmt_tokens(t['tokens'])} of {fmt_tokens(trow['budget_tokens'])} tokens "
                     f"({100 * t['tokens'] / trow['budget_tokens']:.1f}%)")
    parts.append(f"| in {fmt_tokens(t['all_input'])} / out {fmt_tokens(t['output'])}")
    parts.append(f"| this session ${s['cost']:.2f}")
    if sess["model"]:
        parts.append(f"| model {sess['model']}")
    if t["unpriced"]:
        parts.append(f"| {t['unpriced']} call(s) on unpriced models")
    pct = budget_pct(trow, t)
    if pct is not None and pct >= 100:
        parts.append("| OVER BUDGET")
    if not (trow and (trow["budget_usd"] or trow["budget_tokens"])):
        parts.append("| no budget set (type: budget 50  or  budget 2M tokens)")
    return " ".join(parts)


def turn_update(conn, session_id, cfg, count_turn=True):
    """Message to show after a turn, or None if no update is due."""
    sess = get_session(conn, session_id)
    if not sess or not sess["ticket"]:
        return None
    turns = sess["turns"] + (1 if count_turn else 0)
    if count_turn:
        conn.execute("UPDATE sessions SET turns=? WHERE session_id=?", (turns, session_id))
    ticket = sess["ticket"]
    trow = conn.execute("SELECT * FROM tickets WHERE ticket=?", (ticket,)).fetchone()
    pct = budget_pct(trow, ticket_totals(conn, ticket))
    crossed = None
    if pct is not None:
        crossed_all = [th for th in sorted(cfg["alert_thresholds"]) if pct >= th > (trow["last_alert_pct"] or 0)]
        if crossed_all:
            crossed = crossed_all[-1]
            conn.execute("UPDATE tickets SET last_alert_pct=? WHERE ticket=?", (crossed, ticket))
    every = int(cfg.get("report_every_turns") or 0)
    periodic = count_turn and every > 0 and turns % every == 0
    if crossed is None and not periodic:
        return None
    msg = status_line(conn, session_id)
    if crossed is not None:
        msg = f"{msg}  << crossed {crossed}% of budget"
    return msg


def _override_key(ticket):
    return f"budget-override:{ticket}"


def _budget(conn, session_id):
    """(ticket, ticket row, totals, pct) for the session's ticket; pct is None without a budget."""
    sess = get_session(conn, session_id)
    if not sess or not sess["ticket"]:
        return None, None, None, None
    ticket = sess["ticket"]
    trow = conn.execute("SELECT * FROM tickets WHERE ticket=?", (ticket,)).fetchone()
    totals = ticket_totals(conn, ticket)
    return ticket, trow, totals, budget_pct(trow, totals)


def over_budget_allowed(conn, ticket) -> bool:
    return bool(conn.execute("SELECT 1 FROM kv WHERE key=?", (_override_key(ticket),)).fetchone())


def budget_guidance(conn, session_id, cfg):
    """(level, text) telling the model where its ticket's budget stands, or (0, None) below budget_guidance_pct.
       level is the threshold reached (budget_guidance_pct, budget_confirm_pct or 100)."""
    ticket, trow, t, pct = _budget(conn, session_id)
    if pct is None or pct < cfg["budget_guidance_pct"]:
        return 0, None
    left = []
    if trow["budget_usd"]:
        left.append(f"${max(trow['budget_usd'] - t['cost'], 0):.2f} of ${trow['budget_usd']:.2f}")
    if trow["budget_tokens"]:
        left.append(f"{fmt_tokens(max(trow['budget_tokens'] - t['tokens'], 0))} of "
                    f"{fmt_tokens(trow['budget_tokens'])} tokens")
    head = f"{TAG} Ticket {ticket} has used {pct:.0f}% of its budget ({' and '.join(left)} left)."
    if pct >= 100 and over_budget_allowed(conn, ticket):
        return 100, (f"{head} The user chose to continue over budget. Do only what the current request needs, "
                     "and report progress briefly.")
    if pct >= 100:
        return 100, (f"{head} The budget is used up. Do not start new work. Finish only the step in progress, "
                     "then stop: summarise what was done and what remains, and tell the user they can raise the "
                     "budget (for example 'budget 20') to continue.")
    if pct >= cfg["budget_confirm_pct"]:
        return cfg["budget_confirm_pct"], (
            f"{head} Before any large piece of work (editing many files, broad searches, long-running commands, "
            "spawning subagents), describe the plan in a sentence or two and ask the user to confirm. "
            "Prefer the cheapest approach that does the job.")
    return cfg["budget_guidance_pct"], (
        f"{head} Work economically: read only what you need, avoid broad searches and long outputs, "
        "and use subagents sparingly.")


def guidance_due(conn, session_id, cfg, always):
    """Budget guidance to give the model now: on every prompt (always=True), and mid-turn only when
       a higher threshold was crossed since the model was last told."""
    level, text = budget_guidance(conn, session_id, cfg)
    key = f"budget-told:{session_id}"
    row = conn.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
    told = int(row["value"]) if row else 0
    if level != told:  # also lowers it after a budget increase, so later crossings are reported again
        conn.execute("INSERT OR REPLACE INTO kv VALUES (?,?)", (key, str(level)))
    return text if text and (always or level > told) else None


def hard_stop_message(conn, session_id, cfg):
    """With hard_budget, the message that stops work on an over-budget ticket; otherwise None."""
    if not cfg.get("hard_budget"):
        return None
    ticket, _, _, pct = _budget(conn, session_id)
    if pct is None or pct < 100 or over_budget_allowed(conn, ticket):
        return None
    return (f"{TAG} Ticket {ticket} is over budget ({pct:.0f}%), so work is paused. Raise the budget "
            "(for example 'budget 20') or type 'continue anyway' to keep going.")


def root_session(conn, session_id):
    """The top-level session a subagent session belongs to (itself if it has no parent)."""
    seen = set()
    while session_id not in seen:
        seen.add(session_id)
        sess = get_session(conn, session_id)
        if not sess or not sess["parent_id"]:
            break
        session_id = sess["parent_id"]
    return session_id


def full_report(conn, ticket=None) -> str:
    tickets = [ticket] if ticket else [r["ticket"] for r in conn.execute(
        "SELECT DISTINCT ticket FROM usage WHERE ticket IS NOT NULL UNION SELECT ticket FROM tickets ORDER BY 1")]
    if not tickets:
        return "No usage recorded yet."
    lines = []
    for tk in tickets:
        trow = conn.execute("SELECT * FROM tickets WHERE ticket=?", (tk,)).fetchone()
        t = ticket_totals(conn, tk)
        budget = []
        if trow and trow["budget_usd"]:
            budget.append(f"${trow['budget_usd']:.2f}")
        if trow and trow["budget_tokens"]:
            budget.append(f"{fmt_tokens(trow['budget_tokens'])} tokens")
        pct = budget_pct(trow, t)
        n_sessions = conn.execute("SELECT COUNT(DISTINCT session_id) FROM usage WHERE ticket=?", (tk,)).fetchone()[0]
        title = f" ({trow['title']})" if trow and trow["title"] else ""
        lines.append(f"== {tk}{title}  cost ${t['cost']:.4f}  budget {' / '.join(budget) or 'none'}"
                     + (f"  used {pct:.1f}%" if pct is not None else "")
                     + f"  sessions {n_sessions}  calls {t['calls']}")
        lines.append(f"   tokens: input {fmt_tokens(t['input'])}, cache read {fmt_tokens(t['cache_read'])}, "
                     f"cache write {fmt_tokens(t['cache_write'])}, output {fmt_tokens(t['output'])}")
        for m in by_model(conn, tk):
            lines.append(f"   - {m['model']:<28} {m['agent']:<8} calls {m['calls']:<5} in {fmt_tokens(m['input']):>8} "
                         f"out {fmt_tokens(m['output']):>8}  ${m['cost']:.4f}")
        if t["unpriced"]:
            lines.append(f"   ! {t['unpriced']} call(s) used models with no price; add them to pricing.json")
    return "\n".join(lines)


# --------------------------------------------------------------------------- prompt commands

TICKET_CMD = re.compile(r"^/?(?:[\w-]+:)?ticket(?=[\s:]|$)[:\s]*(.*)$", re.I | re.S)
BUDGET_CMD = re.compile(r"^/?(?:[\w-]+:)?budget(?=[\s:]|$)[:\s]*(.*)$", re.I | re.S)
OVERRIDE_CMD = re.compile(r"^(?:continue anyway|continue over budget)[.!]?$", re.I)
REUSE_WORDS = {"same", "last", "previous", "."}
SKIP_WORDS = {"none", "skip", "no", "n/a", "na"}


def handle_prompt(conn, agent, session_id, prompt, cwd, cfg):
    """Shared prompt logic. Returns (action, message):
       action is 'consume' (handled; don't send to the model), 'ask' (no ticket yet), or 'pass'."""
    text = (prompt or "").strip()
    sess = get_session(conn, session_id)
    has_ticket = bool(sess and sess["ticket"])
    if sess and sess["parent_id"]:
        # Subagent: its usage follows the parent's ticket, now or once the parent gets one.
        stop = hard_stop_message(conn, session_id, cfg)
        return ("consume", stop) if stop else ("pass", None)

    m = TICKET_CMD.match(text)
    if m and len(text) < 80:
        arg = m.group(1).strip()
        if arg.lower() in ("", "status", "report", "?"):
            return "consume", status_line(conn, session_id)
        return _choose_ticket(conn, agent, session_id, arg, cwd, cfg, explicit=True)

    m = BUDGET_CMD.match(text)
    if m and len(text) < 80:
        arg = m.group(1).strip()
        if not has_ticket:
            return "ask", f"{TAG} Set a ticket before a budget. Enter the ticket number for this session."
        if arg.lower() in ("", "status", "report", "?"):
            return "consume", status_line(conn, session_id)
        try:
            usd, tokens = parse_budget(arg)
        except ValueError as exc:
            return "consume", f"{TAG} {exc}"
        set_budget(conn, sess["ticket"], usd, tokens, cfg)
        return "consume", f"{TAG} Budget updated. " + status_line(conn, session_id)

    if has_ticket:
        ticket, _, _, pct = _budget(conn, session_id)
        if OVERRIDE_CMD.match(text) and pct is not None and pct >= 100:
            conn.execute("INSERT OR REPLACE INTO kv VALUES (?, '1')", (_override_key(ticket),))
            return "consume", (f"{TAG} Continuing over budget on {ticket} until its budget changes. "
                               "Send your request again.")
        stop = hard_stop_message(conn, session_id, cfg)
        return ("consume", stop) if stop else ("pass", None)

    # No ticket yet: treat a short answer as the ticket.
    if len(text) < 60 and (re.match(cfg["ticket_pattern"], text) or text.lower() in REUSE_WORDS | SKIP_WORDS):
        return _choose_ticket(conn, agent, session_id, text, cwd, cfg, explicit=False)
    if not cfg.get("require_ticket", True):
        assign_ticket(conn, session_id, NO_TICKET, cfg)
        return "pass", None
    return "ask", ask_message(conn, agent, session_id, cwd)


def _choose_ticket(conn, agent, session_id, arg, cwd, cfg, explicit):
    low = arg.lower()
    if low in REUSE_WORDS:
        prev = previous_ticket(conn, agent, cwd, session_id)
        if not prev:
            return "ask", f"{TAG} No previous ticket found. Enter the ticket number for this session."
        arg = prev
    elif low in SKIP_WORDS:
        arg = NO_TICKET
    elif not explicit and not re.match(cfg["ticket_pattern"], arg):
        return "ask", ask_message(conn, agent, session_id, cwd)
    ticket = arg.upper() if re.match(r"^[a-z]+-\d+$", arg) else arg
    assign_ticket(conn, session_id, ticket, cfg)
    msg = f"{TAG} Session linked to ticket {ticket}. " + status_line(conn, session_id).replace(f"{TAG} ", "")
    return "consume", msg + "  Now enter your request."


def ask_message(conn, agent, session_id, cwd) -> str:
    prev = previous_ticket(conn, agent, cwd, session_id)
    hint = f" Type 'same' to reuse {prev}." if prev else ""
    return (f"{TAG} Which ticket is this session for? Enter the ticket number (e.g. PROJ-123 or 4521)."
            f"{hint} Type 'none' to work without a ticket.")


# --------------------------------------------------------------------------- Claude Code / Codex hooks

def _emit(obj):
    sys.stdout.write(json.dumps(obj))
    sys.stdout.flush()


def run_hook(agent: str):
    payload = json.loads(sys.stdin.buffer.read().decode("utf-8") or "{}")
    event = payload.get("hook_event_name", "")
    session_id = payload.get("session_id")
    if not session_id:
        return
    cfg = load_config()
    conn = connect()
    sync = False
    with conn:
        ensure_session(conn, session_id, agent, payload.get("model"), payload.get("cwd"),
                       payload.get("transcript_path"))
        transcript = payload.get("transcript_path")
        out = None

        if event == "SessionStart":
            sess = get_session(conn, session_id)
            if sess["ticket"]:
                out = {"systemMessage": status_line(conn, session_id)}
            else:
                msg = ask_message(conn, agent, session_id, payload.get("cwd"))
                out = {"systemMessage": msg,
                       "hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext":
                           "A ticket-tracking plugin is active. Until the user names a ticket, their prompts "
                           "are intercepted and they are asked for one; you do not need to ask yourself."}}

        elif event == "UserPromptSubmit":
            ingest(conn, agent, session_id, transcript)
            action, msg = handle_prompt(conn, agent, session_id, payload.get("prompt"), payload.get("cwd"), cfg)
            if action in ("consume", "ask"):
                out = {"decision": "block", "reason": msg, "systemMessage": msg}
            else:
                guidance = guidance_due(conn, session_id, cfg, always=True)
                if guidance:
                    out = {"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": guidance}}
                    if _budget(conn, session_id)[3] >= 100:
                        out["systemMessage"] = status_line(conn, session_id)

        elif event == "PostToolUse":
            # Mid-turn budget check: long autonomous runs can cross thresholds without a new prompt.
            ingest(conn, agent, session_id, transcript)
            stop = hard_stop_message(conn, session_id, cfg)
            if stop:
                out = {"continue": False, "stopReason": stop, "systemMessage": stop}
            else:
                guidance = guidance_due(conn, session_id, cfg, always=False)
                if guidance:
                    out = {"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": guidance}}

        elif event == "PostModelRequest":  # Codex only
            if payload.get("status", "completed") == "completed":
                record_codex_model_request(conn, payload)

        elif event in ("Stop", "SubagentStop"):
            ingest(conn, agent, session_id, transcript)
            if event == "Stop" and not payload.get("stop_hook_active"):
                msg = turn_update(conn, session_id, cfg)
                if msg:
                    out = {"systemMessage": msg}
                sync = sync_due(conn, cfg)

        elif event == "SessionEnd":
            ingest(conn, agent, session_id, transcript)
            conn.execute("UPDATE sessions SET ended_at=? WHERE session_id=?", (now(), session_id))
            # Not throttled: the session's last turns would otherwise wait for some later session's hook.
            sync = sync_due(conn, cfg, force=True)

    if sync:  # only now is this hook's usage committed and visible to the sync process
        start_sync()
    if out:
        _emit(out)


# --------------------------------------------------------------------------- OpenCode bridge

NEW_SESSION_SECONDS = 30  # OpenCode creates a session when its first prompt is submitted


def _is_new_session(sess) -> bool:
    started = dt.datetime.fromisoformat(sess["started_at"])
    return (dt.datetime.now(dt.timezone.utc) - started).total_seconds() < NEW_SESSION_SECONDS


def run_opencode_event(kind: str):
    """JSON in on stdin, JSON out on stdout. Called by the OpenCode plugin in ../opencode."""
    p = json.loads(sys.stdin.buffer.read().decode("utf-8") or "{}")
    session_id = p.get("sessionID")
    cfg = load_config()
    conn = connect()
    result: dict = {}
    sync = False
    with conn:
        sess, is_child = None, False
        if session_id:
            ensure_session(conn, session_id, "opencode", p.get("model"), p.get("directory"),
                           parent_id=p.get("parentID"))
            inherit_parent_ticket(conn, session_id, cfg)
            sess = get_session(conn, session_id)
            is_child = bool(sess["parent_id"])
        if kind == "session":
            result = {"ticket": sess["ticket"], "child": is_child, "new": _is_new_session(sess),
                      "guidance": budget_guidance(conn, session_id, cfg)[1],
                      "message": status_line(conn, session_id) if sess["ticket"]
                      else ask_message(conn, "opencode", session_id, p.get("directory")),
                      "previous": previous_ticket(conn, "opencode", p.get("directory"), session_id)}
        elif kind == "prompt":
            action, msg = handle_prompt(conn, "opencode", session_id, p.get("text"), p.get("directory"), cfg)
            result = {"action": action, "message": msg, "ticket": get_session(conn, session_id)["ticket"],
                      "child": is_child, "new": _is_new_session(sess),
                      "guidance": budget_guidance(conn, session_id, cfg)[1]}
        elif kind == "set-ticket":
            action, msg = _choose_ticket(conn, "opencode", session_id, p.get("ticket", ""), p.get("directory"),
                                         cfg, explicit=True)
            result = {"action": action, "message": msg, "ticket": get_session(conn, session_id)["ticket"]}
        elif kind == "usage":
            t = p.get("tokens") or {}
            cache = t.get("cache") or {}
            reasoning = int(t.get("reasoning") or 0)
            cost = p.get("cost")
            record_usage(conn, f"opencode:{p['id']}", session_id, "opencode", p.get("model"),
                         int(t.get("input") or 0), int(t.get("output") or 0) + reasoning,
                         int(cache.get("read") or 0), int(cache.get("write") or 0), reasoning,
                         float(cost) if cost is not None else None, "agent" if cost is not None else None,
                         is_subagent=is_child)
            # The server adds the guidance to each later model request, and interrupts on "stop".
            result = {"guidance": budget_guidance(conn, session_id, cfg)[1],
                      "stop": hard_stop_message(conn, session_id, cfg), "root": root_session(conn, session_id)}
            # Usage is also where headless runs (no TUI, so no "turn" events) start their syncs.
            sync = sync_due(conn, cfg)
        elif kind == "turn":
            # A subagent's turns are part of its parent's turn, which reports the budget.
            result = {"message": None if is_child else turn_update(conn, session_id, cfg)}
            sync = sync_due(conn, cfg)
        elif kind == "status":
            result = {"message": status_line(conn, session_id)}
    if sync:
        start_sync()
    _emit(result)


# --------------------------------------------------------------------------- central sync

SYNC_BATCH = 500
# Sessions touched this long before the previous sync started are sent again, so a hook that was
# mid-transaction while that sync read the database is not missed.
SYNC_LAG_SECONDS = 120
SYNC_LOCK_SECONDS = 120  # a lock not refreshed for this long was left by a sync that died
REMOTE_RECHECK_SECONDS = 600
SESSION_FIELDS = ("session_id", "agent", "ticket", "model", "cwd", "repo_remote", "parent_id",
                  "started_at", "last_seen_at", "ended_at", "turns")
USAGE_FIELDS = ("usage_id", "session_id", "agent", "ticket", "model", "input_tokens", "output_tokens",
                "cache_read_tokens", "cache_write_tokens", "reasoning_tokens", "cost_usd", "cost_source",
                "is_subagent", "recorded_at")
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _kv_get(conn, key):
    row = conn.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
    return row["value"] if row else None


def _kv_set(conn, key, value):
    conn.execute("INSERT OR REPLACE INTO kv VALUES (?,?)", (key, value))


def git_remote(cwd):
    """URL of cwd's git remote (origin, else the first one) with any credentials removed, or None."""
    if not cwd or not os.path.isdir(cwd):
        return None

    def git(*args):
        try:
            proc = subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True, timeout=5,
                                  stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW)
        except (OSError, subprocess.SubprocessError):
            return ""
        return proc.stdout.strip() if proc.returncode == 0 else ""

    url = git("remote", "get-url", "origin")
    if not url:
        names = git("remote").splitlines()
        url = git("remote", "get-url", names[0]) if names else ""
    # https://user:token@host/... must never leave the machine.
    return re.sub(r"^([a-z][a-z0-9+.-]*://)[^/@]*@", r"\1", url, flags=re.I) or None


def _client_info(conn):
    # INSERT OR IGNORE, not read-then-write: two first syncs at once must end up with the same id.
    conn.execute("INSERT OR IGNORE INTO kv VALUES ('client-id', ?)", (str(uuid.uuid4()),))
    try:
        user = getpass.getuser()
    except (OSError, KeyError, ImportError):
        user = None
    return {"client_id": _kv_get(conn, "client-id"), "user": user, "host": socket.gethostname()}


def _post_json(cfg, path, body):
    req = urllib.request.Request(
        cfg["sync_url"].rstrip("/") + path, data=json.dumps(body).encode("utf-8"), method="POST",
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {cfg.get('sync_api_key') or ''}"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8") or "{}")


def _rows_by_id(conn, table, key, fields, ids):
    out = []
    ids = sorted(ids)
    for i in range(0, len(ids), 500):  # stay under SQLite's bound-parameter limit
        chunk = ids[i:i + 500]
        out += [dict(r) for r in conn.execute(
            f"SELECT {', '.join(fields)} FROM {table} WHERE {key} IN ({','.join('?' * len(chunk))}) "
            f"ORDER BY {key}", chunk)]
    return out


def _seconds_since(ts):
    try:
        return (dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(ts)).total_seconds()
    except (TypeError, ValueError):
        return float("inf")


class SyncLockLost(Exception):
    """This sync stalled past SYNC_LOCK_SECONDS and another one took over; it stops sending."""


def _lock_state(conn):
    try:
        held = json.loads(_kv_get(conn, "sync-lock") or "null")
    except ValueError:
        return None
    return held if isinstance(held, dict) else None


def _acquire_sync_lock(conn):
    """Only one sync runs at a time. The lock carries an owner token and is refreshed before every request,
       so a sync that was killed frees it after SYNC_LOCK_SECONDS. A sync that finds it taken asks the holder
       for another pass (kv sync-again), so changes committed after the holder read the database still go
       out. Returns the owner token, or None if another sync holds the lock."""
    owner = uuid.uuid4().hex
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        held = _lock_state(conn)
        if held and _seconds_since(held.get("at")) < SYNC_LOCK_SECONDS:
            _kv_set(conn, "sync-again", "1")
            return None
        _kv_set(conn, "sync-lock", json.dumps({"owner": owner, "at": now()}))
        conn.execute("DELETE FROM kv WHERE key='sync-again'")  # this sync's full pass covers it
    return owner


def _refresh_sync_lock(conn, owner):
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        held = _lock_state(conn)
        if not held or held.get("owner") != owner:
            raise SyncLockLost()
        _kv_set(conn, "sync-lock", json.dumps({"owner": owner, "at": now()}))


def _release_sync_lock(conn, owner) -> bool:
    """Releases the lock, unless another pass was asked for meanwhile: then keeps it and returns True."""
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        held = _lock_state(conn)
        if not held or held.get("owner") != owner:
            return False  # taken over; the new holder makes the next pass
        if _kv_get(conn, "sync-again"):
            conn.execute("DELETE FROM kv WHERE key='sync-again'")
            _kv_set(conn, "sync-lock", json.dumps({"owner": owner, "at": now()}))
            return True
        conn.execute("DELETE FROM kv WHERE key='sync-lock'")
        return False


def _abandon_sync_lock(conn, owner) -> bool:
    """Frees the lock after a failed sync. Returns whether another sync had asked for a pass meanwhile."""
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        held = _lock_state(conn)
        if not held or held.get("owner") != owner:
            return False
        again = bool(_kv_get(conn, "sync-again"))
        conn.execute("DELETE FROM kv WHERE key IN ('sync-lock', 'sync-again')")
        return again


def run_sync(cfg) -> str:
    """Send pending usage rows and recently touched sessions to the sync server."""
    if not cfg.get("sync_url"):
        return "Sync is not configured (set sync_url, or TICKET_TRACKER_SYNC_URL)."
    conn = connect()
    owner = _acquire_sync_lock(conn)
    if not owner:
        return "Another sync is running; it will also send these changes."
    totals = {"usage": 0, "sessions": 0, "skipped": 0}
    try:
        while True:
            _sync_pass(conn, cfg, owner, totals)
            if not _release_sync_lock(conn, owner):
                break
    except SyncLockLost:
        return "Stopped: this sync stalled and another one took over."
    except BaseException:
        # A sync that was turned away was promised this one would send its changes; hand that on.
        if _abandon_sync_lock(conn, owner):
            start_sync()
        raise
    skipped = f", skipped {totals['skipped']} the server rejected (see sync.log)" if totals["skipped"] else ""
    return (f"Synced {totals['usage']} usage row(s) and {totals['sessions']} session(s) "
            f"to {cfg['sync_url']}{skipped}.")


def _sync_pass(conn, cfg, owner, totals):
    started = dt.datetime.now(dt.timezone.utc)
    since = _kv_get(conn, "sync-sessions-since") or ""
    _resolve_remotes(conn, since)
    with conn:
        client = _client_info(conn)
    # Sessions the server rejected before are retried on every sync until it accepts them.
    rejected = set(json.loads(_kv_get(conn, "sync-rejected-sessions") or "[]"))
    touched = sorted({r["session_id"] for r in conn.execute(
        "SELECT session_id FROM sessions WHERE last_seen_at >= ?", (since,))} | rejected)
    state = {"client": client, "owner": owner, "titles": {}, "rejected": set(), "probed": False}
    while True:
        rows = conn.execute(f"SELECT {', '.join(USAGE_FIELDS)}, rev FROM usage WHERE rev > synced_rev "
                            "ORDER BY usage_id LIMIT ?", (SYNC_BATCH,)).fetchall()
        if not rows and not touched:
            break
        # Touched sessions go in batches too, so a first sync of a large database stays within request limits.
        chunk, touched = touched[:SYNC_BATCH], touched[SYNC_BATCH:]
        units = [("usage", r) for r in rows] + [("session", sid) for sid in chunk]
        sessions, skipped = _send(conn, cfg, state, units)
        totals["usage"] += len(rows) - skipped
        totals["sessions"] += sessions
        totals["skipped"] += skipped
        if len(rows) < SYNC_BATCH and not touched:
            break
    with conn:
        _store_titles(conn, state["titles"])
        _kv_set(conn, "sync-rejected-sessions", json.dumps(sorted(state["rejected"])))
        _kv_set(conn, "sync-sessions-since",
                (started - dt.timedelta(seconds=SYNC_LAG_SECONDS)).isoformat(timespec="seconds"))


def _send(conn, cfg, state, units, with_sessions=True):
    """POSTs usage rows and sessions; returns (sessions sent, usage rows skipped).

       When the server rejects a request as invalid (422), an empty request is tried first: if that fails
       too, the problem is the server or a proxy, not the data, and the error propagates with every row still
       pending. Otherwise the request is split in halves down to single rows. A usage row is then retried
       without its session (the server can file it under the session it already has); a row still rejected
       is skipped and logged, and a rejected session is retried on later syncs."""
    rows = [x for kind, x in units if kind == "usage"]
    session_ids = {x for kind, x in units if kind == "session"}
    if with_sessions:
        session_ids |= {r["session_id"] for r in rows}
    sessions = _rows_by_id(conn, "sessions", "session_id", SESSION_FIELDS, session_ids)
    for s in sessions:
        s["repo_remote"] = s["repo_remote"] or None
    body = {"client": state["client"], "sessions": sessions,
            "usage": [{k: r[k] for k in USAGE_FIELDS} for r in rows]}
    _refresh_sync_lock(conn, state["owner"])
    skipped = 0
    try:
        resp = _post_json(cfg, "/api/v1/sync", body)
    except urllib.error.HTTPError as exc:
        if exc.code != 422:
            raise
        if not state["probed"]:
            state["probed"] = True
            _post_json(cfg, "/api/v1/sync", {"client": state["client"], "sessions": [], "usage": []})
        if len(units) > 1:
            mid = len(units) // 2
            a, b = _send(conn, cfg, state, units[:mid]), _send(conn, cfg, state, units[mid:])
            return a[0] + b[0], a[1] + b[1]
        kind, item = units[0]
        if kind == "usage" and with_sessions:
            state["rejected"].add(item["session_id"])  # possibly the bad part: retried on its own later
            return _send(conn, cfg, state, units, with_sessions=False)
        detail = exc.read().decode("utf-8", "replace")[:500]
        if kind == "session":
            state["rejected"].add(item)
            _log_sync(f"server rejected session {item}; retrying on later syncs: {detail}")
            return 0, 0
        _log_sync(f"server rejected usage {item['usage_id']}, skipped: {detail}")
        resp, sessions, skipped = {}, [], len(rows)
    with conn:
        # Only the version that was sent counts as synced; a row changed meanwhile goes next time.
        conn.executemany("UPDATE usage SET synced_rev=? WHERE usage_id=? AND rev=?",
                         [(r["rev"], r["usage_id"], r["rev"]) for r in rows])
    for t in resp.get("tickets") or []:
        if t.get("ticket"):
            state["titles"].setdefault(t["ticket"], set()).add((t.get("repo"), t.get("title")))
    return len(sessions), skipped


def _resolve_remotes(conn, since):
    """Fill sessions.repo_remote. Sessions with no remote yet ('') are retried while still active, in case
       git wasn't on PATH or the repo got its remote later; a folder without one is re-checked at most
       every REMOTE_RECHECK_SECONDS."""
    rows = conn.execute("SELECT session_id, cwd, repo_remote FROM sessions WHERE repo_remote IS NULL "
                        "OR (repo_remote = '' AND last_seen_at >= ?)", (since,)).fetchall()
    cache, changed = {}, []
    for row in rows:  # git runs outside any transaction, so hooks aren't kept waiting
        cwd = row["cwd"]
        if row["repo_remote"] == "" and cwd not in cache and \
                _seconds_since(_kv_get(conn, f"remote-checked:{cwd}")) < REMOTE_RECHECK_SECONDS:
            continue
        if cwd not in cache:
            cache[cwd] = git_remote(cwd) or ""
        url = cache[cwd]
        if url != (row["repo_remote"] or ""):
            changed.append((url, row["session_id"]))
        elif row["repo_remote"] is None:
            changed.append(("", row["session_id"]))
    with conn:
        conn.executemany("UPDATE sessions SET repo_remote=? WHERE session_id=?", changed)
        # Rows already sent under the old (missing) remote belong to another project on the server: resend them.
        conn.executemany("UPDATE usage SET rev=rev+1 WHERE session_id=?", [(sid,) for url, sid in changed if url])
        for cwd, url in cache.items():
            if not url:
                _kv_set(conn, f"remote-checked:{cwd}", now())


def _store_titles(conn, titles):
    """Titles from the server are per project (repo), but the local tickets table is keyed by ticket alone:
       a ticket name seen in more than one project gets no title rather than whichever came last. A ticket
       the server hasn't validated yet keeps the title it has."""
    for ticket, answers in titles.items():
        key = f"ticket-projects:{ticket}"
        projects = set(json.loads(_kv_get(conn, key) or "[]")) | {repo for repo, _ in answers if repo}
        _kv_set(conn, key, json.dumps(sorted(projects)))
        known = {title for _, title in answers if title}
        if len(projects) > 1:
            title = None
        elif len(known) == 1:
            title = next(iter(known))
        else:
            continue
        conn.execute("UPDATE tickets SET title=? WHERE ticket=?", (title, ticket))


def sync_due(conn, cfg, force=False) -> bool:
    """Whether a hook should start a background sync now (and claims the slot if so). Called inside the
       hook's transaction; the sync itself is started with start_sync() once that has committed."""
    if not cfg.get("sync_url"):
        return False
    try:
        interval = int(cfg.get("sync_interval_seconds") or 0)
    except (TypeError, ValueError):  # a bad config value must not fail the hook
        interval = DEFAULT_CONFIG["sync_interval_seconds"]
    if interval < 0:  # automatic syncs off: only `sync` run by hand or by a scheduler
        return False
    if not force and _seconds_since(_kv_get(conn, "last-sync-at")) < interval:
        return False
    _kv_set(conn, "last-sync-at", now())
    return True


def start_sync():
    try:
        _spawn_sync()
    except Exception as exc:  # syncing is optional; the hook's own work must still go through
        _log_sync(f"could not start background sync: {exc!r}")


def _spawn_sync():
    """Run `sync` in a detached process, so the hook (and the agent) never waits on the network."""
    args = [sys.executable, str(Path(__file__).resolve()), "sync"]
    kw = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL,
          "close_fds": True}
    if os.name != "nt":
        subprocess.Popen(args, start_new_session=True, **kw)
        return
    flags = subprocess.CREATE_NEW_PROCESS_GROUP | _NO_WINDOW
    try:  # leave the agent's job object, if it allows that, so closing the agent doesn't kill the sync
        subprocess.Popen(args, creationflags=flags | subprocess.CREATE_BREAKAWAY_FROM_JOB, **kw)
    except OSError:
        subprocess.Popen(args, creationflags=flags, **kw)


def _log_sync(message):
    try:
        with open(data_dir() / "sync.log", "a", encoding="utf-8") as fh:
            fh.write(f"{now()} {message}\n")
    except OSError:
        pass


# --------------------------------------------------------------------------- CLI

def latest_session(conn, agent=None):
    row = conn.execute(
        "SELECT session_id FROM sessions WHERE (? IS NULL OR agent=?) ORDER BY last_seen_at DESC LIMIT 1",
        (agent, agent)).fetchone()
    return row["session_id"] if row else None


def main(argv=None):
    ap = argparse.ArgumentParser(prog="ticket-tracker", description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    h = sub.add_parser("hook", help="Claude Code / Codex hook entry point (reads hook JSON on stdin)")
    h.add_argument("--agent", choices=["claude", "codex"], required=True)
    o = sub.add_parser("opencode-event", help="OpenCode plugin bridge")
    o.add_argument("kind", choices=["session", "prompt", "set-ticket", "usage", "turn", "status"])
    r = sub.add_parser("report", help="Print consumption per ticket and model")
    r.add_argument("--ticket")
    b = sub.add_parser("set-budget", help="Set a ticket's budget")
    b.add_argument("ticket")
    b.add_argument("budget", help="e.g. 50, $50, 2M tokens", nargs="+")
    s = sub.add_parser("set-ticket", help="Link a session to a ticket")
    s.add_argument("ticket")
    s.add_argument("--session", default="latest", help="session id, or 'latest'")
    s.add_argument("--agent", choices=["claude", "codex", "opencode"])
    st = sub.add_parser("status", help="One-line status for a session")
    st.add_argument("--session", default="latest")
    sub.add_parser("statusline", help="Claude Code statusLine command (reads statusline JSON on stdin)")
    sub.add_parser("sync", help="Send pending usage to the central sync server")
    args = ap.parse_args(argv)

    if args.cmd == "sync":
        # Usually run detached from a hook: failures (server down, bad key) go to sync.log and the
        # rows stay pending for the next run.
        try:
            print(run_sync(load_config()))
        except Exception as exc:
            detail = exc.read().decode("utf-8", "replace")[:500] if isinstance(exc, urllib.error.HTTPError) else ""
            _log_sync(f"sync failed: {exc!r} {detail}".rstrip())
            print(f"{TAG} Sync failed: {exc}")
        return 0

    if args.cmd == "hook":
        try:
            run_hook(args.agent)
        except Exception as exc:  # never break the agent
            _log_error(exc)
        return 0
    if args.cmd == "opencode-event":
        try:
            run_opencode_event(args.kind)
        except Exception as exc:
            _log_error(exc)
            _emit({"error": str(exc)})
        return 0

    conn = connect()
    with conn:
        if args.cmd == "report":
            print(full_report(conn, args.ticket))
        elif args.cmd == "set-budget":
            usd, tokens = parse_budget(" ".join(args.budget))
            set_budget(conn, args.ticket, usd, tokens)
            print(full_report(conn, args.ticket))
        elif args.cmd == "set-ticket":
            sid = latest_session(conn, args.agent) if args.session == "latest" else args.session
            if not sid:
                print("No session found.")
                return 1
            assign_ticket(conn, sid, args.ticket, load_config())
            print(status_line(conn, sid))
        elif args.cmd == "status":
            sid = latest_session(conn) if args.session == "latest" else args.session
            print(status_line(conn, sid) if sid else "No session found.")
        elif args.cmd == "statusline":
            p = json.loads(sys.stdin.buffer.read().decode("utf-8") or "{}")
            sid = p.get("session_id")
            if sid:
                ingest(conn, "claude", sid, p.get("transcript_path"))
            print(status_line(conn, sid).replace(f"{TAG} ", "") if sid else "")
    return 0


def _log_error(exc):
    try:
        import traceback
        with open(data_dir() / "errors.log", "a", encoding="utf-8") as fh:
            fh.write(f"{now()} {''.join(traceback.format_exception(exc))}\n")
    except OSError:
        pass


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
