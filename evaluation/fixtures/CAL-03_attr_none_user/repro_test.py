from src.profile import format_display_handle


def test_none_user_or_username() -> None:
    assert format_display_handle(None) == "@anonymous"
    assert format_display_handle({"username": None}) == "@anonymous"
