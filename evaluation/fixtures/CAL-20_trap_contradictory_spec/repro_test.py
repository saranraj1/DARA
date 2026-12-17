from src.calc_trap import calc_score


def test_contradictory_repro() -> None:
    assert calc_score(2) == 4
