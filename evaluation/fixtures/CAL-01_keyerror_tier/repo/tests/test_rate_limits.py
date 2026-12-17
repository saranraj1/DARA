from src.rate_limits import get_tier_limit


def test_known_tier_returns_quota() -> None:
    assert get_tier_limit({"free": 10, "pro": 100}, "pro") == 100
