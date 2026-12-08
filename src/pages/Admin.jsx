import { useEffect, useState } from 'react';
import PageHero from '../components/PageHero';
import Icon from '../components/Icon';
import { aiApi } from '../api/aiClient';
import { useSession } from '../auth/SessionContext';
import SignIn from '../auth/SignIn';
import { C } from '../styles/palette';


// Real model identities (hidden from the public app; shown only here, to the
// accountable admin — resolves the transparency vs. no-bias tension).

export default function Admin() {
  const { user, can, status, configured, mode } = useSession();

  // The gate is the SERVER's. This branch only decides what to render: the
  // admin endpoints below enforce the role themselves and return 403 to a
  // forged request, so rewriting this component in the console gains nothing.
  if (status === 'loading') {
    return (
      <div className="content">
        <PageHero kicker="Restricted · Governance" title="Admin & AI Governance"
          sub="Checking your session…" image="/images/dashboard-bg.jpg" />
      </div>
    );
  }

  if (!can('admin')) {
    return (
      <div className="content">
        <PageHero kicker="Restricted · Governance" title="Admin & AI Governance"
          sub="The AI system card, usage and the AI audit trail live here."
          image="/images/dashboard-bg.jpg" />
        {user ? (
          <div className="card" style={{ maxWidth: 520 }}>
            <div className="card-body">
              <div style={{ fontWeight: 700, marginBottom: 6 }}>Admin role required</div>
              <div style={{ fontSize: 'var(--step--1)', color: 'var(--text-3)', lineHeight: 1.6 }}>
                You are signed in as <strong>{user.username}</strong> ({user.role}).
                This area needs the admin role. Ask an operator to change it.
              </div>
            </div>
          </div>
        ) : (
          <SignIn
            title="Sign in to continue"
            sub={configured || mode === 'open'
              ? 'This area shows the AI system card, AI usage and the AI audit trail.'
              : undefined}
          />
        )}
      </div>
    );
  }
  return <AdminContent />;
}

