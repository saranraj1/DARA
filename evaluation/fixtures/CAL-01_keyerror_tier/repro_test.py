from src.rate_limits import get_tier_limit


def test_missing_tier_falls_back_cleanly() -> None:
    assert get_tier_limit({"free": 10, "default": 60}, "enterprise") == 60
    assert get_tier_limit({"free": 10}, "enterprise") == 0
