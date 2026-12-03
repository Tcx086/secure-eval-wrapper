import { escape, badge, facts, panel, table, details, poll } from './ui.js';
export function renderResearch(model, selectedId = model.candidates[0]?.id) {
  return `<main>${panel('Research overview', `<p>RESEARCH ONLY · read only · ${badge(model.index_state)} · ${escape(model.index_authority)}</p><p>${escape(model.next_step)}</p><p>${escape(model.verification)}</p>`)}
    ${panel('Event backtests · synthetic execution', (model.backtests ?? []).map(b => `<details><summary>${escape(b.id)} ${badge(b.state)}</summary>${details(b)}</details>`).join('') || '<p>No indexed event backtests.</p>')}
    ${panel('Published datasets', table(model.datasets, ['id', 'state', 'coverage_start', 'coverage_end', 'venues', 'research_admission_state']) + model.datasets.map(d => `<details><summary>Dataset ${escape(d.id)} · identifiers, scope and freshness</summary>${details(d)}</details>`).join(''))}
    ${panel('Studies / execution plans', model.studies.map(s => `<details><summary>${escape(s.id)}</summary>${details(s)}</details>`).join('') || '<p>No indexed studies.</p>')}
    ${panel('Trials — failures and unexecuted registrations retained', table(model.trials, ['trial_sequence', 'trial_id', 'study_id', 'status', 'status_time']) + facts(model.trial_counts) + `<p>${escape(model.history_scope ?? 'No ledger indexed; trial counts UNKNOWN.')}</p>`)}
    ${panel('Index / inspection visibility', details({ issues: model.issues, ledger_state: model.ledger_state, inspection_state: model.inspection_state, contamination_state: model.contamination_state, inspections: model.inspections }))}
    ${(model.portfolio_risk ?? []).length ? panel('PORTFOLIO RISK · synthetic research', model.portfolio_risk.map(r => `<details><summary>${escape(r.evidence.portfolio_id)} ${badge(r.state)}</summary><p>${escape(r.authority)}</p><p>${escape(r.verification)}</p>${details(r.evidence)}</details>`).join('')) : ''}
    ${panel('Candidate index', model.candidates.map(c => `<p><a href="#candidate=${encodeURIComponent(c.id)}">${escape(c.id)}</a> ${badge(c.state)}</p>`).join('') || '<p>No indexed candidates.</p>')}
    ${model.candidates.length ? model.candidates.filter(c => c.id === selectedId).map(c => panel(`Candidate ${c.id}`, `${badge(c.state)}${c.error ? `<p>${escape(c.error)}</p>` : `
      <p>${escape(c.next_step)}</p><p>SHADOW_PASSED is not LIVE READY. Desired exposures are not orders. Low correlation alone does not establish independent alpha.</p>
      <h3>Identity / lineage</h3>${details(c.identity)}${table(c.lineage, ['kind', 'id'])}${facts(c.artifact_time)}
      <h3>Predictive evidence</h3>${details(c.predictive)}
      ${Object.entries(c.sections).map(([kind, section]) => `<h3>${escape({ selection: 'Selection robustness · screen → sweep → continuation', distinctness: 'Distinctness · factor / prediction / raw alpha / signal', economics: 'Economics / capacity · native fidelity', ecology: 'Crowding / competition ecology · OBSERVED / MARKET-DERIVED / STRUCTURAL / SIMULATED / MODEL-INFERRED / UNOBSERVABLE', portfolio: 'Portfolio research', shadow: 'Shadow · never live readiness' }[kind])} ${badge(section.state)}</h3>${details(section)}`).join('')}
      <h3>Validation summary</h3>${table(c.validation, ['name', 'state', 'reason'])}<h3>Verdict / blockers</h3>${details(c.verdict)}`}`)).join('') : panel('Candidates', '<p>No indexed candidates. Missing evidence is NOT_RUN / UNKNOWN, never zero.</p>')}
  </main>`;
}
let current;
const selected = () => { try { return decodeURIComponent(location.hash.replace(/^#candidate=/, '')) || undefined; } catch { return undefined; } };
poll('/api/research', model => { current = model; return renderResearch(model, selected()); }, 30000);
if (typeof window !== 'undefined') window.addEventListener('hashchange', () => {
  if (current) document.querySelector('#dashboard').innerHTML = renderResearch(current, selected());
});
