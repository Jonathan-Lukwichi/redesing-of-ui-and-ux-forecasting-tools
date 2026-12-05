"""Safety buffers are sized from the right error, and the roster solver's
status is acted on.

* The buffer's sigma is an SD: RMSE when the forecast carries one, otherwise
  MAE converted to an SD (MAE understates the spread by about 20%).
* The rolling-origin backtest reports a horizon RMSE alongside the MAE.
* A solve that ends with no roster must raise, never decode to an all-zero
  week; a solve stopped by the time limit must say it is not proven optimal.
* The raw forecast endpoint rejects unbounded horizons.
"""
from __future__ import annotations

import math
import sys
import warnings
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient

warnings.filterwarnings("ignore")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core import optimization_engine as E          # noqa: E402
from core import validation as V                   # noqa: E402
from core.forecasting import run_ml_forecast        # noqa: E402

DATES = [f"2026-03-0{i}" for i in range(2, 9)]


def _staff():
    return ([{"staff_id": f"PN{i}", "category": "Professional Nurse", "skill_level": 2,
              "annual_salary_zar": 400_000} for i in range(4)]
            + [{"staff_id": f"EN{i}", "category": "Enrolled Nurse", "skill_level": 1,
                "annual_salary_zar": 220_000} for i in range(4)])


# ── Sigma ────────────────────────────────────────────────────────────────────

def test_sigma_prefers_the_forecast_rmse():
    assert E.forecast_sigma({"sigma": 11.0, "mae": 8.0}) == 11.0


def test_sigma_converts_mae_to_an_sd_when_no_rmse():
    assert E.forecast_sigma({"mae": 8.0}) == pytest.approx(8.0 * math.sqrt(math.pi / 2))


def test_sigma_falls_back_to_the_default():
    assert E.forecast_sigma({}) == E.DEFAULT_SIGMA_EPS


def test_backtest_reports_a_horizon_rmse_at_least_the_mae():
    rng = np.random.default_rng(3)
    t = np.arange(300)
    s = pd.Series(70 + 10 * np.sin(2 * np.pi * t / 7) + rng.normal(0, 4, 300),
                  index=pd.date_range("2024-01-01", periods=300, freq="D"))
    v = V.rolling_origin_evaluate(s, run_ml_forecast, horizon=7, n_folds=3)
    assert v is not None
    assert v["horizon_rmse"] >= v["horizon_mae"] > 0


# ── Solver status ────────────────────────────────────────────────────────────

class _FakeSolver:
    """Stands in for CBC and reports a chosen (status, sol_status)."""
    result = (0, 0)

    def __init__(self, *a, **k):
        pass

    def actualSolve(self, lp, **kw):
        lp.assignStatus(*self.result)
        return self.result[0]


def test_no_roster_found_raises_instead_of_an_all_zero_week(monkeypatch):
    class NoSolution(_FakeSolver):
        result = (0, 0)          # Not Solved, No Solution Found
    monkeypatch.setattr(E, "PULP_CBC_CMD", NoSolution)
    with pytest.raises(E.RosterSolveError):
        E.solve_staff([40] * 7, DATES, _staff())


def test_a_time_limited_roster_is_not_claimed_optimal(monkeypatch):
    class TimeLimited(_FakeSolver):
        result = (1, 2)          # PuLP "Optimal", but only a feasible solution
    monkeypatch.setattr(E, "PULP_CBC_CMD", TimeLimited)
    r = E.solve_staff([40] * 7, DATES, _staff())
    assert r["proven_optimal"] is False
    assert r["status"] != "Optimal"


def test_a_normal_solve_is_proven_optimal():
    r = E.solve_staff([20] * 7, DATES, _staff())
    assert r["proven_optimal"] is True
    assert r["status"] == "Optimal"


# ── Input bounds ─────────────────────────────────────────────────────────────

def test_raw_forecast_endpoint_rejects_an_unbounded_horizon():
    import main
    client = TestClient(main.app)
    body = {"history": [50.0] * 30,
            "dates": [f"2026-01-{d:02d}" for d in range(1, 31)],
            "horizon": 100_000}
    assert client.post("/api/forecast", json=body).status_code == 422


# ── The no-forecast baseline follows the dissertation (Chapter 7) ────────────

def _pool(n):
    return ([{"staff_id": f"PN{i}", "category": "Professional Nurse", "skill_level": 2,
              "annual_salary_zar": 400_000} for i in range(n // 2)]
            + [{"staff_id": f"EN{i}", "category": "Enrolled Nurse", "skill_level": 1,
                "annual_salary_zar": 250_000} for i in range(n - n // 2)])


def test_shift_buffer_is_kappa_sigma_root_share():
    d = E._shift_demand([60.0], kappa=1.65, sigma_eps=10.0)
    for sh in E.SHIFTS:
        share = E.SHIFT_SHARE[sh]
        expect = math.ceil((60 * share + 1.65 * 10 * math.sqrt(share)) / E.NURSE_RATIO[sh])
        assert d[(0, sh)] == max(1, expect)


def test_baseline_cost_reconciles_and_is_the_flat_week_average():
    r = E.solve_staff([50, 44, 40, 38, 42, 30, 32], DATES, _pool(60), sigma_eps=8.0)
    c = r["cost"]
    assert c["baseline"] == "flat_week_average"
    assert c["baseline_level_per_day"] == pytest.approx(np.mean([50, 44, 40, 38, 42, 30, 32]), abs=0.1)
    assert abs(c["before_payroll_zar"] + c["before_locum_zar"] - c["before_zar"]) <= 2
    assert abs(c["before_zar"] - c["after_zar"] - c["saving_zar"]) <= 2
    assert "_slot_assigned" not in r and "_payroll" not in r


def test_a_flat_forecast_saves_nothing_against_the_flat_baseline():
    r = E.solve_staff([40] * 7, DATES, _pool(60), sigma_eps=8.0)
    assert r["cost"]["saving_zar"] == 0


def test_with_spare_capacity_tracking_the_forecast_does_not_cost_more():
    r = E.solve_staff([60, 52, 44, 40, 46, 30, 32], DATES, _pool(60), sigma_eps=8.0,
                      stale_mean=35.0)
    assert r["cost"]["saving_zar"] >= 0
    assert r["cost"]["stale"]["level_per_day"] == 35.0
