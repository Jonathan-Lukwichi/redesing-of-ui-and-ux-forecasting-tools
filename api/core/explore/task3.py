"""
Task 3 — Critical-event classification (works on G3).

class_balance: for each critical-event category we compute its 90th percentile
on the daily series and report how many days exceed it. Surge-day rate per
category is the primary diagnostic for the binary classification target.
"""
from __future__ import annotations
from typing import Any

import numpy as np
import pandas as pd


EVENT_FAMILIES: dict[str, tuple[str, ...]] = {
    "Gunshot":          ("gunshot_male", "gunshot_female", "gunshot_child"),
    "Stab wound":       ("stab_wound_male", "stab_wound_female", "stab_wound_child"),
    "Common assault":   ("common_assault_male", "common_assault_female", "common_assault_child"),
    "Sexual assault":   ("sexual_assault_male", "sexual_assault_female", "sexual_assault_child"),
    "Domestic violence":("domestic_violence_male", "domestic_violence_female", "domestic_violence_child"),
    "Falls":            ("falls_male", "falls_female", "falls_child"),
    "Mob justice":      ("mob_justice_male", "mob_justice_female", "mob_justice_child"),
    "Accidents":        ("accident_mva", "accident_pva", "accident_train", "accident_mba"),
}


# The per-type total the transform writes for each violence family
# (core.datasets.VIOLENCE_TOTAL_COLUMNS): the type's single *_all column when
# above 0, else male + female + child. It is right in every register layout,
# while the male/female/child split above reads 0 before Aug 2024.
EVENT_TOTAL_COLUMN: dict[str, str] = {
    "Gunshot":           "total_gunshot",
    "Stab wound":        "total_stab_wound",
    "Common assault":    "total_common_assault",
    "Sexual assault":    "total_sexual_assault",
    "Domestic violence": "total_domestic_violence",
    "Falls":             "total_falls",
    "Mob justice":       "total_mob_justice",
}


def _row_total(df: pd.DataFrame, cols: tuple[str, ...]) -> pd.Series | None:
    present = [c for c in cols if c in df.columns]
    if not present:
        return None
    return df[present].apply(pd.to_numeric, errors="coerce").fillna(0).sum(axis=1)


def event_family_total(df: pd.DataFrame, label: str) -> pd.Series | None:
    """Daily count of one event family: its per-type total column when the
    table has it, else the sum of the family's columns (a clinical file
    uploaded without the totals)."""
    total = EVENT_TOTAL_COLUMN.get(label)
    if total is not None and total in df.columns:
        return pd.to_numeric(df[total], errors="coerce").fillna(0)
    return _row_total(df, EVENT_FAMILIES[label])


def class_balance(df: pd.DataFrame, percentile: int = 90) -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    total_days = int(len(df))
    for label in EVENT_FAMILIES:
        s = event_family_total(df, label)
        if s is None or s.dropna().empty:
            continue
        x = s.to_numpy()
        threshold = float(np.percentile(x, percentile))
        surge_days = int((x > threshold).sum())
        rate = round(surge_days / total_days * 100, 2) if total_days else 0.0
        rows.append({
            "category":    label,
            "threshold":   round(threshold, 2),
            "surge_days":  surge_days,
            "total_days":  total_days,
            "surge_rate":  rate,
            "mean":        round(float(x.mean()), 2),
            "max":         int(x.max()),
        })

    rows.sort(key=lambda r: r["surge_rate"], reverse=True)
    return {
        "available":  bool(rows),
        "percentile": percentile,
        "expected_rate_pct": round((100 - percentile), 2),
        "categories": rows,
    }
