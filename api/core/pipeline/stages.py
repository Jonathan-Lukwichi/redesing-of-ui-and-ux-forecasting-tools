"""The pipeline stages, in run order. Each takes no arguments, reads the
uploaded data from the registries, and returns a StageResult or raises
StageFailed with a plain-English reason.

Receipts and warnings name files, counts and months only: never a cell value
from a hospital file.
"""
from __future__ import annotations

import asyncio
import gc
import logging
from dataclasses import dataclass, field
from typing import Callable, Literal

import pandas as pd

from core import data_version, datasets, ops_derive, prepare_registry, registry
from core import optimization_engine as engine, simulation_data
from core.explore import findings
from core.pipeline import preflight, staging
from core.pipeline.consolidate import build_ops_daily
from core.transform.assemble import assemble, overlay, quality_checks

log = logging.getLogger("healthforecast.pipeline")

TRANSFORMED = preflight.TRANSFORMED
GROUP_IDS = ("g1", "g2", "g3", "g4")
OPS_IDS = ("inventory_items", "inventory_movements", "staff_list", "shift_log",
           "staffing_daily")
HOURLY_CLINICAL_NOTICE = (
    "Hourly clinical figures are each day's values repeated across its 24 hours, "
    "not counts measured hour by hour.")
EARLY_CLINICAL_NOTICE = (
    "Some clinical breakdowns read 0 before April 2023: the older registers kept "
    "them only in the *_all and total_* columns, which the transformation drops.")
_APRIL_2023 = (2023, 4)


@dataclass
class StageResult:
    receipt: str
    warnings: list[str] = field(default_factory=list)
    status: Literal["done", "skipped", "amber"] = "done"


class StageFailed(Exception):
    """A stage could not finish. The message is shown to the user as is."""

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


def _plural(n: int, word: str) -> str:
    return f"{n:,} {word}" + ("" if n == 1 else "s")


# --- 0. Check -----------------------------------------------------------------

def check() -> StageResult:
    r = preflight.run_checks()
    errors = [f"{i['file']}: {i['message']}" for i in r["issues"] if i["level"] == "error"]
    warnings = [f"{i['file']}: {i['message']}" for i in r["issues"]
                if i["level"] != "error"]
    if errors:
        raise StageFailed("The files are not ready. " + " ".join(errors))
    receipt = "Files present and consistent"
    if r["replaced_months"]:
        receipt += (f"; staged registers replace {_plural(len(r['replaced_months']), 'month')}"
                    f" of the uploaded history ({', '.join(r['replaced_months'])})")
    return StageResult(receipt, warnings)


# --- 1. Transform ---------------------------------------------------------------

def _clear_groups() -> None:
    for g in (*GROUP_IDS, "ops_daily"):
        prepare_registry.clear(g)


def _slot_metadata(sid: str, df: pd.DataFrame, signature: bytes) -> dict:
    # Imported lazily to avoid a circular import.
    from routers.datasets import _build_metadata
    meta = _build_metadata(datasets.get_schema(sid), df, TRANSFORMED, signature)
    meta["filename"] = TRANSFORMED   # the replaced-months rule in preflight reads this
    return meta


def transform() -> StageResult:
    # The checks have passed, so the inputs are about to change: drop the built
    # groups now, so a later failure leaves them absent, never half-replaced.
    _clear_groups()
    months = staging.months()
    if not months:
        return StageResult("No registers staged; the uploaded daily tables are used as "
                           "they are", status="skipped")
    new = assemble(months)
    tables = {sid: overlay(registry.get_df(sid), df) for sid, df in new.items()}
    del new
    daily = tables["daily_arrival"]
    if daily.empty or pd.to_numeric(daily["total_daily_arrivals"]).sum() <= 0:
        raise StageFailed("No arrivals remain after the transform, so the run stopped. "
                          "Upload registers that record arrivals.")

    signature = "".join(m.sha256 for m in months).encode()
    for sid, df in tables.items():
        registry.put(sid, df, _slot_metadata(sid, df, signature))
    warnings = quality_checks(tables)
    if not tables["clinical_hourly"].empty:
        warnings.append(HOURLY_CLINICAL_NOTICE)
    if any((m.year, m.month) < _APRIL_2023 for m in months):
        warnings.append(EARLY_CLINICAL_NOTICE)
    staging.mark_applied()

    arrivals = sum(int(m.receipt["arrivals"]) for m in months)
    return StageResult(f"{_plural(len(months), 'month')}, {arrivals:,} arrivals, "
                       "no patient identifiers kept", warnings)


