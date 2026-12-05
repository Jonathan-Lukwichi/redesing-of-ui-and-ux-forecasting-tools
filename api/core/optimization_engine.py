"""Forecast-driven operations optimization (the Optimization page).

This is the PRESCRIPTIVE counterpart to the descriptive Staff/Supply planner
pages. It takes next week's demand forecast and computes:

  1. The cheapest LAWFUL nurse roster that covers the forecast — a binary
     integer programme solved
     with PuLP/CBC (Chapter 3 §3.5.7). Demand per shift d_s is disaggregated
     from the daily forecast (§3.5.8); the 45h BCEA cap is enforced as a HARD
     constraint, so any demand that cannot be met lawfully shows up as an
     `unfilled` (locum) shortfall rather than as illegal overtime. That gap is
     the honest, forward-looking version of the Staff page's lawful-coverage
     story.

  2. A forecast-scaled (s,S) reorder plan for inventory — projected consumption
     is scaled by the forecast's demand factor, then each item gets a reorder
     point s = d·L + Zσ√L and an order-up-to level S; what to order this week is
     S − on_hand for any item at/under its reorder point.

Both halves are compared against a naive baseline (flat peak-padded staffing /
do-nothing inventory) so the page can show how much the forecast-driven plan
improves operations. The most recent solution is cached in-process so the
Action Center can rank actions from it without re-solving.
"""
from __future__ import annotations
import math
import time
from datetime import datetime
from typing import Any, Optional

import numpy as np
from core import data_version
from pulp import (
    LpProblem, LpVariable, LpMinimize, lpSum, LpInteger, LpBinary,
    LpStatus, PULP_CBC_CMD, value as lp_value,
    LpSolutionOptimal, LpSolutionIntegerFeasible,
)

ROSTER_TIME_LIMIT_S = 30


class RosterSolveError(RuntimeError):
    """The roster solver returned no usable roster (for example, the time
    limit ran out before it found any). Decoding would read every empty
    variable as 0 and report the whole week as unfilled, so callers must
    show an error instead of a plan."""

# ── Constants (Chapter 3 §3.5.8 / Chapter 5 §5.4) ────────────────────────────
SHIFTS = ["Day", "Evening", "Night"]
SHIFT_SHARE = {"Day": 0.41, "Evening": 0.41, "Night": 0.18}   # Ch5 §5.4
NURSE_RATIO = {"Day": 4, "Evening": 5, "Night": 6}            # NDoH norms
SHIFT_HOURS = 12.0
LEGAL_WEEKLY_HOURS = 45.0                                     # BCEA s9
MIN_REST_HOURS = 12.0                                         # BCEA s15(1)(a)
# Shift start times (hours after midnight), as in the dissertation's roster code.
SHIFT_START = {"Day": 6.0, "Evening": 14.0, "Night": 22.0}
# Shift pairs (s on day d, s2 on day d+1) leaving less than MIN_REST_HOURS
# between the end of s and the start of s2; these may not both be worked.
REST_FORBIDDEN = [(s, s2) for s in SHIFTS for s2 in SHIFTS
                  if SHIFT_START[s2] + 24.0 - (SHIFT_START[s] + SHIFT_HOURS) < MIN_REST_HOURS]
WORK_YEAR_HOURS = 2080.0                                      # 52w × 40h
DEFAULT_SIGMA_EPS = 9.35                                      # XGBoost residual SD
DAY_ABBR = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]

# Service-level z-scores for the (s,S) safety stock.
_Z = {0.90: 1.282, 0.91: 1.341, 0.92: 1.405, 0.93: 1.476, 0.94: 1.555,
      0.95: 1.645, 0.96: 1.751, 0.97: 1.881, 0.98: 2.054, 0.99: 2.326}


def _z_for(sl: float) -> float:
    return _Z[min(_Z, key=lambda k: abs(k - sl))]


# Last solution, kept for /last and the Action Center. Staff and supply can be
# run independently (each button on the page), so we accumulate the halves.
_LAST: dict[str, Any] = {"forecast": None, "staff": None, "supply": None,
                          "impact": None, "meta": None}


def get_last() -> dict[str, Any] | None:
    if _LAST.get("staff") is None and _LAST.get("supply") is None:
        return None
    return _LAST


def _build_impact() -> dict[str, Any]:
    """Assemble the headline impact (incl. combined saving) from whichever
    halves have been solved."""
    st = _LAST.get("staff") or {}
    sup = _LAST.get("supply") or {}
    sc = st.get("cost") or {}
    uc = sup.get("cost") or {}
    sk = st.get("kpis") or {}
    uk = sup.get("kpis") or {}
    # Reconcile to a common ANNUAL basis: staff savings are weekly (×52), supply
    # savings are already annualised by the Monte-Carlo horizon.
    staff_annual = sc.get("saving_annual_zar") or 0
    supply_annual = uc.get("saving_zar") or 0
    return {
        "staff_cost": sc,
        "supply_cost": uc,
        "total_saving_annual_zar": round(staff_annual + supply_annual, 0),
        "staff_saving_weekly_zar": sc.get("saving_zar") or 0,
        "staff_saving_annual_zar": staff_annual,
        "supply_saving_annual_zar": supply_annual,
        # The honest figure: measured against what the department spends today,
        # not against a textbook baseline chosen to lose.
        "staff_vs_current_annual_zar": ((st.get("current_practice") or {})
                                        .get("saving_vs_current_annual_zar")),
        "staff_vs_current_comparable": ((st.get("current_practice") or {}).get("comparable")),
        "supply_vs_current_annual_zar": ((sup.get("current_practice") or {})
                                         .get("saving_vs_current_zar")),
        "supply_saving_range_zar": [uc.get("saving_low_zar"), uc.get("saving_high_zar")],
        "lawful_coverage_pct": sk.get("lawful_coverage_pct"),
        "staffing_shortfall": sk.get("staffing_shortfall"),
        "locum_hours": sk.get("locum_hours"),
        "items_to_order": uk.get("items_to_order"),
        "order_cost_zar": uk.get("order_cost_zar"),
        "stockout_risk_addressed_zar": uk.get("stockout_risk_addressed_zar"),
        "forecast_factor": sup.get("forecast_factor"),
    }


# ── Staff: per-shift demand from the forecast (§3.5.8) ───────────────────────
def _shift_demand(daily_total: list[float], kappa: float, sigma_eps: float) -> dict:
    """d_s for each (day_index, shift), as in the dissertation (Chapter 3,
    Algorithm "Workforce Scheduling Integer Programme Construction", and the
    Chapter 7 roster code).

    Each shift gets its share of the daily forecast plus a safety buffer of
    κ·σ·√share patients, the SD of the shift's share of a daily error σ when
    arrivals within the day are independent. The buffer is added to every
    shift on purpose (Chapter 3: an idle rostered hour costs the base rate, a
    short shift costs the locum premium). Patients are converted to nurses by
    the NDoH shift ratio."""
    d_s: dict[tuple[int, str], int] = {}
    for di, total in enumerate(daily_total):
        for sh in SHIFTS:
            arrivals = float(total) * SHIFT_SHARE[sh]
            buffer = kappa * sigma_eps * math.sqrt(SHIFT_SHARE[sh])
            d_s[(di, sh)] = max(1, math.ceil((arrivals + buffer) / NURSE_RATIO[sh]))
    return d_s


# Demand levels must match before a recorded cost can be compared to a plan:
# rostering for 120 arrivals a day and spending for 69 is a difference in
# workload, not in policy. Outside this band the comparison is withheld.
_COMPARABLE_DEMAND_BAND = (0.85, 1.18)


def _staff_current_practice(weekly_cost, observed_arrivals, planned_arrivals,
                            planned_cost, lawful_coverage):
    """The department's RECORDED weekly staffing spend, next to this plan.

    Emits a saving only when the recorded history was worked at a comparable
    demand level. Otherwise it reports both figures and says plainly why they
    cannot be differenced."""
    if not weekly_cost:
        return None
    out = {
        "weekly_zar": round(float(weekly_cost), 0),
        "annual_zar": round(float(weekly_cost) * 52, 0),
        "planned_weekly_zar": round(float(planned_cost), 0),
        "observed_mean_arrivals": (round(float(observed_arrivals), 1)
                                   if observed_arrivals else None),
        "planned_mean_arrivals": round(float(planned_arrivals), 1),
        "note": ("Mean recorded weekly staffing spend (own payroll plus agency) over "
                 "the observed history. Measured under a different roster, so it is a "
                 "reference point rather than a controlled comparison."),
    }
    if not observed_arrivals or observed_arrivals <= 0:
        out["comparable"] = False
        out["not_comparable_reason"] = "The observed demand level is unknown."
        return out

    ratio = float(planned_arrivals) / float(observed_arrivals)
    out["demand_ratio"] = round(ratio, 2)
    lo, hi = _COMPARABLE_DEMAND_BAND
    if not (lo <= ratio <= hi):
        out["comparable"] = False
        out["not_comparable_reason"] = (
            f"This plan plans for {planned_arrivals:.0f} arrivals a day; the recorded "
            f"spend was worked at {observed_arrivals:.0f} a day ({ratio:.2f}x). The "
            "difference is workload, not roster policy, so the two costs are shown "
            "side by side rather than subtracted.")
        return out

    out["comparable"] = True
    delta = float(weekly_cost) - float(planned_cost)
    out["saving_vs_current_weekly_zar"] = round(delta, 0)
    out["saving_vs_current_annual_zar"] = round(delta * 52, 0)
    if delta < 0:
        out["interpretation"] = (
            f"Covering the forecast lawfully costs R{abs(delta):,.0f} a week MORE than "
            f"current spend. That gap is the price of reaching {lawful_coverage:.0f}% "
            "lawful coverage, not an overrun — today's lower spend buys less coverage.")
    else:
        out["interpretation"] = (
            f"The plan reaches {lawful_coverage:.0f}% lawful coverage for "
            f"R{delta:,.0f} a week less than current spend.")
    return out


def _flat_baseline(level: float, d_s: dict, dates: list[str], staff: list[dict],
                   kappa: float, sigma_eps: float, locum_shift_cost: float) -> dict:
    """Cost of the no-forecast roster (dissertation, Chapter 7): the same
    lawful roster solved for a flat `level` arrivals every day, then faced
    with the forecast demand `d_s`. It pays for its own rostered shifts, and
    each slot where demand exceeds what it rostered is covered by locum."""
    flat = solve_staff([level] * len(dates), dates, staff, kappa=kappa,
                       sigma_eps=sigma_eps, _with_baselines=False)
    planned = flat["_slot_assigned"]
    locum_slots = sum(max(0, need - planned[k]) for k, need in d_s.items())
    return {"level": level, "payroll": flat["_payroll"], "locum_slots": locum_slots,
            "cost": flat["_payroll"] + locum_slots * locum_shift_cost}


