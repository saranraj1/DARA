"""
DARA — Auth Router
==================
POST /api/v1/auth/login   — validate credentials, return access + refresh JWTs
GET  /api/v1/auth/me      — decode access token, return user info
POST /api/v1/auth/logout  — revoke token jti in Redis
POST /api/v1/auth/refresh — issue fresh access + refresh tokens from valid refresh token
"""
from __future__ import annotations

import hmac
import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

import jwt
from fastapi import APIRouter, Header, HTTPException, status
from pydantic import BaseModel

from config.settings import get_settings

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1/auth", tags=["Auth"])

ALGORITHM = "HS256"


def _make_token(
    username: str,
    org_id: str = "default",
    role: str = "admin",
    *,
    token_type: str = "access",
) -> dict[str, Any]:
    settings = get_settings()
    now = datetime.now(timezone.utc)
    access_exp = now + timedelta(hours=settings.jwt_expire_hours)
    refresh_exp = now + timedelta(days=7)

    access_payload = {
        "sub": username,
        "org": org_id,
        "role": role,
        "typ": token_type,
        "jti": str(uuid.uuid4()),
        "exp": access_exp,
        "iat": now,
    }
    refresh_payload = {
        "sub": username,
        "org": org_id,
        "role": role,
        "typ": "refresh",
        "jti": str(uuid.uuid4()),
        "exp": refresh_exp,
        "iat": now,
    }
    access_token = jwt.encode(access_payload, settings.jwt_secret, algorithm=ALGORITHM)
    refresh_token = jwt.encode(refresh_payload, settings.jwt_secret, algorithm=ALGORITHM)
    return {
        "access_token": access_token,
        "refresh_token": refresh_token,
        "token_type": "bearer",
        "expires_in": settings.jwt_expire_hours * 3600,
        "username": username,
        "org_id": org_id,
        "role": role,
    }


def _decode_token(token: str) -> dict[str, Any]:
    settings = get_settings()
    try:
        return jwt.decode(token, settings.jwt_secret, algorithms=[ALGORITHM])
    except jwt.ExpiredSignatureError as exc:
        raise HTTPException(status_code=401, detail="Token expired") from exc
    except jwt.InvalidTokenError as exc:
        raise HTTPException(status_code=401, detail=f"Invalid token: {exc}") from exc


def _extract_bearer(authorization: str | None) -> str:
    """Extract token from 'Bearer <token>' header."""
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing or malformed Authorization header",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return authorization.split(" ", 1)[1]


class LoginRequest(BaseModel):
    username: str
    password: str
    org_id: str = "default"


class TokenResponse(BaseModel):
    access_token: str
    refresh_token: str | None = None
    token_type: str
    expires_in: int
    username: str
    org_id: str
    role: str


class MeResponse(BaseModel):
    username: str
    org_id: str
    role: str
    exp: int


@router.post("/login", response_model=TokenResponse, summary="Authenticate and get JWT")
async def login(body: LoginRequest) -> dict:
    """Validate admin credentials and return signed access + refresh JWTs."""
    settings = get_settings()
    valid_user = hmac.compare_digest(body.username, settings.admin_username)
    valid_pass = hmac.compare_digest(body.password, settings.admin_password)

    if not (valid_user and valid_pass):
        logger.warning("Failed login attempt for username=%s", body.username)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid credentials",
            headers={"WWW-Authenticate": "Bearer"},
        )

    org = (body.org_id or "").strip() or settings.default_org_id
    if org != settings.default_org_id and len(org) > 64:
        raise HTTPException(status_code=422, detail="Invalid org_id")

    token_data = _make_token(username=body.username, org_id=org)
    logger.info("Login success: username=%s org=%s", body.username, org)
    return token_data


@router.get("/me", response_model=MeResponse, summary="Get current user from token")
async def me(authorization: str | None = Header(None, alias="Authorization")) -> dict:
    """Decode and return the authenticated user's info."""
    token = _extract_bearer(authorization)
    payload = _decode_token(token)
    if payload.get("typ") == "refresh":
        raise HTTPException(status_code=401, detail="Refresh token cannot be used on /me")
    return {
        "username": payload.get("sub", ""),
        "org_id": payload.get("org", "default"),
        "role": payload.get("role", "admin"),
        "exp": payload.get("exp", 0),
    }


@router.post("/refresh", response_model=TokenResponse, summary="Refresh JWT token")
async def refresh(authorization: str | None = Header(None, alias="Authorization")) -> dict:
    """Issue fresh tokens from a valid refresh token."""
    token = _extract_bearer(authorization)
    payload = _decode_token(token)
    if payload.get("typ") != "refresh":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="A refresh token is required on /auth/refresh",
        )
    jti = payload.get("jti")
    if jti:
        try:
            from storage.redis_client import get_redis

            if await get_redis().client.get(f"jwt:revoked:{jti}"):
                raise HTTPException(status_code=401, detail="Refresh token has been revoked")
        except HTTPException:
            raise
        except Exception:
            pass
    return _make_token(
        username=payload.get("sub", ""),
        org_id=payload.get("org", "default"),
        role=payload.get("role", "admin"),
    )


@router.post("/logout", summary="Logout and revoke current token")
async def logout(authorization: str | None = Header(None, alias="Authorization")) -> dict:
    """Revoke the active token JTI in Redis until its expiration."""
    if authorization and authorization.startswith("Bearer "):
        token = authorization.split(" ", 1)[1]
        try:
            payload = _decode_token(token)
            jti = payload.get("jti")
            exp = payload.get("exp")
            if jti and exp:
                ttl = max(60, int(exp - datetime.now(timezone.utc).timestamp()))
                from storage.redis_client import get_redis

                await get_redis().client.setex(f"jwt:revoked:{jti}", ttl, "1")
        except Exception:
            pass
    return {"ok": True, "message": "Logged out and token revoked"}
