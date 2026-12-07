"""Beds and overnight: the patient-flow counts and their forecast."""
import io

import numpy as np
import pandas as pd

from core import flow_forecast
from core.transform import flow
from core.transform.month import transform_month
from tests.fixtures.register_workbook import FAKE_IDENTIFIERS, build_register


def _grid(raw: bytes) -> pd.DataFrame:
    return pd.read_excel(io.BytesIO(raw), header=None)


def _day_rows(grid: pd.DataFrame, day: int) -> list[int]:
    """Row indices of the patient rows of one day section."""
    first = grid.iloc[:, 0].astype(str).str.strip().str.upper()
    totals = [i for i, v in enumerate(first) if v == "TOTALS"]
    start, end = totals[day - 1] + 1, totals[day]
    return [r for r in range(start, end) if pd.notna(grid.iloc[r, 6]) or pd.notna(grid.iloc[r, 8])]


def test_columns_are_found_by_their_labels():
    cols = flow.detect_flow_columns(_grid(build_register(2025, 3)))
    assert {"ward", "discharged", "episode"} <= set(cols)


def test_counts_carry_over_rows_and_ward_ticks():
    grid = _grid(build_register(2025, 3, days=2))
    rows = _day_rows(grid, 1)
    cols = flow.detect_flow_columns(grid)
    for c in (cols["episode"], cols["ward"]):          # mixed cells, as in a real register
        grid[c] = grid[c].astype(object)
    grid.iloc[rows[0], cols["episode"]] = "Carry Over"      # a patient from the night before
    grid.iloc[rows[0], cols["ward"]] = 1                     # ... later sent to a ward
    grid.iloc[rows[1], cols["ward"]] = 1                     # a new arrival sent to a ward
    out = flow.extract_flow_counts(grid, 2025, 3).set_index("date")
    d1 = out.loc["2025-03-01"]
    assert d1["carry_over_patients"] == 1
    assert d1["admitted_to_ward_all"] == 2
    assert d1["admitted_to_ward_new"] == 1
    assert d1["patient_rows"] >= 5
    assert len(out) == 31
    assert out.loc["2025-03-05", "patient_rows"] == 0          # an empty section


def test_counts_only_numbers_never_identifiers():
    out = flow.extract_flow_counts(_grid(build_register(2025, 3)), 2025, 3)
    assert list(out.columns) == list(flow.COLUMNS)
    text = out.to_csv()
    assert not any(x in text for x in FAKE_IDENTIFIERS)


def test_transform_month_returns_the_flow_table():
    tables = transform_month(build_register(2025, 3), "Casualty_Daily_Register_2025_03.xlsx")
    assert tables.flow is not None and len(tables.flow) == 31


def _synthetic(days=500, seed=0):
    rng = np.random.default_rng(seed)
    idx = pd.date_range("2024-01-01", periods=days, freq="D")
    weekly = 1 + 0.3 * (idx.dayofweek == 0)
    return pd.DataFrame({
        "date": idx.strftime("%Y-%m-%d"),
        "patient_rows": rng.poisson(80, days).astype(float),
        "carry_over_patients": rng.poisson(20 * weekly).astype(float),
        "admitted_to_ward_all": rng.poisson(27, days).astype(float),
        "admitted_to_ward_new": rng.poisson(20, days).astype(float),
        "outcomes_recorded": rng.poisson(70, days).astype(float),
    })


def test_blank_day_rules():
    df = _synthetic(120)
    df.loc[df.date == "2024-01-10", "patient_rows"] = 0           # no register rows
    df.loc[df.date.str.startswith("2024-02"), "carry_over_patients"] = 0   # not recorded that month
    df.loc[df.date == "2024-03-03", "outcomes_recorded"] = 0      # no outcome ticked
    p = flow_forecast.prepare(df)
    assert p.loc["2024-01-10"].isna().all()
    assert p.loc["2024-02-01":"2024-02-29", "carry_over_patients"].isna().all()
    assert np.isnan(p.loc["2024-03-03", "admitted_to_ward_all"])
    assert not np.isnan(p.loc["2024-03-03", "carry_over_patients"])


def test_forecast_payload():
    res = flow_forecast.compute(_synthetic())
    assert res["available"] is True and res["data_through"] == "2025-05-14"
    assert [s["id"] for s in res["series"]] == [s for s, _ in flow_forecast.SERIES]
    for s in res["series"]:
        assert len(s["forecast"]) == 7 and len(s["history"]) == flow_forecast.HISTORY_DAYS
        for d in s["forecast"]:
            assert 0 <= d["low"] <= d["expected"] <= d["high"]
            assert d["usual"] is not None
    night = res["series"][0]["forecast"][0]
    assert night["date"] == "2025-05-15" and night["night_of"] == "2025-05-14"


def test_no_flow_data():
    assert flow_forecast.compute(None) == {"available": False, "reason": "no_flow_data"}


def test_too_few_days_skips_the_series():
    res = flow_forecast.compute(_synthetic(60))
    assert res["available"] is False and len(res["skipped"]) == 3


def test_recording_gaps_are_flagged():
    df = _synthetic()
    assert not any(s["recording_gaps"] for s in flow_forecast.compute(df)["series"])
    last = df.index[-90:]
    df.loc[last[::2], "carry_over_patients"] = 0      # half the recent days written as 0
    res = flow_forecast.compute(df)
    night = res["series"][0]
    assert night["recording_gaps"] is True and night["zero_share"] >= 0.5
    assert res["series"][1]["recording_gaps"] is False