def solve_staff(
    daily_total: list[float],
    dates: list[str],
    staff: list[dict],
    kappa: float = 1.65,
    sigma_eps: float = DEFAULT_SIGMA_EPS,
    weekly_budget_zar: Optional[float] = None,
    current_weekly_cost_zar: Optional[float] = None,
    current_mean_arrivals: Optional[float] = None,
    stale_mean: Optional[float] = None,
    _with_baselines: bool = True,
) -> dict[str, Any]:
    """Build and solve the Chapter 3 §3.5.7 binary IP with PuLP/CBC.

    Decision x[i, d, s] ∈ {0,1}: nurse i works shift s on day d. Demand coverage
    is softened with an integer `unfilled[d,s]` slack priced at a locum rate, so
    the problem is always feasible — the slack quantifies the lawful shortfall.

    The objective is lexicographic over normalised terms: coverage first, then
    the optional weekly budget, then even spread across shifts, then the skills
    mix, and finally payroll cost as the tie-breaker. So the result is the
    CHEAPEST roster among those that cover the forecast demand best while
    staying lawful — not a cost minimum traded off against coverage.
    """
    t0 = time.perf_counter()
    n_days = len(daily_total)
    day_idx = list(range(n_days))

    hourly = {s["staff_id"]: (float(s["annual_salary_zar"]) / WORK_YEAR_HOURS) for s in staff}
    shift_cost = {sid: hr * SHIFT_HOURS for sid, hr in hourly.items()}
    max_hourly = max(hourly.values()) if hourly else 200.0
    locum_shift_cost = max_hourly * 1.8 * SHIFT_HOURS   # agency premium ~1.8×
    pns = [s["staff_id"] for s in staff if s["category"] == "Professional Nurse"]

    d_s = _shift_demand(daily_total, kappa, sigma_eps)

    prob = LpProblem("WorkforceScheduling", LpMinimize)
    x = {(s["staff_id"], d, sh): LpVariable(f"x_{s['staff_id']}_{d}_{sh}", cat=LpBinary)
         for s in staff for d in day_idx for sh in SHIFTS}
    unfilled = {(d, sh): LpVariable(f"u_{d}_{sh}", lowBound=0, cat=LpInteger)
                for d in day_idx for sh in SHIFTS}
    # Skills-mix slack: shortfall of Professional Nurses on a shift (softened so
    # the PN-on-every-shift rule can never force infeasibility).
    pn_short = {(d, sh): LpVariable(f"pn_{d}_{sh}", lowBound=0, cat=LpInteger)
                for d in day_idx for sh in SHIFTS} if pns else {}
    # Balance variable: the minimum coverage FRACTION achieved across all shifts.
    # Maximising it spreads the limited nurses evenly instead of dumping them on
    # one shift (a plain min-cost LP goes to a lop-sided corner solution).
    min_cov = LpVariable("min_cov", lowBound=0, upBound=1)
    # Budget overrun slack (ZAR above the weekly cap). Soft, so a cap that is
    # too tight reports the overrun instead of making the problem infeasible.
    over_budget = LpVariable("over_budget", lowBound=0)

    # ── Objective ────────────────────────────────────────────────────────────
    # Every term is NORMALISED to roughly [0, 1] before weighting, so the
    # lexicographic ordering is carried by the weights alone and CBC never has
    # to compare a rand figure against a headcount. Priority order:
    #   1. coverage      — minimise locum-covered shortfall             (1e6)
    #   2. skills mix    — minimise shifts without a Professional Nurse (1e4)
    #   3. balance       — maximise the worst shift's coverage          (1e2)
    #   4. budget        — minimise spend above the weekly cap          (1e1)
    #   5. cost          — minimise own payroll, the final tie-breaker  (1e0)
    #
    # Clinical safety outranks money on purpose: the skills-mix rule sits ABOVE
    # the budget, so a cap that cannot be met lawfully is reported as an overrun
    # rather than silently met by taking the Professional Nurse off a shift.
    #
    # Tier 5 is what makes the roster genuinely cost-minimal: among all rosters
    # that cover equally, meet the skills mix equally, spread equally and sit
    # equally against the budget, the solver now prefers the cheapest one.
    # Without it the payroll reported below was whatever CBC branched into.
    total_demand = sum(d_s.values()) or 1
    n_slots = max(1, n_days * len(SHIFTS))
    cost_scale = sum(shift_cost.values()) * n_days or 1.0   # upper bound on payroll

    payroll_expr = lpSum(shift_cost[s["staff_id"]] * x[(s["staff_id"], d, sh)]
                         for s in staff for d in day_idx for sh in SHIFTS)
    unfilled_expr = lpSum(unfilled[(d, sh)] for d in day_idx for sh in SHIFTS)

    prob += (1e6 * (unfilled_expr / total_demand)
             + 1e4 * (lpSum(pn_short.values()) / n_slots)
             - 1e2 * min_cov
             + 1e1 * (over_budget / cost_scale)
             + 1e0 * (payroll_expr / cost_scale))

    # Weekly budget (optional): own payroll + the locum the shortfall implies
    # must stay under the cap, or the overrun is reported. Charging locum here
    # stops the solver from "saving" money by leaving shifts unfilled.
    if weekly_budget_zar is not None and float(weekly_budget_zar) > 0:
        prob += (payroll_expr + locum_shift_cost * unfilled_expr
                 <= float(weekly_budget_zar) + over_budget)
    else:
        prob += over_budget == 0

    # Demand coverage (soft via the locum slack).
    for d in day_idx:
        for sh in SHIFTS:
            covered = lpSum(x[(s["staff_id"], d, sh)] for s in staff)
            prob += covered + unfilled[(d, sh)] >= d_s[(d, sh)]
            # Every shift must reach at least the common min-coverage fraction.
            prob += covered >= min_cov * d_s[(d, sh)]

    # 45-hour weekly cap — HARD (the lawful constraint; BCEA s9).
    for s in staff:
        prob += lpSum(x[(s["staff_id"], d, sh)] * SHIFT_HOURS
                      for d in day_idx for sh in SHIFTS) <= LEGAL_WEEKLY_HOURS

    # At most one shift per nurse per day.
    for s in staff:
        for d in day_idx:
            prob += lpSum(x[(s["staff_id"], d, sh)] for sh in SHIFTS) <= 1

    # 12-hour rest (BCEA s15(1)(a)): no pair of shifts on consecutive days
    # that leaves less than twelve hours between them (REST_FORBIDDEN).
    for s in staff:
        for d in day_idx[:-1]:
            for sh, sh2 in REST_FORBIDDEN:
                prob += x[(s["staff_id"], d, sh)] + x[(s["staff_id"], d + 1, sh2)] <= 1

    # Skills mix: at least one Professional Nurse on every shift (softened).
    if pns:
        for d in day_idx:
            for sh in SHIFTS:
                prob += (lpSum(x[(p, d, sh)] for p in pns) + pn_short[(d, sh)] >= 1)

    solver = PULP_CBC_CMD(msg=0, timeLimit=ROSTER_TIME_LIMIT_S)
    prob.solve(solver)
    status = LpStatus[prob.status]
    # PuLP reports "Optimal" even when CBC stopped at the time limit with a
    # merely feasible roster; sol_status tells the two apart.
    if prob.sol_status not in (LpSolutionOptimal, LpSolutionIntegerFeasible):
        raise RosterSolveError(
            f"The roster solver found no roster within {ROSTER_TIME_LIMIT_S} s "
            f"(solver status: {status}).")
    proven_optimal = prob.sol_status == LpSolutionOptimal

    # ── Decode ───────────────────────────────────────────────────────────────
    assigned = {(s["staff_id"], d, sh): int(round(lp_value(x[(s["staff_id"], d, sh)]) or 0))
                for s in staff for d in day_idx for sh in SHIFTS}

    per_day = []
    total_required = total_assigned = total_unfilled = 0
    for d in day_idx:
        req = sum(d_s[(d, sh)] for sh in SHIFTS)
        asg = sum(assigned[(s["staff_id"], d, sh)] for s in staff for sh in SHIFTS)
        unf = sum(int(round(lp_value(unfilled[(d, sh)]) or 0)) for sh in SHIFTS)
        total_required += req; total_assigned += asg; total_unfilled += unf
        per_day.append({
            "day_label": DAY_ABBR[d % 7], "date": dates[d],
            "demand": req, "scheduled": asg, "unfilled": unf,
            "locum_hours": round(unf * SHIFT_HOURS, 0),
        })

    shift_rows = []
    for sh in SHIFTS:
        req = sum(d_s[(d, sh)] for d in day_idx)
        asg = sum(assigned[(s["staff_id"], d, sh)] for s in staff for d in day_idx)
        unf = sum(int(round(lp_value(unfilled[(d, sh)]) or 0)) for d in day_idx)
        shift_rows.append({
            "shift": sh, "required": req, "assigned": asg, "unfilled": unf,
            "locum_hours": round(unf * SHIFT_HOURS, 0),
        })

    roster = []
    used_staff = 0
    payroll = 0.0
    for s in staff:
        sid = s["staff_id"]
        shifts_assigned = [f"{DAY_ABBR[d % 7]}-{sh}"
                           for d in day_idx for sh in SHIFTS if assigned[(sid, d, sh)]]
        n_shifts = len(shifts_assigned)
        wk_hours = n_shifts * SHIFT_HOURS
        wk_cost = n_shifts * shift_cost[sid]
        payroll += wk_cost
        if n_shifts:
            used_staff += 1
        roster.append({
            "staff_id": sid, "name": s.get("name") or sid,   # name: display only
            "category": s["category"], "skill_level": s.get("skill_level", 0),
            "shifts_assigned": shifts_assigned, "n_shifts": n_shifts,
            "weekly_hours": round(wk_hours, 0), "weekly_cost_zar": round(wk_cost, 0),
            "bcea_45h_ok": wk_hours <= LEGAL_WEEKLY_HOURS,   # always True (hard cap)
        })
    roster.sort(key=lambda r: -r["n_shifts"])

    budget_overrun = round(float(lp_value(over_budget) or 0.0), 0)

    locum_hours = total_unfilled * SHIFT_HOURS
    locum_cost = total_unfilled * locum_shift_cost
    total_cost = payroll + locum_cost
    coverage = (total_assigned / total_required * 100) if total_required else 100.0
    lawful_coverage = ((total_required - total_unfilled) / total_required * 100) if total_required else 100.0

    slot_assigned = {(d, sh): sum(assigned[(s["staff_id"], d, sh)] for s in staff)
                     for d in day_idx for sh in SHIFTS}
    after_locum_slots = total_unfilled
    after_locum_cost = after_locum_slots * locum_shift_cost
    after_cost = payroll + after_locum_cost

    # ── BEFORE: the dissertation's no-forecast baseline (Chapter 7). A planner
    # without a forecast staffs every day to one flat level. The same lawful
    # roster is solved for that flat level and then faced with the forecast
    # demand: it pays its own rostered shifts, and every slot where demand
    # exceeds what it rostered is covered by locum. The headline uses the
    # "current" baseline, a flat plan at this week's average level: the best a
    # planner without a forecast could do (Chapter 7), so the saving is the
    # value of tracking day-to-day variation alone. When the long-run average
    # is known, the "stale" baseline (planning from that older level) is
    # reported beside it.
    before = flat_stale = None
    if _with_baselines and n_days:
        week_mean = float(np.mean(daily_total))
        before = _flat_baseline(week_mean, d_s, dates, staff, kappa, sigma_eps,
                                locum_shift_cost)
        if stale_mean and float(stale_mean) > 0:
            flat_stale = _flat_baseline(float(stale_mean), d_s, dates, staff, kappa,
                                        sigma_eps, locum_shift_cost)
    if before is None:          # internal baseline solve: nothing to compare
        before = {"level": None, "payroll": payroll, "locum_slots": after_locum_slots,
                  "cost": after_cost}
    before_locum_slots = before["locum_slots"]
    before_locum_cost = before_locum_slots * locum_shift_cost
    before_cost = before["cost"]
    # Not clamped at zero: against a well-informed flat planner the forecast
    # can cost more in a given week, and the page must say so (Chapter 7).
    savings = before_cost - after_cost

    nurses_needed = math.ceil(total_required * SHIFT_HOURS / LEGAL_WEEKLY_HOURS)

    result = {
        "status": status if proven_optimal else "Feasible (time limit reached)",
        "proven_optimal": proven_optimal,
        "solve_time_seconds": round(time.perf_counter() - t0, 2),
        "cost": {
            "baseline": "flat_week_average",           # Chapter 7 "current" baseline
            "baseline_level_per_day": (round(before["level"], 1)
                                       if before["level"] is not None else None),
            "before_zar": round(before_cost, 0),       # flat no-forecast roster
            "after_zar": round(after_cost, 0),         # forecast-optimized
            "saving_zar": round(savings, 0),
            "saving_pct": round(savings / before_cost * 100, 1) if before_cost else 0.0,
            "saving_annual_zar": round(savings * 52, 0),
            "own_payroll_zar": round(payroll, 0),
            "before_payroll_zar": round(before["payroll"], 0),
            "before_locum_zar": round(before_locum_cost, 0),
            "after_locum_zar": round(after_locum_cost, 0),
            "before_locum_hours": round(before_locum_slots * SHIFT_HOURS, 0),
            "after_locum_hours": round(after_locum_slots * SHIFT_HOURS, 0),
            "stale": (None if flat_stale is None else {
                "level_per_day": round(flat_stale["level"], 1),
                "before_zar": round(flat_stale["cost"], 0),
                "saving_zar": round(flat_stale["cost"] - after_cost, 0),
                "saving_annual_zar": round((flat_stale["cost"] - after_cost) * 52, 0),
            }),
        },
        "_slot_assigned": slot_assigned,
        "_payroll": payroll,
        "current_practice": _staff_current_practice(
            current_weekly_cost_zar, current_mean_arrivals,
            float(np.mean(daily_total)) if len(daily_total) else 0.0,
            after_cost, lawful_coverage),
        "kpis": {
            "coverage_pct": round(coverage, 1),
            "lawful_coverage_pct": round(lawful_coverage, 1),
            "total_required_slots": total_required,
            "total_filled_slots": total_assigned,
            "unfilled_slots": total_unfilled,
            "locum_hours": round(locum_hours, 0),
            "locum_cost_zar": round(locum_cost, 0),
            "nurses_used": used_staff,
            "nurses_available": len(staff),
            "nurses_needed_lawful": nurses_needed,
            "staffing_shortfall": max(0, nurses_needed - len(staff)),
            "weekly_payroll_zar": round(payroll, 0),
            "weekly_cost_zar": round(total_cost, 0),
            "weekly_budget_zar": (round(float(weekly_budget_zar), 0)
                                  if weekly_budget_zar else None),
            "budget_overrun_zar": budget_overrun,
            "budget_respected": (None if not weekly_budget_zar
                                 else budget_overrun <= 0.5),
        },
        "demand_vs_coverage": per_day,
        "shifts": shift_rows,
        "roster": roster,
    }
    if _with_baselines:   # the slot detail is only for the baseline solve
        result.pop("_slot_assigned"); result.pop("_payroll")
    return result


