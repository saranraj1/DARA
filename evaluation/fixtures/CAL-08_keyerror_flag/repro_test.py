from src.flags import is_flag_enabled


def test_missing_or_none_flags_return_false() -> None:
    assert is_flag_enabled({}, "dark_mode") is False
    assert is_flag_enabled(None, "dark_mode") is False
