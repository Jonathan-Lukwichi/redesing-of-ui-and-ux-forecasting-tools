"""Beds and overnight: the last patient-flow forecast.

The forecast is made by the pipeline's Forecast stage (core/pipeline/stages.py)
from the daily_flow table, and cached here. Like /api/forecast/last, the route
stays open: before a run it already says nothing is there, and every consumer
(the page, the assistant) reads this same materialised result.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, Optional

from fastapi import APIRouter

from core import data_version

router = APIRouter(prefix="/api/flow", tags=["flow"])

_LAST: Optional[Dict[str, Any]] = None


def remember(result: Dict[str, Any]) -> None:
    global _LAST
    _LAST = {"ran_at": datetime.now().isoformat(timespec="seconds"),
             "data_version": data_version.current(), "result": result}


def _clear() -> None:
    global _LAST
    _LAST = None


data_version.register("flow", _clear)

# Triage priority figures (core/triage_stats.py), made by the Analyse stage.
_TRIAGE: Optional[Dict[str, Any]] = None


def remember_triage(result: Dict[str, Any]) -> None:
    global _TRIAGE
    _TRIAGE = {"ran_at": datetime.now().isoformat(timespec="seconds"),
               "data_version": data_version.current(), "result": result}


def _clear_triage() -> None:
    global _TRIAGE
    _TRIAGE = None


data_version.register("triage", _clear_triage)


@router.get("/last")
async def last_run() -> Dict[str, Any]:
    """The last Beds and overnight forecast, exactly what the page shows."""
    if _LAST is None or not _LAST["result"].get("available"):
        reason = None if _LAST is None else _LAST["result"].get("reason")
        return {"available": False, "reason": reason}
    return {"available": True, **_LAST}


@router.get("/triage")
async def triage() -> Dict[str, Any]:
    """The last triage priority figures, exactly what the Explore page shows."""
    if _TRIAGE is None or not _TRIAGE["result"].get("available"):
        reason = None if _TRIAGE is None else _TRIAGE["result"].get("reason")
        return {"available": False, "reason": reason}
    return {"available": True, **_TRIAGE}
