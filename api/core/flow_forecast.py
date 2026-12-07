"""Beds and overnight: 7-day forecasts of the patient-flow counts.

Series (from the daily_flow table, transform/flow.py):
  carry_over_patients   patients still in the unit from the night before; the
                        count on day D is the night of D-1, so each forecast
                        day also carries ``night_of``
  admitted_to_ward_all  patients sent to a ward that day
  admitted_to_ward_new  of those, patients who arrived that day

Model: SARIMAX(1,0,1)(1,0,1,7) with a constant and public-holiday flags, fitted
on up to three years of recorded days. On the offline register data (train to
Jun 2024, settings chosen on Jul-Dec 2024, test 2025) this family cut the
weekday-average error by about 37% for carry-over patients and 7% for all ward
admissions, a week ahead. Each forecast day also carries ``usual``: the mean of
the last 8 recorded days of the same weekday, the simple rule it is compared to.

The interval is the model's nominal 95% interval, but on a weekly backtest over
2025 it held the actual value on 86% of nights for carry-over patients (90-96%
for admissions), because carry-over is spiky. The page therefore calls it the
"likely range", never a 95% range.

Recording gaps: each series carries ``zero_share``, the share of the last 90
recorded days with a count of 0. Days with no carry-over rows rose from about
15% (2022-23) to more than half (2025), while the count on other days stayed
near 40-46: carry-over rows are often not written, so a 0 is not an empty unit.
Above 30% the series is flagged ``recording_gaps`` and the page warns.

Blank days are NaN, never 0: a day with no patient rows; a month whose
register has no carry-over rows (carry-over was recorded from Aug 2022); and,
for admissions, a day with no outcome ticked at all.
"""
from __future__ import annotations

import gc
import logging
from datetime import datetime, timezone

import numpy as np
import pandas as pd

from core.forecasting import _is_holiday

log = logging.getLogger("healthforecast.flow")

HORIZON = 7
HISTORY_DAYS = 56
FIT_YEARS = 3
MIN_DAYS = 120
GAP_WINDOW = 90          # recorded days checked for recording gaps
GAP_SHARE = 0.30         # above this share of zero days the page warns
MODEL_NAME = "SARIMAX(1,0,1)(1,0,1,7)"
SERIES = (
    ("carry_over_patients", "Overnight patients"),
    ("admitted_to_ward_all", "Ward admissions"),
    ("admitted_to_ward_new", "Ward admissions from new arrivals"),
)


def prepare(flow: pd.DataFrame) -> pd.DataFrame:
    """Daily frame (one row per calendar day) with the blank-day rules applied."""
    df = flow.copy()
    df["date"] = pd.to_datetime(df["date"])
    df = df.groupby("date").sum(min_count=1).sort_index().asfreq("D")
    for c in ("patient_rows", "outcomes_recorded", *(s for s, _ in SERIES)):
        if c not in df:
            df[c] = np.nan
        df[c] = pd.to_numeric(df[c], errors="coerce").astype(float)
    no_rows = ~(df["patient_rows"] > 0)
    out = pd.DataFrame(index=df.index)
    for sid, _ in SERIES:
        out[sid] = df[sid].where(~no_rows)
    month = out.index.to_period("M")
    carry_recorded = out["carry_over_patients"].groupby(month).transform("sum") > 0
    out["carry_over_patients"] = out["carry_over_patients"].where(carry_recorded)
    no_outcome = ~(df["outcomes_recorded"] > 0)
    for sid in ("admitted_to_ward_all", "admitted_to_ward_new"):
        out[sid] = out[sid].where(~no_outcome)
    return out


class NotEnoughData(ValueError):
    """A series has too few recorded days. The message holds counts only."""


