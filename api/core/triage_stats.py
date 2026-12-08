"""Triage priority figures for the Explore page (aggregates only).

Input: the daily_flow table with its optional triage columns (P1, P2, P3,
normal and after hours, from each day's TOTALS row). Output: per-year mix,
the weekday pattern over the last three full years, the after-hours share and
one data check (days whose triage counts exceed the patients recorded as
arriving). Counts and shares only; no row ever leaves this module.

Labels stay as the registers write them (P1, P2, P3): no colour or clinical
meaning is attached here.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from core.datasets import TRIAGE_COLUMNS

WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
MIN_DAYS_PER_YEAR = 28        # a calendar year with fewer triaged days is not listed
WEEKDAY_YEARS = 3             # the weekday pattern uses the last three full years


def _r(v, n=1):
    return None if v is None or not np.isfinite(v) else round(float(v), n)


def compute(flow: pd.DataFrame | None) -> dict:
    if flow is None or flow.empty or not set(TRIAGE_COLUMNS) <= set(flow.columns):
        return {"available": False, "reason": "no_triage_data"}
    df = flow.copy()
    df["date"] = pd.to_datetime(df["date"])
    num = [c for c in df.columns if c != "date"]
    df[num] = df[num].apply(pd.to_numeric, errors="coerce")
    df = df.groupby("date").sum(min_count=1).sort_index()
    for k in (1, 2, 3):
        df[f"p{k}"] = df[f"p{k}_normal_hours"] + df[f"p{k}_after_hours"]
    df["triaged"] = df[["p1", "p2", "p3"]].sum(axis=1, min_count=3)
    df["after_hours"] = df[["p1_after_hours", "p2_after_hours", "p3_after_hours"]].sum(axis=1, min_count=3)
    rec = df[df["triaged"] > 0]
    if rec.empty:
        return {"available": False, "reason": "no_triage_data"}

    years = []
    for y, g in rec.groupby(rec.index.year):
        if len(g) < MIN_DAYS_PER_YEAR:
            continue
        tot = g["triaged"].sum()
        years.append({
            "year": int(y), "days": int(len(g)),
            "p1_per_day": _r(g["p1"].mean()), "p2_per_day": _r(g["p2"].mean()),
            "p3_per_day": _r(g["p3"].mean()),
            "p1_share": _r(100 * g["p1"].sum() / tot), "p2_share": _r(100 * g["p2"].sum() / tot),
            "p3_share": _r(100 * g["p3"].sum() / tot),
            "after_hours_share": _r(100 * g["after_hours"].sum() / tot),
        })

    # Full calendar years only, for the weekday pattern and the headline.
    full = [y["year"] for y in years if y["days"] >= 360]
    span = full[-WEEKDAY_YEARS:]
    weekday = None
    if span:
        w = rec[rec.index.year.isin(span)]
        means = w.groupby(w.index.dayofweek)[["p1", "p2", "p3"]].mean()
        weekday = {
            "years": [span[0], span[-1]],
            "days": [WEEKDAYS[i] for i in means.index],
            "p1": [_r(v) for v in means["p1"]], "p2": [_r(v) for v in means["p2"]],
            "p3": [_r(v) for v in means["p3"]],
        }
    latest = next((y for y in reversed(years) if y["year"] in full), years[-1] if years else None)

    check = None
    if "patient_rows" in df.columns:
        arrivals = df["patient_rows"] - df.get("carry_over_patients", 0).fillna(0)
        both = rec.index.intersection(arrivals[arrivals > 0].index)
        if len(both):
            over = (rec.loc[both, "triaged"] > arrivals.loc[both]).mean()
            check = {"days_triage_above_arrivals_pct": _r(100 * over), "days_checked": int(len(both))}

    return {
        "available": True,
        "data_from": rec.index[0].strftime("%Y-%m-%d"),
        "data_through": rec.index[-1].strftime("%Y-%m-%d"),
        "latest_year": latest,
        "years": years,
        "weekday": weekday,
        "check": check,
    }