# -- Supply: two-stage stochastic (s,S) programme (Chapter 3 §3.5.6) ----------
# Stage 1 sets (s, S); stage 2 observes demand drawn from the forecast predictive
# distribution. s* is closed-form; S* is the order-up-to level that minimises the
# Monte-Carlo expectation of the per-day total cost
#   C_t = K*1[order] + h*I+ + p*(y~ - I)+ + w*wastage,
# simulated over a rolling horizon for many replications.
MC_HORIZON_DAYS = 90
MC_REPS = 800
MC_GRID = 11

# Length of the recorded operating history in api/data/simulation/*.csv
# (2025-01-01 .. 2026-01-31). Used to annualise the hospital's REALISED cost so
# it can sit next to the simulated policy costs on the same yearly basis.
OBSERVED_PERIOD_DAYS = 396.0

# 95% normal-approximation multiplier for Monte-Carlo half-widths.
_Z95 = 1.959964


def _item_cost_params(it: dict, price: float) -> tuple[float, float, float, float]:
    """Derive (K, h, p, w) for an item from its simulation cost record.
    K = fixed cost per order; h = holding cost / unit / day; p = stockout
    penalty / unit short; w = wastage cost / unit expired."""
    orders_placed = float(it.get("total_orders_placed") or 0)
    K = (float(it.get("total_ordering_cost_zar") or 0) / orders_placed) if orders_placed > 0 else 350.0
    avg_stock = float(it.get("avg_stock_on_hand") or 0)
    hold_total = float(it.get("total_holding_cost_zar") or 0)
    h = (hold_total / (avg_stock * float(it.get("observed_days") or OBSERVED_PERIOD_DAYS))) if (avg_stock > 0 and hold_total > 0) else price * 0.25 / 365.0
    so_units = float(it.get("total_stockout_units") or 0)
    so_cost = float(it.get("total_stockout_cost_zar") or 0)
    p = (so_cost / so_units) if (so_units > 0 and so_cost > 0) else max(price * 5.0, 1.0)
    w = price  # full value lost on expiry
    return K, max(h, 0.0), max(p, 0.0), max(w, 0.0)


def _simulate_policies(D, s_arr, S_arr, I0, L, K, h, p, w, cap):
    """Vectorised inventory simulation over (reps x policies). D is the
    pre-sampled demand matrix (horizon x reps) -- common random numbers across
    all candidate policies. Returns per-policy mean total cost and the mean
    cost split into (ordering, holding, stockout, wastage)."""
    T, R = D.shape
    G = len(S_arr)
    I = np.full((R, G), float(I0))
    on_order = np.zeros((R, G))
    arrivals = np.zeros((T + L + 1, R, G))
    Kc = np.zeros((R, G)); Hc = np.zeros((R, G)); Pc = np.zeros((R, G)); Wc = np.zeros((R, G))
    s_row = s_arr[None, :]; S_row = S_arr[None, :]
    finite_cap = np.isfinite(cap)
    for t in range(T):
        recv = arrivals[t]
        I += recv; on_order -= recv
        ip = I + on_order
        order_qty = np.where(ip <= s_row, np.clip(S_row - ip, 0.0, None), 0.0)
        on_order += order_qty
        arrivals[t + L] += order_qty
        Kc += K * (order_qty > 0)
        d = D[t][:, None]
        Pc += p * np.clip(d - I, 0.0, None)
        I = I - np.minimum(I, d)
        if finite_cap:
            expired = np.clip(I - cap, 0.0, None)
            Wc += w * expired
            I = np.minimum(I, cap)
        Hc += h * I
    total = Kc + Hc + Pc + Wc
    # `total` (reps x policies) is returned as well: because every policy saw the
    # SAME demand draws, differencing two columns gives a PAIRED sample of the
    # saving, which is what the reported confidence interval is built from.
    return (total.mean(axis=0),
            {"ordering": Kc.mean(axis=0), "holding": Hc.mean(axis=0),
             "stockout": Pc.mean(axis=0), "wastage": Wc.mean(axis=0)},
            total)


