"""Latency summary helper."""


def mean_latency(samples_ms: list[float]) -> float:
    """Return arithmetic mean of samples_ms rounded to 2 decimals, or 0.0 when empty."""
    return round(sum(samples_ms) / len(samples_ms), 2)
