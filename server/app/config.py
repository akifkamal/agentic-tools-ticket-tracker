"""Server settings, read from environment variables."""
from __future__ import annotations

import hashlib
import os
import secrets
from dataclasses import dataclass, field

from dotenv import load_dotenv


def key_id(key: str) -> str:
    """Fingerprint of an API key: what a client is bound to, without storing the key itself."""
    return hashlib.sha256(key.encode()).hexdigest()[:16]


def key_hash(key: str) -> str:
    """Full SHA-256 hex of an API key: how a dashboard key is looked up (`api_keys.key_hash`), never the key."""
    return hashlib.sha256(key.encode()).hexdigest()


API_KEY_PREFIX = "tt_"


def new_api_key() -> str:
    """A fresh dashboard API key, shown once to whoever created it."""
    return API_KEY_PREFIX + secrets.token_urlsafe(32)


def dashboard_shaped(key: str) -> bool:
    """Whether `key` could be one made by `new_api_key`, so other bearer tokens never cost a database lookup."""
    return key.startswith(API_KEY_PREFIX) and len(key) <= 64


def parse_api_keys(raw: str) -> dict[str, str]:
    """API_KEYS is a comma-separated list of `name:key` pairs, or bare keys (named after their fingerprint).
       Returns {key: name}; the name is stored with each client so a leaked key can be traced and revoked."""
    keys = {}
    for item in (p.strip() for p in raw.split(",") if p.strip()):
        name, sep, key = item.partition(":")
        if sep:
            keys[key.strip()] = name.strip()
        else:
            keys[name] = f"key-{key_id(name)[:8]}"
    return keys


def parse_token_buckets(raw: str) -> list[int]:
    """AGENT_TOKEN_BUCKETS is a comma-separated, strictly increasing list of bucket boundaries in tokens, with an
       optional K or M suffix: "200K,1M,3M,10M" gives the buckets <200K, 200K-1M, 1M-3M, 3M-10M and >10M."""
    bounds = []
    for item in (p.strip().upper() for p in raw.split(",") if p.strip()):
        scale = {"K": 1_000, "M": 1_000_000}.get(item[-1], 1)
        bounds.append(int(float(item[:-1] if scale > 1 else item) * scale))
    if not bounds or any(a >= b for a, b in zip(bounds, bounds[1:])):
        raise ValueError(f"AGENT_TOKEN_BUCKETS must be increasing token counts, got {raw!r}")
    return bounds


def parse_positive(name: str, raw: str) -> float:
    """A finite number greater than zero, or ValueError naming the variable."""
    try:
        value = float(raw)
    except ValueError:
        value = 0.0
    if not 0 < value < float("inf"):
        raise ValueError(f"{name} must be a number greater than 0, got {raw!r}")
    return value


def parse_share(name: str, raw: str) -> float:
    """A share greater than 0 and at most 1, or ValueError naming the variable."""
    try:
        value = float(raw)
    except ValueError:
        value = 0.0
    if not 0 < value <= 1:
        raise ValueError(f"{name} must be a number greater than 0 and at most 1, got {raw!r}")
    return value


def parse_count(name: str, raw: str) -> int:
    """A whole number of at least 1, or ValueError naming the variable."""
    try:
        value = int(raw)
    except ValueError:
        value = 0
    if value < 1:
        raise ValueError(f"{name} must be a whole number of at least 1, got {raw!r}")
    return value


DEFAULT_TOKEN_BUCKETS = "200K,1M,3M,10M"


