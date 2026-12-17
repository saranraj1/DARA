from src.auth_hdr import parse_bearer_token


def test_malformed_or_missing_header_returns_none() -> None:
    assert parse_bearer_token("Bearer") is None
    assert parse_bearer_token("") is None
    assert parse_bearer_token(None) is None
