// Dev: Vite on :5173 talks to the API on :8000. Production: the API serves the
// built frontend itself, so requests are same-origin (empty base).
// In dev the API host follows the page's host: browsers treat `localhost` and
// `127.0.0.1` as different sites, so a hard-coded host drops the SameSite=strict
// session cookie whenever the page was opened under the other name.
const API_BASE = import.meta.env.VITE_API_BASE_URL
  || (import.meta.env.DEV ? `http://${window.location.hostname}:8000` : '');

// `as: 'blob'` returns the body as a Blob (file downloads); otherwise JSON.
async function request(path, { method = 'GET', body, signal, as = 'json' } = {}) {
  // credentials:'include' so the HttpOnly session cookie travels in dev, where
  // the SPA is on :5173 and the API on :8000. In production both are the same
  // origin and this is a no-op.
  const opts = { method, signal, credentials: 'include' };
  // FormData goes as multipart; a File/Blob goes as the raw body, unwrapped.
  if (body instanceof FormData || body instanceof Blob) {
    opts.body = body;
  } else if (body !== undefined) {
    opts.headers = { 'Content-Type': 'application/json' };
    opts.body = JSON.stringify(body);
  }
  const res = await fetch(`${API_BASE}${path}`, opts);
  if (!res.ok) {
    let detail = null;
    let parsed = null;
    try {
      parsed = await res.json();
      detail = parsed?.detail ?? parsed;
    } catch {
      try { detail = await res.text(); } catch { /* ignore */ }
    }
    const messageText =
      typeof detail === 'string'
        ? detail
        : (detail && typeof detail === 'object' && detail.message)
          ? detail.message
          : detail
            ? JSON.stringify(detail)
            : `${res.status} ${res.statusText}`;
    const err = new Error(`${res.status} ${res.statusText} — ${path}: ${messageText}`);
    err.status = res.status;
    err.detail = detail;
    throw err;
  }
  return as === 'blob' ? res.blob() : res.json();
}

