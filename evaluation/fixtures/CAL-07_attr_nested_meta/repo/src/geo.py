"""Region extraction helper."""


def extract_region(payload: dict) -> str:
    """Return payload['meta']['region'] or 'us-east' when meta or region is None/missing."""
    return payload.get("meta", {}).get("region") or "us-east"
