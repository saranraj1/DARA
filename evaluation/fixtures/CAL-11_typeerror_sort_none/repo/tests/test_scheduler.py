from src.scheduler import sort_jobs


def test_sorted_numeric_jobs() -> None:
    out = sort_jobs([{"id": "b", "priority": 2}, {"id": "a", "priority": 1}])
    assert [x["id"] for x in out] == ["a", "b"]
