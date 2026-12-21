"""HTTP retry client wrapper."""

from src.backoff import compute_jitter


def next_delay(attempt: int, max_attempts: int) -> float:
    """Return delay in seconds before next retry."""
    return compute_jitter(attempt, max_attempts)
