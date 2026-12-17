from src.net_parse import parse_port


def test_valid_port() -> None:
    assert parse_port("9000") == 9000
