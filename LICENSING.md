# Licensing

> **Status: proposed.** These licenses are a proposal for an open-source release and have not been published yet.

Ticket Tracker uses two licenses, one for each half of the repository.

| Part | Paths | License | File |
|---|---|---|---|
| Client: the agent plugins and the local tracker | everything outside `server/`: `scripts/`, `hooks/`, `commands/`, `opencode/`, `.claude-plugin/`, `.codex-plugin/`, `tests/`, docs | MIT | [`LICENSE`](LICENSE) |
| Server: the central sync API, dashboard, validator, scorer, trainer and worker | `server/` | GNU AGPL v3.0 only | [`server/LICENSE`](server/LICENSE) |

## Why the split

- **Client: MIT.** It runs inside developers' agents and reads their session transcripts, so anyone should be able to
  read it, change it and ship it, including inside closed tools. The plugin manifests (`.claude-plugin/plugin.json`,
  `.codex-plugin/plugin.json`, `opencode/package.json`) already declare MIT.
- **Server: AGPL-3.0.** Anyone can self-host it, change it and run it for their own team. If they offer a modified
  server to others over a network, they have to publish their changes under the same license. Nobody can turn it
  into a closed hosted product. The author owns the copyright, so the server can still be offered under a separate
  commercial license to organisations that can't accept the AGPL.

The client and server talk only through the HTTP sync API (`POST /api/v1/sync`). Running the MIT client against an
AGPL server doesn't put the client under the AGPL.

## Third-party dependencies

The client uses only the Python standard library and plain JavaScript. The server's dependencies in
`server/requirements.txt` all have licenses that are compatible with the AGPL-3.0:

| Dependency | License |
|---|---|
| FastAPI, uvicorn, httpx | BSD-3-Clause or MIT |
| psycopg | LGPL-3.0 |
| Jinja2 | BSD-3-Clause |
| cryptography | Apache-2.0 or BSD-3-Clause |
| scikit-learn | BSD-3-Clause |
| Celery, redis-py | BSD-3-Clause or MIT |

The `decider` service in `docker-compose.yml` downloads model weights at runtime. Their license is set by the model
publisher, not by this repository, so check it before you deploy.

## To do before the public release

1. **Source link on the dashboard.** AGPL section 13 requires a server that users reach over a network to offer
   them its source. Add a "source" link to the dashboard's top bar that points at the public repository.
2. **Contributor terms.** Outside contributions are covered by the [Contributor License Agreement](CLA.md)
   (proposed; see [CONTRIBUTING.md](CONTRIBUTING.md)). It grants the owner a license to distribute every
   contribution under any license, commercial ones included, so the server can still be sold. Have a lawyer
   review it, and set up automatic signature checks on pull requests (for example the
   `contributor-assistant/github-action` workflow or the CLA Assistant app) before the first outside pull request
   is merged. A Corporate CLA for company contributors is still to be written.
3. **Secrets in git history.** Before the repository is made public, scan its full history with a tool such as
   `gitleaks` or `trufflehog`.
4. **Name.** Choose and check the project name before publishing. Trademark covers the name; the code licenses
   don't.
