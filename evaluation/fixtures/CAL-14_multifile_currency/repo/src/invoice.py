"""Invoice total converter."""

from src.currency import get_rate


def compute_usd_total(amount: float, currency: str) -> float:
    return round(amount * get_rate(currency), 2)
