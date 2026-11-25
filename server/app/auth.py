"""Dashboard login sessions (docs/prd/dashboard-login.md): a signed, stateless cookie, the `next` check and the
failed-login delay (R). Pure stdlib, no FastAPI."""
from __future__ import annotations

import functools
import hashlib
import hmac
import ipaddress
import json
from urllib.parse import urlsplit

from .config import Settings

SESSION_COOKIE = "tt_session"
SESSION_MAX_SECONDS = 7 * 86400     # absolute cap, even when the browser restores a "session" cookie
SESSION_SKEW_SECONDS = 60           # an issued_at this far in the future still counts (clock drift)
_KEY_LABEL = b"ticket-tracker dashboard session v1"
# scrypt, so a stolen cookie can't be used to guess the password offline at hash speed (SECRET_KEY is optional);
# derived once per app (~16 MB, tens of ms).
SCRYPT_PARAMS = {"n": 2**14, "r": 8, "p": 1, "dklen": 32}

# Failed logins per IP (R2, R4): free attempts, then a doubling delay up to the cap; forgotten after a quiet spell.
LOGIN_FREE_FAILURES = 3
LOGIN_MAX_DELAY_SECONDS = 300
LOGIN_FORGET_SECONDS = 900
# From this many failures past the free ones, 2 ** n is over the cap (queries.record_login_failure uses it too).
LOGIN_CAP_STEPS = LOGIN_MAX_DELAY_SECONDS.bit_length()


@functools.lru_cache(maxsize=8)
def _derive(material: str) -> bytes:
    return hashlib.scrypt(material.encode(), salt=_KEY_LABEL, **SCRYPT_PARAMS)


def session_key(settings: Settings) -> bytes | None:
    """The cookie signing key, derived from the account and SECRET_KEY, so changing either logs everyone out.
       None when no DASHBOARD_PASSWORD is set (no login at all)."""
    if not settings.dashboard_password:
        return None
    # JSON keeps the field boundaries unambiguous ("ab"+"c" vs "a"+"bc").
    return _derive(json.dumps([settings.dashboard_user or "", settings.dashboard_password, settings.secret_key or ""]))


def _sign(key: bytes, issued_at: str) -> str:
    return hmac.new(key, issued_at.encode(), hashlib.sha256).hexdigest()


def make_session(key: bytes, now: float) -> str:
    """A cookie value: `<issued_at>.<hex HMAC-SHA256 of issued_at>`."""
    issued_at = str(int(now))
    return f"{issued_at}.{_sign(key, issued_at)}"


def valid_session(key: bytes | None, value: str | None, now: float) -> bool:
    """True for a value signed with `key`, issued no later than now + skew and at most SESSION_MAX_SECONDS ago."""
    if not key or not value:
        return False
    issued_at, sep, sig = value.partition(".")
    if not sep or not (issued_at.isascii() and issued_at.isdigit()):
        return False
    if not hmac.compare_digest(sig.encode(), _sign(key, issued_at).encode()):
        return False
    age = now - int(issued_at)
    return -SESSION_SKEW_SECONDS <= age <= SESSION_MAX_SECONDS


def safe_next(raw: str | None) -> str:
    """`raw` when it's a local path (L4), else "/": no scheme or host, no `//` or `/\\` prefix, no backslashes or
       control characters (browsers treat `\\` as `/` and drop tabs and newlines)."""
    if not raw or not raw.startswith("/") or raw.startswith("//") or "\\" in raw:
        return "/"
    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in raw):
        return "/"
    parts = urlsplit(raw)
    return "/" if parts.scheme or parts.netloc else raw


def login_delay(failures: int) -> int:
    """Seconds an IP waits after its `failures`-th failed login (R2): 0 for the free ones, then 1, 2, 4 ... capped
       at LOGIN_MAX_DELAY_SECONDS (checked before the power, so a huge count stays cheap)."""
    steps = failures - LOGIN_FREE_FAILURES
    if steps < 0:
        return 0
    if steps >= LOGIN_CAP_STEPS:
        return LOGIN_MAX_DELAY_SECONDS
    return min(2 ** steps, LOGIN_MAX_DELAY_SECONDS)


def client_ip(client) -> str:
    """The throttling key (R6) for Starlette's `request.client` (uvicorn's proxy headers already applied): an IPv4
       address, an IPv6 /64 (one host controls all of it), the IPv4 address of an IPv4-mapped one, "invalid" for
       anything else (a spoofed X-Forwarded-For can't pick its own key), or "unknown" with no client."""
    host = getattr(client, "host", None)
    if not host:
        return "unknown"
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return "invalid"
    if addr.version == 6:
        if addr.ipv4_mapped:
            return str(addr.ipv4_mapped)
        return str(ipaddress.ip_network(f"{addr}/64", strict=False))
    return str(addr)


def wait_text(seconds: int) -> str:
    """"1 second", "N seconds", or whole minutes, rounded up, from 120 s (R3)."""
    if seconds >= 120:
        return f"{-(-seconds // 60)} minutes"
    return "1 second" if seconds == 1 else f"{seconds} seconds"
