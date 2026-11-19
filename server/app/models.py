"""Request and response bodies of the sync API. Field names match the client's SQLite columns."""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated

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


class SyncRequest(BaseModel):
    client: ClientIn
    sessions: list[SessionIn] = Field(default_factory=list, max_length=5000)
    usage: list[UsageIn] = Field(default_factory=list, max_length=5000)


class TicketOut(BaseModel):
    ticket: str               # as the client sent it, so it can match its own row
    provider: str
    repo: str
    validation_status: str
    title: str | None = None


class SyncResponse(BaseModel):
    accepted_sessions: int
    accepted_usage: int
    tickets: list[TicketOut]
