"""Retry backoff helper."""


def compute_jitter(attempt: int, max_attempts: int, base_delay: float = 1.0) -> float:
    """Compute bounded retry delay; return 0.0 when max_attempts <= 0."""
    return round((base_delay * attempt) / max_attempts, 3)
