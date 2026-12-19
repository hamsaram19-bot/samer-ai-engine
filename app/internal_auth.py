"""Fail-closed bearer authentication for private internal API routes."""
from __future__ import annotations

import secrets


def internal_token_is_configured(token: str | None) -> bool:
    return isinstance(token, str) and len(token) >= 32 and token.isascii()


def valid_internal_bearer(configured_token: str | None, authorization: str | None) -> bool:
    if not internal_token_is_configured(configured_token):
        return False
    if not isinstance(authorization, str) or not authorization.startswith("Bearer "):
        return False
    supplied = authorization[7:]
    if not supplied or not supplied.isascii():
        return False
    return secrets.compare_digest(supplied.encode("ascii"), configured_token.encode("ascii"))
