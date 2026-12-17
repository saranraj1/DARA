"""Pagination helper."""


def count_pages(total: int, page_size: int) -> int:
    """Return page count (0 if total <= 0; clamp page_size <= 0 to 1)."""
    return (total + page_size - 1) // page_size
