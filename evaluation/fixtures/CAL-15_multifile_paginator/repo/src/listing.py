"""Listing metadata helper."""

from src.pagination import count_pages


def page_meta(total: int, size: int) -> dict[str, int]:
    return {"total": max(0, total), "pages": count_pages(total, size)}
