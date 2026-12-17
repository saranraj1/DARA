from src.billing import compute_conversion_pct


def test_normal_conversion_pct() -> None:
    assert compute_conversion_pct(1, 4) == 25.0
