from src.checkout import calculate_total


def test_california_tax():
    assert calculate_total(100.0, "CA") == 108.25
