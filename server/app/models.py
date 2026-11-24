"""Request and response bodies of the sync API. Field names match the client's SQLite columns."""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, BeforeValidator, Field

Id = Field(min_length=1, max_length=512)


def _cap(n: int):
    return Annotated[str, BeforeValidator(lambda v: v[:n] if isinstance(v, str) else v)]


class ClientIn(BaseModel):
    client_id: uuid.UUID
    user: _cap(256) | None = None
    host: _cap(256) | None = None


class SessionIn(BaseModel):
    session_id: str = Id
    agent: _cap(64) = Field(min_length=1)
    ticket: _cap(256) | None = None
    model: _cap(256) | None = None
    cwd: _cap(4096) | None = None
    repo_remote: _cap(2048) | None = None
    parent_id: _cap(512) | None = None
    started_at: datetime
    last_seen_at: datetime
    ended_at: datetime | None = None
    turns: int = Field(0, ge=0)


class UsageIn(BaseModel):
    usage_id: str = Id
    session_id: str = Id
    agent: _cap(64) = Field(min_length=1)
    ticket: _cap(256) | None = None
    model: _cap(256) | None = None
    input_tokens: int = Field(0, ge=0)
    output_tokens: int = Field(0, ge=0)
    cache_read_tokens: int = Field(0, ge=0)
    cache_write_tokens: int = Field(0, ge=0)
    reasoning_tokens: int = Field(0, ge=0)
    cost_usd: float | None = Field(None, ge=0)
    cost_source: _cap(32) | None = None
    is_subagent: bool = False
    recorded_at: datetime


class BudgetIn(BaseModel):
    """A client's own budget change (stage 5): the resulting values (None = no limit of that kind)."""
    event_id: str = Id
    session_id: str = Id         # the session it applies to: its project decides the ticket
    ticket: _cap(256) = Field(min_length=1)
    budget_usd: float | None = Field(None, ge=0)
    budget_tokens: int | None = Field(None, ge=0)
    source: Literal["user", "default", "auto"]
    set_at: datetime


class SyncRequest(BaseModel):
    client: ClientIn
    sessions: list[SessionIn] = Field(default_factory=list, max_length=5000)
    usage: list[UsageIn] = Field(default_factory=list, max_length=5000)
    budgets: list[BudgetIn] = Field(default_factory=list, max_length=5000)


class TicketOut(BaseModel):
    ticket: str               # as the client sent it, so it can match its own row
    provider: str
    repo: str
    validation_status: str
    title: str | None = None


class AdminBudgetOut(BaseModel):
    ticket: str               # the server's (provider-normalized) name
    repo: str
    budget_usd: float | None = None
    budget_tokens: int | None = None
    set_at: datetime
    set_by: str | None = None


class RemoteOut(BaseModel):
    remote: str               # as the client sent it in sessions[].repo_remote
    repo: str                 # the project it resolved to


class EstimateOut(BaseModel):
    """One open issue's estimate (stage 4), as the Estimates view computes it."""
    ticket: str               # the server's (provider-normalized) name
    repo: str
    agent_tier: str | None = None
    agent_tier_p: float | None = None
    tokens: int | None = None
    tokens_low: int | None = None
    tokens_high: int | None = None
    tokens_suggested: int | None = None
    suggested_pct: int | None = None    # the percentile tokens_suggested is (75, or 90 for a classifier)
    rate: float | None = None           # USD per 1M tokens
    source: str | None = None           # what gave the tokens: "history n=12 (project)", "classifier v2 (pooled)", ...


class SyncResponse(BaseModel):
    accepted_sessions: int
    accepted_usage: int
    tickets: list[TicketOut]
    # Stage 5: the active admin budgets of every ticket in `projects` (the repos the request's sessions, usage and
    # budgets touched); a covered repo's ticket missing from the list has none.
    admin_budgets: list[AdminBudgetOut] = Field(default_factory=list)
    projects: list[str] = Field(default_factory=list)
    remotes: list[RemoteOut] = Field(default_factory=list)
    # Stage 4: the estimates of the open, scored issues of the GitHub projects in `projects` that have estimates
    # enabled (at most SYNC_ESTIMATES_MAX per project); null when building them failed, so the client keeps the
    # estimates it has.
    estimates: list[EstimateOut] | None = Field(default_factory=list)
