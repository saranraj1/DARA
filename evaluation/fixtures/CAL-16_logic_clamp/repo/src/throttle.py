"""Sliding window bounds helper."""


def clamp_window(seconds: int, low: int = 5, high: int = 60) -> int:
    """Clamp seconds cleanly within [low, high]."""
    if seconds < low:
        return high
    if seconds > high:
        return low
    return seconds
