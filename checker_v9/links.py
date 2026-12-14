"""Signed one-click review links, so a held pack can be handled straight from an email (no login)."""
from __future__ import annotations

import hashlib
import hmac
import time

from .config import settings

DAYS = 14


def _secret() -> bytes:
    base = settings.review_password or settings.webhook_secret
    return hashlib.sha256(("review-link:" + base).encode()).digest() if base else b""


def make_token(job_id: str, exp: int | None = None) -> str:
    exp = exp or int(time.time()) + DAYS * 86400
    return f"{exp}." + hmac.new(_secret(), f"{job_id}.{exp}".encode(), hashlib.sha256).hexdigest()


def valid_token(job_id: str, token: str) -> bool:
    if not _secret():
        return False
    try:
        exp, _ = token.split(".", 1)
        return int(exp) > time.time() and hmac.compare_digest(make_token(job_id, int(exp)), token)
    except Exception:
        return False


def review_url(job_id: str) -> str | None:
    if not (settings.public_url and _secret()):
        return None
    return f"{settings.public_url.rstrip('/')}/review/link/{job_id}?t={make_token(job_id)}"
