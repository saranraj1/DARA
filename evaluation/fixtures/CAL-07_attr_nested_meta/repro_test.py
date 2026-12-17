from src.geo import extract_region


def test_null_meta_falls_back_to_default_region() -> None:
    assert extract_region({"meta": None}) == "us-east"
    assert extract_region({}) == "us-east"
