from src.client import next_delay


def test_zero_max_attempts_returns_zero():
    assert next_delay(1, 0) == 0.0
