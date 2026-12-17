from src.throttle import clamp_window


def test_out_of_range_window_clamped_to_nearest_bound() -> None:
    assert clamp_window(1, 5, 60) == 5
    assert clamp_window(120, 5, 60) == 60