def reorder_supply(
    items: list[dict],
    forecast_factor: float,
    service_level: float = 0.95,
    review_days: int = 7,
    horizon_days: int = MC_HORIZON_DAYS,
    n_reps: int = MC_REPS,
    forecast_rel_err: float = 0.15,
) -> dict[str, Any]:
    """Forecast-driven two-stage (s,S) optimisation (Chapter 3 §3.5.6).

    Per item: D_bar = forecast-scaled mean daily demand, sigma = demand SD
    (intrinsic demand noise combined with the forecast residual σ_ε, so a more
    accurate forecast lowers the required safety stock).
      s* = D_bar*L + z_alpha*sigma*sqrt(L)            (closed form)
      S* = argmin_S  E[ sum C_t(s*, S) ]              (Monte-Carlo grid search)
    BEFORE = a naive policy that ignores forecast uncertainty (no safety stock:
    s=D_bar*L, S=D_bar*(L+R)); AFTER = the optimised (s*, S*). Both costs come
    from the SAME simulator and horizon, so the saving is the value the forecast
    adds. Costs are reported annualised."""
    z = _z_for(service_level)
    factor = float(np.clip(forecast_factor, 0.5, 2.0))
    rng = np.random.default_rng(42)            # deterministic across re-runs
    annual = 365.0 / horizon_days

    orders = []
    before_total = after_total = 0.0
    order_cost = 0.0
    n_to_order = n_at_risk = 0
    breakdown_before = {"ordering": 0.0, "holding": 0.0, "stockout": 0.0, "wastage": 0.0}
    breakdown_after = dict(breakdown_before)
    # Paired saving per replication, summed across items. Replication r is one
    # coherent scenario for the whole catalogue, so summing within r and taking
    # the spread ACROSS r gives an honest interval on the portfolio saving.
    paired_saving = np.zeros(n_reps, dtype=float)
    # What the catalogue costs the hospital TODAY, from the recorded operating
    # history rather than from a textbook policy (see `current_practice` below).
    cp_total = 0.0
    cp_days = 0.0
    cp_items = 0

    for it in items:
        realised = it.get("total_cost_zar")
        realised_days = float(it.get("observed_days") or OBSERVED_PERIOD_DAYS)
        if realised is not None:
            cp_total += float(realised)
            cp_days = max(cp_days, realised_days)
            cp_items += 1

        d_base = float(it.get("mean_daily_consumption") or 0)
        intrinsic_sd = float(it.get("sd_daily_consumption") or 0)
        L = max(1, int(round(float(it.get("lead_time_mean_days") or 5))))
        _cur = it.get("current_stock_units")
        on_hand = float(_cur if _cur is not None else (it.get("avg_stock_on_hand") or 0))
        price = float(it.get("unit_price_zar") or 0)
        shelf_days = float(it.get("shelf_life_months") or 24) * 30.0
        d_proj = d_base * factor

        # σ_ε (§3.5.6): intrinsic demand noise ⊕ forecast residual. The forecast
        # component (D̄·rel_err) is the part a better forecast shrinks — so model
        # accuracy directly changes the safety stock, and hence the cost.
        fc_sigma = d_proj * forecast_rel_err
        sigma = math.hypot(intrinsic_sd, fc_sigma)
        safety = z * sigma * math.sqrt(L)
        s_opt = d_proj * L + safety                          # closed-form reorder s*
        s_base = d_proj * L                                  # naive: no safety
        S_base = d_proj * (L + review_days)                  # naive order-up-to

        if d_proj <= 0:
            orders.append(_order_row(it, on_hand, d_proj, L, safety, s_opt, S_base, 0, price, None, "ok"))
            continue

        K, h, p, w = _item_cost_params(it, price)
        cap = shelf_days * d_proj if shelf_days > 0 else np.inf

        # Candidate S grid (>= s*), spanning up to ~2 review+lead cycles of cover.
        S_hi = s_opt + d_proj * (L + review_days) * 2.0 + safety
        S_grid = np.linspace(max(s_opt, S_base), max(S_hi, S_base + 1.0), MC_GRID)
        s_arr = np.concatenate([[s_base], np.full(MC_GRID, s_opt)])
        S_arr = np.concatenate([[S_base], S_grid])

        D = np.clip(rng.normal(d_proj, max(sigma, 1e-6), size=(horizon_days, n_reps)), 0.0, None)
        costs, comp, per_rep = _simulate_policies(D, s_arr, S_arr, on_hand, L, K, h, p, w, cap)

        before_cost = float(costs[0])
        opt_idx = 1 + int(np.argmin(costs[1:]))
        after_cost = float(costs[opt_idx])
        S_star = float(S_arr[opt_idx])

        before_total += before_cost
        after_total += after_cost
        paired_saving += per_rep[:, 0] - per_rep[:, opt_idx]
        for kk in breakdown_before:
            breakdown_before[kk] += float(comp[kk][0])
            breakdown_after[kk] += float(comp[kk][opt_idx])

        days_cover = round(on_hand / d_proj, 1)
        order_qty = 0
        status = "ok"
        if on_hand <= s_opt:
            order_qty = int(math.ceil(max(0.0, S_star - on_hand)))
            status = "order_now"
            n_to_order += 1
            order_cost += order_qty * price
        if on_hand < safety:
            n_at_risk += 1
        elif on_hand > S_star * 2.5:
            status = "excess"

        orders.append(_order_row(it, on_hand, d_proj, L, safety, s_opt, S_star,
                                 order_qty, price, days_cover, status,
                                 saved=round((before_cost - after_cost) * annual, 0)))

    rank = {"order_now": 0, "excess": 1, "ok": 2}
    abc = {"A": 0, "B": 1, "C": 2}
    orders.sort(key=lambda o: (rank.get(o["status"], 9), abc.get(o["abc_class"], 9), -o["order_cost_zar"]))

    before_a = before_total * annual
    after_a = after_total * annual
    saving_a = max(0.0, before_a - after_a)
    stockout_cut = max(0.0, (breakdown_before["stockout"] - breakdown_after["stockout"]) * annual)

    # 95% interval on the saving, from the PAIRED per-replication differences
    # (common random numbers), annualised on the same basis as the point value.
    half_width = float(_Z95 * paired_saving.std(ddof=1) / math.sqrt(n_reps)) * annual if n_reps > 1 else 0.0

    # Current practice: what the catalogue actually cost over the recorded
    # operating history, annualised. This is a REFERENCE POINT, not a controlled
    # comparison — it comes from a different stock trajectory and different
    # opening conditions — but it is what the hospital spends today, which the
    # textbook baseline below is not.
    current_practice = None
    if cp_items and cp_days > 0:
        cp_annual = cp_total * (365.0 / cp_days)
        current_practice = {
            "annual_zar": round(cp_annual, 0),
            "items_covered": cp_items,
            "observed_days": round(cp_days, 0),
            "saving_vs_current_zar": round(cp_annual - after_a, 0),
            "saving_vs_current_pct": round((cp_annual - after_a) / cp_annual * 100, 1) if cp_annual else 0.0,
            "note": ("Recorded operating cost over the observed history, annualised. "
                     "A reference point from a different stock trajectory, not a "
                     "controlled like-for-like comparison."),
        }

    return {
        "service_level": service_level,
        "forecast_factor": round(factor, 3),
        "horizon_days": horizon_days,
        "n_reps": n_reps,
        "cost": {
            "before_zar": round(before_a, 0),     # textbook reference, annualised
            "after_zar": round(after_a, 0),       # optimised (s*,S*), annualised
            "saving_zar": round(saving_a, 0),
            "saving_pct": round(saving_a / before_a * 100, 1) if before_a else 0.0,
            "saving_half_width_zar": round(half_width, 0),
            "saving_low_zar": round(max(0.0, saving_a - half_width), 0),
            "saving_high_zar": round(saving_a + half_width, 0),
            "basis": "annualised expected total cost (many possible demand paths, 95% CI from paired replications)",
            "cost_basis": "realised",   # K,h,p,w derived from the recorded cost record
            "engine": "mc_ss",
            "baseline": "no_safety_stock",
            "baseline_label": "Textbook reference: same policy with no safety stock",
            "baseline_caveat": ("This baseline carries no safety stock, so it is a "
                                "lower bound on sensible practice, not what the "
                                "hospital does today. See current_practice."),
        },
        "current_practice": current_practice,
        "cost_breakdown": {
            "before": {k: round(v * annual, 0) for k, v in breakdown_before.items()},
            "after": {k: round(v * annual, 0) for k, v in breakdown_after.items()},
        },
        "kpis": {
            "items_total": len(items),
            "items_to_order": n_to_order,
            "items_at_risk_now": n_at_risk,
            "order_cost_zar": round(order_cost, 0),
            "stockout_risk_addressed_zar": round(stockout_cut, 0),
        },
        "orders": orders,
    }


def _order_row(it, on_hand, d_proj, L, safety, rop, order_up_to, order_qty, price,
               days_cover, status, saved=0):
    return {
        "item_id": it.get("item_id"), "item_name": it.get("item_name"),
        "category": it.get("category"), "abc_class": it.get("abc_class"),
        "unit": it.get("unit"), "on_hand": round(on_hand, 0),
        "proj_daily": round(d_proj, 1), "lead_time_days": round(L, 0),
        "safety_stock": round(safety, 0), "reorder_point": round(rop, 0),
        "order_up_to": round(order_up_to, 0), "order_qty": order_qty,
        "order_cost_zar": round(order_qty * price, 0),
        "annual_saving_zar": saved,
        "days_cover": days_cover, "status": status,
    }


# ── Orchestration ────────────────────────────────────────────────────────────
def _meta(forecast: dict, **kw) -> dict[str, Any]:
    m = {"solver": "CBC", "forecast_source": forecast.get("source"),
         "forecast_model": forecast.get("model"), "forecast_model_label": forecast.get("model_label"),
         "forecast_accuracy_pct": forecast.get("accuracy_pct"), "forecast_mae": forecast.get("mae"),
         # Which error sized the safety buffers, and whether it came from a real
         # backtest. A plan built on an unvalidated one-step error should say so.
         "forecast_error_basis": forecast.get("error_basis", "one_step_holdout"),
         "forecast_validated": bool(forecast.get("validated")),
         "forecast_validation_summary": forecast.get("validation_summary"),
         "forecast_mase": forecast.get("mase"),
         "data_version": data_version.current()}
    m.update(kw)
    return m


MAE_TO_SD = math.sqrt(math.pi / 2)   # SD = MAE * 1.2533 for normal errors


def forecast_sigma(forecast: dict) -> float:
    """The forecast error SD (σ_ε) that sizes the staffing buffer and safety
    stock. Uses the forecast's RMSE when it carries one; otherwise converts
    MAE to an SD, because MAE alone understates the spread by about 20%."""
    sigma = forecast.get("sigma")
    if sigma:
        return float(sigma)
    mae = forecast.get("mae")
    return float(mae) * MAE_TO_SD if mae else DEFAULT_SIGMA_EPS


def forecast_rel_err(forecast: dict) -> float:
    """Forecast residual relative error (σ_ε / mean) — the σ_ε lever. A more
    accurate forecast has a smaller value, which shrinks safety stock."""
    daily = forecast.get("daily_total") or []
    mean = float(np.mean(daily)) if daily else 0.0
    return float(np.clip(forecast_sigma(forecast) / mean, 0.02, 0.6)) if mean else 0.15


def forecast_factor(forecast: dict) -> float:
    baseline = float(forecast.get("baseline_avg") or 0)
    daily = forecast.get("daily_total") or []
    fc_avg = float(np.mean(daily)) if daily else baseline
    return fc_avg / baseline if baseline else 1.0


def run_staff(
    forecast: dict,
    staff: list[dict],
    kappa: float = 1.65,
    weekly_budget_zar: Optional[float] = None,
    current_weekly_cost_zar: Optional[float] = None,
    current_mean_arrivals: Optional[float] = None,
) -> dict[str, Any]:
    """Run ONLY the staff optimization; update the shared cache; return the
    staff slice of the page payload."""
    sigma_eps = forecast_sigma(forecast)
    res = solve_staff(forecast["daily_total"], forecast["dates"], staff,
                      kappa=kappa, sigma_eps=sigma_eps, weekly_budget_zar=weekly_budget_zar,
                      current_weekly_cost_zar=current_weekly_cost_zar,
                      current_mean_arrivals=current_mean_arrivals,
                      stale_mean=forecast.get("baseline_avg"))
    _LAST["forecast"] = forecast
    _LAST["staff"] = res
    _LAST["meta"] = _meta(forecast, status=res["status"],
                          solve_time_seconds=res["solve_time_seconds"], kappa=kappa)
    _LAST["impact"] = _build_impact()
    return {"meta": _LAST["meta"], "forecast": forecast, "staff": res, "impact": _LAST["impact"]}


