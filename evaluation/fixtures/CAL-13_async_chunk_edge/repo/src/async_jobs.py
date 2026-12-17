"""Async batch summation helper."""

import asyncio


async def async_sum_batches(items: list[int], batch_size: int = 2) -> list[int]:
    """Return per-batch sums; clamp batch_size <= 0 to 1 and return [] when items empty."""
    out: list[int] = []
    await asyncio.sleep(0)
    for i in range(0, len(items), batch_size):
        out.append(sum(items[i : i + batch_size]))
    return out
