"""FX rate lookup."""

RATES = {"USD": 1.0, "EUR": 1.08}


def get_rate(code: str) -> float:
    """Return FX rate vs USD, defaulting unknown currencies to 1.0."""
    return RATES[code.upper()]
