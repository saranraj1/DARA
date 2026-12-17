"""HTTP Bearer token parser."""


def parse_bearer_token(header: str | None) -> str | None:
    """Extract bearer token when header is 'Bearer <tok>', else return None."""
    parts = header.split()
    if parts[0].lower() != "bearer":
        return None
    return parts[1]
