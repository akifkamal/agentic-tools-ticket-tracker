"""Provider parsing, normalisation and GitHub lookups (no network: httpx.MockTransport)."""
import asyncio
import unittest

import httpx

from app.config import Settings, parse_api_keys
from app.providers import default_registry
from app.providers.base import ProviderError
from app.providers.github import GitHub


def lookup(handler, ticket, token="tok", call_token=None):
    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            return await GitHub(token).lookup("acme/widgets", ticket, http, token=call_token)
    return asyncio.run(run())


def call(handler, method, *args, server_token="tok", **kwargs):
    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            return await getattr(GitHub(server_token), method)("acme/widgets", *args, http=http, **kwargs)
    return asyncio.run(run())


def issue(number, pr=False, labels=()):
    entry = {"number": number, "title": f"Issue {number}", "body": f"body {number}", "state": "open",
             "labels": [{"name": n} for n in labels], "html_url": f"https://github.com/acme/widgets/issues/{number}",
             "updated_at": "2026-11-20T10:00:00Z"}
    if pr:
        entry["pull_request"] = {"url": "..."}
    return entry


class ProviderTest(unittest.TestCase):
    def test_github_remotes(self):
        registry = default_registry(Settings())
        for remote in ("https://github.com/acme/widgets.git", "https://github.com/acme/widgets",
                       "git@github.com:acme/widgets.git", "ssh://github.com/acme/widgets.git",
                       "https://github.com/acme/widgets/", "https://github.com/Acme/Widgets.git"):
            project = registry.resolve(remote, None)
            self.assertEqual((project.provider, project.repo), ("github", "acme/widgets"), remote)
            self.assertEqual(project.web_url, "https://github.com/acme/widgets")

    def test_unknown_remotes_and_folders(self):
        registry = default_registry(Settings())
        self.assertEqual(registry.resolve("git@gitlab.com:team/app.git", None).repo, "gitlab.com/team/app")
        self.assertEqual(registry.resolve("https://dev.azure.com/org/proj/_git/app", None).repo,
                         "dev.azure.com/org/proj/_git/app")
        self.assertEqual(registry.resolve(None, "C:\\work\\scratch\\").repo, "local/scratch")
        self.assertEqual(registry.resolve(None, "/home/me/tool").repo, "local/tool")
        self.assertEqual(registry.resolve(None, "/home/me/tool", "pc1").repo, "local/pc1/tool")
        self.assertEqual(registry.resolve(None, None).repo, "unknown")
        self.assertEqual(registry.resolve(None, None).provider, "unknown")

    def test_github_normalize(self):
        gh = GitHub()
        self.assertEqual(gh.normalize("12"), "#12")
        self.assertEqual(gh.normalize(" #12 "), "#12")
        self.assertEqual(gh.normalize("PROJ-1"), "PROJ-1")

    def test_github_lookup(self):
        seen = []

        def ok(request):
            seen.append(request)
            return httpx.Response(200, json={"title": "Fix login", "html_url": "https://github.com/acme/widgets/issues/12",
                                             "state": "open"})

        info = lookup(ok, "#12")
        self.assertEqual((info.status, info.title, info.state), ("valid", "Fix login", "open"))
        self.assertEqual(seen[0].url.path, "/repos/acme/widgets/issues/12")
        self.assertEqual(seen[0].headers["Authorization"], "Bearer tok")

        # A missing issue in a repo the token can see is invalid ...
        repo_visible = lambda r: httpx.Response(200 if r.url.path == "/repos/acme/widgets" else 404, json={})
        self.assertEqual(lookup(repo_visible, "99").status, "invalid")
        # ... but a private repo the token can't read 404s on everything: that can't be judged.
        hidden = lookup(lambda r: httpx.Response(404), "99", token=None)
        self.assertEqual(hidden.status, "unverified")
        self.assertIn("GITHUB_TOKEN", hidden.error)
        limited = lookup(lambda r: httpx.Response(403), "12")
        self.assertEqual(limited.status, "unverified")
        self.assertTrue(limited.rate_limited)
        self.assertEqual(lookup(ok, "PROJ-1").status, "unsupported")

        def down(request):
            raise httpx.ConnectError("offline")
        self.assertEqual(lookup(down, "12").status, "unverified")

    def test_lookup_token_override(self):
        seen = []

        def ok(request):
            seen.append(request.headers.get("Authorization"))
            return httpx.Response(200, json={"title": "t", "state": "open"})

        lookup(ok, "12", token="global", call_token="project")
        lookup(ok, "12", token="global")
        lookup(ok, "12", token=None)
        self.assertEqual(seen, ["Bearer project", "Bearer global", None])

    def test_list_open_issues_pages_and_skips_prs(self):
        seen = []

        def pages(request):
            seen.append(request)
            if request.url.params.get("page") == "2":
                return httpx.Response(200, json=[issue(3, labels=("bug", "ui"))])
            nxt = "https://api.github.com/repos/acme/widgets/issues?state=open&per_page=100&page=2"
            return httpx.Response(200, json=[issue(1), issue(2, pr=True)],
                                  headers={"Link": f'<{nxt}>; rel="next", <{nxt}>; rel="last"'})

        issues = call(pages, "list_open_issues")
        self.assertEqual([i.number for i in issues], [1, 3])
        self.assertEqual(issues[1].labels, ["bug", "ui"])
        self.assertEqual((issues[0].title, issues[0].body, issues[0].state), ("Issue 1", "body 1", "open"))
        self.assertEqual(issues[0].html_url, "https://github.com/acme/widgets/issues/1")
        self.assertEqual(len(seen), 2)
        self.assertEqual(seen[0].url.path, "/repos/acme/widgets/issues")
        self.assertEqual((seen[0].url.params["state"], seen[0].url.params["per_page"]), ("open", "100"))
        self.assertEqual(seen[1].headers["Authorization"], "Bearer tok")

    def test_list_open_issues_errors(self):
        for status in (403, 429):
            with self.assertRaises(ProviderError) as ctx:
                call(lambda r, s=status: httpx.Response(s), "list_open_issues", server_token="secret-tok")
            self.assertTrue(ctx.exception.rate_limited)
            self.assertNotIn("secret-tok", str(ctx.exception))
        with self.assertRaises(ProviderError) as ctx:
            call(lambda r: httpx.Response(500), "list_open_issues")
        self.assertFalse(ctx.exception.rate_limited)
        self.assertIn("500", str(ctx.exception))

        def down(request):
            raise httpx.ConnectError("offline")
        with self.assertRaises(ProviderError):
            call(down, "list_open_issues")

        # A rate limit on page 2 still fails the listing, so a partial list is never taken for all open issues.
        def second_page_limited(request):
            if request.url.params.get("page") == "2":
                return httpx.Response(403)
            return httpx.Response(200, json=[issue(1)], headers={
                "Link": '<https://api.github.com/repos/acme/widgets/issues?page=2>; rel="next"'})
        with self.assertRaises(ProviderError):
            call(second_page_limited, "list_open_issues")

    def test_list_open_issues_token_override(self):
        seen = []

        def ok(request):
            seen.append(request.headers.get("Authorization"))
            return httpx.Response(200, json=[])
        self.assertEqual(call(ok, "list_open_issues", server_token="global", token="project"), [])
        self.assertEqual(seen, ["Bearer project"])

    def test_check_token(self):
        seen = []

        def partial(request):
            seen.append(request)
            if request.url.path in ("/repos/acme/widgets", "/repos/acme/widgets/issues",
                                    "/repos/acme/widgets/commits"):
                return httpx.Response(200, json=[])
            return httpx.Response(403)

        access = call(partial, "check_token", "project-tok", server_token="global")
        self.assertTrue(access.readable)
        self.assertEqual((access.contents, access.issues, access.pulls), (True, True, False))
        self.assertIsNone(access.error)
        self.assertTrue(all(r.headers["Authorization"] == "Bearer project-tok" for r in seen))

        hidden = call(lambda r: httpx.Response(404), "check_token", "project-tok")
        self.assertFalse(hidden.readable)
        self.assertEqual((hidden.contents, hidden.issues, hidden.pulls), (False, False, False))
        self.assertNotIn("project-tok", hidden.error)

        everything = call(lambda r: httpx.Response(200, json=[]), "check_token", "project-tok")
        self.assertEqual((everything.contents, everything.issues, everything.pulls), (True, True, True))

        def down(request):
            raise httpx.ConnectError("offline")
        failed = call(down, "check_token", "project-tok")
        self.assertFalse(failed.readable)
        self.assertIsNotNone(failed.error)

    def test_repo_size_mb(self):
        seen = []

        def sized(request):
            seen.append((request.url.path, request.headers.get("Authorization")))
            return httpx.Response(200, json={"full_name": "acme/widgets", "size": 2048})  # KB
        self.assertEqual(call(sized, "repo_size_mb", server_token="global", token="project"), 2.0)
        self.assertEqual(seen, [("/repos/acme/widgets", "Bearer project")])
        self.assertEqual(call(sized, "repo_size_mb", server_token="global"), 2.0)
        self.assertEqual(seen[-1][1], "Bearer global")

        def down(request):
            raise httpx.ConnectError("offline")
        # Unknown (the clone is measured instead): errors, hidden repos, odd bodies.
        for handler in (down, lambda r: httpx.Response(404), lambda r: httpx.Response(200, json=[]),
                        lambda r: httpx.Response(200, json={"size": "big"})):
            self.assertIsNone(call(handler, "repo_size_mb"))

    def test_api_keys(self):
        self.assertEqual(parse_api_keys("alice:k1, ci:k2"), {"k1": "alice", "k2": "ci"})
        bare = parse_api_keys("k1,k2")
        self.assertEqual(set(bare), {"k1", "k2"})
        self.assertEqual(bare["k2"], parse_api_keys("k2")["k2"])  # removing k1 doesn't rename k2
        self.assertEqual(parse_api_keys(""), {})


if __name__ == "__main__":
    unittest.main()