def run_supply(
    forecast: dict,
    items: list[dict],
    service_level: float = 0.95,
) -> dict[str, Any]:
    """Run ONLY the supply optimization; update the shared cache; return the
    supply slice of the page payload."""
    res = reorder_supply(items, forecast_factor(forecast), service_level=service_level,
                         forecast_rel_err=forecast_rel_err(forecast))
    _LAST["forecast"] = forecast
    _LAST["supply"] = res
    if _LAST.get("meta") is None:
        _LAST["meta"] = _meta(forecast, service_level=service_level)
    _LAST["impact"] = _build_impact()
    return {"meta": _LAST["meta"], "forecast": forecast, "supply": res, "impact": _LAST["impact"]}


def optimize(
    forecast: dict,
    staff: list[dict],
    items: list[dict],
    kappa: float = 1.65,
    service_level: float = 0.95,
    weekly_budget_zar: Optional[float] = None,
    current_weekly_cost_zar: Optional[float] = None,
    current_mean_arrivals: Optional[float] = None,
) -> dict[str, Any]:
    """Run BOTH optimizations (used by the combined endpoint + Action Center)."""
    run_staff(forecast, staff, kappa=kappa, weekly_budget_zar=weekly_budget_zar,
              current_weekly_cost_zar=current_weekly_cost_zar,
              current_mean_arrivals=current_mean_arrivals)
    run_supply(forecast, items, service_level=service_level)
    return {
        "meta": _LAST["meta"], "forecast": forecast,
        "staff": _LAST["staff"], "supply": _LAST["supply"], "impact": _LAST["impact"],
    }


def compute_both(
    forecast: dict,
    staff: list[dict],
    items: list[dict],
    kappa: float = 1.65,
    service_level: float = 0.95,
) -> dict[str, Any]:
    """Run both optimizations PURELY (no cache write) — for the forecast
    comparison, which evaluates several forecasts without disturbing _LAST."""
    sigma_eps = forecast_sigma(forecast)
    staff_res = solve_staff(forecast["daily_total"], forecast["dates"], staff,
                            kappa=kappa, sigma_eps=sigma_eps,
                            stale_mean=forecast.get("baseline_avg"))
    supply_res = reorder_supply(items, forecast_factor(forecast), service_level=service_level,
                                forecast_rel_err=forecast_rel_err(forecast))
    return {"forecast": forecast, "staff": staff_res, "supply": supply_res}


# ─── Multi-arm policy comparison and lead-time sweep ──────────────────────────
#
# Four inventory policies, ranked by how well they consume the demand forecast:
#   1. naive       — flat monthly bulk order sized to historical mean (no forecast)
#   2. s_q         — continuous-review (s, Q): order a FIXED EOQ whenever the
#                    inventory position falls to the reorder point s (textbook).
#   3. r_s         — periodic-review (R, S): every review period, order up to a
#                    mean-based order-up-to level S (textbook periodic policy).
#   4. ss_static   — classical (s, S) with mean-scaled safety stock (the baseline
#                    the current Optimization page already runs)
#   5. dynamic     — forecast-driven order-up-to BASE-STOCK (Li et al. 2022):
#                    S_t = Σ forecast over (L + R) + z·√(forecast_var + demand_var).
#                    Weekly review; order only when position < target.
#   6. oracle      — perfect-foresight base-stock using ACTUAL demand over the
#                    protection window — a ceiling/benchmark, not deployable.
#
# The point: `dynamic` beats `ss_static` most at SHORT lead times, where the
# forecast horizon still covers the (L + R) window and the forecast is still
# skilful. As lead time grows past the forecast's useful horizon the advantage
# fades — the crossover the sweep chart makes visible. All arms share common
# random numbers per (seed, item), so the comparison is paired and clean.

NB_DISPERSION = 1.4               # Chapter 5 calibrated negative-binomial dispersion
CHAPTER6_TEST_MAPE = 0.126        # Chapter 6 XGBoost test-set MAPE (≈12.6%)
SIM_HORIZON_DAYS = 60             # simulation length per policy per seed
SIM_SEEDS = (42, 123, 456)        # common-random-numbers replications (tuner)
# The weekly plan's headline saving is reported to a manager, so it is measured
# on more replications than the tuner's relative ranking needs. Paired CRN keeps
# the interval tight without a proportional cost in accuracy.
REPORT_SEEDS = (42, 123, 456, 789, 1011, 1213, 1415, 1617, 1819, 2021)
REVIEW_PERIOD_DAYS = 7            # weekly review for the dynamic and oracle arms
NAIVE_BUFFER = 1.20              # naive orders +20% over expected monthly demand

# Default lead-time sweep: short (3d, Li-et-al regime) out to 30d (tender cycles).
DEFAULT_LEAD_TIME_SWEEP = [3, 5, 7, 10, 14, 21, 30]

# Fixed policy ordering / index — used for DETERMINISTIC rng seeding (the
# reference used hash(), which is per-process randomised and breaks
# reproducibility of the thesis figures across restarts).
_POLICIES = ("naive", "s_q", "r_s", "ss_static", "dynamic", "oracle")
_POLICY_IDX = {p: i for i, p in enumerate(_POLICIES)}

# Product-facing arms. Oracle (perfect foresight) is confirmed OUT of every
# user-facing surface — it survives only for offline thesis analysis, reachable
# by explicitly passing arms=_POLICIES to the comparison functions.
_PRODUCT_ARMS = ("naive", "s_q", "r_s", "ss_static", "dynamic")

# ── Standing-policy registry (Plan C) ────────────────────────────────────────
# The families a hospital may ADOPT as its standing reorder policy. Naive and
# oracle are benchmarks, never deployable. Each family declares its tunable
# parameters; the tuner grid-searches them per item on the shared simulator.
DEPLOYABLE_POLICIES: dict[str, dict] = {
    "s_q":       {"label": "(s,Q) reorder / EOQ",     "params": ("s_mult", "q_mult"),
                  "desc": "Continuous review: order a fixed quantity Q when stock falls to s."},
    "r_s":       {"label": "(R,S) periodic review",   "params": ("R", "S_mult"),
                  "desc": "Every R days, top stock up to level S."},
    "ss_static": {"label": "Static (s,S)",            "params": ("s_mult", "q_mult"),
                  "desc": "Weekly review: when stock falls to s, order up to S (mean-based)."},
    "dynamic":   {"label": "Forecast base-stock",     "params": ("z",),
                  "desc": "Weekly review: order up to a forecast-driven target over the lead-time window."},
}

_TUNE_GRIDS: dict[str, list[dict]] = {
    "s_q":       [{"s_mult": a, "q_mult": b}
                  for a in (0.7, 0.85, 1.0, 1.15, 1.3) for b in (0.6, 0.8, 1.0, 1.25, 1.5)],
    "r_s":       [{"R": r, "S_mult": m} for r in (5, 7, 10, 14) for m in (0.85, 1.0, 1.15, 1.3)],
    "ss_static": [{"s_mult": a, "q_mult": b} for a in (0.85, 1.0, 1.15) for b in (0.7, 1.0, 1.3)],
    "dynamic":   [{"z": zz} for zz in (1.036, 1.282, 1.645, 1.881, 2.054)],
}
# The parameter search scores every candidate on ALL SIM_SEEDS (not a coarse
# subset): every grid contains the textbook default, so the tuned choice can
# never evaluate worse than the default it is compared against.


def _stable_key(text: str) -> int:
    """Deterministic small integer from a string (process-independent)."""
    return sum((i + 1) * ord(c) for i, c in enumerate(str(text))) % 100003


def _demand_stream(seed: int, sku: str, d_avg: float, n_days: int = SIM_HORIZON_DAYS):
    """THE shared demand generator: one (seed, item) stream used identically by
    the evidence ladder, the parameter tuner and the weekly planner, so their
    before/after stories agree (common random numbers across all consumers)."""
    rng = np.random.default_rng(seed * 7 + _stable_key(sku))
    actual = np.array([_negbin(d_avg, NB_DISPERSION, rng) for _ in range(n_days)], dtype=float)
    forecast = _synthesize_forecast(actual, CHAPTER6_TEST_MAPE, seed + _stable_key(sku))
    return actual, forecast


def _negbin(mean: float, dispersion: float, rng: np.random.Generator) -> int:
    """Negative-binomial draw parameterised by (mean, dispersion)."""
    if mean <= 0:
        return 0
    n = dispersion
    p = n / (n + mean)
    return int(rng.negative_binomial(n, p))


def _gamma_lead(mean: float, sd: float, rng: np.random.Generator) -> int:
    """Gamma lead-time draw, at least one day."""
    if mean <= 0:
        return 0
    if sd <= 0:
        return max(1, int(round(mean)))
    shape = (mean / sd) ** 2
    scale = (sd ** 2) / mean
    return max(1, int(round(rng.gamma(shape, scale))))


def _synthesize_forecast(actual: np.ndarray, target_mape: float, seed: int) -> np.ndarray:
    """Synthesize a forecast that hits `target_mape` against the actuals.

    Adds Gaussian relative noise with sigma = mape·√(π/2) so E[|noise|] = mape,
    and horizon-degrades sigma by √step so the day-h forecast is noisier than
    the day-1 forecast — i.e. accuracy decays with horizon, as it does in life.
    """
    rng = np.random.default_rng(seed)
    n = len(actual)
    horizons = np.arange(1, n + 1)
    mape_h = target_mape * np.sqrt(horizons)
    sigma_h = mape_h * np.sqrt(np.pi / 2.0)
    noise = rng.normal(0.0, sigma_h)
    return np.clip(actual * (1.0 + noise), 1.0, None)


