# HealthForecast AI

Decision support for a hospital emergency department. The app forecasts daily
patient arrivals, turns the forecast into a lawful nurse roster and a medicine
reorder plan, and explains the results through a read-only AI assistant.
Companion to an MSc dissertation (see "Companion repositories").

Live: https://healthforecast.jlwanalytics.com (Render, deploys `main` automatically).

## How it works

| Step | What happens | Code |
|---|---|---|
| Data | Monthly ED registers are transformed in memory into four tables (daily and hourly arrivals, overall and by specialty) | `api/core/transform/`, `api/core/joins.py` |
| Forecast | Two engines retrained on every run: SARIMAX (weekly seasonality) and Gradient Boosting on calendar, holiday and recent-arrival features. Multi-day forecasts are recursive: each predicted day feeds the next | `api/core/forecasting.py` |
| Validation | Rolling-origin backtest at the planning horizon (MAE, RMSE, MASE against "same as last week", interval coverage). The plans size their safety buffers from this backtest's RMSE | `api/core/validation.py` |
| Optimise | Nurse roster: integer programme (PuLP/CBC) with legal hours, 12-hour rest and skill-mix rules. Supply: (s,S) reorder policy per item, tuned by simulation | `api/core/optimization_engine.py` |
| Explain | AI assistant with read-only tools over the last results; it can propose a run but never decides | `api/ai/` |

Everything runs on demand: one pipeline job (`api/core/pipeline/`) runs the
steps in order, and every page reads that run's cached result.

## Project structure

```
api/                 FastAPI backend (thin routers, logic in core/)
  core/              forecasting, validation, optimisation, pipeline, security
  routers/           HTTP endpoints
  ai/                assistant, tools, knowledge cards, audit
  tests/             pytest suite (run in CI)
  external/msc-modelling   thesis artefacts (git submodule)
src/                 React 18 + Vite frontend
tests/               Playwright responsive suite (run in CI)
docs/                guides and plans
```

## Run locally

Backend (port 8000):

```powershell
cd api
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.lock
python main.py
```

Frontend (port 5173), in a second terminal:

```powershell
npm ci
npm run dev
```

If the forecast pages return 503, fetch the thesis submodule:
`git submodule update --init --recursive`.

## Tests

```powershell
cd api; .venv\Scripts\python.exe -m pytest -q     # backend
npm run build; npx playwright test                 # responsive frontend suite
```

## Companion repositories

- Modelling and evaluation (thesis models): [msc-modelling](https://github.com/Jonathan-Lukwichi/msc-modelling)
- EDA pipeline: [msc-thesis--exploratory-data-analysis](https://github.com/Jonathan-Lukwichi/msc-thesis--exploratory-data-analysis)
- Upstream ETL: [msc-thesis--data-transformation-pipeline-](https://github.com/Jonathan-Lukwichi/msc-thesis--data-transformation-pipeline-)
