"""Read-only tools the Ask-chat can call. Each wraps an existing app endpoint
and trims the result to keep token cost low. Every tool here only reads: there
are no state-changing tools in this module by design.

The chat's run tools live apart, in ai/run_tools.py. They only check the data,
read a run's status and PROPOSE steps; a run starts only when the user confirms
it through POST /api/ai/run, never on the model's say-so."""
from __future__ import annotations
import os
from typing import Any

import httpx

_BASE = (os.getenv("SELF_BASE_URL")
         or f"http://127.0.0.1:{os.getenv('PORT', '8000')}").rstrip("/")


# Anthropic tool schemas (read-only).
TOOL_SCHEMAS = [
    {
        "name": "get_forecast",
        "description": "Get the patient-arrivals forecast. Returns the LAST forecast the user ran in the app — the exact same numbers, model and horizon currently shown on the Forecast page — or runs a fresh one only if the user hasn't run any yet. Always tell the user which model produced it (the 'model' field) and, for specialty runs, which specialty. Use for questions about predicted arrivals on any day in the forecast window.",
        "input_schema": {
            "type": "object",
            "properties": {
                "horizon": {"type": "integer", "enum": [1, 7, 30], "description": "Only used for the fresh-run fallback. Days ahead (1, 7, or 30)."},
                "model": {"type": "string", "enum": ["statistical", "ml"], "description": "Only used for the fresh-run fallback; default ml."},
            },
        },
    },
    {
        "name": "get_supply_status",
        "description": "Get current inventory/supply status: service level, items at risk of stockout, costs, and ABC breakdown. Use for questions about stock, reorders, or stockout risk.",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "get_staff_status",
        "description": "Get the CURRENT nurse staffing state: coverage, nurse shortfall, and the per-shift breakdown. Use ONLY for questions about the situation as it stands today. NOT for 'best roster', 'how many nurses do we need', or planning questions — use get_optimization for those (it holds the demand-matched roster).",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "get_optimization",
        "description": "READ the last forecast-driven optimization plan (never triggers a run): the cheapest lawful nurse roster that covers the forecast (lawful coverage, nurse shortfall, locum hours) and this week's reorder plan under the hospital's STANDING supply policy (the result names the policy family used, e.g. (s,Q) or forecast base-stock, and whether its parameters are tuned). Use for questions about what to do next week, the optimal roster, what to reorder, or which reorder policy is in force. If no plan exists, it says so — tell the user to press Run on the Optimization page.",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "get_explore_findings",
        "description": "Get the headline findings of the exploratory data analysis (the Explore page): typical and busy-day arrival levels, demand shifts such as pre- vs post-COVID, seasonality and calendar effects, computed from the real hospital history. These are the same findings the Explore page shows. Use for questions about patterns in the historical data, what the EDA found, or what is going on in the data.",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "lookup_knowledge",
        "description": "Look up a plain-language explanation of a PAGE, a LABEL, or a METHOD or CONCEPT. Page guides cover every page (Dashboard, Data Hub, Prepare, Explore, the forecast pages, Staff Planner, Supply Planner, Optimization, Action Center, sign-in and roles): what it is for, what each column and abbreviation means (PN, EN, ENA, payroll, BCEA, ABC, days cover, reorder point…), how to use it and how it helps a decision. Methods and concepts: the app's methods (forecast engines, multi-step, backtesting, (s,S), safety stock, inventory costs, Monte-Carlo, the staffing programme) PLUS the statistics and supply-chain foundations for interpreting scenarios: common vs special cause variation (is a spike real?), planning with spread not averages, count distributions and overdispersion, confidence intervals and real-vs-noise differences, correlation vs causation, autocorrelation, Pareto/ABC prioritisation, fair policy comparisons, PDSA adoption cycles, the bullwhip effect, risk pooling, lead time rules, push vs pull, the value of information — and machine-learning foundations: what ML is, overfitting and held-out validation, features and leakage, preprocessing, the bias-variance trade-off (why not deep learning here), and ensembles/boosting. Returns a short teaching summary and its source. Use it whenever you interpret WHY something looks the way it does, alongside (not instead of) the live-number tools.",
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "The concept or question to explain, e.g. 'safety stock' or 'how does the ML forecast work'."},
            },
            "required": ["query"],
        },
    },
]


