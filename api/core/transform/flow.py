"""Daily patient-flow counts from one month's register, aggregates only.

Ported from the offline anonymised pipeline's flow_extract.py (7 Dec 2026),
where the counts were checked month by month against the registers' own day
TOTALS and used for the flow forecasts. It counts PATIENT ROWS, not the
hand-written TOTALS row:

  patient_rows          rows with an arrival time, plus carry-over rows
  carry_over_patients   rows whose Episode Number cell reads "carry over":
                        patients still in the unit from the night before
  admitted_to_ward_all  rows ticked "Internal Transfers Out to other Wards"
  admitted_to_ward_new  the same, on rows that are not carry-overs
  outcomes_recorded     rows ticked as discharged, died (P4), sent to a ward
                        or sent to another hospital

Only those columns, the arrival-time columns and the Episode Number column are
read. Names, hospital numbers and free text never leave this module: the
Episode Number cell is only tested for the words "carry over", and every
output column is a count.
"""
from __future__ import annotations

import calendar
from datetime import datetime

import numpy as np
import pandas as pd

from core.transform import extract

COLUMNS = ("date", "patient_rows", "carry_over_patients", "admitted_to_ward_all",
           "admitted_to_ward_new", "outcomes_recorded")

# field -> the column's first header label (rows 1 to 3), lower case
_OUTCOMES = {
    "ward": "internal transfers out to other wards",
    "discharged": "discharges/rht",
    "died": "deaths (p4)",
    "other_hospital": "external transfers out to other hospitals",
}
_TICKS = ("√", "✓", "x", "X", "v", "V", "y", "Y")


def _labels(sheet: pd.DataFrame, c: int) -> list[str]:
    out = []
    for r in range(1, 4):
        if r < len(sheet):
            v = sheet.iloc[r, c]
            if pd.notna(v) and str(v).strip():
                out.append(str(v).strip().lower())
    return out


def detect_flow_columns(sheet: pd.DataFrame) -> dict[str, int]:
    """Outcome and episode columns, found by their own header labels."""
    cols: dict[str, int] = {}
    for c in range(min(45, sheet.shape[1])):
        labs = _labels(sheet, c)
        if not labs:
            continue
        first = labs[0]
        for field, prefix in _OUTCOMES.items():
            if first.startswith(prefix) and field not in cols:
                cols[field] = c
        if first.startswith("episode number"):
            cols.setdefault("episode", c)
    return cols


def _is_one(v) -> int:
    """A patient row carries a 1 (or a tick) in the column that applies to it."""
    if v is None:
        return 0
    if isinstance(v, (bool, np.bool_)):
        return int(v)
    if isinstance(v, (int, np.integer)):
        return int(v > 0)
    if isinstance(v, (float, np.floating)):
        return int(not np.isnan(v) and v > 0)
    s = str(v).strip()
    if not s:
        return 0
    try:
        return int(float(s) > 0)
    except ValueError:
        return int(s in _TICKS)


def extract_flow_counts(sheet: pd.DataFrame, year: int, month: int) -> pd.DataFrame:
    """One row per register day with the counts in COLUMNS. A count whose
    column the month does not have is NaN, never 0."""
    cols = detect_flow_columns(sheet)
    nh_time, ah_time, ep_default = extract.detect_time_columns(sheet)
    ep_col = cols.get("episode", ep_default)
    first = sheet.iloc[:, 0].astype(str).str.strip().str.upper()
    totals = [i for i, v in enumerate(first) if v == "TOTALS"]
    days_in_month = calendar.monthrange(year, month)[1]
    rows = []
    for i, t_idx in enumerate(totals[1:]):
        start = totals[i] + 1
        day = None
        for r in range(start, t_idx):
            d = pd.to_numeric(sheet.iloc[r, 0], errors="coerce")
            if pd.notna(d) and 1 <= d <= 31:
                day = int(d)
                break
        if day is None or day > days_in_month:
            continue                     # a spare section past the month's end
        rec = dict.fromkeys(COLUMNS[1:], 0)
        for r in range(start, t_idx):
            row = sheet.iloc[r]
            ep = row.iloc[ep_col] if ep_col < len(row) else None
            carry = isinstance(ep, str) and "carry over" in ep.lower()
            hour = extract.parse_time_to_hour(row.iloc[nh_time]) if nh_time is not None else None
            if hour is None and ah_time is not None:
                hour = extract.parse_time_to_hour(row.iloc[ah_time])
            if carry:
                rec["carry_over_patients"] += 1
                rec["patient_rows"] += 1
            elif hour is not None:
                rec["patient_rows"] += 1
            ticks = {f: _is_one(row.iloc[c]) for f, c in cols.items() if f in _OUTCOMES and c < len(row)}
            rec["outcomes_recorded"] += sum(ticks.values())
            w = ticks.get("ward", 0)
            rec["admitted_to_ward_all"] += w
            if not carry:
                rec["admitted_to_ward_new"] += w
        rec["date"] = datetime(year, month, day).strftime("%Y-%m-%d")
        rows.append(rec)
    out = pd.DataFrame(rows, columns=list(COLUMNS))
    if out.empty:
        return out
    # A day written in two sections is summed, as the offline counts were.
    out = out.groupby("date", as_index=False)[list(COLUMNS[1:])].sum()
    for c in COLUMNS[1:]:
        out[c] = out[c].astype(float)
    if "ward" not in cols:
        out[["admitted_to_ward_all", "admitted_to_ward_new"]] = np.nan
    return out.sort_values("date").reset_index(drop=True)