def _simulate_item_policy(
    item: dict,
    actual_demand: np.ndarray,
    forecast_demand: np.ndarray,
    policy: str,
    lead_time_mean: float,
    lead_time_sd: float,
    z: float,
    seed: int,
    params: Optional[dict] = None,
) -> dict:
    """One `SIM_HORIZON_DAYS`-day simulation of one item under one policy.

    `params` (Plan C tuning overrides): s_mult and q_mult scale the derived
    reorder point / order quantity; R overrides the review period; S_mult
    scales the (R,S) order-up-to level; z overrides the dynamic arm's service
    z. Absent keys keep the textbook derivations, so params=None reproduces
    the original arms exactly.

    Returns {total_cost, holding, ordering, stockout, stockouts, service_level}.
    """
    p_ = params or {}
    rng_lead = np.random.default_rng(seed * 100003 + _POLICY_IDX[policy] * 7919 + 13)
    n_days = len(actual_demand)
    unit_cost = float(item["unit_cost"])
    hold_rate = float(item["holding_rate"])
    order_cost = float(item["ordering_cost"])
    stockout_penalty = 5.0 * unit_cost  # clinical proxy: 5× unit cost per unit short

    d_avg = float(np.mean(actual_demand))
    d_std = float(np.std(actual_demand)) if len(actual_demand) > 1 else max(1.0, 0.3 * d_avg)

    # Static (s, S) sizing — the target for naive and thresholds for ss_static.
    safety = z * d_std * np.sqrt(lead_time_mean)
    s_thr = (d_avg * lead_time_mean + safety) * float(p_.get("s_mult", 1.0))
    D_annual = d_avg * 365
    H = unit_cost * hold_rate
    eoq = float(np.sqrt(2 * D_annual * order_cost / H)) if (H > 0 and D_annual > 0) else max(1.0, d_avg * 7)
    eoq *= float(p_.get("q_mult", 1.0))
    S_cap = s_thr + eoq
    review = max(1, int(p_.get("R", REVIEW_PERIOD_DAYS)))
    z_eff = float(p_.get("z", z))
    S_mult = float(p_.get("S_mult", 1.0))

    stock = float(item.get("on_hand", int(S_cap)))
    pending: list[tuple] = []

    total_hold = total_order = total_stockout = 0.0
    stockouts = 0
    units_consumed = units_short = 0.0

    for day in range(n_days):
        # Deliveries arriving today
        remaining = []
        for arr_day, qty in pending:
            if arr_day <= day:
                stock += qty
            else:
                remaining.append((arr_day, qty))
        pending = remaining

        # Consumption
        demand = int(actual_demand[day])
        if demand <= stock:
            stock -= demand
            units_consumed += demand
        else:
            units_consumed += stock
            short = demand - stock
            units_short += short
            total_stockout += short * stockout_penalty
            stockouts += 1
            stock = 0

        # Reorder rule per policy
        place = 0
        if policy == "naive":
            if day % 30 == 0:                                   # monthly bulk
                place = max(1, int(round(d_avg * 30 * NAIVE_BUFFER)))

        elif policy == "s_q":
            # Continuous-review (s, Q): check every day; order a FIXED EOQ
            # whenever the inventory position drops to the reorder point.
            position = stock + sum(q for _, q in pending)
            if position <= s_thr:
                place = max(1, int(round(eoq)))

        elif policy == "r_s":
            # Periodic-review (R, S): every review, top up to a mean-based
            # order-up-to level covering demand over the (L + R) window.
            if day % review == 0:
                S_rs = (d_avg * (lead_time_mean + review) + safety) * S_mult
                position = stock + sum(q for _, q in pending)
                if position < S_rs:
                    place = max(1, int(round(S_rs - position)))

        elif policy == "ss_static":
            if day % review == 0:
                position = stock + sum(q for _, q in pending)
                if position < s_thr:
                    place = max(1, int(round(S_cap - position)))

        elif policy == "dynamic":
            if day % review == 0:
                L_int = max(1, int(round(lead_time_mean)))
                window = forecast_demand[day:min(n_days, day + L_int + review)]
                if len(window):
                    mean_window = float(np.sum(window))
                    forecast_var = (CHAPTER6_TEST_MAPE * mean_window) ** 2
                    nb_var = mean_window * (1.0 + mean_window / NB_DISPERSION)
                    target = mean_window + z_eff * np.sqrt(forecast_var + nb_var)
                    position = stock + sum(q for _, q in pending)
                    if position < target:
                        place = max(1, int(round(target - position)))

        elif policy == "oracle":
            if day % REVIEW_PERIOD_DAYS == 0:
                L_int = max(1, int(round(lead_time_mean)))
                window = actual_demand[day:min(n_days, day + L_int + REVIEW_PERIOD_DAYS)]
                if len(window):
                    mean_window = float(np.sum(window))
                    nb_var = mean_window * (1.0 + mean_window / NB_DISPERSION)
                    target = mean_window + z * np.sqrt(nb_var)
                    position = stock + sum(q for _, q in pending)
                    if position < target:
                        place = max(1, int(round(target - position)))
        else:
            raise ValueError(f"Unknown policy: {policy}")

        if place > 0:
            lead = _gamma_lead(lead_time_mean, lead_time_sd, rng_lead)
            pending.append((day + lead, place))
            total_order += order_cost

        total_hold += stock * unit_cost * hold_rate / 365.0

    service_level = units_consumed / max(1e-9, units_consumed + units_short)
    return {
        "total_cost": total_hold + total_order + total_stockout,
        "holding": total_hold,
        "ordering": total_order,
        "stockout": total_stockout,
        "stockouts": stockouts,
        "service_level": service_level,
    }


def _run_comparison_for_lead_time(items: list[dict], z: float, lead_time_mean: float,
                                  arms: tuple = _PRODUCT_ARMS) -> dict:
    """Run the product policy arms × `SIM_SEEDS` for a given mean lead time.

    Common random numbers: each (seed, item) generates ONE actual demand and
    ONE forecast realisation shared across all policies, so policy differences
    are paired and cleaner than independent draws would give. Pass
    arms=_POLICIES for offline research runs that include the oracle ceiling.
    """
    lead_time_sd = 0.3 * lead_time_mean            # coefficient of variation 30%
    accum = {p: {k: [] for k in ("total_cost", "holding", "ordering",
                                 "stockout", "stockouts", "service_level")}
             for p in arms}

    for seed in SIM_SEEDS:
        for item in items:
            d_avg = float(item["daily_demand_avg"])
            actual, forecast = _demand_stream(seed, item["sku"], d_avg)
            for p in arms:
                r = _simulate_item_policy(item, actual, forecast, p,
                                          lead_time_mean, lead_time_sd, z, seed)
                for k in accum[p]:
                    accum[p][k].append(r[k])

    summary = {}
    for p, metrics in accum.items():
        tc = metrics["total_cost"]
        summary[p] = {
            "total_cost_mean": float(np.mean(tc)),
            "total_cost_sd": float(np.std(tc, ddof=1)) if len(tc) > 1 else 0.0,
            "holding_mean": float(np.mean(metrics["holding"])),
            "ordering_mean": float(np.mean(metrics["ordering"])),
            "stockout_mean": float(np.mean(metrics["stockout"])),
            "stockouts_mean": float(np.mean(metrics["stockouts"])),
            "service_level_mean": float(np.mean(metrics["service_level"])),
        }
    return summary


def optimize_supply_multi_arm(
    items: list[dict],
    service_level: float = 0.95,
    lead_time_mean: Optional[float] = None,
) -> dict[str, Any]:
    """Compare naive / ss_static / dynamic / oracle at ONE lead time.

    If `lead_time_mean` is None, uses the mean of the items' lead_time_days.
    Deltas are reported versus the ss_static (classical (s,S)) baseline, so the
    dynamic arm's gain reads directly as "what the forecast-driven policy adds".
    """
    z = _z_for(service_level)
    if lead_time_mean is None:
        lead_time_mean = float(np.mean([item.get("lead_time_days", 7) for item in items]))
    summary = _run_comparison_for_lead_time(items, z, float(lead_time_mean))

    baseline_cost = summary["ss_static"]["total_cost_mean"]
    for p in summary:
        summary[p]["delta_vs_baseline_pct"] = (
            100.0 * (baseline_cost - summary[p]["total_cost_mean"]) / max(1.0, baseline_cost)
        )

    return {
        "success": True,
        "service_level": service_level,
        "z_score": round(z, 3),
        "lead_time_mean_days": float(lead_time_mean),
        "n_items": len(items),
        "n_seeds": len(SIM_SEEDS),
        "sim_horizon_days": SIM_HORIZON_DAYS,
        "policies": summary,
        "message": (f"Compared naive, (s,Q), (R,S), static (s,S) and forecast base-stock "
                    f"across {len(items)} SKUs at mean lead time {lead_time_mean:.0f}d."),
    }


def optimize_supply_lead_time_sweep(
    items: list[dict],
    service_level: float = 0.95,
    lead_times: Optional[list] = None,
) -> dict[str, Any]:
    """Sweep the four policies across a range of mean lead times.

    Returns crossover-chart data: for each policy an array of costs indexed by
    lead-time bin, plus per-row deltas. The story is the intersection of the
    `dynamic` and `ss_static` lines: dynamic wins to the LEFT of the crossover
    (short lead times) where the forecast horizon still tracks the (L+R) window.
    """
    if lead_times is None:
        lead_times = list(DEFAULT_LEAD_TIME_SWEEP)
    z = _z_for(service_level)

    series = {p: [] for p in _PRODUCT_ARMS}
    rows = []
    for L in lead_times:
        summary = _run_comparison_for_lead_time(items, z, float(L))
        for p in _PRODUCT_ARMS:
            series[p].append(round(summary[p]["total_cost_mean"], 2))
        rows.append({
            "lead_time_days": float(L),
            "costs": {p: round(summary[p]["total_cost_mean"], 2) for p in _PRODUCT_ARMS},
            "dynamic_vs_ss_static_pct": round(
                100.0 * (summary["ss_static"]["total_cost_mean"]
                         - summary["dynamic"]["total_cost_mean"])
                / max(1.0, summary["ss_static"]["total_cost_mean"]), 2),
        })

    # Crossover = the end of the CONTIGUOUS winning streak from the short-lead
    # end (i.e. the last lead time before dynamic first drops below static).
    # Using the *largest* positive L would be dishonest: mid-range simulation
    # noise can flip a later bin positive and overstate the region where the
    # forecast actually helps. The "wins to the left of the crossover" story
    # is only true for the contiguous run.
    crossover_lead_time = None
    for r in rows:
        if r["dynamic_vs_ss_static_pct"] > 0:
            crossover_lead_time = r["lead_time_days"]
        else:
            break

    return {
        "success": True,
        "service_level": service_level,
        "z_score": round(z, 3),
        "n_items": len(items),
        "n_seeds": len(SIM_SEEDS),
        "lead_times": [float(L) for L in lead_times],
        "series": series,
        "rows": rows,
        "crossover_lead_time_days": crossover_lead_time,
        "message": (f"Swept lead times {lead_times[0]:.0f}d–{lead_times[-1]:.0f}d across "
                    f"{len(items)} SKUs. Dynamic base-stock beats static up to about "
                    f"{crossover_lead_time if crossover_lead_time else 'no'} days."),
    }


# ─── Staff scheduling strategy comparison ─────────────────────────────────────
#
# The workforce analogue of the inventory policy ladder. Six rostering
# strategies for the SAME fixed pool of 23 active nurses, ordered by how they
# use the demand forecast, compared on the Chapter 7 KPIs (cost split, lawful
# vs actual coverage, overwork, BCEA breaches, staffing shortfall):
#
#   1. peak       — staff every week to the historical PEAK demand (over-staff;
#                   maximal, wasteful overtime — the "always cover" reflex)
#   2. mean       — flat roster sized to average demand (no forecast; the Ch7
#                   historical-mean baseline). Under-covers peaks → locum.
#   3. forecast_lawful    — size to the forecast, capped at the lawful 45h/week.
#                   The Ch7 headline strategy: lawful, honest shortfall.
#   4. forecast_ot        — size to the forecast, allow overtime to 58h/week
#                   (the observed propped-up coverage). Trades locum for OT.
#   5. forecast_stochastic— forecast + z·σ safety-staffing buffer.
#   6. oracle     — perfect foresight (ceiling; not deployable).
#
# Unlike inventory, "best" here is MULTI-OBJECTIVE: the cheapest roster (mean)
# under-covers, and no roster closes the structural shortage (a hiring problem,
# per Ch7). So we mark forecast_lawful as *recommended* rather than crowning a
# single cost winner. Self-contained + calibrated to the Ch7 numbers (≈90%
# lawful coverage, ~3-nurse shortfall, ~50h weeks) so it is always demonstrable.

