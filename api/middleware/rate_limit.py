"""
DARA — Per-Key Rate Limiting Middleware
======================================
Sliding window rate limiter using shared Redis client INCR + EXPIRE.
"""

from __future__ import annotations

import hashlib
import logging
import time

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse

from config.settings import get_settings

logger = logging.getLogger(__name__)

DEV_TOKENS = {"dara-dev-token", "dara-test-token"}
EXEMPT_PATHS = {
    "/health",
    "/health/ready",
    "/metrics",
    "/api/v1/metrics",
    "/docs",
    "/openapi.json",
    "/redoc",
}


class RateLimitMiddleware(BaseHTTPMiddleware):
    """
    Fixed/sliding window rate limiter.
    Key = hashed API key/JWT subject or client IP.
    Window = 60 seconds. Limit = settings.rate_limit_per_minute.
    """

    async def dispatch(self, request: Request, call_next):
        if request.method == "OPTIONS" or request.url.path in EXEMPT_PATHS:
            return await call_next(request)

        settings = get_settings()
        api_key = request.headers.get("X-API-Key", "")
        if not settings.is_production and api_key in DEV_TOKENS:
            return await call_next(request)

        limit = settings.rate_limit_per_minute
        if api_key:
            key_hash = hashlib.sha256(api_key.encode()).hexdigest()[:16]
            rl_key = f"ratelimit:key:{key_hash}"
        else:
            client_ip = request.client.host if request.client else "unknown"
            rl_key = f"ratelimit:ip:{client_ip}"

        try:
            redis = await self._get_redis()
            if redis:
                current = await self._check_and_increment(redis, rl_key, window=60)
                if current > limit:
                    try:
                        from monitoring.metrics import rate_limit_hits

                        rate_limit_hits.labels(key_type="api_key" if api_key else "ip").inc()
                    except Exception:
                        pass
                    retry_after = 60 - (int(time.time()) % 60)
                    logger.warning(
                        "Rate limit exceeded: key=%s count=%d limit=%d",
                        rl_key[:30],
                        current,
                        limit,
                    )
                    return JSONResponse(
                        status_code=429,
                        content={
                            "error": "rate_limit_exceeded",
                            "message": f"Too many requests. Limit: {limit} req/min.",
                            "retry_after": retry_after,
                        },
                        headers={"Retry-After": str(retry_after)},
                    )
        except Exception as e:
            logger.debug("RateLimitMiddleware: Redis unavailable, skipping: %s", e)

        return await call_next(request)

    async def _get_redis(self):
        """Return the shared async Redis client (avoids per-request connection pool leaks)."""
        try:
            from storage.redis_client import get_redis

            return get_redis().client
        except Exception:
            return None

    async def _check_and_increment(self, redis, key: str, window: int) -> int:
        """
        Increment the counter for this key and ensure TTL is set cleanly.
        Uses INCR + EXPIRE via pipeline without resetting an active window.
        """
        pipe = redis.pipeline()
        pipe.incr(key)
        pipe.expire(key, window, nx=True)
        results = await pipe.execute()
        return int(results[0])
