from src.runner import exec_task


def test_exec_task() -> None:
    assert exec_task(" ok ") == "ok"
