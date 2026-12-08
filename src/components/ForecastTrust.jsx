/* The forecast's trust state, DERIVED — never asserted.
 *
 * This replaces a hardcoded "Validated & reliable" that rendered in confident
 * green on every forecast regardless of horizon, data coverage or whether any
 * backtest had ever run. In a clinical operations tool an unearned assurance
 * claim is worse than no claim: it invites a planner to trust a number they
 * cannot check. Every state below is computed from what the API actually
 * reports, and the honest "not checked yet" state is a first-class outcome
 * rather than something to paper over.
 *
 * Order of evidence, strongest first:
 *   1. is_backtest   — this exact window was forecast blind and compared to
 *                      what really happened. The strongest claim available.
 *   2. validated     — rolling-origin backtesting has run for this engine at
 *                      this horizon (POST /api/forecast/validate).
 *   3. low_volume    — counts too small for a percentage to mean anything.
 *   4. unvalidated   — the engine's own one-step self-report. Say so plainly.
 */
import { TOKENS as C } from './trustTokens';

function state(data) {
  if (!data) return null;

  if (data.is_backtest && data.backtest) {
    const bt = data.backtest;
    return {
      tone: 'strong',
      label: 'Checked against what happened',
      detail: `Compared with what really happened over these ${bt.n_compared} day${bt.n_compared === 1 ? '' : 's'}. Plan with the shaded range, not the single number.`,
    };
  }

  if (data.validated && data.validation) {
    const v = data.validation;
    const beats = v.beats_seasonal_naive;
    return {
      tone: beats === false ? 'weak' : 'good',
      label: beats === false
        ? 'Backtested — not beating a simple rule'
        : `Backtested on ${v.n_folds} past weeks`,
      // Plain English only: accuracy scores (MASE, percentages) are admin-only
      // and the API strips them for everyone else (api/core/disclosure.py).
      detail: beats === false
        ? 'At this horizon the model does no better than assuming next week repeats last week. Plan with the range, and prefer the other engine.'
        : 'Checked against past weeks at this horizon. Plan with the shaded range, not the single number.',
    };
  }

  if (data.low_volume) {
    return {
      tone: 'caution',
      label: 'Too few cases to score',
      detail: 'Numbers this small swing a lot from day to day. Use the range, not the single number.',
    };
  }

  return {
    tone: 'unknown',
    label: 'Not yet backtested',
    detail: 'This forecast has not been checked against past weeks yet. Plan with the shaded range.',
  };
}

export default function ForecastTrust({ data, onValidate, validating, compact }) {
  const s = state(data);
  if (!s) return null;
  const t = C[s.tone];
  const canCheck = typeof onValidate === 'function' && !data?.is_backtest && !data?.validated;

  return (
    <div style={{ textAlign: compact ? 'left' : 'right' }}>
      <div style={{
        fontSize: 'var(--step--2)', color: 'var(--text-3)', fontWeight: 700,
        textTransform: 'uppercase', letterSpacing: 0.5,
      }}>
        Forecast
      </div>
      <div style={{ fontSize: 'var(--step-0)', fontWeight: 800, color: t.fg, marginTop: 2 }}>
        <span aria-hidden="true" style={{ marginRight: 6 }}>{t.glyph}</span>{s.label}
      </div>
      <div style={{
        fontSize: 'var(--step--2)', color: 'var(--text-3)', marginTop: 3,
        maxWidth: 320, lineHeight: 1.45, marginLeft: compact ? 0 : 'auto',
      }}>
        {s.detail}
      </div>
      {canCheck && (
        <button
          className="btn btn-sm"
          onClick={onValidate}
          disabled={validating}
          style={{ marginTop: 8 }}
        >
          {validating ? 'Backtesting…' : 'Check this forecast'}
        </button>
      )}
    </div>
  );
}

export { state as forecastTrustState };