STAFF_N_ACTIVE = 23                 # active nurses in the pool (Ch7: 23 of 30 posts)
STAFF_MEAN_ARRIVALS = 64.0          # daily ED arrivals (Steve Biko test block ≈ this)
NURSE_HOURLY_ZAR = 180.0            # illustrative nurse hourly rate
STAFF_OT_MULT = 1.5                 # overtime premium (hours above 45/week)
STAFF_LOCUM_MULT = 1.8             # locum premium (Rispel 2015)
STAFF_MAX_WEEKLY_H = 58.0           # observed overwork ceiling (Abrahams 2022)
STAFF_SIM_WEEKS = 12
# Product strategies (oracle removed from every user-facing surface; pass
# STAFF_STRATEGIES_RESEARCH explicitly for offline thesis analysis).
STAFF_STRATEGIES = ("peak", "mean", "forecast_lawful", "forecast_ot",
                    "forecast_stochastic")
STAFF_STRATEGIES_RESEARCH = STAFF_STRATEGIES + ("oracle",)


def _required_nurse_hours(arrivals: float) -> float:
    """Nurse-hours demanded by `arrivals` patients — three shifts (Ch5 shares)
    at the NDoH nurse-to-patient ratios, 12h each. Linear in arrivals."""
    return sum((SHIFT_SHARE[s] / NURSE_RATIO[s]) * arrivals * SHIFT_HOURS for s in SHIFTS)


def compare_staff_strategies(
    mean_arrivals: Optional[float] = None,
    service_z: float = 1.282,
    strategies: tuple = STAFF_STRATEGIES,
    n_active: Optional[int] = None,
) -> dict[str, Any]:
    """Compare six rostering strategies for the fixed 23-nurse pool.

    Returns per-strategy annualised cost split + coverage/overwork/breach KPIs.
    Deterministic (seed 42). `mean_arrivals` lets the UI explore lighter/heavier
    demand regimes.
    """
    rng = np.random.default_rng(42)
    weeks = STAFF_SIM_WEEKS
    days = weeks * 7
    ma = float(mean_arrivals or STAFF_MEAN_ARRIVALS)

    actual_arr = np.array([_negbin(ma, NB_DISPERSION, rng) for _ in range(days)], dtype=float)
    forecast_arr = _synthesize_forecast(actual_arr, CHAPTER6_TEST_MAPE, 42)

    def weekly(arr: np.ndarray) -> np.ndarray:
        return np.array([_required_nurse_hours(float(arr[w * 7:(w + 1) * 7].sum()))
                         for w in range(weeks)])

    req_w = weekly(actual_arr)                 # actual weekly nurse-hours demanded
    fc_w = weekly(forecast_arr)                # forecast of that demand
    N = int(n_active or STAFF_N_ACTIVE)
    lawful_cap = N * LEGAL_WEEKLY_HOURS        # 23 × 45h
    max_cap = N * STAFF_MAX_WEEKLY_H           # 23 × 58h
    peak = float(req_w.max())
    mean_req = float(req_w.mean())
    annual = 52.0 / weeks
    rate = NURSE_HOURLY_ZAR
    ones = np.ones(weeks)

    out_strategies = {}
    for strat in strategies:
        if strat == "peak":
            sched = np.minimum(peak, max_cap) * ones
        elif strat == "mean":
            sched = np.minimum(mean_req, max_cap) * ones
        elif strat == "forecast_lawful":
            sched = np.minimum(fc_w, lawful_cap)
        elif strat == "forecast_ot":
            sched = np.minimum(fc_w, max_cap)
        elif strat == "forecast_stochastic":
            sched = np.minimum(fc_w + service_z * (CHAPTER6_TEST_MAPE * fc_w), max_cap)
        elif strat == "oracle":
            sched = np.minimum(req_w, max_cap)
        else:
            raise ValueError(f"Unknown strategy: {strat}")

        covered = np.minimum(sched, req_w)
        gap = np.maximum(0.0, req_w - sched)                 # unmet → locum
        ot = np.maximum(0.0, sched - lawful_cap)             # pool overtime hours
        lawful_cov = np.minimum(np.minimum(sched, lawful_cap), req_w) / np.maximum(1.0, req_w)
        actual_cov = (covered + gap) / np.maximum(1.0, req_w)  # locum backfills the gap

        base_payroll = lawful_cap * rate * weeks             # fixed salary floor (all strategies)
        ot_cost = float(ot.sum()) * rate * STAFF_OT_MULT
        locum_cost = float(gap.sum()) * rate * STAFF_LOCUM_MULT
        total = base_payroll + ot_cost + locum_cost

        out_strategies[strat] = {
            "annual_cost_zar": round(total * annual, 0),
            "base_payroll_zar": round(base_payroll * annual, 0),
            "overtime_cost_zar": round(ot_cost * annual, 0),
            "locum_cost_zar": round(locum_cost * annual, 0),
            "lawful_coverage_pct": round(float(lawful_cov.mean()) * 100, 1),
            "actual_coverage_pct": round(float(actual_cov.mean()) * 100, 1),
            "mean_weekly_hours": round(float(sched.mean()) / N, 1),
            "overtime_hours": round(float(ot.sum()) * annual, 0),
            "bcea_breach_weeks_pct": round(float(np.mean(sched / N > LEGAL_WEEKLY_HOURS)) * 100, 0),
            "staffing_shortfall_nurses": round(
                float(np.mean(np.maximum(0.0, np.ceil(req_w / LEGAL_WEEKLY_HOURS) - N))), 1),
        }

    return {
        "success": True,
        "n_active": N,
        "mean_arrivals": ma,
        "sim_weeks": weeks,
        "lawful_weekly_cap_h": LEGAL_WEEKLY_HOURS,
        "strategies": out_strategies,
        "recommended": "forecast_lawful",
        "deployable": ["forecast_lawful"],   # unlawful strategies are benchmarks only
        "message": (f"Compared rostering strategies for {N} nurses at ~{ma:.0f} "
                    f"arrivals/day. Best is multi-objective: forecast-driven lawful "
                    f"rostering is the recommended balance; no roster closes the "
                    f"structural shortage (a hiring problem)."),
    }


# ─── Plan C: standing-policy store, per-family tuning, per-policy planning ───
#
# The chosen policy FAMILY is a standing decision (strategic); the tuner finds
# the best parameters WITHIN the family (tactical); the planner turns tuned
# parameters into this week's order rows. Store follows the /last pattern so
# the pages, the planner chips and the AI assistant all read the same state.

_POLICY_STATE: dict[str, Any] = {
    "policy": "dynamic",            # default standing policy: forecast base-stock
    "label": DEPLOYABLE_POLICIES["dynamic"]["label"],
    "params_by_item": None,         # sku -> tuned params (None until tuned)
    "tuned_at": None,
    "lead_time_mean": None,
    "service_level": None,
}


def get_policy_state() -> dict[str, Any]:
    return dict(_POLICY_STATE)


def set_policy(policy: str, tuned: Optional[dict] = None) -> dict[str, Any]:
    if policy not in DEPLOYABLE_POLICIES:
        raise ValueError(f"'{policy}' is not a deployable policy "
                         f"(choose from {list(DEPLOYABLE_POLICIES)})")
    _POLICY_STATE.update({
        "policy": policy,
        "label": DEPLOYABLE_POLICIES[policy]["label"],
        "params_by_item": (tuned or {}).get("params_by_item"),
        "tuned_at": (tuned or {}).get("tuned_at"),
        "lead_time_mean": (tuned or {}).get("lead_time_mean"),
        "service_level": (tuned or {}).get("service_level"),
    })
    return get_policy_state()


def reset_tuned_params() -> bool:
    """Forget tuned parameters but keep the adopted policy family.

    Returns True if anything was cleared.
    """
    keys = ("params_by_item", "tuned_at", "lead_time_mean", "service_level")
    cleared = any(_POLICY_STATE.get(k) is not None for k in keys)
    for k in keys:
        _POLICY_STATE[k] = None
    return cleared


def _clear_last() -> None:
    for k in _LAST:
        _LAST[k] = None


# Whether the most recent invalidation threw tuned settings away, so a run can
# tell the user to re-tune (a run never re-tunes on its own).
_TUNED_WAS_RESET = False


def tuned_was_reset() -> bool:
    return _TUNED_WAS_RESET


def _clear_plan() -> None:
    """Forget the last runs but keep the adopted family and its tuned settings."""
    global _TUNED_WAS_RESET
    _clear_last()
    _TUNED_WAS_RESET = False


def _invalidate() -> None:
    global _TUNED_WAS_RESET
    _clear_last()
    _TUNED_WAS_RESET = reset_tuned_params()


# Registered in this order so invalidate_all ends with the reset's result.
data_version.register("optimization_plan", _clear_plan)
data_version.register("optimization_engine", _invalidate)


def tune_policy(
    items: list[dict],
    policy: str,
    service_level: float = 0.95,
    lead_time_mean: Optional[float] = None,
) -> dict[str, Any]:
    """Per-item grid search of the family's parameters on the shared simulator.

    Candidates are scored on all SIM_SEEDS with common random numbers, and the
    grids include the textbook defaults, so `saving_vs_default` is a paired
    comparison that is non-negative by construction.
    """
    if policy not in DEPLOYABLE_POLICIES:
        raise ValueError(f"'{policy}' is not a deployable policy")
    z = _z_for(service_level)
    if lead_time_mean is None:
        lead_time_mean = float(np.mean([it.get("lead_time_days", 7) for it in items]))
    lead_time_sd = 0.3 * float(lead_time_mean)
    grid = _TUNE_GRIDS[policy]

    params_by_item: dict[str, dict] = {}
    tuned_costs, default_costs, services = [], [], []

    for item in items:
        streams = {s: _demand_stream(s, item["sku"], float(item["daily_demand_avg"]))
                   for s in SIM_SEEDS}
        best_params, best_cost = None, np.inf
        for cand in grid:
            c = 0.0
            for s in SIM_SEEDS:
                a, f = streams[s]
                c += _simulate_item_policy(item, a, f, policy, float(lead_time_mean),
                                           lead_time_sd, z, s, params=cand)["total_cost"]
            if c < best_cost:
                best_cost, best_params = c, cand
        params_by_item[str(item["sku"])] = dict(best_params)

        for s in SIM_SEEDS:
            a, f = streams[s]
            tuned_costs.append(_simulate_item_policy(
                item, a, f, policy, float(lead_time_mean), lead_time_sd, z, s,
                params=best_params))
            default_costs.append(_simulate_item_policy(
                item, a, f, policy, float(lead_time_mean), lead_time_sd, z, s)["total_cost"])
        services.extend(r["service_level"] for r in tuned_costs[-len(SIM_SEEDS):])

    tuned_total = float(np.mean([r["total_cost"] for r in tuned_costs]))
    default_total = float(np.mean(default_costs))
    result = {
        "success": True,
        "policy": policy,
        "label": DEPLOYABLE_POLICIES[policy]["label"],
        "service_level": service_level,
        "lead_time_mean": float(lead_time_mean),
        "n_items": len(items),
        "params_by_item": params_by_item,
        "tuned_cost_mean": round(tuned_total, 2),
        "default_cost_mean": round(default_total, 2),
        "saving_vs_default_pct": round(
            100.0 * (default_total - tuned_total) / max(1.0, default_total), 1),
        "service_level_mean": round(float(np.mean(services)) * 100, 1),
        "tuned_at": datetime.now().isoformat(timespec="seconds"),
    }
    return result


