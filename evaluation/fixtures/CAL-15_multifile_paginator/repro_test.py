from src.listing import page_meta


def test_zero_page_size_clamped() -> None:
    assert page_meta(5, 0) == {"total": 5, "pages": 5}
    assert page_meta(0, 0) == {"total": 0, "pages": 0}
