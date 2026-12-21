"""Checkout total calculation."""

from src.tax import get_tax_rate


def calculate_total(subtotal: float, region: str) -> float:
    """Compute tax-inclusive total rounded to cents."""
    rate = get_tax_rate(region)
    return round(subtotal * (1.0 + rate), 2)
