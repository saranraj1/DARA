from src.billing import compute_conversion_pct


def test_zero_total_returns_zero() -> None:
    assert compute_conversion_pct(0, 0) == 0.0
    assert compute_conversion_pct(3, -1) == 0.0
