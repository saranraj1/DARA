from src.client import next_delay


def test_normal_retry_delay():
    assert next_delay(1, 4) == 0.25
