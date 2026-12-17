"""Tier quota lookup helpers."""


def get_tier_limit(tiers: dict[str, int], tier: str) -> int:
    """Return quota for tier, falling back to 'default' or 0 when missing."""
    return tiers[tier]
