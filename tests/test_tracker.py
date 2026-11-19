"""End-to-end tests: drive the hook entry points the way each agent does (JSON on stdin)."""
import datetime
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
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

    def run_cli(self, *args, stdin=None):
        proc = subprocess.run([sys.executable, str(SCRIPT), *args], input=(stdin or "").encode(),
                              capture_output=True, env=self.env, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr.decode())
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


class SyncStub(BaseHTTPRequestHandler):
    """Stands in for the central server: records each POST and answers with a ticket title."""
    received = []
    reject_all = False  # stands in for a server or proxy that rejects every request

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if SyncStub.reject_all or any(u["model"] == "rejected-model" for u in body["usage"]):  # stands in for a row that fails validation
            self.send_response(422)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        SyncStub.received.append({"auth": self.headers.get("Authorization"), "body": body})
        remotes = {s["session_id"]: s["repo_remote"] for s in body["sessions"]}
        tickets = {(u["ticket"], remotes.get(u["session_id"])) for u in body["usage"] if u["ticket"]}
        reply = json.dumps({"tickets": [{"ticket": t, "repo": repo, "title": f"Title of {t}"}
                                        for t, repo in tickets]}).encode()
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


if __name__ == "__main__":
    unittest.main()
