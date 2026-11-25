"""End-to-end tests: drive the hook entry points the way each agent does (JSON on stdin)."""
import datetime
import importlib.util
import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "ticket_tracker.py"


def assistant_line(msg_id, model, inp, out, read=0, write_1h=0, request="req1", sidechain=False):
    return json.dumps({
        "type": "assistant", "isSidechain": sidechain, "requestId": request,
        "message": {"id": msg_id, "model": model, "usage": {
            "input_tokens": inp, "output_tokens": out, "cache_read_input_tokens": read,
            "cache_creation_input_tokens": write_1h,
            "cache_creation": {"ephemeral_1h_input_tokens": write_1h, "ephemeral_5m_input_tokens": 0}}},
    }) + "\n"


class TrackerBase(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp())
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("TICKET_TRACKER_SYNC")}
        self.env.update({"TICKET_TRACKER_HOME": str(self.home), "TICKET_TRACKER_REPORT_EVERY": "2"})

    def tearDown(self):
        # A detached background sync may still hold the database briefly on Windows.
        shutil.rmtree(self.home, ignore_errors=True)

    def run_cli(self, *args, stdin=None, code=0):
        proc = subprocess.run([sys.executable, str(SCRIPT), *args], input=(stdin or "").encode(),
                              capture_output=True, env=self.env, timeout=30)
        self.assertEqual(proc.returncode, code, proc.stderr.decode())
        self.assertFalse((self.home / "errors.log").exists(),
                         (self.home / "errors.log").read_text() if (self.home / "errors.log").exists() else "")
        return proc.stdout.decode("utf-8")

    def hook(self, agent, **payload):
        out = self.run_cli("hook", "--agent", agent, stdin=json.dumps(payload))
        return json.loads(out) if out.strip() else {}

    def opencode(self, kind, **payload):
        return json.loads(self.run_cli("opencode-event", kind, stdin=json.dumps(payload)))


