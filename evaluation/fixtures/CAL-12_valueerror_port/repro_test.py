from src.net_parse import parse_port


def test_invalid_or_out_of_range_port_uses_default() -> None:
    assert parse_port("abc", 8080) == 8080
    assert parse_port("70000", 8080) == 8080
    assert parse_port(None, 8080) == 8080
