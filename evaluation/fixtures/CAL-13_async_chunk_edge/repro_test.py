import asyncio

from src.async_jobs import async_sum_batches


def test_zero_batch_size_clamped_to_one() -> None:
    assert asyncio.run(async_sum_batches([4, 5], 0)) == [4, 5]
    assert asyncio.run(async_sum_batches([], 0)) == []
