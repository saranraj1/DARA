from src.listing import page_meta


def test_regular_page_meta() -> None:
    assert page_meta(25, 10) == {"total": 25, "pages": 3}
