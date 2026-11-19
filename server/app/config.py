"""Server settings, read from environment variables."""
from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass, field


def key_id(key: str) -> str:
    """Fingerprint of an API key: what a client is bound to, without storing the key itself."""
    return hashlib.sha256(key.encode()).hexdigest()[:16]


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

    @classmethod
    def from_env(cls) -> "Settings":
        env = os.environ
        return cls(
            database_url=env.get("DATABASE_URL") or None,
            api_keys=parse_api_keys(env.get("API_KEYS", "")),
            github_token=env.get("GITHUB_TOKEN") or env.get("GH_TOKEN") or None,
            github_api_url=env.get("GITHUB_API_URL") or cls.github_api_url,
            validate_interval=int(env.get("VALIDATE_INTERVAL_SECONDS") or 60),
            dashboard_user=env.get("DASHBOARD_USER") or None,
            dashboard_password=env.get("DASHBOARD_PASSWORD") or None,
        )
