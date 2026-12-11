"""Part F of the level (claim checks): the constants, the arithmetic and the cap. Pure functions, offline."""
from conftest import aibf_module

S = aibf_module._sibling("score")


def test_part_f_constants_and_the_cap_of_150():
    assert (S.CLAIM_BENCH_MAX, S.CLAIM_WRAPPER_MAX, S.CLAIM_MAX) == (100, 100, 150)
    assert (S.BENCH_UNCHECKED_EACH, S.BENCH_UNCHECKED_MAX) == (25, 50)
    assert S.claim_points(100, 100) == 150 and S.claim_points(100, 0) == 100 and S.claim_points(0, 80) == 80
    assert S.claim_points(500, 500) == 150 and S.claim_points(-5, -5) == 0


def test_unchecked_brags_are_25_each_and_50_at_most():
    assert [S.bench_points(n) for n in (0, 1, 2, 3, 9)] == [0, 25, 50, 50, 50]


def test_a_brag_shbf_settled_counts_round_100_times_level_over_999():
    assert S.bench_points(0, [999]) == 100 and S.bench_points(0, [0]) == 0
    assert S.bench_points(0, [500]) == round(100 * 500 / 999)
    assert S.bench_points(0, [300, 600]) == round(100 * 600 / 999)      # the worst settled brag counts
    assert S.bench_points(2, [999]) == 100                              # capped at 100 for part F's benchmark half


def test_wrapper_points_only_for_a_mismatch():
    assert S.wrapper_points("THIN_WRAPPER", True) == 80 and S.wrapper_points("WRAPPER_PLUS", True) == 50
    assert S.wrapper_points("THIN_WRAPPER", False) == 0 and S.wrapper_points("WRAPPER_PLUS", False) == 0
    assert S.wrapper_points("OWN_MODEL", True) == 0 and S.wrapper_points("UNKNOWN", True) == 0 and S.wrapper_points(None, True) == 0


def test_the_scale_lists_part_f_and_the_old_numbers_are_the_same():
    sc = S.scale()
    assert sc["max"] == 999 and sc["parts"]["claims"] == 150
    assert (sc["parts"]["bait"], sc["parts"]["code"], sc["parts"]["provenance"], sc["parts"]["reputation"]) == (150, 500, 150, 149)
    assert sc["bands"] == {"OVERSOLD": 350, "BULLSHIT": 650} and sc["floors"] == {"malware": 900, "blocklist": 999}
