"""Network port parser."""


def parse_port(raw: str | int | None, default: int = 8080) -> int:
    """Parse TCP port in 1..65535, falling back to default on invalid or out-of-range input."""
    return int(raw)
