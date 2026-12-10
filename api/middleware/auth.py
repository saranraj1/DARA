"""
DARA — API Auth Middleware
===========================
Validates Bearer JWT tokens issued by /api/v1/auth/login.
Supports X-Admin-Token / api_secret_key for programmatic admin/service calls.

Bypass paths (always public):
  /health, /health/ready, /metrics, /api/v1/metrics, /docs, /redoc, /openapi.json
  /api/v1/auth/*  (login, refresh, logout)
  /api/v1/webhooks/*, /api/v1/slack/*, /webhooks/github/pr-feedback (HMAC-signed)
"""

from __future__ import annotations

import hmac
import logging

import jwt
from fastapi import HTTPException, Request, status
from fastapi.security import HTTPBearer

from config.settings import get_settings

logger = logging.getLogger(__name__)
_bearer = HTTPBearer(auto_error=False)

BYPASS_PATHS = {
    "/health",
    "/health/ready",
    "/metrics",
    "/api/v1/metrics",
    "/docs",
    "/redoc",
    "/openapi.json",
    "/webhooks/github/pr-feedback",
}
BYPASS_PREFIXES = (
    "/api/v1/auth/",
    "/api/v1/webhooks/",
    "/api/v1/slack/",
)

ALGORITHM = "HS256"


def _validate_jwt(token: str) -> dict:
    """Decode and validate an access JWT payload, raising 401 on failure."""
    settings = get_settings()
    try:
        payload = jwt.decode(token, settings.jwt_secret, algorithms=[ALGORITHM])
    except jwt.ExpiredSignatureError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token expired — please log in again",
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc
    except jwt.InvalidTokenError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"Invalid token: {exc}",
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc

    if payload.get("typ") == "refresh":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Refresh token cannot be used for API access",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return payload


async def _is_revoked(jti: str | None) -> bool:
    """Check Redis revocation list for logged-out JWT IDs."""
    if not jti:
        return False
    try:
        from storage.redis_client import get_redis

        redis = get_redis()
        val = await redis.client.get(f"jwt:revoked:{jti}")
        return bool(val)
    except Exception:
        return False


async def verify_token(request: Request) -> None:
    """
    FastAPI dependency injected on all protected routes.

    Auth flow:
      1. Skip public / HMAC-signed webhook paths.
      2. If explicit opt-in (`environment == "development"` and `allow_unauth_dev`), allow.
      3. Validate Bearer JWT (`_validate_jwt` + revocation check) and set request.state.
      4. Validate constant-time `api_secret_key` Bearer or `X-Admin-Token` against configured secret.
      5. Reject with 401 if none match.
    """
    path = request.url.path
    if path in BYPASS_PATHS or any(path.startswith(p) for p in BYPASS_PREFIXES):
        return

    settings = get_settings()
    if settings.environment == "development" and settings.allow_unauth_dev:
        return

    creds = await _bearer(request)
    if creds:
        bearer_token = creds.credentials
        try:
            payload = _validate_jwt(bearer_token)
            if await _is_revoked(payload.get("jti")):
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Token has been revoked — please log in again",
                    headers={"WWW-Authenticate": "Bearer"},
                )
            request.state.jwt_user = payload.get("sub", "unknown")
            request.state.jwt_org = payload.get("org", settings.default_org_id)
            request.state.jwt_role = payload.get("role", "admin")
            return
        except HTTPException as exc:
            if "revoked" in str(exc.detail).lower():
                raise

        expected_api = getattr(settings, "api_secret_key", "") or ""
        if expected_api and hmac.compare_digest(bearer_token, expected_api):
            request.state.jwt_user = "service-api-key"
            request.state.jwt_org = settings.default_org_id
            request.state.jwt_role = "admin"
            return

    x_admin = request.headers.get("X-Admin-Token")
    expected_admin = getattr(settings, "admin_api_key", "") or ""
    if x_admin and expected_admin and hmac.compare_digest(x_admin, expected_admin):
        request.state.jwt_user = "admin-token"
        request.state.jwt_org = settings.default_org_id
        request.state.jwt_role = "admin"
        return

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Missing or invalid Authorization header — please log in",
        headers={"WWW-Authenticate": "Bearer"},
    )
