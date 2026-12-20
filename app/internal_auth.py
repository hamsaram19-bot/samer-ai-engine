"""Fail-closed bearer authentication for private internal API routes."""
from __future__ import annotations

import secrets


def _normalize_token(token: str | None) -> str:
    """Normalize copy/paste whitespace without weakening token comparison."""
    return token.strip() if isinstance(token, str) else ""


def internal_token_is_configured(token: str | None) -> bool:
    normalized = _normalize_token(token)
    return len(normalized) >= 32 and normalized.isascii()


def valid_internal_bearer(configured_token: str | None, authorization: str | None) -> bool:
    configured = _normalize_token(configured_token)
    if not internal_token_is_configured(configured):
        return False
    if not isinstance(authorization, str):
        return False
    scheme, separator, supplied = authorization.strip().partition(" ")
    if not separator or scheme.lower() != "bearer":
        return False
    supplied = _normalize_token(supplied)
    if not supplied or not supplied.isascii():
        return False
    return secrets.compare_digest(supplied.encode("ascii"), configured.encode("ascii"))
