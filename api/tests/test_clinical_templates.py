"""Clinical template detection, column mappings and the header guard.

Ported with the offline pipeline's fix of 7 Dec 2026: three register layouts
were read with the wrong mapping (B_WIDE: Apr 2022 - Mar 2023; C_EARLY:
Apr 2023 - Jul 2024; C_NO_SA: Aug - Sep 2024). Every frame here is a small
synthetic header grid: no register is read.
"""
import logging
from datetime import datetime

import pandas as pd
import pytest

from core.explore import task3
from core.explore.sections.critical_events_by_horizon import build_critical_events_by_horizon
from core.transform import TransformError, assemble, clinical, month

# A header label, as the registers spell it, that satisfies each anchor.
_LABEL = {
    "medicine": "Medicine", "psychiatry": "Psychiatry", "0-5": "0 - 5 years",
    "12": "12  + years", "male": "Male", "female": "Female", "mva": "MVA",
    "gunshot": "Gun shot", "domestic": "Domestic Violence", "dog": "Dog bite",
    "heroin": "Heroin", "car": "Car", "needle": "Needle prick",
    "carri": "Misscarriauge", "theatre": "To Theatre", "tb": "TB",
    "mening": "Meningitis",
}
_WIDTH = {"A_EARLY": 180, "A": 185, "B": 296, "B_WIDE": 304,
          "C_EARLY": 253, "C_NO_SA": 267, "C": 270}
FAKE_HEADER = "ZZFAKEHEADER"


def _grid(n_cols, n_rows=3):
    return pd.DataFrame([[None] * n_cols for _ in range(n_rows)])


def _header(version):
    """Three header rows laid out as `version`: the cells detection reads, and
    one label at every anchor column of that version's mapping."""
    df = _grid(_WIDTH[version])
    mapping = clinical.MAPPINGS[version]
    for field, expect in clinical.HEADER_ANCHORS.items():
        if field in mapping:
            col = mapping[field][0] if isinstance(mapping[field], list) else mapping[field]
            df.iloc[1, col] = _LABEL[expect]
    if version.startswith("C"):
        df.iloc[1, 5] = "Death on Arrival"
    else:
        df.iloc[1, 5] = "Arrival Time"
    if version in ("C", "C_NO_SA"):
        # Violence split by sex: 'Male' under Gun shot, and under Domestic Violence
        df.iloc[2, 122] = "Male"
        df.iloc[2, clinical.MAPPINGS[version]["domestic_violence_male"]] = "Male"
    if version == "C":
        df.iloc[1, 125] = "Sexual Assault"
    if version == "C_NO_SA":
        df.iloc[1, 125] = "Domestic Violence"
    return df


@pytest.mark.parametrize("version", sorted(_WIDTH))
def test_each_layout_is_detected_and_passes_the_guard(version):
    df = _header(version)
    assert clinical.detect_template_version(df) == version
    clinical.check_header_anchors(df, clinical.MAPPINGS[version], version, "f.xlsx")


def test_new_mappings_are_the_documented_shifts():
    b, bw = clinical.MAPPING_B, clinical.MAPPING_B_WIDE
    assert bw["spec_medicine"] == b["spec_medicine"] == 33           # below 94: unshifted
    assert bw["age_0_5"] == b["age_0_5"] + 8 == 102                  # 94 and up: +8
    assert bw["gunshot_all"] == [c + 8 for c in b["gunshot_all"]]
    c, cn = clinical.MAPPING_C, clinical.MAPPING_C_NO_SA
    assert not any(k.startswith("sexual_assault_") and k[15:] in ("male", "female", "child")
                   for k in cn)
    assert cn["gunshot_male"] == c["gunshot_male"] == 122            # below 125: unshifted
    assert cn["domestic_violence_male"] == c["domestic_violence_male"] - 3 == 125
    assert cn["meningitis"] == c["meningitis"] - 3
    ce = clinical.MAPPING_C_EARLY
    assert ce["gunshot_all"] == 122 and ce["falls_all"] == 127
    assert not any(k.endswith(("_male", "_female", "_child")) and not k.startswith("gender")
                   for k in ce)


@pytest.mark.parametrize("layout,wrong", [
    ("B_WIDE", "B"),          # the bug: B read nationality columns as age and gender
    ("C_EARLY", "C"),         # one column per violence type, read as the sex split
    ("C_NO_SA", "C"),         # no sexual-assault group: everything from 125 is 3 off
])
def test_guard_rejects_the_old_mapping_on_the_new_layouts(layout, wrong):
    df = _header(layout)
    df.iloc[0, 0] = FAKE_HEADER
    with pytest.raises(clinical.HeaderMismatchError) as e:
        clinical.check_header_anchors(df, clinical.MAPPINGS[wrong], wrong, "f.xlsx")
    err = e.value
    assert isinstance(err, TransformError)
    msg = err.public_message
    assert msg.startswith("f.xlsx:") and f"template {wrong}" in msg
    assert "column" in msg
    assert FAKE_HEADER not in msg


def test_guard_message_never_quotes_a_header_cell():
    df = _header("C")
    col = clinical.MAPPING_C["spec_medicine"]
    df.iloc[1, col] = FAKE_HEADER
    with pytest.raises(clinical.HeaderMismatchError) as e:
        clinical.check_header_anchors(df, clinical.MAPPING_C, "C", "f.xlsx")
    assert "spec_medicine" in e.value.public_message
    assert FAKE_HEADER not in e.value.public_message


def test_guard_reports_a_missing_column():
    df = _header("C").iloc[:, :200]
    with pytest.raises(clinical.HeaderMismatchError) as e:
        clinical.check_header_anchors(df, clinical.MAPPING_C, "C", "f.xlsx")
    assert "missing" in e.value.public_message


