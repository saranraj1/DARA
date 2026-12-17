"""Order pricing calculation helper."""


def net_total(price: float, discount: float | None) -> float:
    """Subtract optional discount (treating None as 0.0) clamped to >= 0.0."""
    return round(max(0.0, price - discount), 2)
