from src.telemetry import mean_latency


def test_non_empty_mean() -> None:
    assert mean_latency([10.0, 20.0]) == 15.0
