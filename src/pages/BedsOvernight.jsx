import { useEffect, useState } from 'react';
import PageHero from '../components/PageHero';
import KPI from '../components/KPI';
import Card, { CardGrid } from '../components/ui/Card';
import { LineChart } from '../components/Charts';
import { api } from '../api/client';

/* Beds and overnight: the Forecast step's patient-flow forecast, read from
 * /api/flow/last (the materialized result; nothing computes on page load). */

const WD = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'];
const MON = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
const asDate = (iso) => new Date(iso + 'T00:00:00');
const dayLabel = (iso) => { const d = asDate(iso); return `${WD[d.getDay()]} ${d.getDate()} ${MON[d.getMonth()]}`; };
const r0 = (v) => (v == null ? '—' : Math.round(v));
const range = (d) => `${r0(d.low)}–${r0(d.high)}`;

function chartData(series) {
  const hist = series.history.map((h) => h.value);
  const lastIdx = hist.length - 1;
  const last = hist[lastIdx] ?? 0;
  const pad = Array(Math.max(0, lastIdx)).fill(0);
  const f = series.forecast;
  return {
    hist: [...hist.map((v) => v ?? 0), ...Array(f.length).fill(0)],
    line: [...pad, last, ...f.map((d) => d.expected)],
    upper: [...pad, last, ...f.map((d) => d.high)],
    lower: [...pad, last, ...f.map((d) => d.low)],
  };
}

function FlowChart({ series, title, note }) {
  const c = chartData(series);
  const weeks = Math.round(series.history.length / 7);
  return (
    <Card>
      <Card.Header>
        <Card.Title>{title}</Card.Title>
        <Card.Description>{note}</Card.Description>
      </Card.Header>
      <LineChart
        series={[
          { data: c.hist, color: '#475569' },
          { data: c.line, color: 'var(--accent)', band: { upper: c.upper, lower: c.lower } },
        ]}
        xLabels={[`−${weeks} weeks`, '', 'Last day', '+7 days']}
        height={240}
        ariaLabel={`${title}: last ${weeks} weeks and the next 7 days with a likely range`}
      />
      <div style={{ display: 'flex', gap: 14, fontSize: 12, color: 'var(--text-3)', marginTop: 6, flexWrap: 'wrap' }}>
        <span><span className="dot" style={{ color: '#475569' }} /> Recorded</span>
        <span><span className="dot" style={{ color: 'var(--accent)' }} /> Expected, with its likely range shaded</span>
      </div>
    </Card>
  );
}

