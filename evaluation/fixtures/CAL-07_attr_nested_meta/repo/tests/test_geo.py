from src.geo import extract_region


def test_explicit_region() -> None:
    assert extract_region({"meta": {"region": "eu-west"}}) == "eu-west"
