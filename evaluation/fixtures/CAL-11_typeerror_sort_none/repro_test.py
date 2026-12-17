from src.scheduler import sort_jobs


def test_none_priority_sorted_as_zero() -> None:
    out = sort_jobs([{"id": "b", "priority": 2}, {"id": "z", "priority": None}])
    assert [x["id"] for x in out] == ["z", "b"]