# --- 2. Operations ------------------------------------------------------------

def operations() -> StageResult:
    frames = {sid: registry.get_df(sid) for sid in OPS_IDS}
    missing = [sid for sid, df in frames.items() if df is None]
    if missing:
        raise StageFailed(f"Missing operations files: {', '.join(missing)}.")
    items, staff = frames["inventory_items"], frames["staff_list"]
    try:
        derived = ops_derive.derive(items, frames["inventory_movements"], staff,
                                    frames["shift_log"], frames["staffing_daily"])
    except ValueError as e:   # the messages name the file, never a cell value
        raise StageFailed(str(e)) from None
    origin = ops_derive.origin_of(items, staff)
    simulation_data.publish(derived, origin, posts=len(staff))
    days = int(derived["supply_panel.csv"]["date"].nunique())
    active = len(derived["staff_members.csv"])
    return StageResult(f"{_plural(len(items), 'item')}, {active:,} active staff of "
                       f"{_plural(len(staff), 'post')}, {_plural(days, 'day')} of stock "
                       "movements")


# --- 3. Consolidate -----------------------------------------------------------

def _build_failure(group: str, exc) -> str:
    detail = getattr(exc, "detail", None)
    if isinstance(detail, dict) and detail.get("error") == "missing_sources":
        return detail["message"]
    # Other join errors may quote data, so only the group is named.
    return f"Could not build {group.upper()} from the uploaded files."


def consolidate() -> StageResult:
    try:
        return _consolidate()
    except BaseException:
        _clear_groups()   # groups built before the failure go too: none half-replaced
        raise


def _consolidate() -> StageResult:
    # Imported lazily to avoid a circular import.
    from fastapi import HTTPException
    from routers.prepare import BuildRequest, build

    rows = {}
    for g in GROUP_IDS:
        try:
            meta = asyncio.run(build(BuildRequest(group=g)))
        except HTTPException as e:
            raise StageFailed(_build_failure(g, e)) from None
        rows[g] = int(meta["rows"])
        del meta
        gc.collect()

    df = build_ops_daily(prepare_registry.get_df("g1"), registry.get_df("staffing_daily"),
                         registry.get_df("inventory_movements"),
                         registry.get_df("inventory_items"))
    dates = pd.to_datetime(df["date"])
    prepare_registry.put("ops_daily", df, {
        "id": "ops_daily", "label": "Daily operations", "grain": "daily",
        "rows": int(len(df)), "columns": list(df.columns), "n_columns": int(df.shape[1]),
        "date_range": ({"start": str(dates.min().date()), "end": str(dates.max().date())}
                       if len(df) else None),
    })
    groups = ", ".join(f"{g.upper()} {_plural(n, 'row')}" for g, n in rows.items())
    receipt = f"{groups}; daily operations {_plural(len(df), 'day')}"
    if df.empty:
        return StageResult(receipt, ["The arrivals, staffing and stock movement files share "
                                     "no dates, so the daily operations table is empty."],
                           status="amber")
    return StageResult(receipt)


# --- 4. Analyse ---------------------------------------------------------------

def analyse_staff() -> StageResult:
    # Imported lazily to avoid a circular import.
    from fastapi import HTTPException
    from routers import staff

    try:
        out = asyncio.run(staff.overview())
    except HTTPException:
        raise StageFailed("The staff tables are missing, so there is no staffing "
                          "overview.") from None
    return StageResult(f"{out['n_active_staff']} active staff over {out['days_covered']} days")


def analyse_supply() -> StageResult:
    # Imported lazily to avoid a circular import.
    from fastapi import HTTPException
    from routers import supply

    try:
        out = asyncio.run(supply.overview())
    except HTTPException:
        raise StageFailed("The stock tables are missing, so there is no supply "
                          "overview.") from None
    return StageResult(f"{out['n_items']} items, {out['items_at_risk']} at risk of stockout")


def analyse_stage() -> StageResult:
    """All three areas: arrivals, staff, supply."""
    arrivals = analyse_arrivals()
    staff_part = analyse_staff()
    supply_part = analyse_supply()
    parts = (staff_part, supply_part, arrivals)
    triage_note = _triage_stats()
    return StageResult("; ".join(p.receipt for p in parts) + triage_note,
                       [w for p in parts for w in p.warnings],
                       "amber" if any(p.status == "amber" for p in parts) else "done")


