from src.invoice import compute_usd_total


def test_eur_invoice() -> None:
    assert compute_usd_total(100.0, "EUR") == 108.0