export default function BedsOvernight() {
  const [state, setState] = useState({ phase: 'loading' });

  useEffect(() => {
    let alive = true;
    api.flow.last()
      .then((d) => {
        if (!alive) return;
        if (d?.available && d.result?.series?.length) setState({ phase: 'live', res: d.result });
        else setState({ phase: 'empty', reason: d?.reason });
      })
      .catch((e) => alive && setState({ phase: 'error', message: e.message || 'Request failed' }));
    return () => { alive = false; };
  }, []);

  const hero = (
    <PageHero
      kicker="Operations"
      title="Beds and overnight"
      sub="Patients expected to stay overnight in the unit, and patients expected to need a ward bed, over the next 7 days."
    />
  );

  if (state.phase === 'loading') {
    return (
      <div className="content" aria-busy="true">
        {hero}
        <div className="grid-kpi">
          {[0, 1, 2, 3].map((i) => <KPI key={i} loading label="Loading" />)}
        </div>
      </div>
    );
  }

  if (state.phase !== 'live') {
    const text = state.phase === 'error'
      ? `The forecast could not be loaded: ${state.message}`
      : state.reason === 'no_flow_data'
        ? 'This run has no patient-flow counts. Upload the monthly registers on the Data Hub and run the pipeline: the overnight and ward-admission counts are read from them.'
        : 'Too few recorded days to forecast overnight patients or ward admissions from this data.';
    return (
      <div className="content">
        {hero}
        <Card dashed>
          <Card.Header><Card.Title>No overnight forecast in this run</Card.Title></Card.Header>
          <Card.Description>{text}</Card.Description>
        </Card>
      </div>
    );
  }

  const { res } = state;
  const byId = Object.fromEntries(res.series.map((s) => [s.id, s]));
  const night = byId.carry_over_patients;
  const ward = byId.admitted_to_ward_all;
  const wardNew = byId.admitted_to_ward_new;
  const nightGaps = Boolean(night?.recording_gaps);
  const pct = (v) => `${Math.round((v ?? 0) * 100)}%`;

  const nights = night?.forecast || [];
  const next = nights[0];
  const busiest = nights.reduce((b, d) => (b && b.expected >= d.expected ? b : d), null);
  const above = nights.filter((d) => d.usual != null && d.expected > d.usual * 1.1);
  const wardDays = ward?.forecast || [];
  const wardTotal = wardDays.reduce((s, d) => s + d.expected, 0);
  const wardUsual = wardDays.every((d) => d.usual != null) ? wardDays.reduce((s, d) => s + d.usual, 0) : null;
  const busiestWard = wardDays.reduce((b, d) => (b && b.expected >= d.expected ? b : d), null);

  // One row per calendar day. The overnight figure for a day is the night that
  // starts on it (night_of); the ward figures are admissions on that day.
  const pick = (s, key, date) => (s ? s.forecast.find((d) => d[key] === date) || null : null);
  const dates = [...new Set([
    ...nights.map((d) => d.night_of),
    ...wardDays.map((d) => d.date),
  ])].sort();
  const rows = dates.map((date) => ({
    date,
    nightDay: pick(night, 'night_of', date),
    wardDay: pick(ward, 'date', date),
    newDay: pick(wardNew, 'date', date),
  }));

  return (
    <div className="content">
      {hero}

      {nightGaps && (
        <Card tone="warning" role="note" style={{ flexShrink: 0 }}>
          <Card.Header><Card.Title>Check before using the overnight figures</Card.Title></Card.Header>
          <Card.Description>
            On {pct(night.zero_share)} of the last 90 recorded days the register shows no patient kept overnight,
            while on the other days it shows dozens. This most likely means overnight patients were not written into
            the register on those days, not that the unit was empty. The overnight forecast follows that recording
            pattern, so treat it as a rough guide until the hospital confirms how overnight patients are recorded.
            The ward-admission figures do not depend on it.
          </Card.Description>
        </Card>
      )}

      <div className="grid-kpi">
        <KPI label="Next night" value={next ? r0(next.expected) : '—'} unit="patients overnight"
          foot={next ? `${nightGaps ? 'rough guide · ' : ''}night of ${dayLabel(next.night_of)} · range ${range(next)}${next.usual != null ? ` · usual ${r0(next.usual)}` : ''}` : 'not forecast'}
          spark={night ? night.history.slice(-14).map((h) => h.value ?? 0) : undefined} sparkColor="var(--brand)" />
        <KPI label="Busiest night this week" value={busiest ? r0(busiest.expected) : '—'} unit="patients"
          foot={busiest ? `${nightGaps ? 'rough guide · ' : ''}night of ${dayLabel(busiest.night_of)} · up to ${r0(busiest.high)}` : 'not forecast'}
          spark={nights.map((d) => d.expected)} sparkColor="var(--warning)" />
        <KPI label="Ward admissions, next 7 days" value={ward ? r0(wardTotal) : '—'} unit="patients"
          foot={ward ? `about ${r0(wardTotal / Math.max(1, wardDays.length))} a day${wardUsual != null ? ` · usual week ${r0(wardUsual)}` : ''}` : 'not forecast'}
          spark={wardDays.map((d) => d.expected)} sparkColor="var(--accent)" />
        <KPI label="Nights above the usual" value={night ? above.length : '—'} unit={night ? `of ${nights.length}` : ''}
          foot={night ? `${nightGaps ? 'rough guide · ' : ''}expected more than 10% above the same weekday’s recent average` : 'not forecast'} />
      </div>

      <CardGrid minItemWidth={320}>
        {night && (
          <FlowChart series={night} title="Patients staying overnight"
            note={`Counted the next morning as carry-over patients, so each point is the night before the date.${nightGaps ? ' Days at 0 are mostly days the overnight patients were not recorded.' : ''}`} />
        )}
        {ward && (
          <FlowChart series={ward} title="Ward admissions"
            note="Patients sent from the unit to a ward each day, including patients who stayed overnight first." />
        )}
      </CardGrid>

      <Card>
        <Card.Header>
          <Card.Title>The next 7 days</Card.Title>
          <Card.Description>Expected value with its likely range, and the usual figure: the average of the same weekday over the last 8 recorded weeks.</Card.Description>
        </Card.Header>
        <div className="table-scroll" role="region" tabIndex={0} aria-label="Data table (scrolls sideways on small screens)">
          <table className="tbl">
            <thead>
              <tr>
                <th>Day</th>
                {night && <th>Overnight patients</th>}
                {night && <th>Usual</th>}
                {ward && <th>Ward admissions</th>}
                {ward && <th>Usual</th>}
                {wardNew && <th>Of which new arrivals</th>}
              </tr>
            </thead>
            <tbody>
              {rows.map((r) => (
                <tr key={r.date}>
                  <td>{dayLabel(r.date)}</td>
                  {night && <td className="tnum">{r.nightDay ? <>{r0(r.nightDay.expected)} <span style={{ color: 'var(--text-3)' }}>({range(r.nightDay)})</span></> : '—'}</td>}
                  {night && <td className="tnum">{r0(r.nightDay?.usual)}</td>}
                  {ward && <td className="tnum">{r.wardDay ? <>{r0(r.wardDay.expected)} <span style={{ color: 'var(--text-3)' }}>({range(r.wardDay)})</span></> : '—'}</td>}
                  {ward && <td className="tnum">{r0(r.wardDay?.usual)}</td>}
                  {wardNew && <td className="tnum">{r.newDay ? r0(r.newDay.expected) : '—'}</td>}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
        <Card.Description style={{ marginTop: 8 }}>
          {night ? 'Overnight figures are for the night that starts on that day. ' : ''}Data recorded up to {dayLabel(res.data_through)}.
        </Card.Description>
      </Card>

      <Card tone="info">
        <Card.Header><Card.Title>For planning</Card.Title></Card.Header>
        <Card.Description>
          {busiest && !nightGaps
            ? <>The busiest night is expected on {dayLabel(busiest.night_of)}, with about {r0(busiest.expected)} patients staying in the unit (up to {r0(busiest.high)}). </>
            : null}
          {busiestWard
            ? <>Ward requests are highest on {dayLabel(busiestWard.date)} (about {r0(busiestWard.expected)}). </>
            : null}
          {nightGaps
            ? 'Plan ward beds for the upper end of the range. Hold overnight cover decisions until the overnight recording is confirmed. '
            : 'Plan overnight cover and ward beds for the upper end of the range on the nights marked above the usual. '}
          The range, not the single number, is what keeps a busy day from becoming a shortfall.
        </Card.Description>
      </Card>
    </div>
  );
}
