from src.batch_queue import peek_head


def test_empty_queue_returns_none() -> None:
    assert peek_head([]) is None
