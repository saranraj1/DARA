"""Queue inspection helpers."""


def peek_head(items: list[str]) -> str | None:
    """Return first queued item, or None when items is empty."""
    return items[0]
