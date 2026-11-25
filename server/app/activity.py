"""The activity flow graph's data (docs/prd/activity-flow.md, Definitions and D2). Pure: turns `queries.activity`
rows into compact JSON for the dashboard's panel; no database access. Nothing is folded here: every person, agent,
model and ticket keeps its node (the page folds the people column itself)."""
from __future__ import annotations

from datetime import date
from typing import Iterable, Mapping

ACTIVITY_BUCKETS = 240      # equal time buckets the filter range is cut into
ACTIVITY_MAX_EVENTS = 20000  # past this many events, adjacent buckets merge (D3)
COST_DIGITS = 6         # costs are rounded to this many decimals, to keep the payload small

COLUMNS = ("people", "agents", "models", "tickets")


def _nodes(row: Mapping) -> tuple[dict, ...]:
    """The row's node in each column, as `{id, label}` (tickets also carry `ticket_id`)."""
    person = f"{row['user_name'] or '?'}@{row['host'] or '?'}"
    model = row["model"] or "?"
    if row["ticket_id"] is None:
        ticket = {"id": "none", "label": "(no ticket)", "ticket_id": None}
    else:
        ticket = {"id": str(row["ticket_id"]), "label": f"{row['repo']} {row['ticket']}",
                  "ticket_id": row["ticket_id"]}
    return ({"id": person, "label": person}, {"id": row["agent"], "label": row["agent"]},
            {"id": model, "label": model}, ticket)


def _merge(sums: dict[tuple, list], max_events: int) -> tuple[int, dict[tuple, list]]:
    """`(buckets, sums)` with adjacent buckets merged by the smallest factor that divides `ACTIVITY_BUCKETS` (so the
       buckets stay equal) and leaves at most `max_events` events; one bucket is as far as it goes."""
    if len(sums) <= max_events:
        return ACTIVITY_BUCKETS, sums
    for factor in range(2, ACTIVITY_BUCKETS + 1):
        if ACTIVITY_BUCKETS % factor:
            continue
        merged: dict[tuple, list] = {}
        for (bucket, *ids), (tokens, cost, calls) in sums.items():
            total = merged.setdefault((bucket // factor, *ids), [0, 0.0, 0])
            total[0] += tokens
            total[1] += cost
            total[2] += calls
        if len(merged) <= max_events or factor == ACTIVITY_BUCKETS:
            return ACTIVITY_BUCKETS // factor, merged
    raise AssertionError("unreachable")


def graph(rows: Iterable[Mapping], start: date, end: date, max_events: int = ACTIVITY_MAX_EVENTS) -> dict:
    """`{start, end, buckets, people, agents, models, tickets, events}`: start and end are ISO dates (end inclusive),
       each column is a list of `{id, label, tokens, cost, calls}` by tokens desc, then label (then id), and
       `events` are `[bucket, person, agent, model, ticket, tokens, cost, calls]`, indexes into those lists,
       summed per index tuple and sorted by bucket. `buckets` is the number of equal buckets the events use:
       `ACTIVITY_BUCKETS`, or fewer when more than `max_events` events made adjacent buckets merge (D3)."""
    columns: list[dict[str, dict]] = [{} for _ in COLUMNS]
    sums: dict[tuple, list] = {}
    for row in rows:
        tokens, cost, calls = int(row["tokens"]), float(row["cost"]), int(row["calls"])
        ids = []
        for nodes, node in zip(columns, _nodes(row)):
            node = nodes.setdefault(node["id"], {**node, "tokens": 0, "cost": 0.0, "calls": 0})
            node["tokens"] += tokens
            node["cost"] += cost
            node["calls"] += calls
            ids.append(node["id"])
        total = sums.setdefault((row["bucket"], *ids), [0, 0.0, 0])
        total[0] += tokens
        total[1] += cost
        total[2] += calls

    buckets, sums = _merge(sums, max_events)
    ordered = [sorted(nodes.values(), key=lambda n: (-n["tokens"], n["label"], n["id"])) for nodes in columns]
    for node in (n for nodes in ordered for n in nodes):
        node["cost"] = round(node["cost"], COST_DIGITS)
    index = [{n["id"]: i for i, n in enumerate(nodes)} for nodes in ordered]
    events = sorted(
        [bucket, *(ix[i] for ix, i in zip(index, ids)), tokens, round(cost, COST_DIGITS), calls]
        for (bucket, *ids), (tokens, cost, calls) in sums.items())
    return {"start": start.isoformat(), "end": end.isoformat(), "buckets": buckets,
            **dict(zip(COLUMNS, ordered)), "events": events}
