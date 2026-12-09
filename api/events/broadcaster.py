"""
DARA — Server-Sent Events broadcaster (Redis Pub/Sub + in-process fan-out).
"""
from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timezone

logger = logging.getLogger(__name__)

_PUBSUB_CHANNEL = "dara:events"


class EventBroadcaster:
    """Async fan-out broadcaster backed by local subscribers and optional Redis Pub/Sub."""

    def __init__(self) -> None:
        self._subscribers: set[asyncio.Queue] = set()
        self._lock = asyncio.Lock()
        self._pubsub_task: asyncio.Task | None = None

    async def publish(self, payload: dict) -> None:
        """Publish an event to Redis Pub/Sub and local in-process SSE subscribers."""
        event = dict(payload)
        event["_ts"] = datetime.now(timezone.utc).isoformat()
        msg = f"data: {json.dumps(event)}\n\n"

        # Publish cross-process via Redis (best-effort)
        published_redis = False
        try:
            from storage.redis_client import get_redis

            await get_redis().publish(_PUBSUB_CHANNEL, event)
            published_redis = True
        except Exception:
            pass

        if not published_redis or self._pubsub_task is None or self._pubsub_task.done():
            await self._fanout_local(msg)

    async def _fanout_local(self, msg: str) -> None:
        async with self._lock:
            overflowed: set[asyncio.Queue] = set()
            for q in self._subscribers:
                try:
                    q.put_nowait(msg)
                except asyncio.QueueFull:
                    overflowed.add(q)
            self._subscribers -= overflowed

    async def _ensure_redis_listener(self) -> None:
        if self._pubsub_task is not None and not self._pubsub_task.done():
            return

        async def _listen() -> None:
            try:
                from storage.redis_client import get_redis

                pubsub = await get_redis().subscribe(_PUBSUB_CHANNEL)
                try:
                    async for raw in pubsub.listen():
                        if raw.get("type") != "message":
                            continue
                        data_str = raw.get("data")
                        if isinstance(data_str, bytes):
                            data_str = data_str.decode("utf-8", errors="replace")
                        msg = f"data: {data_str}\n\n"
                        await self._fanout_local(msg)
                finally:
                    await pubsub.unsubscribe(_PUBSUB_CHANNEL)
                    await pubsub.aclose()
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                logger.debug("EventBroadcaster Redis Pub/Sub listener stopped: %s", exc)

        self._pubsub_task = asyncio.create_task(_listen())

    async def subscribe(self):
        """Async generator yielding SSE-formatted event strings."""
        await self._ensure_redis_listener()
        q: asyncio.Queue[str] = asyncio.Queue(maxsize=128)
        async with self._lock:
            self._subscribers.add(q)
        logger.info("SSE client connected (total=%d)", len(self._subscribers))
        try:
            yield f"data: {json.dumps({'type': 'connected', 'subscribers': len(self._subscribers)})}\n\n"
            while True:
                # If queue was pruned due to overflow, terminate stream so client reconnects cleanly
                async with self._lock:
                    active = q in self._subscribers
                if not active and q.empty():
                    yield f"data: {json.dumps({'type': 'overflow', 'message': 'Stream overflow; reconnect'})}\n\n"
                    break
                try:
                    msg = await asyncio.wait_for(q.get(), timeout=20.0)
                    yield msg
                except TimeoutError:
                    yield ": heartbeat\n\n"
        except asyncio.CancelledError:
            pass
        finally:
            async with self._lock:
                self._subscribers.discard(q)
            logger.info("SSE client disconnected (total=%d)", len(self._subscribers))


_broadcaster: EventBroadcaster | None = None


def get_broadcaster() -> EventBroadcaster:
    global _broadcaster
    if _broadcaster is None:
        _broadcaster = EventBroadcaster()
    return _broadcaster
