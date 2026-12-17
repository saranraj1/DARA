import asyncio

from src.async_jobs import async_sum_batches


def test_regular_async_batches() -> None:
    assert asyncio.run(async_sum_batches([1, 2, 3], 2)) == [3, 3]
