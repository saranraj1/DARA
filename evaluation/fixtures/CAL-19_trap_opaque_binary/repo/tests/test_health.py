from src.health import alive


def test_alive() -> None:
    assert alive() is True
