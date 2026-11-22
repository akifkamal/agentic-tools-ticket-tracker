"""What every issue-tracker provider implements."""
from __future__ import annotations

import re
from dataclasses import dataclass

import httpx


@dataclass
class Project:
    provider: str
    repo: str                 # e.g. "owner/name"; the dashboard's project name
    web_url: str | None = None


@dataclass
class TicketInfo:
    status: str               # valid | invalid | unverified | unsupported
    title: str | None = None
    url: str | None = None
    state: str | None = None
    error: str | None = None
    rate_limited: bool = False  # stop the current validation pass and retry later


@dataclass
class Issue:
    number: int
    title: str
    body: str
    labels: list[str]
    state: str
    html_url: str | None = None


@dataclass
class TokenAccess:
    """What a token can read in one repo. Messages never include the token."""
    readable: bool
    contents: bool = False
    issues: bool = False
    pulls: bool = False
    error: str | None = None


@dataclass
class PullSignals:
    """One merged pull request linked to an issue. Times are the provider's ISO 8601 strings."""
    number: int
    opened_at: str | None
    merged_at: str | None
    first_approved_at: str | None
    review_rounds: int
    review_comments: int
    additions: int
    deletions: int


class ProviderError(Exception):
    """A provider call that couldn't complete. The message never includes a token."""

    def __init__(self, message: str, rate_limited: bool = False):
        super().__init__(message)
        self.rate_limited = rate_limited


class PullsUnreadable(ProviderError):
    """The token can't read the repo's pull requests (403/404 that isn't a rate limit)."""


class Provider:
    """One issue tracker. Adding Azure DevOps, Jira, ... means subclassing this and registering it."""
    name = "unknown"

    def parse_remote(self, url: str) -> Project | None:
        """The project for a git remote URL, or None if the remote isn't hosted by this provider."""
        return None

    def normalize(self, ticket: str) -> str:
        """Canonical key, so the same ticket typed two ways ('12', '#12') is stored once."""
        return ticket.strip()

    async def lookup(self, repo: str, ticket: str, http: httpx.AsyncClient, token: str | None = None) -> TicketInfo:
        """`token` overrides the provider's own token for this call (a project's token)."""
        return TicketInfo("unsupported", error=f"no issue tracker is configured for {self.name} projects")

    async def list_open_issues(self, repo: str, http: httpx.AsyncClient, token: str | None = None) -> list[Issue]:
        """Every open issue (not pull request) in the repo. Raises ProviderError when the list can't be read
           completely."""
        raise ProviderError(f"listing issues is not supported for {self.name} projects")

    async def linked_prs(self, repo: str, number: int, http: httpx.AsyncClient,
                         token: str | None = None) -> list[PullSignals]:
        """The merged pull requests linked to issue `number`. Unsupported providers have none."""
        return []


class Unknown(Provider):
    """Fallback for remotes no provider recognises, and for sessions outside a git repo."""

    @staticmethod
    def project(remote: str | None, cwd: str | None, owner: str | None = None) -> Project:
        """`owner` (the client's host) keeps folders with the same name on different machines apart."""
        if remote:
            repo = re.sub(r"^[a-z][a-z0-9+.-]*://", "", remote.strip(), flags=re.I)  # scheme
            repo = re.sub(r"^[^@/]+@", "", repo)                                    # user (git@)
            repo = re.sub(r"(?:\.git)?/*$", "", repo)
            if "://" not in remote:  # scp-like "host:owner/repo"
                repo = repo.replace(":", "/", 1)
            return Project("unknown", repo or "unknown")
        prefix = f"local/{owner}" if owner else "local"
        if cwd:
            name = re.split(r"[\\/]", cwd.rstrip("\\/"))[-1]
            return Project("unknown", f"{prefix}/{name}" if name else prefix)
        return Project("unknown", prefix if owner else "unknown")
