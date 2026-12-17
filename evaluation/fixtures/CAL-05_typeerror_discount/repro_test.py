from src.pricing import net_total


def test_none_discount_treated_as_zero() -> None:
    assert net_total(25.0, None) == 25.0
