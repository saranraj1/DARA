from src.checkout import calculate_total


def test_tax_exempt_region_defaults_to_zero():
    assert calculate_total(100.0, "OR") == 100.0
