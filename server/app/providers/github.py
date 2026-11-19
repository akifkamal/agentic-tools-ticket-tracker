"""GitHub: tickets are issue (or pull request) numbers in the session's repo."""
from __future__ import annotations

import re

import httpx

from .base import Project, Provider, TicketInfo

REMOTE = re.compile(r"github\.com[:/]+([^/\s:]+)/([^/\s]+?)(?:\.git)?/*$", re.I)
ISSUE = re.compile(r"^#?(\d+)$")


class GitHub(Provider):
    name = "github"

    def __init__(self, token: str | None = None, api_url: str = "https://api.github.com"):
        self.token = token
        self.api_url = api_url.rstrip("/")

    def parse_remote(self, url: str) -> Project | None:
        m = REMOTE.search(url.strip())
        if not m:
            return None
        repo = f"{m.group(1)}/{m.group(2)}".lower()
        return Project(self.name, repo, f"https://github.com/{repo}")

    def normalize(self, ticket: str) -> str:
        m = ISSUE.match(ticket.strip())
        return f"#{m.group(1)}" if m else ticket.strip()

    async def lookup(self, repo: str, ticket: str, http: httpx.AsyncClient) -> TicketInfo:
        m = ISSUE.match(ticket.strip())
        if not m:
            return TicketInfo("unsupported", error="not a GitHub issue number")
        headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        try:
            resp = await http.get(f"{self.api_url}/repos/{repo}/issues/{m.group(1)}", headers=headers)
        except httpx.HTTPError as exc:
            return TicketInfo("unverified", error=f"GitHub request failed: {exc!r}")
        if resp.status_code == 200:
            issue = resp.json()
            return TicketInfo("valid", title=issue.get("title"), url=issue.get("html_url"), state=issue.get("state"))
        if resp.status_code in (404, 410):
            # A private repo answers 404 for every issue when the token can't read it; only call the
            # ticket invalid when the repo itself is visible.
            try:
                repo_resp = await http.get(f"{self.api_url}/repos/{repo}", headers=headers)
            except httpx.HTTPError as exc:
                return TicketInfo("unverified", error=f"GitHub request failed: {exc!r}")
            if repo_resp.status_code == 200:
                return TicketInfo("invalid", error=f"{repo} has no issue #{m.group(1)}")
            if repo_resp.status_code == 404:
                return TicketInfo("unverified", error=f"{repo} is not visible to the server; set GITHUB_TOKEN to a "
                                                      "token that can read its issues")
            resp = repo_resp
        return TicketInfo("unverified", error=f"GitHub returned {resp.status_code}",
                          rate_limited=resp.status_code in (403, 429))
