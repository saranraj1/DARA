from src.pricing import net_total


def test_regular_discount() -> None:
    assert net_total(25.0, 5.0) == 20.0
