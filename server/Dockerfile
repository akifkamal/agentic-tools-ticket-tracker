# CodeGraph (issue estimates: impact numbers) is an npm package whose real payload is a per-platform bundle with
# its own Node 24 runtime. npm installs it in a pinned Node image; only that bundle is copied across, so neither
# npm nor a second Node ends up in the API image.
FROM node:24.11.1-slim AS codegraph
ENV CODEGRAPH_TELEMETRY=0
RUN npm i -g @colbymchenry/codegraph@1.6.2 \
    && mv /usr/local/lib/node_modules/@colbymchenry/codegraph/node_modules/@colbymchenry/codegraph-linux-* /opt/codegraph \
    && /opt/codegraph/bin/codegraph --version

FROM python:3.12-slim
# git: shallow clones of opted-in repos (app/repos.py).
RUN apt-get update \
    && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*
COPY --from=codegraph /opt/codegraph /opt/codegraph
# The API runs as `app`, not root. /data/repos is created owned by it, so a fresh `repos` volume mounted there
# inherits that ownership; CodeGraph keeps its own state in ~/.codegraph, inside app's home.
RUN ln -s /opt/codegraph/bin/codegraph /usr/local/bin/codegraph \
    && useradd --system --uid 10001 --user-group --create-home --home-dir /home/app --shell /usr/sbin/nologin app \
    && mkdir -p /data/repos /home/app/.codegraph \
    && chown -R app:app /data/repos /home/app
WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app app
# CodeGraph telemetry is on by default and the container has network access (for GitHub): keep it off.
# The CLI starts no daemon, but NO_DAEMON makes sure of it.
ENV PYTHONUNBUFFERED=1 \
    HOME=/home/app \
    CODEGRAPH_TELEMETRY=0 \
    CODEGRAPH_NO_DAEMON=1
USER app
EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers"]
