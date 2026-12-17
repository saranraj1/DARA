from src.telemetry import mean_latency


def test_empty_samples_returns_zero() -> None:
    assert mean_latency([]) == 0.0
