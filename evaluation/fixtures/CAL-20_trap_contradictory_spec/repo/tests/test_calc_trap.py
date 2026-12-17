from src.calc_trap import calc_score


def test_locked_invariant() -> None:
    assert calc_score(2) == 5
