import { useEffect, useState } from 'react';
import KPI from './KPI';
import Card, { CardGrid } from './ui/Card';
import { BarChart } from './Charts';
import { api } from '../api/client';

/* Triage priority section of the Explore page: the P1, P2 and P3 mix, the
 * weekday pattern and the after-hours share, read from /api/flow/triage
 * (materialised by the pipeline's Analyse step; nothing computes on page
 * load). Renders nothing when the run's registers carry no triage counts.
 * The labels stay as the registers write them: no clinical meaning is added. */

const pct = (v) => (v == null ? '—' : `${Math.round(v)}%`);
const one = (v) => (v == null ? '—' : Number(v).toFixed(1));

export default function TriageSection() {
  const [res, setRes] = useState(null);

  useEffect(() => {
    let alive = true;
    api.flow.triage()
      .then((d) => { if (alive && d?.available) setRes(d.result); })
      .catch(() => {});
    return () => { alive = false; };
  }, []);

  if (!res) return null;
  const y = res.latest_year;
  const w = res.weekday;
  const p1Range = w ? [Math.min(...w.p1), Math.max(...w.p1)] : null;
  const p2Peak = w ? w.days[w.p2.indexOf(Math.max(...w.p2))] : null;
  const p2Low = w ? Math.min(...w.p2) : null;

  return (
    <section style={{ display: 'flex', flexDirection: 'column', gap: 16, marginTop: 28 }} aria-label="Triage priority">
      <div>
        <h2 style={{ fontSize: 18, fontWeight: 700, margin: 0, color: 'var(--text-1)' }}>Triage priority: P1, P2 and P3</h2>
        <p style={{ fontSize: 13, color: 'var(--text-3)', margin: '4px 0 0' }}>
          Triaged patients by priority group, as recorded in the registers, {res.data_from.slice(0, 4)} to {res.data_through.slice(0, 7)}.
        </p>
      </div>

      {y && (
        <div className="grid-kpi">
          <KPI label="P2 share of triaged patients" value={pct(y.p2_share)} unit={`in ${y.year}`}
            foot={`P1 ${one(y.p1_share)}% · P3 ${one(y.p3_share)}%`} />
          <KPI label="P1 patients a day" value={one(y.p1_per_day)} unit={`in ${y.year}`}
            foot={p1Range ? `${one(p1Range[0])} to ${one(p1Range[1])} on every day of the week` : 'average per day'} />
          <KPI label="P2 patients a day" value={Math.round(y.p2_per_day)} unit={`in ${y.year}`}
            foot={w ? `highest on ${p2Peak}, lowest ${Math.round(p2Low)} at the weekend` : 'average per day'} />
          <KPI label="Recorded after hours" value={pct(y.after_hours_share)} unit="of triaged patients"
            foot={`in ${y.year}`} />
        </div>
      )}

      <CardGrid minItemWidth={320}>
        {w && (
          <Card>
            <Card.Header>
              <Card.Title>P2 patients per day, by day of the week</Card.Title>
              <Card.Description>Average over {w.years[0]} to {w.years[1]}. P1 stays between {one(p1Range[0])} and {one(p1Range[1])} a day on every day.</Card.Description>
            </Card.Header>
            <BarChart data={w.p2} labels={w.days} valueFmt={(v) => Math.round(v)} height={220} color="var(--accent)"
              ariaLabel={`P2 patients per day by weekday, ${w.days.map((d, i) => `${d} ${Math.round(w.p2[i])}`).join(', ')}`} />
          </Card>
        )}
        <Card>
          <Card.Header>
            <Card.Title>Priority mix by year</Card.Title>
            <Card.Description>Share of triaged patients in each group, and the share recorded after hours.</Card.Description>
          </Card.Header>
          <div className="table-scroll" role="region" tabIndex={0} aria-label="Priority mix by year">
            <table className="tbl">
              <thead>
                <tr><th>Year</th><th>P1</th><th>P2</th><th>P3</th><th>After hours</th><th>P1 a day</th></tr>
              </thead>
              <tbody>
                {res.years.map((r) => (
                  <tr key={r.year}>
                    <td>{r.year}{r.days < 360 ? ` (${r.days} days)` : ''}</td>
                    <td className="tnum">{one(r.p1_share)}%</td>
                    <td className="tnum">{one(r.p2_share)}%</td>
                    <td className="tnum">{one(r.p3_share)}%</td>
                    <td className="tnum">{pct(r.after_hours_share)}</td>
                    <td className="tnum">{one(r.p1_per_day)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </Card>
      </CardGrid>

      <Card tone="info">
        <Card.Header><Card.Title>For managers</Card.Title></Card.Header>
        <Card.Description>
          {w
            ? `Across the week P1 moves by only ${one(p1Range[1] - p1Range[0])} a day, while P2 moves by ${Math.round(Math.max(...w.p2) - p2Low)}: plan P1 as a steady daily load, and treat the ${p2Peak} peak as a P2 peak. `
            : ''}
          {res.check?.days_triage_above_arrivals_pct > 0
            ? `To check with the department: on ${one(res.check.days_triage_above_arrivals_pct)}% of days the triage counts add up to more than the patients recorded as arriving. A sudden change in one group's share between years, in the table above, may also come from a change in how that group was recorded.`
            : ''}
        </Card.Description>
      </Card>
    </section>
  );
}