def _triage_stats() -> str:
    """Triage priority figures for Explore, when the run's flow table has the
    triage columns. Never fails the Analyse stage."""
    from core import triage_stats
    from routers import flow

    table = registry.get_df("daily_flow")
    try:
        res = triage_stats.compute(table)
    except Exception as e:  # noqa: BLE001 - optional section; log the type only
        log.warning("triage figures failed: %s", type(e).__name__)
        res = {"available": False, "reason": "failed"}
    finally:
        del table
    flow.remember_triage(res)
    return "; triage priority mix" if res.get("available") else ""


def analyse_arrivals() -> StageResult:
    f = findings.run_findings()
    m = findings.run_metrics("all")
    receipt = f"{f['count']} findings, {m['count']} metrics"
    codes = sorted(set(f["failed_codes"]) | set(m["failed_codes"]))   # this run only
    if not codes:
        return StageResult(receipt)
    return StageResult(receipt, [f"Some analyses did not finish ({', '.join(codes)}); "
                                 "the rest are shown."], status="amber")


# --- 5. Forecast --------------------------------------------------------------

PIPELINE_MODEL = "ml"
PIPELINE_HORIZON = 7
WEEKLY_SPECIALTIES = ("Maternity", "Psychiatry")
WEEKLY_HORIZON = 4


def _forecast_failure(exc) -> str:
    detail = getattr(exc, "detail", None)
    if isinstance(detail, dict) and detail.get("error") == "g1_not_merged":
        return "There is no daily demand group (G1) to forecast from."
    if getattr(exc, "status_code", None) == 422:
        return "Too little arrivals history to forecast: at least 30 days are needed."
    # Other engine errors may quote data, so only the target is named.
    return "The Total ED forecast could not be fitted to the uploaded arrivals."


def forecast_stage() -> StageResult:
    # Imported lazily to avoid a circular import.
    from fastapi import HTTPException
    from routers import forecast, optimization

    try:
        s, _weekly = forecast._series_for("g1", None)
        # Backtest first: the forecast then finds it and sizes its error with it.
        validation = forecast.compute_validation(
            forecast._training_window(s, False), PIPELINE_MODEL, PIPELINE_HORIZON)
        res = forecast.compute_total(PIPELINE_MODEL, PIPELINE_HORIZON)
    except HTTPException as e:
        raise StageFailed(_forecast_failure(e)) from None
    forecast._remember_run("total", res)
    optimization._FC_CACHE[(PIPELINE_MODEL, "open")] = optimization.week_forecast_from_result(
        res, PIPELINE_MODEL)
    del s
    gc.collect()

    done, absent, failed = _specialty_forecasts(forecast)
    receipt = f"Total ED: {PIPELINE_HORIZON}-day forecast from {res['forecast_start']}, "
    warnings: list[str] = []
    status = "done"
    if validation is not None and res.get("validated"):
        receipt += f"backtested on {_plural(int(validation['n_folds']), 'rolling origin')}"
    else:
        receipt += "not backtested, so plans use the model's one-step error"
        warnings.append("The Total ED forecast was not backtested: rolling-origin validation "
                        "needs at least 90 days of training data plus one full horizon.")
        status = "amber"
    receipt += f"; {len(done)} {'specialty' if len(done) == 1 else 'specialties'} forecast"
    weekly = [n for n in done if n in WEEKLY_SPECIALTIES]
    if weekly:
        receipt += f" ({' and '.join(weekly)} by week)"
    if absent:
        warnings.append(f"Not in the clinical file, so not forecast: {', '.join(absent)}.")
        status = "amber"
    if failed:
        warnings.append(f"Could not be forecast from the uploaded data: {', '.join(failed)}.")
        status = "amber"
    flow_note, flow_warning = _flow_forecast()
    receipt += flow_note
    if flow_warning:
        warnings.append(flow_warning)
        status = "amber"
    return StageResult(receipt, warnings, status)


