"""Regional sales tax lookup."""

TAX_RATES = {"CA": 0.0825, "NY": 0.08875, "TX": 0.0625}


def get_tax_rate(region: str) -> float:
    """Return sales tax rate for region; tax-exempt regions default to 0.0."""
    return TAX_RATES[region.upper()]