# ── Territory ────────────────────────────────────────────────────────────────
# Which scope each live-data tool reads from. `lookup_knowledge` is deliberately
# absent: teaching content explains a CONCEPT and leaks no hospital number, so
# every role gets it. The rest read live operational data and are filtered to
# the caller's territory — otherwise the page gate is theatre, because a stock
# manager who cannot open the Staffing page could simply ask the chat box for
# the nurse shortfall and get it.
TOOL_SCOPE = {
    "get_forecast":      "forecast:read",
    "get_supply_status": "supply:read",
    "get_staff_status":  "staff:read",
    "get_optimization":  None,      # split per half at execution time
    "get_explore_findings": "data:read",
    "lookup_knowledge":  None,      # universal
}


def schemas_for(user) -> list[dict]:
    """The tool schemas this caller may use. Filtering the SCHEMA (not just the
    result) matters: a tool the model cannot see is one it cannot promise the
    user an answer from and then fail to deliver."""
    if user is None:
        return list(TOOL_SCHEMAS)
    out = []
    for schema in TOOL_SCHEMAS:
        scope = TOOL_SCOPE.get(schema["name"])
        if scope is None or user.can(scope):
            out.append(schema)
    return out


def _staff_cost_view(staff: dict) -> dict:
    """The staffing costs, labelled: one planned week, two comparisons."""
    c = staff.get("cost") or {}
    cur = staff.get("current_practice") or {}
    return {
        "period": "ONE WEEK (the planned week). Only saving_per_year is yearly.",
        "compared_with": ("a roster planned without a forecast: every day staffed to the "
                          "week's average level, then faced with the forecast demand. When "
                          "every nurse is already at the legal maximum, the saving is zero"),
        "flat_average_roster_cost": c.get("before_zar"),
        "forecast_matched_roster_cost": c.get("after_zar"),
        "saving_this_week": c.get("saving_zar"),
        "saving_pct": c.get("saving_pct"),
        "saving_per_year": c.get("saving_annual_zar"),
        "recorded_current_spend_per_week": cur.get("weekly_zar"),
        "versus_recorded_current_spend": cur.get("interpretation"),
    }


def _supply_cost_view(supply: dict) -> dict:
    """The supply costs, labelled: already per year, two comparisons."""
    c = supply.get("cost") or {}
    cur = supply.get("current_practice") or {}
    return {
        "period": "PER YEAR. These are already annual figures: never multiply them by 52.",
        "compared_with": c.get("baseline_label"),
        "comparison_caveat": c.get("baseline_caveat"),
        "reference_policy_cost": c.get("before_zar"),
        "planned_policy_cost": c.get("after_zar"),
        "saving_per_year": c.get("saving_zar"),
        "saving_per_year_95pct_range": [c.get("saving_low_zar"), c.get("saving_high_zar")],
        "saving_pct": c.get("saving_pct"),
        "recorded_current_cost_per_year": cur.get("annual_zar"),
        "saving_vs_recorded_current_per_year": cur.get("saving_vs_current_zar"),
        "saving_vs_recorded_current_pct": cur.get("saving_vs_current_pct"),
        "versus_recorded_current_note": cur.get("note"),
    }


def _filter_optimization(payload: dict, user) -> dict:
    """The optimisation plan holds both halves. A manager sees their own."""
    if user is None:
        return payload
    see_staff = user.can("staff:read")
    see_supply = user.can("supply:read")
    if see_staff and see_supply:
        return payload
    out = dict(payload)
    if not see_staff:
        for k in ("staff", "staff_by_shift", "roster", "staff_cost_weekly_zar"):
            out.pop(k, None)
    if not see_supply:
        for k in ("supply", "orders_now", "supply_cost_annual_zar",
                  "supply_plan_policy", "standing_supply_policy",
                  "policy_parameters_tuned"):
            out.pop(k, None)
    out["_scope_note"] = (
        f"Some of this plan is outside your area ({'staffing' if not see_staff else 'supply'}) "
        "and has been left out.")
    return out


def _window_note(days: list[dict]) -> str | None:
    """Flag when the whole forecast window lies in the past, so the assistant
    tells the user it is a historical run/backtest — not the week ahead."""
    try:
        from datetime import date
        last = max(str(d.get("date") or "") for d in days) if days else ""
        if last and last < date.today().isoformat():
            return ("NOTE: this forecast window ends in the past — it is a historical "
                    "run/backtest the user made, not the week ahead. Say so in one "
                    "short clause when presenting it.")
    except Exception:
        pass
    return None


