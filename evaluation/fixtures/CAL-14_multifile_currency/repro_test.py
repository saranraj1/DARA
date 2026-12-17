from src.invoice import compute_usd_total


def test_unknown_currency_defaults_to_par() -> None:
    assert compute_usd_total(50.0, "GBP") == 50.0
