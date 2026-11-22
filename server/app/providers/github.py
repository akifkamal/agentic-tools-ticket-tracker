"""GitHub: tickets are issue (or pull request) numbers in the session's repo."""
from __future__ import annotations

import re

import httpx

from .base import Issue, Project, Provider, ProviderError, PullSignals, PullsUnreadable, TicketInfo, TokenAccess

REMOTE = re.compile(r"github\.com[:/]+([^/\s:]+)/([^/\s]+?)(?:\.git)?/*$", re.I)
ISSUE = re.compile(r"^#?(\d+)$")


def rate_limited(resp: httpx.Response) -> bool:
    """A primary or secondary rate limit: 429, a Retry-After header, or no requests left in the window. A 403
       without these is a permission problem."""
    return (resp.status_code == 429 or "retry-after" in resp.headers
            or resp.headers.get("x-ratelimit-remaining") == "0")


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

    def _headers(self, token: str | None = None) -> dict[str, str]:
        """Request headers; `token` (a project's) wins over the server-wide one."""
        headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
        token = token or self.token
        if token:
            headers["Authorization"] = f"Bearer {token}"
        return headers

    async def lookup(self, repo: str, ticket: str, http: httpx.AsyncClient, token: str | None = None) -> TicketInfo:
        m = ISSUE.match(ticket.strip())
        if not m:
            return TicketInfo("unsupported", error="not a GitHub issue number")
        headers = self._headers(token)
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
                repo_resp = await self._get_repo(repo, http, headers)
            except httpx.HTTPError as exc:
                return TicketInfo("unverified", error=f"GitHub request failed: {exc!r}")
            if repo_resp.status_code == 200:
                return TicketInfo("invalid", error=f"{repo} has no issue #{m.group(1)}")
            if repo_resp.status_code == 404:
                return TicketInfo("unverified", error=f"{repo} is not visible to the server; set GITHUB_TOKEN or the "
                                                      "project's token to one that can read its issues")
            resp = repo_resp
        return TicketInfo("unverified", error=f"GitHub returned {resp.status_code}",
                          rate_limited=resp.status_code in (403, 429))

    async def list_open_issues(self, repo: str, http: httpx.AsyncClient, token: str | None = None) -> list[Issue]:
        headers = self._headers(token)
        url: str | None = f"{self.api_url}/repos/{repo}/issues"
        params: dict[str, str] | None = {"state": "open", "per_page": "100"}
        issues: list[Issue] = []
        while url:
            try:
                resp = await http.get(url, headers=headers, params=params)
            except httpx.HTTPError as exc:
                raise ProviderError(f"GitHub request failed: {exc!r}") from None
            if resp.status_code != 200:
                raise ProviderError(f"GitHub returned {resp.status_code} listing {repo} issues",
                                    rate_limited=resp.status_code in (403, 429))
            for entry in resp.json():
                if "pull_request" in entry:  # the issues API lists pull requests too
                    continue
                issues.append(Issue(number=entry["number"], title=entry.get("title") or "",
                                    body=entry.get("body") or "",
                                    labels=[label["name"] for label in entry.get("labels") or []
                                            if isinstance(label, dict) and label.get("name")],
                                    state=entry.get("state") or "open", html_url=entry.get("html_url")))
            url = resp.links.get("next", {}).get("url")  # already carries the query string
            params = None
        return issues

    async def _get_pages(self, url: str, http: httpx.AsyncClient, headers: dict[str, str], what: str,
                         pulls: bool = False) -> list:
        """Every page of a list endpoint (100 per page, following Link rel="next"). A non-200 raises ProviderError,
           rate limited per `rate_limited`; with `pulls`, a 403/404 that isn't a rate limit raises PullsUnreadable,
           since it means the token lacks Pull requests read."""
        entries: list = []
        params: dict[str, str] | None = {"per_page": "100"}
        next_url: str | None = url
        while next_url:
            resp = await self._get_json(next_url, http, headers, what, pulls, params)
            entries.extend(resp.json())
            next_url = resp.links.get("next", {}).get("url")  # already carries the query string
            params = None
        return entries

    async def _get_json(self, url: str, http: httpx.AsyncClient, headers: dict[str, str], what: str,
                        pulls: bool = False, params: dict[str, str] | None = None) -> httpx.Response:
        try:
            resp = await http.get(url, headers=headers, params=params)
        except httpx.HTTPError as exc:
            raise ProviderError(f"GitHub request failed: {exc!r}") from None
        if resp.status_code == 200:
            return resp
        message = f"GitHub returned {resp.status_code} reading {what}"
        limited = rate_limited(resp)
        if pulls and not limited and resp.status_code in (403, 404):
            raise PullsUnreadable(message + "; the token can't read pull requests")
        raise ProviderError(message, rate_limited=limited)

    async def linked_prs(self, repo: str, number: int, http: httpx.AsyncClient,
                         token: str | None = None) -> list[PullSignals]:
        """Merged pull requests in `repo` that reference issue `number`, from the issue's timeline
           (`cross-referenced` events; PRs in other repos are ignored).

           Per PR, review_rounds counts the submitted reviews that APPROVED or requested CHANGES; a PR that only got
           COMMENTED reviews counts as one round, and one with no reviews as zero. Pending and dismissed reviews
           don't count. review_comments is the PR's `review_comments` (inline comments), first_approved_at the
           earliest APPROVED review."""
        headers = self._headers(token)
        events = await self._get_pages(f"{self.api_url}/repos/{repo}/issues/{number}/timeline", http, headers,
                                       f"{repo}#{number} timeline")
        numbers: list[int] = []
        for event in events:
            if not isinstance(event, dict) or event.get("event") != "cross-referenced":
                continue
            source = (event.get("source") or {}).get("issue") or {}
            merged = (source.get("pull_request") or {}).get("merged_at")
            source_repo = (source.get("repository") or {}).get("full_name") or ""
            if merged and source_repo.lower() == repo.lower() and source.get("number") not in numbers:
                numbers.append(source["number"])
        return [await self._pull_signals(repo, n, http, headers) for n in numbers]

    async def _pull_signals(self, repo: str, number: int, http: httpx.AsyncClient,
                            headers: dict[str, str]) -> PullSignals:
        base = f"{self.api_url}/repos/{repo}/pulls/{number}"
        pr = (await self._get_json(base, http, headers, f"{repo} pull #{number}", pulls=True)).json()
        reviews = [r for r in await self._get_pages(f"{base}/reviews", http, headers,
                                                    f"{repo} pull #{number} reviews", pulls=True)
                   if isinstance(r, dict) and r.get("submitted_at")]
        rounds = sum(1 for r in reviews if r.get("state") in ("APPROVED", "CHANGES_REQUESTED"))
        if not rounds and any(r.get("state") == "COMMENTED" for r in reviews):
            rounds = 1
        approvals = sorted(r["submitted_at"] for r in reviews if r.get("state") == "APPROVED")
        return PullSignals(number=number, opened_at=pr.get("created_at"), merged_at=pr.get("merged_at"),
                           first_approved_at=approvals[0] if approvals else None, review_rounds=rounds,
                           review_comments=int(pr.get("review_comments") or 0),
                           additions=int(pr.get("additions") or 0), deletions=int(pr.get("deletions") or 0))

    async def _get_repo(self, repo: str, http: httpx.AsyncClient, headers: dict[str, str]) -> httpx.Response:
        return await http.get(f"{self.api_url}/repos/{repo}", headers=headers)

    async def repo_size_mb(self, repo: str, http: httpx.AsyncClient, token: str | None = None) -> float | None:
        """The repo's size from `GET /repos/{repo}` (GitHub reports KB), so an oversized repo is skipped before it
           is cloned. None when it can't be read; the clone is measured then."""
        try:
            resp = await self._get_repo(repo, http, self._headers(token))
            data = resp.json() if resp.status_code == 200 else None
        except (httpx.HTTPError, ValueError):
            return None
        size = data.get("size") if isinstance(data, dict) else None
        if isinstance(size, bool) or not isinstance(size, (int, float)):
            return None
        return size / 1024

    async def check_token(self, repo: str, token: str, http: httpx.AsyncClient) -> TokenAccess:
        """What `token` can read in `repo`. The repo's `permissions` field only says pull/push/admin, which
           doesn't show a fine-grained token's scopes, so each part is probed with a one-item request."""
        headers = self._headers(token)

        async def readable(path: str) -> bool:
            resp = await http.get(f"{self.api_url}/repos/{repo}{path}", headers=headers,
                                  params={"per_page": "1"} if path else None)
            return resp.status_code == 200

        try:
            resp = await self._get_repo(repo, http, headers)
            if resp.status_code != 200:
                return TokenAccess(False, error=f"GitHub returned {resp.status_code} for {repo}; the token "
                                                "can't read the repo")
            return TokenAccess(True, contents=await readable("/commits"), issues=await readable("/issues"),
                               pulls=await readable("/pulls"))
        except httpx.HTTPError as exc:
            return TokenAccess(False, error=f"GitHub request failed: {exc!r}")