def _get(path: str) -> dict:
    with httpx.Client(timeout=120) as c:
        r = c.get(f"{_BASE}{path}")
        return r.json() if r.headers.get("content-type", "").startswith("application/json") else {"error": r.text[:300]}


def _post(path: str, body: dict) -> dict:
    with httpx.Client(timeout=120) as c:
        r = c.post(f"{_BASE}{path}", json=body)
        return r.json() if r.headers.get("content-type", "").startswith("application/json") else {"error": r.text[:300]}


# Where the stock and staffing numbers come from, in neutral words. By
# Jonathan's decision (2026-11-11) no tool result labels the data by origin:
# the presenter says so in person. If the user asks directly, the assistant
# answers from the DATA ORIGIN note in its system prompt (ai/chat.py), which
# stays truthful.

def _supply_source() -> str:
    return ("the inventory files (item catalogue and daily stock movements) used in the "
            "latest pipeline run. Say so if asked where the numbers come from.")


def _staff_source(n_active, days) -> str:
    pool = f"a {n_active}-nurse pool" if n_active else "a nurse pool"
    return (f"the staffing files ({pool} over {days} days) used in the latest pipeline "
            "run. Say so if asked where the numbers come from.")


# Before a step has run there are no figures from it: the result routes refuse
# (core/security.py), and each tool says so in words instead of reaching for
# default numbers. Teaching cards hold no hospital number, so lookup_knowledge
# still answers. The step is the one that makes the tool's result.
TOOL_STEP = {
    "get_forecast": "forecast",
    "get_supply_status": "supply",
    "get_staff_status": "staff",
    "get_optimization": "optimise",
    "get_explore_findings": "arrivals",
}

WHAT = {
    "forecast": "forecast",
    "supply": "supply analysis",
    "staff": "staffing analysis",
    "optimise": "optimization plan",
    "arrivals": "patient-arrivals analysis",
}


def no_data(step: str) -> dict[str, Any]:
    return {
        "error": (f"No {WHAT[step]} yet: that step has not run on this server, so there "
                  "are no figures to report. Say exactly that. If you may run steps for "
                  "this user, offer to run it with propose_run; otherwise ask them to "
                  "upload their data on the Data Hub and run the pipeline, or to press "
                  "'Use the sample data' on any results page. Do not estimate or quote "
                  "any number."),
        "no_data": True,
        "step": step,
    }


