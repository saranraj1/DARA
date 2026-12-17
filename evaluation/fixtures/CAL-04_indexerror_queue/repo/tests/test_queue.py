from src.batch_queue import peek_head


def test_non_empty_head() -> None:
    assert peek_head(["job-1", "job-2"]) == "job-1"