class TrackerTest(TrackerBase):
    # ------------------------------------------------------------------ Claude Code

    def test_claude_flow(self):
        transcript = self.home / "s1.jsonl"
        transcript.write_text("")
        base = {"session_id": "s1", "transcript_path": str(transcript), "cwd": "/repo", "model": "claude-opus-5-5"}

        out = self.hook("claude", hook_event_name="SessionStart", source="startup", **base)
        self.assertIn("Which ticket", out["systemMessage"])

        out = self.hook("claude", hook_event_name="UserPromptSubmit", prompt="fix the login bug", **base)
        self.assertEqual(out["decision"], "block")
        self.assertIn("Which ticket", out["reason"])

        out = self.hook("claude", hook_event_name="UserPromptSubmit", prompt="proj-42", **base)
        self.assertEqual(out["decision"], "block")
        self.assertIn("PROJ-42", out["reason"])

        out = self.hook("claude", hook_event_name="UserPromptSubmit", prompt="budget $1", **base)
        self.assertIn("$1.00", out["reason"])

        out = self.hook("claude", hook_event_name="UserPromptSubmit", prompt="fix the login bug", **base)
        self.assertEqual(out, {})  # passes through to the model

        # Same message streamed as two lines (one per content block) must count once.
        line = assistant_line("m1", "claude-opus-5-5", 1000, 2000, read=10_000, write_1h=5000)
        sub_dir = self.home / "s1" / "subagents"
        sub_dir.mkdir(parents=True)
        (sub_dir / "agent-a.jsonl").write_text(assistant_line("m2", "claude-haiku-5-5", 500, 100))
        transcript.write_text(line + line)

        out = self.hook("claude", hook_event_name="Stop", stop_hook_active=False, **base)
        self.assertEqual(out, {})  # turn 1: no periodic update yet, 1% of budget

        # Expected opus cost: 1000*4 + 2000*20 + 10000*0.2 + 5000*8 (1h write = 2x) = 86,000 / 1M
        # Haiku: 500*0.1 + 100*0.5 = 100 / 1M
        report = self.run_cli("report", "--ticket", "PROJ-42")
        self.assertIn("$0.0861", report)
        self.assertIn("claude-opus-5-5", report)
        self.assertIn("claude-haiku-5-5", report)

        transcript.write_text(line + line + assistant_line("m3", "claude-opus-5-5", 0, 50_000, request="r2"))
        out = self.hook("claude", hook_event_name="Stop", stop_hook_active=False, **base)
        # 0.0861 + 50k*20/1M = 1.0861 -> crossed 100% of the $1 budget, and turn 2 is periodic
        self.assertIn("OVER BUDGET", out["systemMessage"])
        self.assertIn("crossed 100%", out["systemMessage"])
        self.assertIn("model claude-opus-5-5", out["systemMessage"])

        out = self.hook("claude", hook_event_name="UserPromptSubmit", prompt="continue", **base)
        self.assertIn("additionalContext", out["hookSpecificOutput"])

        # A /clear starts a new session id: offer to reuse the previous ticket.
        base2 = {**base, "session_id": "s2", "transcript_path": str(self.home / "s2.jsonl")}
        out = self.hook("claude", hook_event_name="SessionStart", source="clear", **base2)
        self.assertIn("same", out["systemMessage"])
        out = self.hook("claude", hook_event_name="UserPromptSubmit", prompt="same", **base2)
        self.assertIn("PROJ-42", out["reason"])

    def test_slash_command_forms(self):
        base = {"session_id": "s9", "transcript_path": "", "cwd": "/r"}
        out = self.hook("claude", hook_event_name="UserPromptSubmit", prompt="/ticket-tracker:ticket abc-7", **base)
        self.assertIn("ABC-7", out["reason"])
        out = self.hook("claude", hook_event_name="UserPromptSubmit", prompt="/budget 2M tokens", **base)
        self.assertIn("2.00M tokens", out["reason"])
        out = self.hook("claude", hook_event_name="UserPromptSubmit", prompt="/ticket-tracker:usage-report", **base)
        self.assertEqual(out, {})  # not mistaken for a ticket command
        out = self.hook("claude", hook_event_name="UserPromptSubmit", prompt="ticket status", **base)
        self.assertIn("ABC-7", out["reason"])

    # ------------------------------------------------------------------ Codex

    def test_codex_post_model_request(self):
        base = {"session_id": "c1", "transcript_path": "", "cwd": "/repo", "model": "gpt-5.5-codex"}
        self.hook("codex", hook_event_name="SessionStart", source="startup", **base)
        self.hook("codex", hook_event_name="UserPromptSubmit", prompt="OPS-9", turn_id="t1", **base)
        self.hook("codex", hook_event_name="PostModelRequest", status="completed", turn_id="t1",
                  token_usage={"input_tokens": 12_000, "cached_input_tokens": 10_000,
                               "output_tokens": 3000, "reasoning_output_tokens": 1000}, **base)
        report = self.run_cli("report", "--ticket", "OPS-9")
        # 2000*5 + 10000*0.5 + 3000*30 = 105,000 / 1M
        self.assertIn("$0.1050", report)
        self.assertIn("gpt-5.5-codex", report)

    def test_codex_rollout_fallback(self):
        rollout = self.home / "rollout.jsonl"
        events = [
            {"type": "turn_context", "payload": {"model": "gpt-5.5"}},
            {"type": "event_msg", "payload": {"type": "token_count", "info": {
                "last_token_usage": {"input_tokens": 1000, "cached_input_tokens": 0, "output_tokens": 100},
                "total_token_usage": {"total_tokens": 1100}}}},
            {"type": "event_msg", "payload": {"type": "token_count", "info": {  # duplicate emission
                "last_token_usage": {"input_tokens": 1000, "cached_input_tokens": 0, "output_tokens": 100},
                "total_token_usage": {"total_tokens": 1100}}}},
        ]
        rollout.write_text("".join(json.dumps(e) + "\n" for e in events))
        base = {"session_id": "c2", "transcript_path": str(rollout), "cwd": "/repo"}
        self.hook("codex", hook_event_name="UserPromptSubmit", prompt="none", **base)
        self.hook("codex", hook_event_name="Stop", stop_hook_active=False, **base)
        report = self.run_cli("report", "--ticket", "UNTRACKED")
        self.assertIn("calls 1", report)
        self.assertIn("$0.0080", report)  # 1000*5 + 100*30

    def _budgeted_claude_session(self, sid):
        transcript = self.home / f"{sid}.jsonl"
        transcript.write_text("")
        base = {"session_id": sid, "transcript_path": str(transcript), "cwd": "/repo", "model": "claude-haiku-5-5"}
        self.hook("claude", hook_event_name="UserPromptSubmit", prompt="WEB-1", **base)
        self.hook("claude", hook_event_name="UserPromptSubmit", prompt="budget 1000 tokens", **base)
        return transcript, base

    def test_budget_guidance(self):
        transcript, base = self._budgeted_claude_session("g1")
        lines = assistant_line("m1", "claude-haiku-5-5", 400, 0)
        transcript.write_text(lines)
        self.assertEqual(self.hook("claude", hook_event_name="PostToolUse", **base), {})  # 40%: nothing yet

        lines += assistant_line("m2", "claude-haiku-5-5", 200, 0, request="r2")
        transcript.write_text(lines)
        out = self.hook("claude", hook_event_name="PostToolUse", **base)  # 60%: told mid-turn, once
        self.assertIn("used 60%", out["hookSpecificOutput"]["additionalContext"])
        self.assertIn("400 of 1.0K tokens left", out["hookSpecificOutput"]["additionalContext"])
        self.assertIn("economically", out["hookSpecificOutput"]["additionalContext"])
        self.assertEqual(self.hook("claude", hook_event_name="PostToolUse", **base), {})
        out = self.hook("claude", hook_event_name="UserPromptSubmit", prompt="next step", **base)
        self.assertIn("economically", out["hookSpecificOutput"]["additionalContext"])  # every prompt from 50%

        lines += assistant_line("m3", "claude-haiku-5-5", 200, 0, request="r3")
        transcript.write_text(lines)
        out = self.hook("claude", hook_event_name="PostToolUse", **base)  # 80%
        self.assertIn("ask the user to confirm", out["hookSpecificOutput"]["additionalContext"])

        lines += assistant_line("m4", "claude-haiku-5-5", 300, 0, request="r4")
        transcript.write_text(lines)
        out = self.hook("claude", hook_event_name="PostToolUse", **base)  # 110%, no hard stop configured
        self.assertNotIn("continue", out)
        self.assertIn("summarise what was done", out["hookSpecificOutput"]["additionalContext"])
        out = self.hook("claude", hook_event_name="UserPromptSubmit", prompt="keep going", **base)
        self.assertNotIn("decision", out)
        self.assertIn("OVER BUDGET", out["systemMessage"])

    def test_hard_budget(self):
        self.env["TICKET_TRACKER_HARD_BUDGET"] = "1"
        transcript, base = self._budgeted_claude_session("h1")
        transcript.write_text(assistant_line("m1", "claude-haiku-5-5", 1100, 0))
        out = self.hook("claude", hook_event_name="PostToolUse", **base)
        self.assertIs(out["continue"], False)
        self.assertIn("work is paused", out["stopReason"])

        out = self.hook("claude", hook_event_name="UserPromptSubmit", prompt="next task", **base)
        self.assertEqual(out["decision"], "block")
        self.assertIn("continue anyway", out["reason"])
        out = self.hook("claude", hook_event_name="UserPromptSubmit", prompt="Continue anyway", **base)
        self.assertIn("Continuing over budget", out["reason"])
        out = self.hook("claude", hook_event_name="UserPromptSubmit", prompt="next task", **base)
        self.assertNotIn("decision", out)
        self.assertIn("chose to continue over budget", out["hookSpecificOutput"]["additionalContext"])
        self.assertNotIn("continue", self.hook("claude", hook_event_name="PostToolUse", **base))

        # A new budget drops the override; raising it enough lifts the pause.
        self.hook("claude", hook_event_name="UserPromptSubmit", prompt="budget 1000 tokens", **base)
        out = self.hook("claude", hook_event_name="UserPromptSubmit", prompt="next task", **base)
        self.assertEqual(out["decision"], "block")
        self.hook("claude", hook_event_name="UserPromptSubmit", prompt="budget 5000 tokens", **base)
        self.assertNotIn("decision", self.hook("claude", hook_event_name="UserPromptSubmit", prompt="next", **base))

    # ------------------------------------------------------------------ OpenCode

    def test_opencode_subagent_inherits_ticket(self):
        self.opencode("session", sessionID="p1", directory="/repo")
        self.opencode("prompt", sessionID="p1", text="WEB-7", directory="/repo")
        state = self.opencode("session", sessionID="c1", parentID="p1", directory="/repo")
        self.assertEqual(state["ticket"], "WEB-7")
        self.assertTrue(state["child"])
        self.assertTrue(state["new"])
        res = self.opencode("prompt", sessionID="c1", text="search the codebase for the parser", directory="/repo")
        self.assertEqual(res["action"], "pass")
        self.opencode("usage", id="evt-c1", sessionID="c1", directory="/repo", model="anthropic/claude-haiku-5-5",
                      tokens={"input": 10, "output": 5}, cost=0.001)
        self.assertIsNone(self.opencode("turn", sessionID="c1", directory="/repo")["message"])
        conn = sqlite3.connect(self.home / "usage.db")
        row = conn.execute("SELECT ticket, is_subagent FROM usage WHERE usage_id='opencode:evt-c1'").fetchone()
        conn.close()
        self.assertEqual(row, ("WEB-7", 1))

    def test_opencode_subagent_before_parent_ticket(self):
        # The parent's first prompt goes through with an "ask" and the model spawns a subagent anyway:
        # the child is never asked, and its usage moves to the ticket the parent picks later.
        self.opencode("prompt", sessionID="p2", text="refactor the parser", directory="/repo")
        self.opencode("session", sessionID="c2", parentID="p2", directory="/repo")
        res = self.opencode("prompt", sessionID="c2", text="read parser.py", directory="/repo")
        self.assertEqual(res["action"], "pass")
        self.assertIsNone(res["ticket"])
        self.opencode("usage", id="evt-c2", sessionID="c2", directory="/repo", model="anthropic/claude-haiku-5-5",
                      tokens={"input": 10, "output": 5}, cost=0.001)
        self.opencode("prompt", sessionID="p2", text="WEB-8", directory="/repo")
        self.assertEqual(self.opencode("session", sessionID="c2", directory="/repo")["ticket"], "WEB-8")
        self.assertIn("$0.0010", self.run_cli("report", "--ticket", "WEB-8"))

    def test_opencode_budget(self):
        self.env["TICKET_TRACKER_HARD_BUDGET"] = "1"
        self.opencode("prompt", sessionID="p3", text="WEB-9", directory="/repo")
        self.opencode("prompt", sessionID="p3", text="budget 0.01", directory="/repo")
        self.opencode("session", sessionID="c3", parentID="p3", directory="/repo")
        spend = {"directory": "/repo", "model": "anthropic/claude-haiku-5-5", "tokens": {"input": 10, "output": 5}}
        res = self.opencode("usage", id="b1", sessionID="p3", cost=0.006, **spend)
        self.assertIn("used 60%", res["guidance"])
        self.assertIsNone(res["stop"])
        res = self.opencode("usage", id="b2", sessionID="c3", cost=0.005, **spend)  # the subagent tips it over
        self.assertIn("work is paused", res["stop"])
        self.assertEqual(res["root"], "p3")
        res = self.opencode("prompt", sessionID="p3", text="next task", directory="/repo")
        self.assertEqual(res["action"], "consume")
        self.assertIn("continue anyway", res["message"])
        res = self.opencode("prompt", sessionID="c3", text="keep searching", directory="/repo")
        self.assertEqual(res["action"], "consume")
        self.opencode("prompt", sessionID="p3", text="continue anyway", directory="/repo")
        res = self.opencode("prompt", sessionID="p3", text="next task", directory="/repo")
        self.assertEqual(res["action"], "pass")
        self.assertIn("chose to continue over budget", res["guidance"])

    def test_opencode_bridge(self):
        state = self.opencode("session", sessionID="o1", directory="/repo")
        self.assertIsNone(state["ticket"])
        res = self.opencode("prompt", sessionID="o1", text="refactor the parser", directory="/repo")
        self.assertEqual(res["action"], "ask")
        usage = {"sessionID": "o1", "directory": "/repo", "model": "anthropic/claude-sonnet-5-5",
                 "tokens": {"input": 100, "output": 50, "reasoning": 10, "cache": {"read": 1000, "write": 0}},
                 "cost": 0.0123}
        self.opencode("usage", id="evt1", **usage)
        self.opencode("usage", id="evt1", **usage)  # same event delivered twice
        res = self.opencode("prompt", sessionID="o1", text="WEB-5", directory="/repo")
        self.assertEqual(res["action"], "consume")
        self.assertEqual(res["ticket"], "WEB-5")
        self.opencode("prompt", sessionID="o1", text="budget 0.02", directory="/repo")
        res = self.opencode("turn", sessionID="o1", directory="/repo")
        self.assertIn("crossed 50%", res["message"])  # 0.0123 / 0.02 = 61%
        report = self.run_cli("report", "--ticket", "WEB-5")
        self.assertIn("$0.0123", report)  # agent-reported cost, counted once, back-filled to the ticket
        self.assertIn("claude-sonnet-5-5", report)

    def test_opencode_spawns_hide_their_window(self):
        # OpenCode's service has no console, so a Python spawn without windowsHide opens one on Windows each call.
        js = (ROOT / "opencode" / "bridge.js").read_text(encoding="utf-8")
        calls = re.findall(r"spawnSync\((.*?)\n?\s*\}\)", js, re.S)
        self.assertEqual(len(calls), 2)
        for call in calls:
            self.assertIn("windowsHide: true", call)


