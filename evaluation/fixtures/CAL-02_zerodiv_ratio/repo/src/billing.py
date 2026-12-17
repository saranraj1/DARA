"""Billing conversion ratio helpers."""


def compute_conversion_pct(converted: int, total: int) -> float:
    """Return (converted / total) * 100.0 rounded to 2 decimals, or 0.0 if total <= 0."""
    return round((converted / total) * 100.0, 2)
