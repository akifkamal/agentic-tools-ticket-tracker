"""Provider parsing, normalisation and GitHub lookups (no network: httpx.MockTransport)."""
import asyncio
import unittest

import httpx

from app.config import Settings, parse_api_keys
from app.providers import default_registry
from app.providers.github import GitHub


def lookup(handler, ticket, token="tok"):
    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            return await GitHub(token).lookup("acme/widgets", ticket, http)
    return asyncio.run(run())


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

    def test_api_keys(self):
        self.assertEqual(parse_api_keys("alice:k1, ci:k2"), {"k1": "alice", "k2": "ci"})
        bare = parse_api_keys("k1,k2")
        self.assertEqual(set(bare), {"k1", "k2"})
        self.assertEqual(bare["k2"], parse_api_keys("k2")["k2"])  # removing k1 doesn't rename k2
        self.assertEqual(parse_api_keys(""), {})


if __name__ == "__main__":
    unittest.main()