def _register(version, year, month_, cells):
    """Header rows, a monthly TOTALS row, then day 1: one patient row and the
    day's subtotal row carrying `cells` (column -> count)."""
    head = _header(version)
    n = head.shape[1]
    totals = [None] * n
    totals[0] = "TOTALS"
    patient = [None] * n
    patient[0] = 1
    subtotal = [None] * n
    for c, v in cells.items():
        subtotal[c] = v
    body = pd.DataFrame([totals, patient, subtotal])
    return pd.concat([head, body], ignore_index=True)


def test_b_wide_reads_age_and_gender_from_the_shifted_columns():
    m = clinical.MAPPING_B_WIDE
    cells = {m["spec_medicine"]: 20, m["age_0_5"]: 3, m["age_12_plus"]: 17,
             m["gender_male"]: 11, m["gender_female"]: 9,
             m["gunshot_all"][0]: 2, m["gunshot_all"][1]: 1,
             94: 99, 98: 99}                     # nationality columns, read by MAPPING_B
    sheet = _register("B_WIDE", 2022, 4, cells)
    out = clinical.extract_clinical_data(sheet, 2022, 4, "f.xlsx", logging.getLogger("t"))
    day1 = out.set_index("day").loc[1]
    assert (day1["age_0_5"], day1["age_12_plus"]) == (3, 17)
    assert (day1["gender_male"], day1["gender_female"]) == (11, 9)
    assert day1["gunshot_all"] == 3


def test_c_early_reads_one_column_per_violence_type():
    m = clinical.MAPPING_C_EARLY
    cells = {m["spec_medicine"]: 20, m["gender_male"]: 12, m["gunshot_all"]: 4,
             m["falls_all"]: 6, m["stab_wound_all"]: 2}
    sheet = _register("C_EARLY", 2023, 6, cells)
    out = clinical.extract_clinical_data(sheet, 2023, 6, "f.xlsx", logging.getLogger("t"))
    day1 = out.set_index("day").loc[1]
    assert (day1["gunshot_all"], day1["falls_all"], day1["stab_wound_all"]) == (4, 6, 2)
    assert "gunshot_male" not in out.columns


def test_extract_raises_the_guard_error_instead_of_returning_empty(monkeypatch):
    sheet = _register("C", 2024, 10, {35: 20})
    monkeypatch.setitem(clinical.MAPPINGS, "C", clinical.MAPPING_C_NO_SA)
    with pytest.raises(clinical.HeaderMismatchError):
        clinical.extract_clinical_data(sheet, 2024, 10, "f.xlsx", logging.getLogger("t"))


def test_upload_surfaces_the_guard_message(monkeypatch):
    from tests.fixtures.register_workbook import build_register
    raw = build_register(2024, 3, days=1)
    name = "Casualty_Daily_Register_2024_03.xlsx"

    def mismatch(sheet, year, month_, label, logger):
        raise clinical.HeaderMismatchError(
            f"{label}: the clinical columns do not match template C")

    monkeypatch.setattr(clinical, "extract_clinical_data", mismatch)
    with pytest.raises(TransformError) as e:
        month.transform_month(raw, name)
    assert e.value.public_message == f"{name}: the clinical columns do not match template C"
    assert e.value.__cause__ is None and e.value.__context__ is None


# --- per-type violence totals --------------------------------------------------

def _clin_rows(fields_by_day):
    rows = []
    for d, fields in fields_by_day.items():
        rows.append({"date": datetime(2023, 6, d), "year": 2023, "month": 6, "day": d,
                     "source_file": "f.xlsx",
                     **dict.fromkeys(clinical.ALL_CLINICAL_FIELDS, 0), **fields})
    return pd.DataFrame(rows)


def test_pure_clinical_keeps_one_total_per_violence_type():
    # Day 1 laid out as C_EARLY (one column per type), day 2 as C (sex split).
    combined = _clin_rows({1: {"gunshot_all": 4, "falls_all": 6},
                           2: {"gunshot_male": 1, "gunshot_female": 2, "falls_child": 3}})
    pure = assemble._pure_clinical(assemble._clinical_reasons_daily(combined)).set_index("date")
    assert pure.loc["2023-06-01", "total_gunshot"] == 4
    assert pure.loc["2023-06-01", "total_falls"] == 6
    assert pure.loc["2023-06-02", "total_gunshot"] == 3
    assert pure.loc["2023-06-02", "total_falls"] == 3
    # The split columns stay, the *_all columns and other aggregates still go.
    assert pure.loc["2023-06-02", "gunshot_female"] == 2
    assert not any(c.endswith("_all") for c in pure.columns)
    assert "total_trauma" not in pure.columns and "total_accidents" not in pure.columns


def test_critical_events_use_the_per_type_totals():
    g3 = pd.DataFrame({"total_gunshot": [4, 2], "gunshot_male": [0, 2],
                       "total_falls": [6, 0], "falls_male": [0, 0]})
    rows = {r["category"]: r["value"] for r in
            build_critical_events_by_horizon(g3, None, None, horizon="day")["rows"]}
    assert rows["Gunshot"] == 3.0 and rows["Falls"] == 3.0
    cats = {c["category"]: c["mean"] for c in task3.class_balance(g3)["categories"]}
    assert cats["Gunshot"] == 3.0 and cats["Falls"] == 3.0


def test_critical_events_fall_back_to_the_split_without_totals():
    g3 = pd.DataFrame({"gunshot_male": [1, 1], "gunshot_child": [1, 3]})
    cats = {c["category"]: c["mean"] for c in task3.class_balance(g3)["categories"]}
    assert cats == {"Gunshot": 3.0}
