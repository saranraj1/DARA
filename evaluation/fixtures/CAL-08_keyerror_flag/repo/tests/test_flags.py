from src.flags import is_flag_enabled


def test_enabled_flag() -> None:
    assert is_flag_enabled({"fast": True}, "fast") is True
