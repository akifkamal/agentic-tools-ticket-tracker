"""The activity flow graph's data (docs/prd/activity-flow.md, D2). Pure: no database."""
import json
import unittest
from datetime import date

from app import activity

START, END = date(2026, 11, 1), date(2026, 11, 30)


def row(bucket=0, user="ana", host="lap", agent="claude", model="claude-sonnet-4", ticket_id=1, ticket="12",
        repo="acme/widgets", calls=1, tokens=100, cost=0.5):
    return {"bucket": bucket, "user_name": user, "host": host, "agent": agent, "model": model,
            "ticket_id": ticket_id, "ticket": ticket, "repo": repo, "calls": calls, "tokens": tokens, "cost": cost}


def column_sums(g):
    return (sum(e[5] for e in g["events"]), sum(e[6] for e in g["events"]), sum(e[7] for e in g["events"]))


class GraphTest(unittest.TestCase):
    def test_shape(self):
        g = activity.graph([row()], START, END)
        self.assertEqual((g["start"], g["end"], g["buckets"]), ("2026-11-01", "2026-11-30", activity.ACTIVITY_BUCKETS))
        self.assertEqual(g["people"], [{"id": "ana@lap", "label": "ana@lap", "tokens": 100, "cost": 0.5, "calls": 1}])
        self.assertEqual(g["agents"], [{"id": "claude", "label": "claude", "tokens": 100, "cost": 0.5, "calls": 1}])
        self.assertEqual(g["models"][0]["label"], "claude-sonnet-4")
        self.assertEqual(g["tickets"], [{"id": "1", "label": "acme/widgets 12", "ticket_id": 1, "tokens": 100,
                                         "cost": 0.5, "calls": 1}])
        self.assertEqual(g["events"], [[0, 0, 0, 0, 0, 100, 0.5, 1]])
        json.dumps(g)  # embedded with tojson

    def test_empty(self):
        g = activity.graph([], START, END)
        self.assertEqual([g[k] for k in ("people", "agents", "models", "tickets", "events")], [[]] * 5)

    def test_every_ticket_kept_in_token_order(self):
        rows = [row(bucket=i, ticket_id=i + 1, ticket=str(100 + i), tokens=(i + 1) * 10, user=f"u{i % 3}")
                for i in range(17)]
        g = activity.graph(rows, START, END)
        self.assertEqual(len(g["tickets"]), 17)
        self.assertEqual([t["ticket_id"] for t in g["tickets"]], list(range(17, 0, -1)))
        self.assertEqual([t["tokens"] for t in g["tickets"]], sorted((t["tokens"] for t in g["tickets"]), reverse=True))

    def test_ties_by_label(self):
        rows = [row(ticket_id=2, ticket="b", model="m-b"), row(ticket_id=3, ticket="a", model="m-a"),
                row(ticket_id=1, ticket="c", model="m-c", tokens=200)]
        g = activity.graph(rows, START, END)
        self.assertEqual([t["label"] for t in g["tickets"]], ["acme/widgets c", "acme/widgets a", "acme/widgets b"])
        self.assertEqual([m["label"] for m in g["models"]], ["m-c", "m-a", "m-b"])

    def test_totals_preserved(self):
        rows = [row(bucket=b, user=u, agent=a, model=m, ticket_id=t, ticket=str(t), tokens=b * 7 + (t or 3),
                    cost=(b + (t or 3)) / 3, calls=t or 3)
                for b in (0, 5, 239) for u in ("ana", "bo") for a in ("claude", "codex") for m in ("x", None)
                for t in (1, 2, None)]
        g = activity.graph(rows, START, END)
        tokens, cost, calls = column_sums(g)
        self.assertEqual(tokens, sum(r["tokens"] for r in rows))
        self.assertAlmostEqual(cost, sum(r["cost"] for r in rows), places=4)
        self.assertEqual(calls, sum(r["calls"] for r in rows))
        for column in ("people", "agents", "models", "tickets"):
            self.assertEqual(sum(n["tokens"] for n in g[column]), tokens, column)
            self.assertEqual(sum(n["calls"] for n in g[column]), calls, column)
            self.assertAlmostEqual(sum(n["cost"] for n in g[column]), cost, places=4)
        self.assertEqual([e[0] for e in g["events"]], sorted(e[0] for e in g["events"]))

    def test_no_ticket_is_one_node_across_projects(self):
        rows = [row(ticket_id=None, ticket=None, repo="acme/widgets", tokens=10),
                row(ticket_id=None, ticket=None, repo="acme/gadgets", tokens=20, bucket=1),
                row(ticket_id=7, ticket="12", repo="acme/gadgets", tokens=5)]
        g = activity.graph(rows, START, END)
        self.assertEqual(g["tickets"][0], {"id": "none", "label": "(no ticket)", "ticket_id": None, "tokens": 30,
                                           "cost": 1.0, "calls": 2})
        self.assertEqual(g["tickets"][1]["label"], "acme/gadgets 12")

    def test_same_ticket_name_in_two_projects_stays_apart(self):
        g = activity.graph([row(ticket_id=1, repo="acme/widgets"), row(ticket_id=2, repo="acme/gadgets")], START, END)
        self.assertEqual([t["id"] for t in g["tickets"]], ["2", "1"])  # tie: by label

    def test_missing_parts(self):
        g = activity.graph([row(user=None, host="lap", model=None), row(user="ana", host=None, tokens=50)], START, END)
        self.assertEqual([p["label"] for p in g["people"]], ["?@lap", "ana@?"])
        self.assertEqual(g["people"][0]["id"], "?@lap")
        self.assertEqual([m["label"] for m in g["models"]], ["?", "claude-sonnet-4"])

    def test_duplicate_index_tuples_are_summed(self):
        # Same person label from two rows (a NULL user and a literal "?" user) maps to one node and one event.
        rows = [row(user=None, tokens=10, cost=0.1, calls=1), row(user="?", tokens=20, cost=0.2, calls=2),
                row(bucket=3, tokens=1)]
        g = activity.graph(rows, START, END)
        self.assertEqual([p["id"] for p in g["people"]], ["?@lap", "ana@lap"])
        self.assertEqual(g["events"], [[0, 0, 0, 0, 0, 30, 0.3, 3], [3, 1, 0, 0, 0, 1, 0.5, 1]])

    def test_cost_rounded(self):
        g = activity.graph([row(cost=1 / 3)], START, END)
        self.assertEqual(g["events"][0][6], 0.333333)