export const api = {
  auth: {
    login:  (username, password) =>
      request('/api/auth/login', { method: 'POST', body: { username, password } }),
    logout: () => request('/api/auth/logout', { method: 'POST' }),
    me:     () => request('/api/auth/me'),
    users:  () => request('/api/auth/users'),
  },

  // Action Center decisions. These persist server-side and carry the signed-in
  // user, so the trail survives a refresh and names a real person.
  actions: {
    decide:    (body) => request('/api/actions/decision', { method: 'POST', body }),
    decisions: () => request('/api/actions/decisions'),
    history:   ({ action_key = null, limit = 100 } = {}) => {
      const qs = new URLSearchParams({ limit: String(limit) });
      if (action_key) qs.set('action_key', action_key);
      return request(`/api/actions/history?${qs.toString()}`);
    },
  },

  forecastDemo: (signal) => request('/api/forecast/demo', { signal }),

  forecast: {
    run: ({ model = 'statistical', horizon = 7, alias = null, start_date = null } = {}) =>
      request('/api/forecast/run', {
        method: 'POST',
        body: { model, horizon, alias, start_date },
      }),
    // Rolling-origin backtest for one engine at one horizon. On demand only:
    // it costs one model fit per fold, so nothing calls it on page load.
    validate: ({ model = 'ml', horizon = 7, group = 'g1', specialty = null, n_folds = 6 } = {}) =>
      request('/api/forecast/validate', {
        method: 'POST',
        body: { model, horizon, group, specialty, n_folds },
      }),
    validateLast: () => request('/api/forecast/validate/last'),

    specialty: ({ specialty, model = 'statistical', horizon = 7, alias = null, resolution = 'daily', start_date = null } = {}) =>
      request('/api/forecast/specialty', {
        method: 'POST',
        body: { specialty, model, horizon, alias, resolution, start_date },
      }),
    coverage: (group = 'g1', signal) =>
      request(`/api/forecast/coverage?group=${group}`, { signal }),
    engines: ({ group = 'g1', specialty = null } = {}, signal) =>
      request(`/api/forecast/engines?group=${group}${specialty ? `&specialty=${encodeURIComponent(specialty)}` : ''}`, { signal }),
    demo: (signal) => request('/api/forecast/demo', { signal }),
    // The last per-specialty run for one specialty — read-only.
    specialtyLast: (specialty, signal) =>
      request(`/api/forecast/specialty/last?specialty=${encodeURIComponent(specialty)}`, { signal }),
    // The last materialized forecast run — read-only, never triggers a fresh run.
    last: (signal) => request('/api/forecast/last', { signal }),
  },

  flow: {
    // Patient flow (Explore): the last overnight and ward-admission forecast,
    // and the triage priority figures (read-only).
    last: (signal) => request('/api/flow/last', { signal }),
    triage: (signal) => request('/api/flow/triage', { signal }),
  },

  datasets: {
    inventory: (signal) => request('/api/datasets/inventory', { signal }),
    get: (id, signal) => request(`/api/datasets/${id}`, { signal }),
    preview: (id, n = 10, signal) =>
      request(`/api/datasets/${id}/preview?n=${n}`, { signal }),
    upload: (id, file) => {
      const fd = new FormData();
      fd.append('file', file);
      return request(`/api/datasets/${id}/upload`, { method: 'POST', body: fd });
    },
    fetch:        (id) => request(`/api/datasets/${id}/fetch`, { method: 'POST' }),
    sourceStatus: (signal) => request('/api/datasets/source/status', { signal }),
    clear: (id) => request(`/api/datasets/${id}`, { method: 'DELETE' }),
    clearAll: () => request('/api/datasets', { method: 'DELETE' }),
  },

  // The one-button pipeline. Registers go one file per request as the raw
  // body (never multipart, so the server never spools a hospital file to
  // disk) and are transformed as they arrive.
  pipeline: {
    uploadRegister: (file) =>
      request(`/api/pipeline/registers?filename=${encodeURIComponent(file.name)}`,
        { method: 'POST', body: file }),
    staged:      (signal) => request('/api/pipeline/staged', { signal }),
    clearStaged: () => request('/api/pipeline/staged', { method: 'DELETE' }),
    preflight:   (signal) => request('/api/pipeline/preflight', { signal }),
    run:         () => request('/api/pipeline/run', { method: 'POST' }),
    // Load the stored data plus the simulated demo pack, then run the same
    // pipeline. replace confirms replacing uploaded data (data writers only).
    sample:      ({ replace = false } = {}) =>
      request(`/api/pipeline/sample${replace ? '?replace=true' : ''}`, { method: 'POST' }),
    status:      (signal) => request('/api/pipeline/status', { signal }),
    transformedUrl: (id) => `${API_BASE}/api/pipeline/transformed/${encodeURIComponent(id)}.csv`,
    // Needs data:write, so it is fetched with the session cookie, not linked.
    transformed: (id) =>
      request(`/api/pipeline/transformed/${encodeURIComponent(id)}.csv`, { as: 'blob' }),
  },

  prepare: {
    groups: (signal) => request('/api/prepare/groups', { signal }),
    build: ({ group, dateStart, dateEnd }) =>
      request('/api/prepare/build', {
        method: 'POST',
        body: { group, date_start: dateStart, date_end: dateEnd },
      }),
    get: (id, signal) => request(`/api/prepare/${id}`, { signal }),
    preview: (id, n = 20, signal) =>
      request(`/api/prepare/${id}/preview?n=${n}`, { signal }),
    quality: (id, signal) => request(`/api/prepare/${id}/quality`, { signal }),
    clear: (id) => request(`/api/prepare/${id}`, { method: 'DELETE' }),
    clearAll: () => request('/api/prepare', { method: 'DELETE' }),
  },

  supply: {
    overview: (signal) => request('/api/supply/overview', { signal }),
    item: (id, signal) => request(`/api/supply/item/${id}`, { signal }),
    // Policy comparison + lead-time sweep (forecast-value demonstration cards).
    compare:     (payload) => request('/api/supply/compare', { method: 'POST', body: payload }),
    sweep:       (payload) => request('/api/supply/sweep', { method: 'POST', body: payload }),
    compareDemo: ({ leadTime, serviceLevel } = {}, signal) => {
      const p = new URLSearchParams();
      if (leadTime != null) p.set('lead_time', leadTime);
      if (serviceLevel != null) p.set('service_level', serviceLevel);
      const q = p.toString();
      return request(`/api/supply/compare-demo${q ? '?' + q : ''}`, { signal });
    },
    sweepDemo:   (signal) => request('/api/supply/sweep-demo', { signal }),
    compareLast: (signal) => request('/api/supply/compare-last', { signal }),
    sweepLast:   (signal) => request('/api/supply/sweep-last', { signal }),
  },

  staff: {
    overview: (signal) => request('/api/staff/overview', { signal }),
    // Rostering strategy comparison (forecast-value demonstration card).
    strategyCompareDemo: ({ meanArrivals } = {}, signal) => {
      const q = meanArrivals != null ? `?mean_arrivals=${meanArrivals}` : '';
      return request(`/api/staff/strategy-compare-demo${q}`, { signal });
    },
    strategyCompareLast: (signal) => request('/api/staff/strategy-compare-last', { signal }),
  },

  optimization: {
    // Each "Run" button hits one of these. Server has sensible defaults.
    runStaff: ({ model = 'ml', kappa = 1.65, weekly_budget_zar = null, start_date = null } = {}) =>
      request('/api/optimization/staff', {
        method: 'POST',
        body: { model, kappa, weekly_budget_zar, start_date },
      }),
    runSupply: ({ model = 'ml', service_level = 0.95, start_date = null } = {}) =>
      request('/api/optimization/supply', {
        method: 'POST',
        body: { model, service_level, start_date },
      }),
    // Combined (both models) — used by the Action Center.
    run: ({ model = 'ml', kappa = 1.65, service_level = 0.95, weekly_budget_zar = null, start_date = null } = {}) =>
      request('/api/optimization/run', {
        method: 'POST',
        body: { model, kappa, service_level, weekly_budget_zar, start_date },
      }),
    // Run the full optimization under BOTH forecast models and compare.
    compare: ({ kappa = 1.65, service_level = 0.95 } = {}) =>
      request('/api/optimization/compare', { method: 'POST', body: { kappa, service_level } }),
    forecastOptions: (signal) => request('/api/optimization/forecast-options', { signal }),
    last:      (signal) => request('/api/optimization/last', { signal }),
    staffPool: (signal) => request('/api/optimization/staff-pool', { signal }),
    // Standing supply policy (Plan C): registry + adoption + per-item tuning.
    policy:     (signal) => request('/api/optimization/policy', { signal }),
    setPolicy:  (policy) => request('/api/optimization/policy', { method: 'PUT', body: { policy } }),
    tunePolicy: (policy) => request('/api/optimization/policy/tune', { method: 'POST', body: { policy } }),
    tuneLast:   (signal) => request('/api/optimization/policy/tune/last', { signal }),
  },

  task1: {
    // GET /api/task1/models — sorted by val_RMSE asc, each item has badge + card.
    models:   (signal) => request('/api/task1/models', { signal }),
    // GET /api/task1/metrics — per-horizon errors for all 6 models.
    metrics:  (signal) => request('/api/task1/metrics', { signal }),
    // POST /api/task1/forecast — { alias, horizon, start_date }.
    forecast: ({ alias, horizon, start_date }) =>
      request('/api/task1/forecast', {
        method: 'POST',
        body: { alias, horizon, start_date },
      }),
  },

  task2: {
    // GET /api/task2/specialties — 7 specialties, each with its available_models[].
    specialties: (signal) => request('/api/task2/specialties', { signal }),
    metrics:     (signal) => request('/api/task2/metrics', { signal }),
    forecast: ({ specialty, alias, horizon, start_date }) =>
      request('/api/task2/forecast', {
        method: 'POST',
        body: { specialty, alias, horizon, start_date },
      }),
  },

  explore: {
    index:           (signal) => request('/api/explore/index', { signal }),
    findings:        (signal) => request('/api/explore/findings', { signal }),
    metrics:         (section = 'forecast', signal) =>
      request(`/api/explore/metrics?section=${section}`, { signal }),
    findingsIndex:   (signal) => request('/api/explore/findings/index', { signal }),
    findingsCoverage:(signal) => request('/api/explore/findings/coverage', { signal }),
    missingness:     (group = 'g1', signal) => request(`/api/explore/missingness?group=${group}`, { signal }),
    outliers:        (group = 'g1', signal) => request(`/api/explore/outliers?group=${group}`, { signal }),
    covidRegimes:    (group = 'g1', signal) => request(`/api/explore/covid_regimes?group=${group}`, { signal }),
    task1Distribution:    (group = 'g1', signal) => request(`/api/explore/task1/distribution?group=${group}`, { signal }),
    task1Stl:             (group = 'g1', signal) => request(`/api/explore/task1/stl?group=${group}`, { signal }),
    task1AcfPacf:         (group = 'g1', signal) => request(`/api/explore/task1/acf_pacf?group=${group}`, { signal }),
    task1CalendarEffects: (group = 'g1', signal) => request(`/api/explore/task1/calendar_effects?group=${group}`, { signal }),
    task2SpecialtyMix:    (group = 'g3', signal) => request(`/api/explore/task2/specialty_mix?group=${group}`, { signal }),
    task2SpecialtyCorr:   (group = 'g3', signal) => request(`/api/explore/task2/specialty_corr?group=${group}`, { signal }),
    task3ClassBalance:    (group = 'g3', signal) => request(`/api/explore/task3/class_balance?group=${group}`, { signal }),
    layer2HourlyProfile:  (group = 'g2', signal) => request(`/api/explore/layer2/hourly_profile?group=${group}`, { signal }),
    impactMatrix:         (group = 'g1', signal) => request(`/api/explore/impact_matrix?group=${group}`, { signal }),
  },

  reports: {
    // Emails a client-built PDF (base64) with an AI-written cover note.
    // context = the same data object used to build the PDF, so the note stays
    // grounded in exactly what's in the report.
    email: ({ to, pdf_base64, context, recipient_name = null }) =>
      request('/api/reports/email', {
        method: 'POST',
        body: { to, pdf_base64, context, recipient_name },
      }),
  },
};