def execute(name: str, inp: dict[str, Any], user=None) -> dict[str, Any]:
    """Run a tool, return a compact result dict (or an error explaining the fix).

    `user` is the authenticated caller, or None when identity is unavailable
    (the Action Center generator calls these internally). When a user is given,
    the tool is refused unless they hold its scope — enforced HERE as well as in
    `schemas_for`, because a model can name a tool it was never offered."""
    scope = TOOL_SCOPE.get(name)
    if user is not None and scope is not None and not user.can(scope):
        return {"error": (f"Out of scope: your role ({user.role}) does not cover this. "
                          "Tell the user plainly that this area is not theirs to see, "
                          "and suggest who would have it."),
                "out_of_scope": True}
    step = TOOL_STEP.get(name)
    if step is not None:
        from core.pipeline import job   # lazily: the pipeline imports routers
        if not job.step_ready(step):
            return no_data(step)
    try:
        if name == "get_forecast":
            # Read ONLY the run already materialised in the app (the /last
            # pattern). The assistant never runs a forecast of its own: the
            # engines are not perfectly deterministic, so a private run would
            # disagree with the screen, and it would silently replace the
            # user's "last forecast".
            last = _get("/api/forecast/last")
            if not (last.get("available") and (last.get("result") or {}).get("forecast")):
                return {"error": ("No forecast has been run in the app since the server last "
                                  "started, so there are no forecast numbers to report. Say "
                                  "exactly that, and tell the user to open the Dashboard or "
                                  "press Run on the Total ED page. Do not estimate.")}
            d = last["result"]
            where = "a specialty forecast page" if last.get("kind") == "specialty" else \
                    "the Dashboard or the Total ED forecast page"
            source = (f"the forecast last run in the app (on {where}) at "
                      f"{last.get('ran_at', 'an unknown time')} — the same numbers shown on screen")
            days = d.get("forecast", [])
            model_label = {"ml": "best ML model", "statistical": "best statistical model"}.get(
                d.get("requested_model"), d.get("requested_model") or "unknown")
            note = _window_note(days)
            return {
                # NOTE: accuracy/error figures are deliberately omitted — the public
                # assistant must not quote accuracy numbers (see chat prompt).
                **({"window_note": note} if note else {}),
                "source": source,
                # Words, not scores: accuracy figures are admin-only.
                "trust": (
                    "checked against what actually happened in this window" if d.get("is_backtest")
                    else ("checked against past weeks; "
                          + ("it beats the simple rule 'next week repeats last week'"
                             if (d.get("validation") or {}).get("beats_seasonal_naive")
                             else "it does NOT beat the simple rule 'next week repeats last week'"))
                    if d.get("validated")
                    else "not yet checked against past weeks"),
                "model": model_label,
                "specialty": d.get("requested_specialty"),
                "is_backtest": d.get("is_backtest", False),
                "horizon_days": len(days),
                "forecast_start": d.get("forecast_start"),
                "total": round(sum(x["predicted"] for x in days)),
                "busiest": max(days, key=lambda x: x["predicted"], default=None) and {
                    "date": max(days, key=lambda x: x["predicted"])["date"],
                    "predicted": round(max(days, key=lambda x: x["predicted"])["predicted"])},
                "days": [{"date": x["date"], "predicted": round(x["predicted"]),
                          "range": [round(x["lower"]), round(x["upper"])],
                          **({"actual": round(x["actual"])} if x.get("actual") is not None else {})}
                         for x in days],
            }
        if name == "get_supply_status":
            d = _get("/api/supply/overview")
            if d.get("error") or d.get("detail"):
                return {"error": "Supply data not available — the inventory files may not be loaded."}
            return {
                "source": (_supply_source()),
                "kpis": d.get("kpis"),
                "items_at_risk": d.get("items_at_risk"),
                "at_risk": [{"item": i["item_name"], "class": i["abc_class"],
                             "service_pct": i["service_level"], "stockout_events": i["stockout_events"]}
                            for i in d.get("items", []) if i.get("status") == "stockout"][:8],
            }
        if name == "get_staff_status":
            d = _get("/api/staff/overview")
            if d.get("error") or d.get("detail"):
                return {"error": "Staffing data not available — the staffing files may not be loaded."}
            k = d.get("kpis") or {}
            days = d.get("days_covered")
            # Decision numbers ONLY. Payroll, weekly-hours averages and BCEA
            # breach counts are deliberately omitted from the chat payload —
            # they belong to the Staffing page explainer, not conversational
            # answers (the model cannot recite what it never sees).
            # Shift totals are summed over the whole simulated period; they
            # are renamed so they can never be read out as a weekly figure.
            shifts = [{
                "shift": s.get("shift"),
                "avg_nurses_required_per_shift": s.get("avg_required"),
                "avg_nurses_filled_per_shift": s.get("avg_filled"),
                "locum_hours_total_over_period": s.get("locum_hours"),
            } for s in (d.get("shifts") or [])]
            return {
                "source": _staff_source(k.get("n_active_staff"), days),
                "period_days": days,
                "note": ("Current state only, over the recorded history. For COSTS, savings, "
                         "the demand-matched BEST roster or next week's shortfall, ALSO call "
                         "get_optimization (it holds them); only if it says no plan exists, "
                         "tell the user to run the staff optimization on the Optimization page. "
                         "The staffing_shortfall here is against AVERAGE past demand; "
                         "get_optimization's is against the forecast week, so the two can "
                         "differ: say which one you quote. Locum "
                         f"hours are TOTALS over all {days} days, not per week."),
                "kpis": {key: k.get(key) for key in (
                    "lawful_coverage_pct", "coverage_pct", "staffing_shortfall",
                    "nurses_needed_legal", "nurses_needed_fte", "n_active_staff", "n_posts")},
                "definitions": {
                    "coverage_pct": "share of required shifts actually filled — reached only by nurses working beyond the legal limit",
                    "lawful_coverage_pct": "share of required shifts the nurses COULD fill if each worked only the legal 45 hours a week; the gap to coverage_pct is the overwork",
                    "staffing_shortfall": "extra nurses needed to cover demand within the legal 45-hour week (whole nurses: nurses_needed_legal minus n_active_staff)",
                    "nurses_needed_legal": "whole nurses needed at lawful hours: the workload in full-time equivalents rounded UP",
                    "nurses_needed_fte": "the workload in full-time equivalents (can be fractional); quote nurses_needed_legal as the headcount",
                },
                "shifts": shifts,
            }
        if name == "get_explore_findings":
            # Deterministic analyses of the merged history: the same call the
            # Explore page makes returns the same findings, so no /last cache
            # is needed for the numbers to agree with the screen.
            d = _get("/api/explore/findings")
            if d.get("error") or d.get("detail") or not d.get("findings"):
                return {"error": "No exploratory findings are available yet — the data groups may not be built. Tell the user to open the Prepare page."}
            return {
                "source": "the Explore page's findings, computed from the real hospital arrival history",
                "note": ("'possible_reason' is a suggested explanation that has NOT been "
                         "statistically tested. Present it as a possibility, never as a proven cause."),
                "findings": [{
                    "title": f.get("title"), "headline": f.get("headline"),
                    "summary": f.get("summary"), "possible_reason": f.get("mechanism"),
                    "suggested_action": f.get("action"),
                } for f in d["findings"][:8]],
            }
        if name == "lookup_knowledge":
            from ai import knowledge
            cards = knowledge.search(inp.get("query", ""), k=2)
            if not cards:
                return {"note": "No specific card matched; explain from general knowledge but keep it simple and grounded.",
                        "available_topics": knowledge.topics()}
            return {"cards": cards}
        if name == "get_optimization":
            # Plan C: everything computes on demand from the page. This tool
            # only READS the materialized last plan; it never triggers a run.
            d = _get("/api/optimization/last")
            pol = ((_get("/api/optimization/policy") or {}).get("state")) or {}
            policy_info = {
                "standing_supply_policy": pol.get("label"),
                "policy_parameters_tuned": bool(pol.get("tuned_at")),
            }
            if not d or (not d.get("staff") and not d.get("supply")):
                return {
                    "error": ("No optimization plan has been run yet — nothing computes "
                              "automatically. Tell the user: press 'Run staff optimization' "
                              "and 'Run supply optimization' on the Optimization page."),
                    **policy_info,
                }
            staff = d.get("staff") or {}; supply = d.get("supply") or {}
            sk = staff.get("kpis") or {}; sc = staff.get("cost") or {}
            uk = supply.get("kpis") or {}; uc = supply.get("cost") or {}
            return _filter_optimization({
                **policy_info,
                "supply_plan_policy": supply.get("policy_label"),
                "week_starting": (d.get("forecast") or {}).get("week_starting"),
                "forecast_source": (d.get("forecast") or {}).get("source"),
                # Each cost block states its period and its comparison, so a
                # weekly figure is never annualised twice or read as yearly.
                "staff_cost_weekly_zar": _staff_cost_view(staff),
                "staff": {k: sk.get(k) for k in (
                    "lawful_coverage_pct", "staffing_shortfall", "nurses_needed_lawful",
                    "nurses_available", "locum_hours", "unfilled_slots")},
                # Nurses by staff_id only: names are never read out.
                "roster": [{"nurse": r.get("staff_id"), "role": r.get("category"),
                            "shifts": r.get("shifts_assigned")}
                           for r in (staff.get("roster") or []) if r.get("n_shifts")],
                "staff_by_shift": [{"shift": s["shift"], "required": s["required"],
                                    "assigned": s["assigned"], "unfilled": s["unfilled"]}
                                   for s in (staff.get("shifts") or [])],
                "supply_cost_annual_zar": _supply_cost_view(supply),
                "supply": {k: uk.get(k) for k in (
                    "items_to_order", "items_total", "order_cost_zar",
                    "stockout_risk_addressed_zar", "items_at_risk_now")},
                "orders_now": [{"item": o["item_name"], "qty": o["order_qty"],
                                "abc": o["abc_class"], "cost_zar": o["order_cost_zar"]}
                               for o in (supply.get("orders") or []) if o["status"] == "order_now"][:8],
            }, user)

    except Exception as e:
        return {"error": f"tool failed: {type(e).__name__}: {e}"}
    return {"error": f"unknown tool {name}"}