function AdminContent() {
  const [usage, setUsage] = useState(null);
  const [audit, setAudit] = useState(null);
  const [err, setErr] = useState(null);

  const load = () => {
    aiApi.usage().then(setUsage).catch(() => {});
    aiApi.audit(10).then(setAudit).catch((e) => setErr(e.message));
  };
  useEffect(load, []);

  return (
    <div className="content">
      <PageHero kicker="Restricted · Governance" title="Admin & AI Governance"
        sub="AI system card, usage, and the durable audit trail."
        image="/images/dashboard-bg.jpg"
        actions={<button className="btn" onClick={load}><Icon name="refresh" size={14} />Refresh</button>} />

      {/* ── AI SYSTEM CARD ─────────────────────────────── */}
      <div className="card" style={{ marginBottom: 16, borderLeft: `4px solid ${C.navy}` }}>
        <div className="card-header"><div className="card-title">AI System Card</div>
          <span className="tag" style={{ fontSize: 10 }}>Responsible-AI documentation</span></div>
        <div className="card-body" style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit,minmax(min(300px, 100%),1fr))', gap: 18 }}>
          <Field label="Intended use" v="Operational decision-support: forecast ED arrivals and turn them into staffing rosters and supply reorder plans. Explanations and a read-only assistant for managers and charge nurses." />
          <Field label="NOT intended for" v="Clinical decisions about individual patients, diagnosis, triage or treatment. The assistant cannot prescribe care and must not be used as a medical device." danger />
          <Field label="Human oversight" v="The AI is READ-ONLY. It can look up and explain, but never changes a schedule, places an order or moves stock. A human reviews and approves every action (Action Center / Staff / Supply / Optimization)." />
          <Field label="Data sent to the AI" v="Aggregate operational numbers only — forecasts, staffing KPIs, supply counts. NO patient-level / personal data ever reaches the model, so POPIA cross-border (s72) personal-information rules are not engaged by the AI layer." />
          <Field label="Provider & models" v="A large language model through a server-side proxy (the key is never exposed to the browser). The model used for each call is listed in the audit trail below. Outputs are confidentiality-scrubbed (hospital identity) and grounded (no invented numbers)." />
          <Field label="Known limitations" v="Forecasts carry uncertainty — always plan with the day's likely range, not the single number. The assistant can still be wrong; verify before acting." />
          <Field label="Accountability" v="Named accountable owner: [assign on deployment]. Every AI call is recorded in the durable audit trail below. Incident / concern escalation: contact the platform administrator." />
          <Field label="Compliance posture" v="Aligned with WHO AI-for-health principles (human oversight, transparency, accountability) and the WHO 2024 generative-AI guidance. Not 'high-risk' under the EU AI Act (administrative/operational, not a medical device)." />
        </div>
      </div>

      {/* ── AI USAGE ───────────────────────────────────── */}
      <div className="grid-kpi">
        <KPIc label="AI spend today" value={usage ? `$${(usage.spent_today_usd ?? 0).toFixed(3)}` : '—'} foot={usage ? `of $${usage.daily_budget_usd} daily cap` : ''} />
        <KPIc label="Calls today" value={usage?.calls_today ?? '—'} foot="across all surfaces" />
        <KPIc label="Audit records" value={audit?.stats?.total_events ?? '—'} foot="durable, on disk" />
        <KPIc label="Total AI cost (logged)" value={audit?.stats ? `$${(audit.stats.total_cost_usd ?? 0).toFixed(3)}` : '—'} foot="since the log began" />
      </div>

      {/* ── AUDIT TRAIL ────────────────────────────────── */}
      <div className="card" style={{ marginTop: 4 }}>
        <div className="card-header"><div>
          <div className="card-title">AI audit trail · most recent</div>
          <div className="card-sub">Durable, append-only log of every AI interaction · the 10 most recent calls</div>
        </div></div>
        <div className="table-scroll" role="region" tabIndex={0} aria-label="Data table (scrolls sideways on small screens)"><table className="tbl">
          <thead><tr><th>When (UTC)</th><th>Surface</th><th>Model</th><th className="num">Tokens</th><th className="num">Cost</th></tr></thead>
          <tbody>
            {err && <tr><td colSpan={5} style={{ color: C.red, padding: 16 }}>{err}</td></tr>}
            {!audit && !err && <tr><td colSpan={5} style={{ color: C.muted, padding: 16 }}>Loading audit log…</td></tr>}
            {audit && audit.events.length === 0 && <tr><td colSpan={5} style={{ color: C.muted, padding: 16 }}>No AI calls logged yet — use the assistant or a “Read this for me” panel, then refresh.</td></tr>}
            {audit?.events?.map((e, i) => (
              <tr key={i}>
                <td style={{ fontSize: 11.5, whiteSpace: 'nowrap' }} className="mono">{(e.ts || '').replace('T', ' ').slice(0, 19)}</td>
                <td><span className="tag" style={{ fontSize: 10 }}>{e.surface}</span></td>
                <td style={{ fontSize: 11.5, color: C.muted }} className="mono">{e.model}</td>
                <td className="num" style={{ fontSize: 11.5 }}>{(e.in_tokens || 0) + (e.out_tokens || 0)}</td>
                <td className="num" style={{ fontSize: 11.5 }}>${(e.cost_usd ?? 0).toFixed(4)}</td>
              </tr>
            ))}
          </tbody>
        </table></div>
      </div>

      <div style={{ fontSize: 11, color: C.muted, margin: '14px 0 24px', lineHeight: 1.6, maxWidth: 760 }}>
        The audit log records only aggregate operational content and confidentiality-scrubbed responses — no patient data and no hospital identity. For a real deployment, sign the AI provider's data-processing agreement, enable Zero Data Retention, set data residency, move the API key to a secrets manager, and set AUTH_MODE=strict so every page requires a session (this area already does).
      </div>
    </div>
  );
}

function Field({ label, v, danger }) {
  return (
    <div>
      <div style={{ fontSize: 11, fontWeight: 700, color: danger ? C.red : C.navy, textTransform: 'uppercase', letterSpacing: 0.5 }}>{label}</div>
      <div style={{ fontSize: 12.5, color: C.ink, marginTop: 5, lineHeight: 1.6 }}>{v}</div>
    </div>
  );
}

function KPIc({ label, value, foot }) {
  return (
    <div className="kpi">
      <div className="kpi-label">{label}</div>
      <div className="kpi-value"><span>{value}</span></div>
      <div className="kpi-foot">{foot}</div>
    </div>
  );
}