def _exog(index: pd.DatetimeIndex) -> pd.DataFrame:
    hol = np.array([_is_holiday(d) for d in index], dtype=float)
    before = np.array([_is_holiday(d + pd.Timedelta(days=1)) for d in index], dtype=float)
    after = np.array([_is_holiday(d - pd.Timedelta(days=1)) for d in index], dtype=float)
    return pd.DataFrame({"const": 1.0, "is_holiday": hol, "day_before_holiday": before,
                         "day_after_holiday": after}, index=index)


def _usual(s: pd.Series, day: pd.Timestamp) -> float | None:
    past = s[(s.index.dayofweek == day.dayofweek)].dropna().tail(8)
    return round(float(past.mean()), 1) if len(past) else None


def _one(sid: str, label: str, s: pd.Series) -> dict:
    from statsmodels.tsa.statespace.sarimax import SARIMAX

    rec = s.dropna()
    if rec.empty:
        raise NotEnoughData("no recorded days")
    end = s.index[-1]
    start = max(rec.index[0], end - pd.Timedelta(days=365 * FIT_YEARS))
    y = s.loc[start:end]
    n = int(y.notna().sum())
    if n < MIN_DAYS:
        raise NotEnoughData(f"only {n} recorded days")
    future = pd.date_range(end + pd.Timedelta(days=1), periods=HORIZON, freq="D")
    model = SARIMAX(y, exog=_exog(y.index), order=(1, 0, 1), seasonal_order=(1, 0, 1, 7),
                    trend="n")
    res = model.fit(disp=False, maxiter=200)
    fc = res.get_forecast(HORIZON, exog=_exog(future))
    mean = fc.predicted_mean.clip(lower=0).values
    ci = fc.conf_int(alpha=0.05).clip(lower=0).values
    del model, res, fc
    hist = s.loc[end - pd.Timedelta(days=HISTORY_DAYS - 1):end]
    days = []
    for i, d in enumerate(future):
        row = {"date": d.strftime("%Y-%m-%d"), "weekday": d.strftime("%a"),
               "expected": round(float(mean[i]), 1), "low": round(float(ci[i, 0]), 1),
               "high": round(float(ci[i, 1]), 1), "usual": _usual(s, d)}
        if sid == "carry_over_patients":
            row["night_of"] = (d - pd.Timedelta(days=1)).strftime("%Y-%m-%d")
        days.append(row)
    recent = rec.tail(GAP_WINDOW)
    zero_share = round(float((recent == 0).mean()), 2) if len(recent) else None
    return {
        "id": sid, "label": label, "model": MODEL_NAME, "fitted_days": n,
        "zero_share": zero_share,
        "recording_gaps": bool(zero_share is not None and zero_share > GAP_SHARE),
        "fit_start": start.strftime("%Y-%m-%d"),
        "history": [{"date": d.strftime("%Y-%m-%d"),
                     "value": None if pd.isna(v) else round(float(v), 1)} for d, v in hist.items()],
        "forecast": days,
    }


def compute(flow: pd.DataFrame | None) -> dict:
    """The /last payload. ``available`` is False when there are no flow counts."""
    if flow is None or flow.empty:
        return {"available": False, "reason": "no_flow_data"}
    daily = prepare(flow)
    # The forecast starts the day after the last day with patient rows.
    recorded = daily.dropna(how="all")
    if recorded.empty:
        return {"available": False, "reason": "no_flow_data"}
    daily = daily.loc[:recorded.index[-1]]
    series, skipped = [], []
    for sid, label in SERIES:
        try:
            series.append(_one(sid, label, daily[sid]))
        except Exception as e:  # noqa: BLE001 - one series failing never stops the others
            log.warning("flow forecast: %s skipped (%s)", sid, type(e).__name__)
            skipped.append({"id": sid, "label": label,
                            "reason": str(e) if isinstance(e, NotEnoughData) else "could not be fitted"})
        gc.collect()
    return {
        "available": bool(series),
        "reason": None if series else "no_series",
        "data_through": recorded.index[-1].strftime("%Y-%m-%d"),
        "horizon": HORIZON,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "series": series,
        "skipped": skipped,
    }
