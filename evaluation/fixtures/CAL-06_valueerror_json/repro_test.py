from src.config_loader import parse_json_config


def test_empty_and_invalid_json_returns_empty_dict() -> None:
    assert parse_json_config("") == {}
    assert parse_json_config("{bad") == {}
    assert parse_json_config(None) == {}
