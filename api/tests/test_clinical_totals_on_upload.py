"""Clinical CSVs without the total_<violence> columns still validate."""
import pandas as pd

from core.datasets import CLINICAL_DAILY, VIOLENCE_TOTAL_COLUMNS
from core.transform.clinical import fill_violence_totals
from routers.datasets import _validate


def _old_style_frame():
    cols = [c for c in CLINICAL_DAILY.expected_columns if c not in VIOLENCE_TOTAL_COLUMNS]
    df = pd.DataFrame(0, index=range(3), columns=cols)
    df["date"] = ["2024-01-01", "2024-01-02", "2024-01-03"]
    df.loc[0, ["gunshot_male", "gunshot_female", "gunshot_child"]] = [2, 1, 1]
    return df


def test_missing_totals_are_rebuilt_and_the_schema_passes():
    df = _old_style_frame()
    assert _validate(df, CLINICAL_DAILY)["schema_valid"] is False
    out = fill_violence_totals(df.copy())
    v = _validate(out, CLINICAL_DAILY)
    assert v["schema_valid"] is True and v["extra_columns"] == []
    assert out.loc[0, "total_gunshot"] == 4 and out.loc[1, "total_gunshot"] == 0


def test_all_column_wins_when_present():
    df = pd.DataFrame({"gunshot_all": [3, 0], "gunshot_male": [9, 2]})
    out = fill_violence_totals(df)
    assert list(out["total_gunshot"]) == [3, 2]


def test_existing_totals_are_left_alone():
    df = pd.DataFrame({"total_falls": [7], "falls_male": [1]})
    assert fill_violence_totals(df)["total_falls"].iloc[0] == 7
