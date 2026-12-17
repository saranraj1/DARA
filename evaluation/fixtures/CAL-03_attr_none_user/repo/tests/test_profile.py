from src.profile import format_display_handle


def test_valid_username() -> None:
    assert format_display_handle({"username": " @saran "}) == "@saran"
