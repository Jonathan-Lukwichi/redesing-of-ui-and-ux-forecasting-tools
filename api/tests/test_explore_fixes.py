"""Explore page backend fixes (2026-12-08).

- task1.stl_decomposition keeps every day (no 1,500-day cap), so the page's
  header, KPIs and year bars cover the whole record.
- task2.specialty_mix reports raw daily totals plus `n_days`, so per-day
  averages are totals / n_days (not totals / thinned chart points).
- impact_matrix drops zero-arrival days (recording gaps) before computing
  calendar and temperature effects, adds the year-end / year-start / winter
  holiday / day-before-holiday flags when present, labels every row, and
  returns the temperature quartile ranges as `temp_ranges`.
- The warm-day lift metric ignores zero-arrival days.
All data here is synthetic.
"""
from types import SimpleNamespace

import numpy as np
import pandas as pd

from core.explore import impact_matrix as im
from core.explore import task1, task2
from core.explore.metrics.weather_lift import WeatherLiftMetric


def _daily(n=2000, seed=1):
    rng = np.random.default_rng(seed)
    dates = pd.date_range("2019-05-01", periods=n, freq="D")
    df = pd.DataFrame({
        "date": dates,
        "total_daily_arrivals": rng.poisson(55, n).astype(float),
        "temp_mean_C": rng.normal(18, 4, n),
        "is_weekend": (dates.dayofweek >= 5).astype(int),
        "is_year_end": ((dates.month == 12) & (dates.day == 31)).astype(int),
        "is_year_start": ((dates.month == 1) & (dates.day == 1)).astype(int),
    })
    return df


def test_stl_keeps_every_day():
    df = _daily(n=2000)
    out = task1.stl_decomposition(df)
    assert out["available"]
    assert len(out["dates"]) == 2000 == out["n_days"]
    assert len(out["observed"]) == 2000
    assert out["dates"][0] == "2019-05-01"


def test_specialty_mix_totals_are_raw_and_n_days_present():
    n = 1200
    dates = pd.date_range("2020-01-01", periods=n, freq="D")
    df = pd.DataFrame({
        "date": dates,
        "spec_medicine": np.full(n, 44),
        "spec_surgery": np.r_[np.zeros(n // 2), np.full(n - n // 2, 4)],
    })
    out = task2.specialty_mix(df, max_points=500)
    assert out["n_days"] == n
    assert len(out["dates"]) < n                       # chart is thinned
    assert out["totals"]["Medicine"] == 44 * n          # raw sum, not smoothed
    assert out["totals"]["Surgery"] == 4 * (n - n // 2)
    assert out["totals"]["Medicine"] / out["n_days"] == 44


def test_impact_matrix_drops_zero_days():
    df = _daily()
    # A block of zero-arrival weekend days must not drag the weekend effect down.
    weekend_idx = df.index[df["is_weekend"] == 1][:40]
    base = im.impact_matrix(df)
    df.loc[weekend_idx, "total_daily_arrivals"] = 0
    out = im.impact_matrix(df)
    assert out["n_zero_days_excluded"] == 40
    wk = next(r for r in out["rows"] if r["feature"] == "is_weekend")
    wk_base = next(r for r in base["rows"] if r["feature"] == "is_weekend")
    # Dropping the zeros keeps the effect close to the no-gap value.
    assert abs(wk["true"]["pct"] - wk_base["true"]["pct"]) < 3
    assert wk["true"]["n_on"] == wk_base["true"]["n_on"] - 40


def test_impact_matrix_new_flags_labels_and_temp_ranges():
    out = im.impact_matrix(_daily())
    by = {r["feature"]: r for r in out["rows"]}
    assert by["is_year_end"]["label"] == "31 December"
    assert by["is_year_start"]["label"] == "1 January"
    # Flags absent from the data are skipped, not errors.
    assert "is_winter_holiday" not in by and "is_day_before_holiday" not in by
    temp = by["temp_mean_C"]
    levels = [q for q in ("Q1", "Q2", "Q3", "Q4") if q in temp]
    assert len(temp["temp_ranges"]) == len(levels) == 4
    assert out["temp_ranges"] == temp["temp_ranges"]
    for s in temp["temp_ranges"]:
        assert s.endswith("°C") and "–" in s


def test_weather_lift_ignores_zero_days():
    df = _daily()
    prof = SimpleNamespace(target="total_daily_arrivals", weather_temp="temp_mean_C")
    before = WeatherLiftMetric().run("g1", df, prof, None)
    cold = df["temp_mean_C"] <= df["temp_mean_C"].quantile(0.25)
    df.loc[df.index[cold][:30], "total_daily_arrivals"] = 0
    after = WeatherLiftMetric().run("g1", df, prof, None)
    assert abs(after.detail["cold_q1_mean"] - before.detail["cold_q1_mean"]) < 1.5