def run_supply_policy(
    forecast: dict,
    items: list[dict],
    policy: str,
    service_level: float = 0.95,
    params_by_item: Optional[dict] = None,
) -> dict[str, Any]:
    """Policy-aware counterpart of run_supply: plan under the standing policy,
    update the shared cache, return the page payload slice."""
    res = plan_orders_for_policy(policy, items, forecast, service_level, params_by_item)
    _LAST["forecast"] = forecast
    _LAST["supply"] = res
    if _LAST.get("meta") is None:
        _LAST["meta"] = _meta(forecast, service_level=service_level)
    _LAST["meta"]["supply_policy"] = policy
    _LAST["meta"]["supply_policy_label"] = DEPLOYABLE_POLICIES[policy]["label"]
    _LAST["impact"] = _build_impact()
    return {"meta": _LAST["meta"], "forecast": forecast, "supply": res, "impact": _LAST["impact"]}


def plan_orders_for_policy(
    policy: str,
    items: list[dict],
    forecast: dict,
    service_level: float = 0.95,
    params_by_item: Optional[dict] = None,
) -> dict[str, Any]:
    """This week's order rows under the standing policy.

    ss_static and dynamic reuse the validated Monte-Carlo (s,S) engine
    (ss_static = mean-based: forecast factor 1, no forecast-error term;
    dynamic = the existing forecast-driven optimisation). s_q and r_s build
    day-0 order decisions from their (tuned or textbook) parameters, with
    before/after costs from the shared arm simulator (naive = before).
    """
    if policy == "dynamic":
        res = reorder_supply(items, forecast_factor(forecast), service_level=service_level,
                             forecast_rel_err=forecast_rel_err(forecast))
        res["policy"], res["policy_label"] = policy, DEPLOYABLE_POLICIES[policy]["label"]
        return res
    if policy == "ss_static":
        res = reorder_supply(items, 1.0, service_level=service_level, forecast_rel_err=0.0)
        res["policy"], res["policy_label"] = policy, DEPLOYABLE_POLICIES[policy]["label"]
        return res
    if policy not in ("s_q", "r_s"):
        raise ValueError(f"'{policy}' is not a deployable policy")

    z = _z_for(service_level)
    p_all = params_by_item or {}
    lead_mean = float(np.mean([float(it.get("lead_time_mean_days") or 5) for it in items]))
    lead_sd = 0.3 * lead_mean
    annual = 365.0 / SIM_HORIZON_DAYS

    orders = []
    before_total = after_total = 0.0
    order_cost = 0.0
    n_to_order = n_at_risk = 0
    breakdown_before = {"ordering": 0.0, "holding": 0.0, "stockout": 0.0, "wastage": 0.0}
    breakdown_after = dict(breakdown_before)

    rng = np.random.default_rng(42)
    paired_saving = np.zeros(len(REPORT_SEEDS), dtype=float)
    cp_total = 0.0
    cp_days = 0.0
    cp_items = 0
    for it in items:
        realised = it.get("total_cost_zar")
        if realised is not None:
            cp_total += float(realised)
            cp_days = max(cp_days, float(it.get("observed_days") or OBSERVED_PERIOD_DAYS))
            cp_items += 1

        d_avg = float(it.get("mean_daily_consumption") or 0)
        sd = float(it.get("sd_daily_consumption") or 0) or max(1.0, 0.3 * d_avg)
        L = max(1, int(round(float(it.get("lead_time_mean_days") or 5))))
        _cur = it.get("current_stock_units")
        on_hand = float(_cur if _cur is not None else (it.get("avg_stock_on_hand") or 0))
        price = float(it.get("unit_price_zar") or 0)
        params = p_all.get(str(it.get("item_id") or it.get("sku") or it.get("item_name")), {})

        safety = z * sd * math.sqrt(L) * float(params.get("s_mult", 1.0))
        s_pt = d_avg * L * float(params.get("s_mult", 1.0)) + safety
        K = float(it.get("ordering_cost_zar") or 50.0)
        H = price * 0.25
        D_annual = d_avg * 365
        eoq = math.sqrt(2 * D_annual * K / H) if (H > 0 and D_annual > 0) else max(1.0, d_avg * 7)
        eoq *= float(params.get("q_mult", 1.0))
        R = int(params.get("R", REVIEW_PERIOD_DAYS))
        S_rs = (d_avg * (L + R) + safety) * float(params.get("S_mult", 1.0))

        order_qty, order_up_to = 0, (s_pt + eoq if policy == "s_q" else S_rs)
        status = "ok"
        if policy == "s_q" and on_hand <= s_pt:
            order_qty = max(1, int(round(eoq)))
        elif policy == "r_s" and on_hand < S_rs:
            order_qty = max(1, int(round(S_rs - on_hand)))
        if order_qty:
            status = "order_now"
            n_to_order += 1
            order_cost += order_qty * price
        if on_hand < safety:
            n_at_risk += 1
        elif d_avg > 0 and on_hand > order_up_to * 2.5:
            status = "excess"

        # Before/after from the shared arm simulator: naive vs this policy,
        # averaged over all SIM_SEEDS with common random numbers per seed.
        sim_item = {"sku": str(it.get("item_id") or it.get("item_name")),
                    "daily_demand_avg": d_avg, "unit_cost": price,
                    "holding_rate": 0.25, "ordering_cost": K}
        b_cost = a_cost = 0.0
        n_rep = len(REPORT_SEEDS)
        for si, seed in enumerate(REPORT_SEEDS):
            actual, fc = _demand_stream(seed, sim_item["sku"], d_avg)
            b = _simulate_item_policy(sim_item, actual, fc, "naive", lead_mean, lead_sd, z, seed)
            a = _simulate_item_policy(sim_item, actual, fc, policy, lead_mean, lead_sd, z, seed,
                                      params=params or None)
            b_cost += b["total_cost"] / n_rep
            a_cost += a["total_cost"] / n_rep
            # Same seed = same demand stream for both arms, so this difference
            # is paired and the spread across seeds is a real interval.
            paired_saving[si] += b["total_cost"] - a["total_cost"]
            for kk in ("ordering", "holding", "stockout"):
                breakdown_before[kk] += b[kk] / n_rep
                breakdown_after[kk] += a[kk] / n_rep
        before_total += b_cost
        after_total += a_cost

        days_cover = round(on_hand / d_avg, 1) if d_avg > 0 else None
        orders.append(_order_row(it, on_hand, d_avg, L, safety, s_pt, order_up_to,
                                 order_qty, price, days_cover, status,
                                 saved=round(max(0.0, (b_cost - a_cost) * annual), 0)))

    rank = {"order_now": 0, "excess": 1, "ok": 2}
    abc = {"A": 0, "B": 1, "C": 2}
    orders.sort(key=lambda o: (rank.get(o["status"], 9), abc.get(o["abc_class"], 9), -o["order_cost_zar"]))

    before_a, after_a = before_total * annual, after_total * annual
    saving_a = max(0.0, before_a - after_a)
    n_rep = len(REPORT_SEEDS)
    half_width = (float(_Z95 * paired_saving.std(ddof=1) / math.sqrt(n_rep)) * annual
                  if n_rep > 1 else 0.0)

    # No current-practice comparison here: this arm simulator prices holding at a
    # flat 25% rate and shortage at 5x unit cost, which is NOT the basis the
    # recorded spend was measured on. Dividing one by the other would produce a
    # confident-looking percentage that means nothing.
    current_practice = None

    return {
        "policy": policy,
        "policy_label": DEPLOYABLE_POLICIES[policy]["label"],
        "service_level": service_level,
        "horizon_days": SIM_HORIZON_DAYS,
        "n_reps": n_rep,
        "cost": {
            "before_zar": round(before_a, 0),
            "after_zar": round(after_a, 0),
            "saving_zar": round(saving_a, 0),
            "saving_pct": round(saving_a / before_a * 100, 1) if before_a else 0.0,
            "saving_half_width_zar": round(half_width, 0),
            "saving_low_zar": round(max(0.0, saving_a - half_width), 0),
            "saving_high_zar": round(saving_a + half_width, 0),
            "basis": "annualised expected total cost (policy-arm model, 95% CI from paired demand scenarios)",
            "cost_basis": "synthetic",  # flat 25% holding, 5x unit-cost shortage proxy
            "engine": "arm_sim",
            "comparable_with_mc_engine": False,
            "comparison_caveat": ("Costs from the policy-arm model are on a modelled "
                                  "cost basis and are NOT comparable with the (s,S) "
                                  "engine's rand figures or with recorded spend. "
                                  "Compare policy-arm results only with each other."),
            "baseline": "naive",
            "baseline_label": "Textbook reference: flat monthly bulk order, no forecast",
            "baseline_caveat": ("The naive arm ignores the forecast entirely, so it is a "
                                "lower bound on sensible practice, not what the hospital "
                                "does today. See current_practice."),
        },
        "current_practice": current_practice,
        "cost_breakdown": {
            "before": {k: round(v * annual, 0) for k, v in breakdown_before.items()},
            "after": {k: round(v * annual, 0) for k, v in breakdown_after.items()},
        },
        "kpis": {
            "items_total": len(items),
            "items_to_order": n_to_order,
            "items_at_risk_now": n_at_risk,
            "order_cost_zar": round(order_cost, 0),
            "stockout_risk_addressed_zar": round(max(0.0, (breakdown_before["stockout"]
                                                           - breakdown_after["stockout"]) * annual), 0),
        },
        "orders": orders,
    }
