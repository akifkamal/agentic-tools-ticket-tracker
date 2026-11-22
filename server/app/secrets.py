"""Encryption of stored secrets (per-project GitHub tokens).

SECRET_KEY may be any non-empty string. The Fernet key is derived from it as
urlsafe_b64encode(sha256(SECRET_KEY)): a plain hash, not a slow password KDF, so SECRET_KEY should be a long
random value (e.g. `python -c "import secrets; print(secrets.token_urlsafe(32))"`), not a memorable passphrase.
Changing SECRET_KEY makes existing blobs undecryptable; the tokens then have to be set again.
"""
from __future__ import annotations

import base64
import hashlib

from cryptography.fernet import Fernet

# Recognizable GitHub token prefixes, longest first; a hint may show one of these.
TOKEN_PREFIXES = ("github_pat_", "ghp_", "gho_", "ghu_", "ghs_", "ghr_")
# A hint is only given when at least this many characters stay hidden.
MIN_HIDDEN = 12


def _fernet(key: str) -> Fernet:
    if not key:
        raise ValueError("SECRET_KEY is not set")
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(key.encode()).digest()))


def encrypt(key: str, token: str) -> bytes:
    return _fernet(key).encrypt(token.encode())


def decrypt(key: str, blob: bytes) -> str:
    """Raises cryptography.fernet.InvalidToken for a wrong key or a tampered blob."""
    return _fernet(key).decrypt(bytes(blob)).decode()


def hint(token: str) -> str:
    """`ghp_...a1b2`: a known prefix and the last 4 characters, or just `...` when the token is too short to
       reveal anything."""
    prefix = next((p for p in TOKEN_PREFIXES if token.startswith(p)), "")
    if len(token) - len(prefix) - 4 < MIN_HIDDEN:
        return "..."
    return f"{prefix}...{token[-4:]}"
