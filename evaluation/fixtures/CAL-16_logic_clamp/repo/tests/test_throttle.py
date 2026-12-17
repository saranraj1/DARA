from src.throttle import clamp_window


def test_in_range_window() -> None:
    assert clamp_window(30) == 30