def _flow_forecast() -> tuple[str, str | None]:
    """Beds and overnight: forecast the patient-flow counts when the run has
    them. Never fails the Forecast stage: a run without flow counts simply has
    nothing to show on that page."""
    from core import flow_forecast
    from routers import flow

    table = registry.get_df("daily_flow")
    if table is None or table.empty:
        flow.remember({"available": False, "reason": "no_flow_data"})
        return "", None
    try:
        res = flow_forecast.compute(table)
    except Exception as e:  # noqa: BLE001 - optional view; log the type only
        log.warning("flow forecast failed: %s", type(e).__name__)
        flow.remember({"available": False, "reason": "failed"})
        return "", "The overnight and ward-admission forecast could not be made from this data."
    finally:
        del table
        gc.collect()
    flow.remember(res)
    if not res.get("available"):
        return "", "Too few recorded days to forecast overnight patients or ward admissions."
    names = [s["label"].lower() for s in res["series"]]
    note = f"; {' and '.join([', '.join(names[:-1]), names[-1]] if len(names) > 1 else names)} forecast"
    skipped = res.get("skipped") or []
    warning = (f"Not forecast: {', '.join(s['label'].lower() for s in skipped)}." if skipped else None)
    return note, warning


def _specialty_forecasts(forecast) -> tuple[list[str], list[str], list[str]]:
    """Each specialty into its own keyed store, never the Total ED /last."""
    g3 = prepare_registry.get_df("g3")
    columns = set(g3.columns) if g3 is not None else set()
    del g3
    done, absent, failed = [], [], []
    for name, col in forecast.SPECIALTY_COLUMN.items():
        if col not in columns:
            absent.append(name)
            continue
        weekly = name in WEEKLY_SPECIALTIES
        try:
            res = forecast.compute_specialty(
                name, PIPELINE_MODEL, WEEKLY_HORIZON if weekly else PIPELINE_HORIZON,
                "weekly" if weekly else "daily")
        except Exception:  # noqa: BLE001 - one specialty never stops the rest
            failed.append(name)
            continue
        res["data_version"] = data_version.current()
        forecast._LAST_SPECIALTY[name] = res
        done.append(name)
    return done, absent, failed


# --- 6. Optimise --------------------------------------------------------------

POLICY_NOTICE = ("Tuned reorder settings were reset because the data changed. "
                 "Re-tune on the Optimization page.")


def recommended_family(comparison: dict | None) -> str | None:
    """The deployable family with the lowest simulated total cost. Naive and
    oracle are benchmarks, so they are never candidates; None if no deployable
    family was compared."""
    policies = (comparison or {}).get("policies") or {}
    costs = {p: float(v["total_cost_mean"]) for p, v in policies.items()
             if p in engine.DEPLOYABLE_POLICIES and v.get("total_cost_mean") is not None}
    return min(costs, key=costs.get) if costs else None


def _plan_failure(exc) -> str:
    detail = getattr(exc, "detail", None)
    if isinstance(detail, dict) and detail.get("error") == "g1_not_merged":
        return ("There is no daily demand group (G1), so there is no forecast to plan "
                "from. The run never plans from built-in example data instead.")
    if isinstance(detail, dict) and detail.get("error") == "simulation_missing":
        return "The staff or stock tables are missing, so no plan was made."
    return "The roster and supply plan could not be built from the forecast."


def optimise_stage() -> StageResult:
    # Imported lazily to avoid a circular import.
    from fastapi import HTTPException
    from routers import optimization, staff, supply

    try:
        plan = optimization.run_for_pipeline(PIPELINE_MODEL)
    except HTTPException as e:
        raise StageFailed(_plan_failure(e)) from None
    except engine.RosterSolveError as e:
        raise StageFailed(str(e)) from None
    except ValueError:   # the live forecast had no days
        raise StageFailed("The forecast has no days to plan from.") from None
    gc.collect()
    # The evidence ladders, through the route functions so their /last caches fill.
    comparison = asyncio.run(supply.supply_compare_demo())
    gc.collect()
    ladder = asyncio.run(staff.staff_strategy_compare_demo())

    state = engine.get_policy_state()
    adopted = engine.DEPLOYABLE_POLICIES[state["policy"]]["label"]
    week = (plan.get("forecast") or {}).get("week_starting")
    kpis = (plan.get("supply") or {}).get("kpis") or {}
    receipt = (f"Lawful roster for the week from {week}; supply plan under the adopted "
               f"family, {adopted}, with {kpis.get('items_to_order', 0)} of "
               f"{_plural(int(kpis.get('items_total', 0)), 'item')} to order")
    rec = recommended_family(comparison)
    if rec is None:
        receipt += "; no recommendation, because no deployable family was compared"
    elif rec == state["policy"]:
        receipt += f"; the evidence recommends {adopted}, the adopted family"
    else:
        receipt += (f"; the evidence recommends {engine.DEPLOYABLE_POLICIES[rec]['label']}, "
                    f"while {adopted} stays adopted until changed on the Optimization page")
    n = len(ladder.get("strategies") or {})
    receipt += (f"; {n} rostering {'strategy' if n == 1 else 'strategies'} compared, "
                "and only the lawful roster is deployed")
    warnings = [POLICY_NOTICE] if engine.tuned_was_reset() else []
    status = "done"
    if (plan.get("staff") or {}).get("proven_optimal") is False:
        warnings.append("The roster solver reached its time limit, so the roster is lawful "
                        "but may not be the cheapest one.")
        status = "amber"
    return StageResult(receipt, warnings, status)