def repo_of(remote):
    """'https://github.com/acme/widgets.git' -> 'acme/widgets', as the server's provider registry would."""
    return "/".join(re.sub(r"\.git$", "", remote.rstrip("/")).replace(":", "/").split("/")[-2:]) if remote else None


def estimate(ticket, repo="acme/widgets", **fields):
    """One `estimates` entry of a sync response (a history estimate unless overridden)."""
    return {"ticket": ticket, "repo": repo, "agent_tier": "3", "agent_tier_p": 0.62, "tokens": 1_200_000,
            "tokens_low": 600_000, "tokens_high": 2_100_000, "tokens_suggested": 1_800_000, "suggested_pct": 75,
            "rate": 3.0, "source": "history n=12 (project)", **fields}


ESTIMATE_TEXT = ("Estimate: tier 3 (62%), ~1.20M tokens (600.0K-2.10M), $1.80-$6.30, source history n=12 (project). "
                 "Suggested (p75): budget 1.80M tokens")

class SyncStub(BaseHTTPRequestHandler):
    """Stands in for the central server: records each POST and answers with ticket titles, the repos of the
       request's remotes and the admin budgets of the projects it covers."""
    received = []
    reject_all = False  # stands in for a server or proxy that rejects every request
    admin = []  # admin budgets the server holds: [{"ticket", "repo", "budget_usd", "budget_tokens", ...}]
    old = False  # answers like a server from before stage 5 (no admin_budgets / projects / remotes)
    known_sessions = set()
    estimates = None  # the estimates the server holds (None: a server from before stage 4, no `estimates` field)
    null_estimates = False  # answers `estimates: null`, as a server that failed to build them
    reject_sessions = set()  # session ids the server rejects (the whole request, with 422)
    script = []  # per accepted request, in order: keys that replace the reply's own (e.g. {"estimates": None})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        budgets = body.get("budgets") or []
        sent = {s["session_id"] for s in body["sessions"]}
        if (SyncStub.reject_all or any(u["model"] == "rejected-model" for u in body["usage"])
                or any(s["session_id"] in SyncStub.reject_sessions for s in body["sessions"])
                or any(b["ticket"] == "REJ-1" or b["session_id"] not in sent | SyncStub.known_sessions
                       for b in budgets)):  # stands in for a row that fails validation
            self.send_response(422)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        SyncStub.known_sessions |= sent
        SyncStub.received.append({"auth": self.headers.get("Authorization"), "body": body})
        remotes = {s["session_id"]: s["repo_remote"] for s in body["sessions"]}
        tickets = {(u["ticket"], repo_of(remotes.get(u["session_id"]))) for u in body["usage"] if u["ticket"]}
        reply = {"tickets": [{"ticket": t, "repo": repo, "title": f"Title of {t}"} for t, repo in tickets]}
        if not SyncStub.old:
            projects = {repo_of(r) for r in remotes.values() if r} | {a["repo"] for a in SyncStub.admin}
            reply.update({
                "admin_budgets": [{"set_at": "2026-11-20T10:00:00+00:00", "set_by": "boss", **a}
                                  for a in SyncStub.admin],
                "projects": sorted(projects),
                "remotes": [{"remote": r, "repo": repo_of(r)} for r in sorted({r for r in remotes.values() if r})]})
            if SyncStub.null_estimates:
                reply["estimates"] = None
            elif SyncStub.estimates is not None:
                reply["estimates"] = [e for e in SyncStub.estimates if e["repo"] in projects]
        if SyncStub.script:
            reply.update(SyncStub.script.pop(0))
        reply = json.dumps(reply).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(reply)))
        self.end_headers()
        self.wfile.write(reply)

    def log_message(self, *args):
        pass