class PayloadBoundTest(unittest.TestCase):
    """D3: past `max_events` events, adjacent buckets merge so the replay still spans the whole range."""

    def busy(self):
        # 240 buckets x 3 people x 2 tickets: 1440 distinct events
        return [row(bucket=b, user=u, ticket_id=t, ticket=str(t), tokens=b + t, cost=(b + t) / 7, calls=t)
                for b in range(activity.ACTIVITY_BUCKETS) for u in ("ana", "bo", "cy") for t in (1, 2)]

    def test_small_inputs_untouched(self):
        rows = self.busy()
        g = activity.graph(rows, START, END, max_events=len(rows))
        self.assertEqual(g["buckets"], activity.ACTIVITY_BUCKETS)
        self.assertEqual(len(g["events"]), len(rows))
        self.assertEqual(activity.ACTIVITY_MAX_EVENTS, 20000)

    def test_merges_buckets_to_fit(self):
        rows = self.busy()
        g = activity.graph(rows, START, END, max_events=500)
        self.assertLessEqual(len(g["events"]), 500)
        # the smallest factor that divides the buckets and fits: 3 (80 buckets x 6 = 480 events)
        self.assertEqual(g["buckets"], 80)
        self.assertEqual(activity.ACTIVITY_BUCKETS % g["buckets"], 0)
        self.assertEqual(max(e[0] for e in g["events"]), 79)  # still spans the range
        self.assertEqual(min(e[0] for e in g["events"]), 0)
        tokens, cost, calls = column_sums(g)
        self.assertEqual(tokens, sum(r["tokens"] for r in rows))
        self.assertAlmostEqual(cost, sum(r["cost"] for r in rows), places=3)
        self.assertEqual(calls, sum(r["calls"] for r in rows))
        self.assertEqual(g, {**activity.graph(rows, START, END), "buckets": 80, "events": g["events"]})
        self.assertEqual([e[0] for e in g["events"]], sorted(e[0] for e in g["events"]))

    def test_one_bucket_at_most(self):
        # More combinations than the bound even in one bucket: one bucket is as far as merging goes.
        g = activity.graph(self.busy(), START, END, max_events=2)
        self.assertEqual(g["buckets"], 1)
        self.assertEqual(len(g["events"]), 6)
        self.assertEqual({e[0] for e in g["events"]}, {0})


if __name__ == "__main__":
    unittest.main()