# --- 7. Recommend -------------------------------------------------------------

NEEDS_AI_KEY = "Recommendations need an AI key"


def recommend_stage() -> StageResult:
    """Rebuild the stored Action Center list from the run's own results. It is the
    one stage that needs an AI provider, so every way it can not finish ends amber:
    stages 1 to 6 stand alone and the run still completes."""
    from ai import config, telemetry, actions

    if not config.configured():
        return StageResult(NEEDS_AI_KEY, status="amber")
    if telemetry.over_budget():
        return StageResult("Recommendations were not rebuilt: the assistant's daily "
                           "budget is reached.", status="amber")
    try:
        out = actions.build_and_store()
    except Exception as e:  # noqa: BLE001 - provider errors can carry request text
        log.warning("pipeline: recommendations failed (%s)", type(e).__name__)
        return StageResult("Recommendations could not be rebuilt; the Action Center "
                           "will build them on demand.",
                           ["The AI provider did not return a usable list."], "amber")
    n = len(out.get("actions") or [])
    if n == 0:
        # Stored all the same, so the page shows when it was built.
        return StageResult("The AI returned no recommendations. Run again to rebuild them.",
                           status="amber")
    return StageResult(f"{_plural(n, 'recommendation')} rebuilt from this run's forecast, "
                       "roster and supply plan")


# Run order.
STAGES: list[tuple[str, str, Callable[[], StageResult]]] = [
    ("check", "Check", check),
    ("transform", "Transform", transform),
    ("operations", "Operations", operations),
    ("consolidate", "Consolidate", consolidate),
    ("analyse", "Analyse", analyse_stage),
    ("forecast", "Forecast", forecast_stage),
    ("optimise", "Optimise", optimise_stage),
    ("recommend", "Recommend", recommend_stage),
]

# Steps the assistant can run on their own, beyond the pipeline's run order.
EXTRA_STAGES: list[tuple[str, str, Callable[[], StageResult]]] = [
    ("analyse_arrivals", "Analyse arrivals", analyse_arrivals),
    ("analyse_staff", "Analyse staff", analyse_staff),
    ("analyse_supply", "Analyse supply", analyse_supply),
]


def stage_entry(stage_id: str) -> tuple[str, str, Callable[[], StageResult]]:
    """The (id, label, function) for a stage: the pipeline first, then the extras.
    STAGES is read at call time so tests that patch it are honoured."""
    for entry in (*STAGES, *EXTRA_STAGES):
        if entry[0] == stage_id:
            return entry
    raise ValueError(f"Unknown stage: {stage_id}")


# Which ready steps a stage leaves behind.
PRODUCES = {
    "analyse": ("arrivals", "staff", "supply"),
    "analyse_arrivals": ("arrivals",),
    "analyse_staff": ("staff",),
    "analyse_supply": ("supply",),
    "forecast": ("forecast",),
    "optimise": ("optimise",),
    "recommend": ("recommend",),
}

# The data_version clearers a step runs before it starts, so only what it owns
# is forgotten (re-optimising keeps the tuned reorder settings).
CLEARS = {
    "forecast": ("forecast", "optimization", "flow"),
    "optimise": ("optimization_plan", "staff", "supply"),
    "recommend": ("actions",),
}

# The preparation stages a step may need to have run first.
PREP_STAGE_IDS = ("transform", "operations", "consolidate")