class SyncTest(TrackerBase):
    def setUp(self):
        super().setUp()
        SyncStub.received = []
        SyncStub.reject_all = False
        SyncStub.admin = []
        SyncStub.old = False
        SyncStub.known_sessions = set()
        SyncStub.estimates = None
        SyncStub.null_estimates = False
        SyncStub.reject_sessions = set()
        SyncStub.script = []
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), SyncStub)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.env["TICKET_TRACKER_SYNC_URL"] = f"http://127.0.0.1:{self.server.server_port}"
        self.env["TICKET_TRACKER_SYNC_KEY"] = "secret"
        self.env["TICKET_TRACKER_SYNC_INTERVAL"] = "-1"  # manual syncs only, unless a test turns them on
        # A project whose remote URL carries credentials, which must never be sent.
        self.repo = self.home / "repo"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        subprocess.run(["git", "-C", str(self.repo), "remote", "add", "origin",
                        "https://user:tok@github.com/acme/widgets.git"], check=True)

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        super().tearDown()

    def spend(self, event_id, session="o1"):
        self.opencode("usage", id=event_id, sessionID=session, directory=str(self.repo),
                      model="anthropic/claude-haiku-5-5", tokens={"input": 10, "output": 5}, cost=0.001)

    def pending(self):
        conn = sqlite3.connect(self.home / "usage.db")
        n = conn.execute("SELECT COUNT(*) FROM usage WHERE rev > synced_rev").fetchone()[0]
        conn.close()
        return n

    def test_sync_sends_pending_rows_once(self):
        self.spend("e1")  # recorded before a ticket is chosen
        self.assertIn("Synced 1 usage row(s)", self.run_cli("sync"))
        self.assertEqual(len(SyncStub.received), 1)
        req = SyncStub.received[0]
        self.assertEqual(req["auth"], "Bearer secret")
        self.assertIsNone(req["body"]["usage"][0]["ticket"])
        session = req["body"]["sessions"][0]
        self.assertEqual(session["repo_remote"], "https://github.com/acme/widgets.git")
        self.assertTrue(req["body"]["client"]["client_id"])

        self.assertIn("Synced 0 usage row(s)", self.run_cli("sync"))
        self.assertEqual(SyncStub.received[-1]["body"]["usage"], [])  # only the recently touched session

        # Choosing a ticket back-fills the earlier row, so it is sent again with the ticket.
        self.opencode("prompt", sessionID="o1", text="#12", directory=str(self.repo))
        self.assertEqual(self.pending(), 1)
        self.run_cli("sync")
        body = SyncStub.received[-1]["body"]
        self.assertEqual(body["usage"][0]["ticket"], "#12")
        self.assertEqual(body["sessions"][0]["ticket"], "#12")
        self.assertEqual(self.pending(), 0)
        self.assertIn("#12 (Title of #12)", self.run_cli("report", "--ticket", "#12"))

    def test_sync_failure_keeps_rows_pending(self):
        self.spend("e1")
        with socket.socket() as sock:  # a port nothing listens on
            sock.bind(("127.0.0.1", 0))
            self.env["TICKET_TRACKER_SYNC_URL"] = f"http://127.0.0.1:{sock.getsockname()[1]}"
        self.assertIn("Sync failed", self.run_cli("sync"))
        self.assertTrue((self.home / "sync.log").exists())
        self.assertEqual(self.pending(), 1)

    def test_hook_starts_background_sync(self):
        self.env["TICKET_TRACKER_SYNC_INTERVAL"] = "3600"
        self.opencode("prompt", sessionID="o1", text="#3", directory=str(self.repo))
        self.spend("e1")  # a headless run has no "turn" events: usage starts the sync
        deadline = time.time() + 20
        while self.pending() and time.time() < deadline:
            time.sleep(0.2)
        self.assertEqual(self.pending(), 0)
        self.spend("e2")
        self.opencode("turn", sessionID="o1", directory=str(self.repo))  # throttled: no second sync
        time.sleep(1)
        self.assertEqual(len(SyncStub.received), 1)
        self.assertEqual(self.pending(), 1)

    def wait_for_requests(self, n):
        deadline = time.time() + 20
        while len(SyncStub.received) < n and time.time() < deadline:
            time.sleep(0.2)
        return len(SyncStub.received)

    def test_session_end_always_syncs(self):
        self.env["TICKET_TRACKER_SYNC_INTERVAL"] = "3600"
        transcript = self.home / "c1.jsonl"
        transcript.write_text(assistant_line("m1", "claude-opus-5-5", 100, 50))
        base = {"session_id": "c1", "transcript_path": str(transcript), "cwd": str(self.repo)}
        self.hook("claude", hook_event_name="UserPromptSubmit", prompt="#4", **base)
        self.hook("claude", hook_event_name="Stop", stop_hook_active=False, **base)
        self.assertEqual(self.wait_for_requests(1), 1)
        transcript.write_text(assistant_line("m1", "claude-opus-5-5", 100, 50)
                              + assistant_line("m2", "claude-opus-5-5", 100, 50, request="r2"))
        self.hook("claude", hook_event_name="SessionEnd", **base)  # within the interval, but the last chance
        self.assertEqual(self.wait_for_requests(2), 2)
        deadline = time.time() + 20
        while self.pending() and time.time() < deadline:
            time.sleep(0.2)
        self.assertEqual(self.pending(), 0)
        self.assertEqual([u["usage_id"] for u in SyncStub.received[1]["body"]["usage"]], ["claude:m2:r2"])

    def test_remote_added_later_resends_usage(self):
        plain = self.home / "plain"
        plain.mkdir()
        subprocess.run(["git", "init", "-q", str(plain)], check=True)
        self.opencode("usage", id="e1", sessionID="o1", directory=str(plain), model="anthropic/claude-haiku-5-5",
                      tokens={"input": 10, "output": 5}, cost=0.001)
        self.run_cli("sync")
        self.assertIsNone(SyncStub.received[-1]["body"]["sessions"][0]["repo_remote"])
        subprocess.run(["git", "-C", str(plain), "remote", "add", "origin", "git@github.com:acme/plain.git"],
                       check=True)
        self.run_cli("sync")  # a folder without a remote is only re-checked every 10 minutes
        self.assertIsNone(SyncStub.received[-1]["body"]["sessions"][0]["repo_remote"])
        conn = sqlite3.connect(self.home / "usage.db")
        with conn:
            conn.execute("DELETE FROM kv WHERE key LIKE 'remote-checked:%'")  # ... and those 10 minutes pass
        conn.close()
        self.run_cli("sync")
        body = SyncStub.received[-1]["body"]
        self.assertEqual(body["sessions"][0]["repo_remote"], "git@github.com:acme/plain.git")
        self.assertEqual([u["usage_id"] for u in body["usage"]], ["opencode:e1"])

    def test_same_ticket_in_two_repos_gets_no_title(self):
        other = self.home / "other"
        other.mkdir()
        subprocess.run(["git", "init", "-q", str(other)], check=True)
        subprocess.run(["git", "-C", str(other), "remote", "add", "origin", "https://github.com/acme/api.git"],
                       check=True)
        for sid, folder in (("o1", self.repo), ("o2", other)):
            self.opencode("prompt", sessionID=sid, text="#12", directory=str(folder))
            self.opencode("usage", id=f"e-{sid}", sessionID=sid, directory=str(folder),
                          model="anthropic/claude-haiku-5-5", tokens={"input": 10, "output": 5}, cost=0.001)
        self.run_cli("sync")
        self.assertNotIn("Title of", self.run_cli("report", "--ticket", "#12"))

    def test_rejected_row_is_skipped(self):
        self.spend("e1")
        self.opencode("usage", id="bad", sessionID="o1", directory=str(self.repo), model="rejected-model",
                      tokens={"input": 1, "output": 1}, cost=0.001)
        self.spend("e3")
        out = self.run_cli("sync")
        self.assertIn("Synced 2 usage row(s)", out)
        self.assertIn("skipped 1", out)
        sent = sorted(u["usage_id"] for r in SyncStub.received for u in r["body"]["usage"])
        self.assertEqual(sent, ["opencode:e1", "opencode:e3"])
        self.assertIn("opencode:bad", (self.home / "sync.log").read_text())
        self.assertEqual(self.pending(), 0)

    def test_request_wide_rejection_skips_nothing(self):
        self.spend("e1")
        self.spend("e2")
        SyncStub.reject_all = True
        self.assertIn("Sync failed", self.run_cli("sync"))
        self.assertEqual(self.pending(), 2)
        SyncStub.reject_all = False
        self.assertIn("Synced 2 usage row(s)", self.run_cli("sync"))

    def kv(self, key, value=None):
        conn = sqlite3.connect(self.home / "usage.db")
        with conn:
            if value is not None:
                conn.execute("INSERT OR REPLACE INTO kv VALUES (?, ?)", (key, value))
            row = conn.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        conn.close()
        return row[0] if row else None

    def test_sync_lock(self):
        self.spend("e1")
        fresh = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
        self.kv("sync-lock", json.dumps({"owner": "other", "at": fresh}))
        self.assertIn("Another sync is running", self.run_cli("sync"))
        self.assertEqual(self.kv("sync-again"), "1")  # the running sync is asked for another pass
        self.assertEqual(self.pending(), 1)
        # A lock that stopped being refreshed was left by a sync that died: it is taken over.
        self.kv("sync-lock", json.dumps({"owner": "other", "at": "2026-01-01T00:00:00+00:00"}))
        self.assertIn("Synced 1 usage row(s)", self.run_cli("sync"))
        self.assertIsNone(self.kv("sync-lock"))
        self.assertIsNone(self.kv("sync-again"))

    # ------------------------------------------------------------------ budget events and admin budgets

    def query(self, sql, *args):
        conn = sqlite3.connect(self.home / "usage.db")
        rows = conn.execute(sql, args).fetchall()
        conn.close()
        return rows

    def budgets_sent(self):
        return [b for r in SyncStub.received for b in r["body"].get("budgets", [])]

    def other_repo(self):
        other = self.home / "other"
        other.mkdir()
        subprocess.run(["git", "init", "-q", str(other)], check=True)
        subprocess.run(["git", "-C", str(other), "remote", "add", "origin", "https://github.com/acme/api.git"],
                       check=True)
        return other

    def test_budget_events_sent_once_with_session(self):
        self.env["TICKET_TRACKER_DEFAULT_BUDGET_TOKENS"] = "1000"
        self.opencode("prompt", sessionID="o1", text="#12", directory=str(self.repo))
        self.opencode("prompt", sessionID="o1", text="budget 50", directory=str(self.repo))
        self.run_cli("sync")
        sent = self.budgets_sent()
        self.assertEqual([(b["source"], b["budget_usd"], b["budget_tokens"], b["session_id"], b["ticket"])
                          for b in sent],
                         [("default", None, 1000, "o1", "#12"), ("user", 50.0, 1000, "o1", "#12")])
        self.assertTrue(all(b["event_id"] and b["set_at"] for b in sent))
        self.assertIn("o1", [s["session_id"] for s in SyncStub.received[0]["body"]["sessions"]])
        self.run_cli("sync")
        self.assertEqual(len(self.budgets_sent()), 2)  # sent once
        self.assertEqual(self.query("SELECT budget_source FROM tickets WHERE ticket='#12'"), [("user",)])

    def test_budget_event_without_session_waits(self):
        self.run_cli("set-budget", "#7", "20")
        self.run_cli("sync")
        self.assertEqual(self.budgets_sent(), [])
        self.opencode("prompt", sessionID="o1", text="#7", directory=str(self.repo))
        self.run_cli("sync")
        self.assertEqual([(b["source"], b["budget_usd"], b["session_id"]) for b in self.budgets_sent()],
                         [("user", 20.0, "o1")])

    def test_rejected_budget_event_is_skipped(self):
        self.opencode("prompt", sessionID="o1", text="REJ-1", directory=str(self.repo))
        self.opencode("prompt", sessionID="o1", text="budget 5", directory=str(self.repo))
        self.opencode("prompt", sessionID="o2", text="WEB-2", directory=str(self.repo))
        self.opencode("prompt", sessionID="o2", text="budget 6", directory=str(self.repo))
        self.run_cli("sync")
        self.assertEqual([b["ticket"] for b in self.budgets_sent()], ["WEB-2"])
        self.assertIn("budget event", (self.home / "sync.log").read_text())
        self.assertEqual(self.query("SELECT COUNT(*) FROM budget_events WHERE synced=0"), [(0,)])

    def test_admin_budget_locks_and_clears(self):
        base = {"session_id": "c1", "transcript_path": "", "cwd": str(self.repo)}
        self.hook("claude", hook_event_name="UserPromptSubmit", prompt="12", **base)  # the server calls it #12
        self.hook("claude", hook_event_name="UserPromptSubmit", prompt="budget 50", **base)
        SyncStub.admin = [{"ticket": "#12", "repo": "acme/widgets", "budget_usd": 5.0, "budget_tokens": 2_000_000}]
        self.run_cli("sync")
        out = self.hook("claude", hook_event_name="UserPromptSubmit", prompt="ticket status", **base)
        self.assertIn("$0.00 of $5.00", out["reason"])
        self.assertIn("(set by admin)", out["reason"])
        self.assertIn("(set by admin)", self.run_cli("report", "--ticket", "12"))

        out = self.hook("claude", hook_event_name="UserPromptSubmit", prompt="budget 99", **base)
        self.assertEqual(out["decision"], "block")
        self.assertIn("Ticket 12's budget ($5.00 / 2.00M tokens) is set by admin (boss, 2026-11-20)", out["reason"])
        self.assertIn("can't be changed here", out["reason"])
        out = self.run_cli("set-budget", "12", "99", code=1)
        self.assertIn("is set by admin", out)
        self.assertEqual(self.query("SELECT budget_usd, budget_source FROM tickets WHERE ticket='12'"),
                         [(5.0, "admin")])
        # The admin change is recorded locally, but not sent back up.
        self.run_cli("sync")
        self.assertEqual([b["source"] for b in self.budgets_sent()], ["user"])

        SyncStub.admin = []  # cleared on the server: the client's own budget comes back
        self.run_cli("sync")
        self.assertEqual(self.query("SELECT budget_usd, budget_tokens, budget_source FROM tickets WHERE ticket='12'"),
                         [(50.0, None, "user")])
        out = self.hook("claude", hook_event_name="UserPromptSubmit", prompt="budget 60", **base)
        self.assertIn("Budget updated", out["reason"])
        self.assertNotIn("set by admin", out["reason"])

    def test_same_ticket_in_two_repos_admin_budget(self):
        plain = self.home / "plain"  # a folder with no remote: its repo is never known
        plain.mkdir()
        subprocess.run(["git", "init", "-q", str(plain)], check=True)
        SyncStub.admin = [{"ticket": "#12", "repo": "acme/widgets", "budget_usd": 8.0, "budget_tokens": None},
                          {"ticket": "#12", "repo": "acme/api", "budget_usd": 5.0, "budget_tokens": 2_000_000}]
        self.opencode("prompt", sessionID="o1", text="#12", directory=str(self.repo))
        self.opencode("prompt", sessionID="o2", text="12", directory=str(plain))
        self.run_cli("sync")
        rows = dict((r[0], r[1:]) for r in self.query(
            "SELECT ticket, budget_usd, budget_tokens, budget_source FROM tickets"))
        self.assertEqual(rows["#12"], (8.0, None, "admin"))  # its own repo's budget
        self.assertEqual(rows["12"], (5.0, 2_000_000, "admin"))  # repo unknown: the lowest of each field

    def test_folder_repo_learned_at_sync_and_used_without_git(self):
        self.other_repo()
        SyncStub.admin = [{"ticket": "#12", "repo": "acme/widgets", "budget_usd": 8.0, "budget_tokens": None},
                          {"ticket": "#12", "repo": "acme/api", "budget_usd": 5.0, "budget_tokens": 2_000_000}]
        self.opencode("prompt", sessionID="o1", text="#3", directory=str(self.repo))
        self.run_cli("sync")
        self.assertEqual(self.query("SELECT repo FROM remote_repos"), [("acme/widgets",)])
        self.assertEqual(self.query("SELECT remote FROM folder_remotes WHERE cwd=?", str(self.repo)),
                         [("https://github.com/acme/widgets.git",)])
        # A later session in the same folder, before any sync and with no git on PATH: the admin lock
        # applies when the ticket is chosen, from the local copy, for this folder's repo.
        self.env["PATH"] = os.path.dirname(sys.executable)
        res = self.opencode("prompt", sessionID="o2", text="#12", directory=str(self.repo))
        self.assertIn("$0.00 of $8.00", res["message"])
        self.assertIn("(set by admin)", res["message"])
        self.assertEqual(self.query("SELECT repo_remote FROM sessions WHERE session_id='o2'"), [(None,)])

    def test_hard_stop_on_admin_budget_refuses_continue_anyway(self):
        self.env["TICKET_TRACKER_HARD_BUDGET"] = "1"
        transcript = self.home / "h1.jsonl"
        transcript.write_text("")
        base = {"session_id": "h1", "transcript_path": str(transcript), "cwd": str(self.repo)}
        SyncStub.admin = [{"ticket": "#12", "repo": "acme/widgets", "budget_usd": None, "budget_tokens": 1000}]
        self.hook("claude", hook_event_name="UserPromptSubmit", prompt="#12", **base)
        self.run_cli("sync")
        transcript.write_text(assistant_line("m1", "claude-haiku-5-5", 1100, 0))
        out = self.hook("claude", hook_event_name="PostToolUse", **base)
        self.assertIs(out["continue"], False)
        self.assertIn("ask the admin", out["stopReason"])
        self.assertNotIn("continue anyway", out["stopReason"])
        out = self.hook("claude", hook_event_name="UserPromptSubmit", prompt="continue anyway", **base)
        self.assertEqual(out["decision"], "block")
        self.assertIn("set by admin", out["reason"])
        out = self.hook("claude", hook_event_name="UserPromptSubmit", prompt="next task", **base)
        self.assertEqual(out["decision"], "block")
        self.assertIn("ask the admin", out["reason"])

    def test_old_server_response_changes_nothing(self):
        SyncStub.admin = [{"ticket": "#12", "repo": "acme/widgets", "budget_usd": 8.0, "budget_tokens": None}]
        self.opencode("prompt", sessionID="o1", text="#12", directory=str(self.repo))
        self.opencode("prompt", sessionID="o2", text="#13", directory=str(self.repo))
        self.opencode("prompt", sessionID="o2", text="budget 40", directory=str(self.repo))
        self.run_cli("sync")
        state = ("SELECT ticket, budget_usd, budget_tokens, budget_source, admin_set_by, admin_set_at, last_alert_pct "
                 "FROM tickets ORDER BY ticket")
        before = self.query(state), self.query("SELECT * FROM server_budgets")
        SyncStub.old = True
        SyncStub.admin = []
        self.spend("e1")
        self.run_cli("sync")
        after = self.query(state), self.query("SELECT * FROM server_budgets")
        self.assertEqual(before, after)
        self.assertEqual(after[0][0][1:3], (8.0, None))

    # ------------------------------------------------------------------ estimates (stage 4)

    def learn_repo(self, folder=None, session="o0"):
        """A sync with a session in `folder`, so later sessions there know its repo without git."""
        self.opencode("prompt", sessionID=session, text="#1", directory=str(folder or self.repo))
        self.run_cli("sync")

    def choose(self, agent, sid, ticket, folder=None):
        """Chooses a ticket the way each agent does; returns the message shown to the user."""
        folder = str(folder or self.repo)
        if agent == "opencode":
            res = self.opencode("set-ticket", sessionID=sid, ticket=ticket, directory=folder)
            self.assertEqual(res["action"], "consume")
            return res["message"]
        out = self.hook(agent, hook_event_name="UserPromptSubmit", session_id=sid, transcript_path="", cwd=folder,
                        prompt=ticket)
        self.assertEqual(out["decision"], "block")
        return out["reason"]

    def test_estimate_shown_on_every_agent(self):
        SyncStub.estimates = [estimate("#12"), estimate("#40", repo="acme/elsewhere")]
        self.learn_repo()
        self.assertEqual(self.query("SELECT repo, ticket, agent_tier, tokens_suggested, suggested_pct, source "
                                    "FROM estimates"),
                         [("acme/widgets", "#12", "3", 1_800_000, 75, "history n=12 (project)")])
        for agent, sid in (("claude", "c1"), ("codex", "x1"), ("opencode", "o1")):
            msg = self.choose(agent, sid, "12")
            self.assertIn("Session linked to ticket 12.", msg)
            self.assertIn(ESTIMATE_TEXT, msg)
            self.assertLess(msg.index("Session linked"), msg.index("Estimate:"))
            self.assertNotIn("Budget set to", msg)          # auto_budget_from_estimate is off by default
            self.assertNotIn("\n", msg)                      # one line: OpenCode replies with it verbatim
        self.assertEqual(self.query("SELECT budget_tokens, budget_source FROM tickets WHERE ticket='12'"),
                         [(None, None)])
        # The OpenCode prompt path (a ticket typed instead of the dialog) shows it too.
        res = self.opencode("prompt", sessionID="o2", text="#12", directory=str(self.repo))
        self.assertIn(ESTIMATE_TEXT, res["message"])
        # Without a stored estimate nothing is added.
        msg = self.choose("claude", "c2", "#99")
        self.assertIn("Session linked to ticket #99.", msg)
        self.assertNotIn("Estimate", msg)

    def test_classifier_estimate_names_p90(self):
        SyncStub.estimates = [estimate("#12", source="classifier v2 (project)", suggested_pct=90,
                                       tokens_suggested=2_500_000, agent_tier=None, agent_tier_p=None)]
        self.learn_repo()
        msg = self.choose("claude", "c1", "#12")
        self.assertIn("Estimate: ~1.20M tokens (600.0K-2.10M), $1.80-$6.30, source classifier v2 (project). "
                      "Suggested (p90): budget 2.50M tokens", msg)

    def test_auto_budget_only_when_the_ticket_has_none(self):
        self.env["TICKET_TRACKER_AUTO_BUDGET"] = "1"
        SyncStub.estimates = [estimate(f"#{n}") for n in (12, 13, 14, 15)]
        SyncStub.admin = [{"ticket": "#15", "repo": "acme/widgets", "budget_usd": 4.0, "budget_tokens": None}]
        self.learn_repo()
        msg = self.choose("claude", "c1", "#12")
        self.assertIn(ESTIMATE_TEXT, msg)
        self.assertIn("Budget set to 1.80M tokens from the estimate (p75).", msg)
        self.assertIn("of 1.80M tokens", msg)                # the status line shows the new budget
        self.assertEqual(self.query("SELECT budget_usd, budget_tokens, budget_source FROM tickets "
                                    "WHERE ticket='#12'"), [(None, 1_800_000, "auto")])
        self.assertEqual(self.query("SELECT budget_tokens, source, session_id FROM budget_events WHERE ticket='#12'"),
                         [(1_800_000, "auto", "c1")])
        # Choosing it again (another session) keeps that budget and doesn't record another change.
        self.assertNotIn("Budget set to", self.choose("opencode", "o1", "#12"))
        self.assertEqual(self.query("SELECT COUNT(*) FROM budget_events WHERE ticket='#12'"), [(1,)])

        self.run_cli("set-budget", "#13", "20")             # the user's own budget
        msg = self.choose("codex", "x1", "#13")
        self.assertIn(ESTIMATE_TEXT, msg)
        self.assertNotIn("Budget set to", msg)
        self.assertEqual(self.query("SELECT budget_usd, budget_tokens, budget_source FROM tickets "
                                    "WHERE ticket='#13'"), [(20.0, None, "user")])

        msg = self.choose("claude", "c3", "#15")             # an admin budget
        self.assertNotIn("Budget set to", msg)
        self.assertEqual(self.query("SELECT budget_usd, budget_tokens, budget_source FROM tickets "
                                    "WHERE ticket='#15'"), [(4.0, None, "admin")])

        self.env["TICKET_TRACKER_DEFAULT_BUDGET_USD"] = "7"  # a configured default
        msg = self.choose("opencode", "o4", "#14")
        self.assertNotIn("Budget set to", msg)
        self.assertEqual(self.query("SELECT budget_usd, budget_tokens, budget_source FROM tickets "
                                    "WHERE ticket='#14'"), [(7.0, None, "default")])

    def test_same_name_in_two_repos(self):
        other = self.other_repo()
        plain = self.home / "plain"                          # no remote: its repo is never known
        plain.mkdir()
        subprocess.run(["git", "init", "-q", str(plain)], check=True)
        SyncStub.estimates = [estimate("#12"), estimate("#12", repo="acme/api", agent_tier="5", agent_tier_p=0.5),
                              estimate("#20", repo="acme/api", agent_tier="1", agent_tier_p=0.9)]
        self.learn_repo()
        self.learn_repo(other, session="o9")
        self.assertEqual(self.query("SELECT repo, ticket FROM estimates ORDER BY repo, ticket"),
                         [("acme/api", "#12"), ("acme/api", "#20"), ("acme/widgets", "#12")])
        self.assertIn("Estimate: tier 3 (62%)", self.choose("claude", "c1", "12"))
        self.assertIn("Estimate: tier 5 (50%)", self.choose("claude", "c2", "#12", folder=other))
        self.assertNotIn("Estimate", self.choose("claude", "c3", "#12", folder=plain))  # ambiguous: nothing
        self.assertIn("Estimate: tier 1 (90%)", self.choose("claude", "c4", "#20", folder=plain))  # one repo
        self.assertNotIn("Estimate", self.choose("claude", "c5", "#20"))  # its own repo has no #20

    def test_estimates_replaced_per_covered_repo(self):
        SyncStub.estimates = [estimate("#12"), estimate("#13")]
        self.learn_repo()
        SyncStub.estimates = [estimate("#13", tokens=500_000)]
        self.run_cli("sync")
        self.assertEqual(self.query("SELECT ticket, tokens FROM estimates"), [("#13", 500_000)])
        # A server without the field, or with null (it failed to build them), leaves them as they are.
        SyncStub.estimates = None
        self.spend("e1")
        self.run_cli("sync")
        self.assertEqual(self.query("SELECT ticket, tokens FROM estimates"), [("#13", 500_000)])
        SyncStub.null_estimates = True
        self.spend("e3")
        self.run_cli("sync")
        self.assertEqual(self.query("SELECT ticket, tokens FROM estimates"), [("#13", 500_000)])
        SyncStub.null_estimates = False
        SyncStub.old = True
        SyncStub.estimates = []
        self.spend("e2")
        self.run_cli("sync")
        self.assertEqual(self.query("SELECT ticket, tokens FROM estimates"), [("#13", 500_000)])

    # ------------------------------------------------------------------ review fixes

    def execute(self, sql, *args):
        conn = sqlite3.connect(self.home / "usage.db")
        with conn:
            conn.execute(sql, args)
        conn.close()

    def sync_in_batches(self, batch):
        """`sync`, run in this process with SYNC_BATCH = batch, so one pass sends several requests."""
        spec = importlib.util.spec_from_file_location("ticket_tracker_inproc", SCRIPT)
        tt = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(tt)
        tt.SYNC_BATCH = batch
        with mock.patch.dict(os.environ, self.env, clear=True):
            return tt.run_sync(tt.load_config())

    def test_pre_upgrade_budget_restored_after_admin_clear(self):
        self.opencode("prompt", sessionID="o1", text="#12", directory=str(self.repo))
        self.opencode("prompt", sessionID="o1", text="budget 30", directory=str(self.repo))
        # As a database from before budget sources: a budget, no source and no events.
        self.execute("UPDATE tickets SET budget_source=NULL")
        self.execute("DELETE FROM budget_events")
        self.execute("DELETE FROM kv WHERE key='migration:budget-sources'")
        self.run_cli("report")
        self.run_cli("report")  # once only
        self.assertEqual(self.query("SELECT budget_source FROM tickets WHERE ticket='#12'"), [("user",)])
        self.assertEqual(self.query("SELECT source, budget_usd, budget_tokens, session_id, synced FROM budget_events"),
                         [("user", 30.0, None, "o1", 0)])
        SyncStub.admin = [{"ticket": "#12", "repo": "acme/widgets", "budget_usd": 5.0, "budget_tokens": None}]
        self.run_cli("sync")
        self.assertEqual([(b["source"], b["budget_usd"]) for b in self.budgets_sent()], [("user", 30.0)])
        self.assertEqual(self.query("SELECT budget_usd, budget_source FROM tickets WHERE ticket='#12'"),
                         [(5.0, "admin")])
        SyncStub.admin = []
        self.run_cli("sync")
        self.assertEqual(self.query("SELECT budget_usd, budget_tokens, budget_source FROM tickets "
                                    "WHERE ticket='#12'"), [(30.0, None, "user")])

    def test_estimates_kept_for_a_response_with_null_estimates(self):
        other = self.other_repo()
        SyncStub.estimates = [estimate("#12"), estimate("#20", repo="acme/api")]
        self.learn_repo()
        self.learn_repo(other, session="o9")
        SyncStub.estimates = [estimate("#12", tokens=1), estimate("#20", repo="acme/api", tokens=500_000)]
        # One request per session: o0 (acme/widgets) gets `estimates: null`, o9 (acme/api) a list.
        SyncStub.script = [{"estimates": None}, {}]
        n = len(SyncStub.received)
        self.sync_in_batches(1)
        self.assertEqual([[s["session_id"] for s in r["body"]["sessions"]] for r in SyncStub.received[n:]],
                         [["o0"], ["o9"]])
        self.assertEqual(self.query("SELECT repo, ticket, tokens FROM estimates ORDER BY repo"),
                         [("acme/api", "#20", 500_000), ("acme/widgets", "#12", 1_200_000)])

    def test_admin_budget_cleared_between_batches(self):
        admin = {"ticket": "#12", "repo": "acme/widgets", "budget_usd": 5.0, "budget_tokens": None,
                 "set_at": "2026-11-20T10:00:00+00:00", "set_by": "boss"}
        self.opencode("prompt", sessionID="o0", text="#1", directory=str(self.repo))
        self.opencode("prompt", sessionID="o1", text="#12", directory=str(self.repo))
        SyncStub.admin = [admin]
        self.run_cli("sync")
        self.assertEqual(self.query("SELECT budget_usd, budget_source FROM tickets WHERE ticket='#12'"),
                         [(5.0, "admin")])
        # Cleared while the next pass runs: its first request still saw it, the last one doesn't.
        SyncStub.admin = []
        SyncStub.script = [{"admin_budgets": [admin]}, {}]
        self.sync_in_batches(1)
        self.assertEqual(self.query("SELECT * FROM server_budgets"), [])
        self.assertEqual(self.query("SELECT budget_usd, budget_source FROM tickets WHERE ticket='#12'"),
                         [(None, None)])

    def test_budget_event_of_a_rejected_session_stays_pending(self):
        SyncStub.reject_sessions = {"o1"}
        self.opencode("prompt", sessionID="o1", text="#12", directory=str(self.repo))
        self.opencode("prompt", sessionID="o1", text="budget 50", directory=str(self.repo))
        self.run_cli("sync")
        self.assertEqual(self.budgets_sent(), [])
        self.assertEqual(self.query("SELECT synced FROM budget_events"), [(0,)])
        self.assertIn("server rejected session o1", (self.home / "sync.log").read_text())
        SyncStub.reject_sessions = set()
        self.run_cli("sync")
        self.assertEqual([(b["source"], b["session_id"]) for b in self.budgets_sent()], [("user", "o1")])
        self.assertEqual(self.query("SELECT synced FROM budget_events"), [(1,)])

    def test_admin_hard_stop_starts_a_sync(self):
        self.env["TICKET_TRACKER_HARD_BUDGET"] = "1"
        self.env["TICKET_TRACKER_SYNC_INTERVAL"] = "3600"
        transcript = self.home / "h1.jsonl"
        transcript.write_text("")
        base = {"session_id": "h1", "transcript_path": str(transcript), "cwd": str(self.repo)}
        SyncStub.admin = [{"ticket": "#12", "repo": "acme/widgets", "budget_usd": None, "budget_tokens": 1000}]
        self.hook("claude", hook_event_name="UserPromptSubmit", prompt="#12", **base)
        self.run_cli("sync")
        n = len(SyncStub.received)
        transcript.write_text(assistant_line("m1", "claude-haiku-5-5", 1100, 0))
        SyncStub.admin = [{"ticket": "#12", "repo": "acme/widgets", "budget_usd": None, "budget_tokens": 10_000}]
        out = self.hook("claude", hook_event_name="UserPromptSubmit", prompt="next task", **base)
        self.assertEqual(out["decision"], "block")
        self.assertIn("ticket_tracker.py", out["reason"])
        self.assertIn(" sync", out["reason"])
        self.assertEqual(self.wait_for_requests(n + 1), n + 1)  # the raised budget is fetched in the background
        deadline = time.time() + 20
        while self.query("SELECT budget_tokens FROM tickets WHERE ticket='#12'") != [(10_000,)] \
                and time.time() < deadline:
            time.sleep(0.2)
        out = self.hook("claude", hook_event_name="UserPromptSubmit", prompt="next task", **base)
        self.assertNotEqual(out.get("decision"), "block")
        # The refused "continue anyway" also syncs (the throttle is cleared to see it).
        SyncStub.admin = [{"ticket": "#12", "repo": "acme/widgets", "budget_usd": None, "budget_tokens": 500}]
        self.run_cli("sync")
        self.execute("DELETE FROM kv WHERE key='last-sync-at'")
        n = len(SyncStub.received)
        out = self.hook("claude", hook_event_name="UserPromptSubmit", prompt="continue anyway", **base)
        self.assertIn("set by admin", out["reason"])
        self.assertIn(" sync", out["reason"])
        self.assertEqual(self.wait_for_requests(n + 1), n + 1)

    def test_no_default_event_when_admin_applies_at_creation(self):
        self.env["TICKET_TRACKER_DEFAULT_BUDGET_TOKENS"] = "1000"
        SyncStub.admin = [{"ticket": "#15", "repo": "acme/widgets", "budget_usd": 4.0, "budget_tokens": None}]
        self.learn_repo()
        self.choose("claude", "c1", "#15")
        self.assertEqual(self.query("SELECT budget_usd, budget_tokens, budget_source FROM tickets "
                                    "WHERE ticket='#15'"), [(4.0, None, "admin")])
        self.assertEqual(self.query("SELECT source FROM budget_events WHERE ticket='#15'"), [("admin",)])
        # Without an admin budget the default is still recorded, under the session that chose the ticket.
        self.choose("claude", "c2", "#16")
        self.assertEqual(self.query("SELECT source, budget_tokens, session_id FROM budget_events "
                                    "WHERE ticket='#16'"), [("default", 1000, "c2")])

    def test_untracked_has_no_budget_events_or_admin_budget(self):
        self.env["TICKET_TRACKER_DEFAULT_BUDGET_USD"] = "7"
        SyncStub.admin = [{"ticket": "UNTRACKED", "repo": "acme/widgets", "budget_usd": 1.0, "budget_tokens": None}]
        self.opencode("prompt", sessionID="o1", text="none", directory=str(self.repo))
        self.opencode("prompt", sessionID="o1", text="budget 50", directory=str(self.repo))
        self.run_cli("sync")
        self.assertEqual(self.query("SELECT COUNT(*) FROM budget_events WHERE ticket='UNTRACKED'"), [(0,)])
        self.assertEqual(self.budgets_sent(), [])
        self.assertEqual(self.query("SELECT budget_usd, budget_source FROM tickets WHERE ticket='UNTRACKED'"),
                         [(50.0, "user")])

    def test_admin_budget_resets_alerts_and_override(self):
        self.opencode("prompt", sessionID="o1", text="#12", directory=str(self.repo))
        self.opencode("prompt", sessionID="o1", text="budget 50", directory=str(self.repo))
        row = {"ticket": "#12", "repo": "acme/widgets", "budget_tokens": None}
        for admin, expected in (([dict(row, budget_usd=5.0)], (5.0, "admin")),   # applied
                                ([dict(row, budget_usd=6.0)], (6.0, "admin")),   # changed
                                ([], (50.0, "user"))):                           # cleared
            self.execute("UPDATE tickets SET last_alert_pct=80 WHERE ticket='#12'")
            self.kv("budget-override:#12", "1")
            SyncStub.admin = admin
            self.run_cli("sync")
            self.assertEqual(self.query("SELECT budget_usd, budget_source, last_alert_pct FROM tickets "
                                        "WHERE ticket='#12'"), [(*expected, 0)])
            self.assertIsNone(self.kv("budget-override:#12"))

    def test_malformed_server_rows_are_skipped(self):
        self.opencode("prompt", sessionID="o1", text="#12", directory=str(self.repo))
        good = {"ticket": "#12", "repo": "acme/widgets", "budget_usd": 5.0, "budget_tokens": None,
                "set_by": "boss", "set_at": "2026-11-20T10:00:00+00:00"}
        SyncStub.script = [{
            "projects": ["acme/widgets", ["bad"], 3],
            "remotes": [{"remote": "https://github.com/acme/widgets.git", "repo": "acme/widgets"},
                        {"remote": ["x"], "repo": "y"}, "junk"],
            "admin_budgets": [good, {"ticket": ["#13"], "repo": "acme/widgets"},
                              {"ticket": "#14", "repo": "acme/widgets", "budget_usd": {"x": 1}},
                              {"ticket": "#15", "repo": "acme/widgets", "set_by": ["x"]}, "junk"],
            "estimates": [estimate("#12"), estimate({"a": 1}), estimate("#13", source=["x"]),
                          estimate("#16", tokens=float("inf")), estimate("#17", agent_tier={"t": 1}), None],
        }]
        out = self.run_cli("sync")
        self.assertIn("Synced", out)
        self.assertEqual(self.query("SELECT repo, ticket, budget_usd FROM server_budgets"),
                         [("acme/widgets", "#12", 5.0)])
        self.assertEqual(self.query("SELECT ticket, tokens FROM estimates ORDER BY ticket"),
                         [("#12", 1_200_000), ("#16", None)])
        self.assertEqual(self.query("SELECT budget_usd, budget_source FROM tickets WHERE ticket='#12'"),
                         [(5.0, "admin")])


if __name__ == "__main__":
    unittest.main()
