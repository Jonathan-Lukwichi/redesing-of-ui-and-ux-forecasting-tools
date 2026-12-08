"""Nurse counts are whole people (Jonathan, 2026-12-08). The workload is
measured in full-time equivalents (FTE), which can be fractional, but the
number of nurses needed is rounded UP — 30.45 FTE of work needs 31 nurses —
and the shortfall is that whole number minus the nurses on staff, so the card
"need 31, have 23, short 8" always adds up. The Optimization page already
rounds up the same way."""
import pytest

from routers.staff import lawful_staffing

WEEK_H = 45.0


def test_fractional_workload_rounds_up_to_whole_nurses():
    # 30.46 FTE of work over 4 weeks, 23 nurses on staff. The old card read
    # "need ~30.5, have 23" and a shortfall of 7 (rounded 7.46 down).
    s = lawful_staffing(req_hours=30.46 * WEEK_H * 4, weeks=4, n_active=23)
    assert s["nurses_needed_fte"] == 30.5
    assert s["nurses_needed_legal"] == 31
    assert isinstance(s["nurses_needed_legal"], int)
    assert s["staffing_shortfall"] == 8


@pytest.mark.parametrize("fte,n_active", [(30.45, 23), (23.0, 23), (22.2, 23), (40.01, 30), (7.5, 0)])
def test_the_card_always_adds_up(fte, n_active):
    s = lawful_staffing(req_hours=fte * WEEK_H * 3, weeks=3, n_active=n_active)
    assert s["nurses_needed_legal"] >= s["nurses_needed_fte"]
    assert s["staffing_shortfall"] == max(0, s["nurses_needed_legal"] - n_active)


def test_an_exact_workload_is_not_pushed_up_by_float_noise():
    # 23 FTE exactly must read 23 nurses, not 24, even if the division lands
    # a hair above 23.
    s = lawful_staffing(req_hours=23 * WEEK_H * 57 / 7 * (1 + 1e-12), weeks=57 / 7, n_active=23)
    assert s["nurses_needed_legal"] == 23
    assert s["staffing_shortfall"] == 0


def test_no_weeks_means_no_shortfall():
    s = lawful_staffing(req_hours=0.0, weeks=0, n_active=23)
    assert s["nurses_needed_legal"] == 23
    assert s["staffing_shortfall"] == 0
