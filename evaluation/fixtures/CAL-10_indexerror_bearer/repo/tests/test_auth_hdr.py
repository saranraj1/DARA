from src.auth_hdr import parse_bearer_token


def test_valid_bearer() -> None:
    assert parse_bearer_token("Bearer abc123") == "abc123"