@dataclass
class Settings:
    database_url: str | None = None
    api_keys: dict[str, str] = field(default_factory=dict)
    github_token: str | None = None
    github_api_url: str = "https://api.github.com"
    # Seconds between ticket validation passes; 0 turns the background validator off.
    validate_interval: int = 60
    # Optional HTTP basic auth for the dashboard and the summary API.
    dashboard_user: str | None = None
    dashboard_password: str | None = None
    # Issue scoring (docs/prd/issue-estimates.md). Off without decider_url or with score_interval 0.
    decider_url: str | None = None
    decider_model: str | None = None
    score_interval: int = 86400
    score_retry: int = 300                  # seconds to the next pass when the decider isn't ready
    score_max_issues: int = 100             # issues scored per pass, across all projects
    score_max_repo_mb: int = 500            # larger clones are skipped
    score_data_dir: str = "/data/repos"     # one clone per project, under <dir>/<project_id>
    # Encrypts the per-project GitHub tokens; without it they can't be saved.
    secret_key: str | None = None
    codegraph_bin: str = "codegraph"
    agent_token_buckets: list[int] = field(default_factory=lambda: parse_token_buckets(DEFAULT_TOKEN_BUCKETS))
    log_level: str = "INFO"                 # of the app's own `ticket_tracker.*` loggers
    # Blended USD per 1M tokens, the last fallback when no rate is set or observed.
    default_usd_per_mtok: float = 3.0
    # Classifier training (stage 3): finished tickets before a first model, new ones before a retrain, and the
    # seconds between training checks (0 turns the trainer off).
    train_min_tickets: int = 50
    train_every: int = 20
    train_check_seconds: int = 3600
    # Shadow check (stage 6): a scope's classifier is shown once it beat the baseline estimate over the last
    # `shadow_window` finished tickets (lower median error, closer on at least `shadow_win_share` of them).
    shadow_window: int = 10
    shadow_win_share: float = 0.6
    # Celery broker (docs/prd/worker-jobs.md): set, the background passes run in workers instead of the API process.
    broker_url: str | None = None

    @property
    def worker_mode(self) -> bool:
        return bool(self.broker_url)

    @classmethod
    def from_env(cls) -> "Settings":
        load_dotenv()
        env = os.environ
        return cls(
            database_url=env.get("DATABASE_URL") or None,
            api_keys=parse_api_keys(env.get("API_KEYS", "")),
            github_token=env.get("GITHUB_TOKEN") or env.get("GH_TOKEN") or None,
            github_api_url=env.get("GITHUB_API_URL") or cls.github_api_url,
            validate_interval=int(env.get("VALIDATE_INTERVAL_SECONDS") or 60),
            dashboard_user=env.get("DASHBOARD_USER") or None,
            dashboard_password=env.get("DASHBOARD_PASSWORD") or None,
            decider_url=env.get("DECIDER_URL") or None,
            decider_model=env.get("DECIDER_MODEL") or None,
            score_interval=int(env.get("SCORE_INTERVAL_SECONDS") or 86400),
            score_retry=int(env.get("SCORE_RETRY_SECONDS") or 300),
            score_max_issues=int(env.get("SCORE_MAX_ISSUES") or 100),
            score_max_repo_mb=int(env.get("SCORE_MAX_REPO_MB") or 500),
            score_data_dir=env.get("SCORE_DATA_DIR") or cls.score_data_dir,
            secret_key=env.get("SECRET_KEY") or None,
            codegraph_bin=env.get("CODEGRAPH_BIN") or cls.codegraph_bin,
            agent_token_buckets=parse_token_buckets(env.get("AGENT_TOKEN_BUCKETS") or DEFAULT_TOKEN_BUCKETS),
            log_level=(env.get("LOG_LEVEL") or cls.log_level).strip().upper(),
            default_usd_per_mtok=parse_positive("DEFAULT_USD_PER_MTOK", env.get("DEFAULT_USD_PER_MTOK") or "3.0"),
            train_min_tickets=int(env.get("TRAIN_MIN_TICKETS") or 50),
            train_every=int(env.get("TRAIN_EVERY") or 20),
            train_check_seconds=int(env.get("TRAIN_CHECK_SECONDS") or 3600),
            shadow_window=parse_count("SHADOW_WINDOW", env.get("SHADOW_WINDOW") or "10"),
            shadow_win_share=parse_share("SHADOW_WIN_SHARE", env.get("SHADOW_WIN_SHARE") or "0.6"),
            broker_url=env.get("CELERY_BROKER_URL") or None,
        )
