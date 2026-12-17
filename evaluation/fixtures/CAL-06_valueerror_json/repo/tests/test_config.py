from src.config_loader import parse_json_config


def test_valid_json() -> None:
    assert parse_json_config('{"env": "prod"}') == {"env": "prod"}
