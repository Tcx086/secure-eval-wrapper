import { relative } from 'node:path';
import { realpathSync } from 'node:fs';
import { performance } from 'node:perf_hooks';
import { createArtifactReader } from './microstructure-readers.mjs';
import { whitelistedPath } from './readers.mjs';
import { readPublication } from './publications.mjs';
import { bounded, epoch, freshness, pick } from './display.mjs';

const MAX_ENTRIES = 64;
const payload = record => record?.payload ?? record;
const fields = (record, keys) => bounded(pick(payload(record), keys.split(' ')));
const native = (record, version = 1) => record && !Array.isArray(record) && record.schema_version === version;
const absent = (state = 'NOT_RUN', error = null) => ({ state, error, evidence: null });
const BUNDLES = {
  distinctness: { id: 'm9_bundle_id', docs: ['decision/distinctness.json', 'diagnostics/conditional.json', 'diagnostics/residualization.json'], keys: 'stage candidate_id panel_family scopes aggregation labels' },
  economics: { id: 'm11_bundle_id', docs: ['evidence/m11-evidence.json', 'economics/net-edge.json', 'economics/cost-components.json', 'latency/delay-stress.json', 'execution/feasibility.json', 'capacity/capacity-evidence.json'], keys: 'stage labels execution_fidelity cost_scope observations full_costs_and_capacity_complete feasibility_statuses risk_statuses orders selection' },
  portfolio: { id: 'm12_bundle_id', docs: ['evidence/m12-evidence.json', 'inputs/portfolio-policy.json', 'portfolio/intents.json', 'portfolio/targets.json', 'portfolio/states.json', 'portfolio/risk-diagnostics.json', 'execution/rebalance-requests.json'], keys: 'stage labels capital_semantics execution_fidelity capacity_status round_trip_cost_completeness impact_completeness accounting_reconciled claims' },
  shadow: { id: 'shadow_bundle_id', docs: ['decision/shadow-verdict.json', 'evaluation/final.json', 'audit/inspections.json', 'audit/gaps.json'], keys: 'session_id available_time status reasons provenance labels ceiling formal_prospective_claim economics metrics' },
};

export function createResearchModel({ researchRoot, now = Date.now } = {}) {
  const reader = createArtifactReader();
  let cached, cachedAt = -Infinity, cycleBytes = 0;
  const read = (root, name, options) => reader.metrics.bytes_read - cycleBytes >= 8 * 1024 * 1024
    ? { available: false, data: null, error: 'INDEX_READ_BUDGET' } : reader.read(root, name, options);
  const contained = path => {
    const base = realpathSync(researchRoot), actual = realpathSync(whitelistedPath(researchRoot, path));
    whitelistedPath(base, relative(base, actual));
    return actual;
  };
  function section(root, kind, candidateId) {
    if (!root) return absent();
    if (kind === 'selection') {
      const source = read(root, 'selection-evidence.json');
      const doc = source.data, p = payload(doc);
      if (!source.available) return absent('UNKNOWN', source.error);
      const statuses = ['MEASURED', 'NOT_APPLICABLE', 'NOT_COMPUTABLE', 'INSUFFICIENT_DATA', 'INVALID'];
      if (!native(doc) || typeof doc.evidence_id !== 'string' || !doc.evidence_id.startsWith('selection-robustness-evidence:')
        || !statuses.includes(p?.dsr?.status) || !statuses.includes(p?.pbo?.status) || !native(p?.selection_scope)) return absent('INVALID', 'SELECTION_SCHEMA');
      if (p.selected_candidate !== candidateId) return absent('INVALID', 'CANDIDATE_BINDING_MISMATCH');
      return { state: p.applicability?.scope_status === 'PARTIAL_SELECTION_SCOPE' ? 'PARTIAL_SELECTION_SCOPE' : p.dsr.status,
        artifact_time: freshness(source.mtime, now(), Infinity, 'selection artifact file mtime; NOT research creation time'),
        evidence: fields(doc, 'return_statistics psr dsr pbo effective_sample_size effective_trials expected_maximum_sharpe applicability warnings'),
        history: fields(p.selection_scope, 'family search_space_id search_plan_ids study_ids programs studies plans trial_records raw_trial_history_count audit unjoined_hypothesis_trials') };
    }
    if (kind === 'ecology') {
      const alpha = read(root, 'alpha-ecology.json'), competition = read(root, 'competition-ecology.json');
      if (!native(alpha.data) || !alpha.data.evidence_id?.startsWith('alpha-ecology-evidence:')) return absent('INVALID', alpha.error ?? 'ECOLOGY_SCHEMA');
      if (competition.data && (!native(competition.data) || !competition.data.evidence_id?.startsWith('competition-ecology-evidence:'))) return absent('INVALID', 'COMPETITION_SCHEMA');
      if (alpha.data.payload.candidate_id !== candidateId || (competition.data && competition.data.payload.candidate_id !== candidateId)) return absent('INVALID', 'CANDIDATE_BINDING_MISMATCH');
      return { state: 'RESEARCH_ONLY', evidence: {
        alpha: fields(alpha.data, 'candidate_id expression_id dataset_snapshot_id metrics ttc market_evidence contamination_class competitor_positions_observed competitor_capital authority'),
        competition: competition.data ? fields(competition.data, 'candidate_id results responses unknowns observability_matrix model_synchronization_probability scenario_count research_only limitations') : { state: 'NOT_RUN' },
        limitation: 'Simulated competitor capital is not observed capital. Taxonomy belongs to each metric.' } };
    }
    const spec = BUNDLES[kind], manifest = read(root, 'manifest.json').data;
    if (kind === 'shadow' && !manifest) {
      const reg = read(root, 'registration.json').data;
      return native(reg?.spec) ? { state: 'REGISTERED', evidence: { session_id: reg.session_id, trial_id: reg.trial_id, registered_at: reg.audit_time,
        live_ready: false, current_lifecycle: 'UNKNOWN until a trial ledger or terminal artifact is indexed' } } : absent('UNKNOWN', 'SHADOW_REGISTRATION_UNAVAILABLE');
    }
    if (!manifest || typeof manifest[spec.id] !== 'string' || !manifest.files || (manifest.schema_version != null && manifest.schema_version !== 1)) return absent('INVALID', 'BUNDLE_SCHEMA');
    const docs = {};
    for (const name of spec.docs) {
      if (!Object.hasOwn(manifest.files, name)) continue;
      const source = read(root, name, { array: true });
      if (!source.available) return absent('UNKNOWN', source.error);
      const digest = typeof manifest.files[name] === 'string' ? manifest.files[name] : manifest.files[name]?.sha256;
      if (source.sha256 !== digest) return absent('INVALID', 'MEMBER_DIGEST_MISMATCH');
      if (source.data.schema_version != null && !native(source.data)) return absent('INVALID', 'UNSUPPORTED_SCHEMA');
      if (Array.isArray(source.data) && source.data.some(row => row?.schema_version != null && !native(row))) return absent('INVALID', 'UNSUPPORTED_RECORD_SCHEMA');
      docs[name] = source.data;
    }
    if (!docs[spec.docs[0]]) return absent('INVALID', 'MISSING_SUMMARY');
    const main = payload(docs[spec.docs[0]]);
    return { state: main.status ?? main.stage ?? 'RECORDED', verification: 'NOT_REVERIFIED',
      evidence: { summary: fields(main, spec.keys), details: bounded(Object.fromEntries(Object.entries(docs).slice(1))),
        ...(kind === 'shadow' ? { live_ready: false, limitation: 'SHADOW_PASSED is not LIVE READY' } : {}),
        ...(kind === 'portfolio' ? { authority: 'RESEARCH ONLY; desired exposures and hypothetical requests are not orders' } : {}) } };
  }
  function buildCandidate(entry, root) {
    const started = performance.now(), source = read(root, 'candidate/candidate-v2.json'), doc = source.data;
    if (!native(doc, 2) || doc.candidate_v2_id !== entry.id) return { id: entry.id, state: 'INVALID', error: source.error ?? 'CANDIDATE_SCHEMA_OR_ID' };
    const decision = read(root, 'decision/promotion.json').data;
    const sections = {};
    for (const kind of ['selection', 'distinctness', 'economics', 'ecology', 'portfolio', 'shadow']) {
      try {
        const relative = entry.artifacts?.[kind];
        const artifactRoot = relative ? contained(relative) : null;
        sections[kind] = section(artifactRoot, kind, entry.id);
        if (Buffer.byteLength(JSON.stringify(sections[kind])) > 65536) sections[kind] = absent('UNKNOWN', 'SECTION_DISPLAY_LIMIT');
      } catch { sections[kind] = absent('INVALID', 'PATH_OUTSIDE_RESEARCH_ROOT'); }
    }
    const references = bounded(doc.payload?.references ?? {});
    const verdict = native(decision) ? fields(decision, 'stage blocking_requirements conditional_requirements deferred labels ceiling') : { stage: 'UNKNOWN', blocking_requirements: null };
    const resolved = read(root, 'resolved/evidence.json').data;
    const predictive = native(resolved) ? fields(resolved, 'coverage contamination_class search_status conflicts') : { state: 'NOT_RUN' };
    const validation = [['Causality', /CAUSAL/], ['Dataset integrity', /DATASET|DATA_INTEGRITY/], ['Determinism', /DETERMIN/]].map(([name, pattern]) => {
      const rows = (predictive.coverage ?? []).filter(r => pattern.test(r.evidence_type));
      return { name, state: rows.length ? rows.map(r => r.status).join(' / ') : 'NOT_RUN', reason: rows.length ? rows.map(r => r.blocking_reason ?? r.evidence_type).join('; ') : 'No explicit matching validation claim indexed.' };
    });
    for (const [name, key] of [['Selection robustness', 'selection'], ['Distinctness', 'distinctness'], ['Economics', 'economics'], ['Capacity', 'economics'], ['Crowding', 'ecology'], ['Portfolio', 'portfolio'], ['Shadow', 'shadow']]) {
      validation.push({ name, state: sections[key].state, reason: sections[key].error ?? 'Native evidence status; not a universal acceptance verdict.' });
    }
    const history = sections.selection.history;
    const selectedTrial = history?.audit?.attempts?.find(t => t.search_variant_id === references.search_variant);
    const lineage = Object.entries({ Dataset: references.evaluation_dataset, Study: selectedTrial?.study_id, Trial: selectedTrial?.trial_id,
      Variant: references.search_variant, Candidate: entry.id, Model: references.model_artifact,
      Prediction: null, 'Raw Alpha': null, Signal: null, Combination: null,
      Economics: sections.economics.evidence?.summary?.stage, Portfolio: sections.portfolio.evidence?.summary?.stage,
      Shadow: sections.shadow.evidence?.summary?.session_id }).map(([kind, id]) => ({ kind, id: id ?? 'UNKNOWN / NOT_RUN' }));
    return { id: entry.id, state: verdict.stage, identity: fields(doc, 'references contamination_class labels ceiling'),
      artifact_time: freshness(source.mtime, now(), Infinity, 'candidate file mtime; creation time NOT_REPORTED'),
      predictive, sections, verdict, validation, lineage, live_ready: false,
      next_step: verdict.blocking_requirements?.length ? 'Resolve the recorded blocking requirements through governed research commands.' : 'Inspect missing evidence and native limitations before selecting the next governed research step.',
      build_ms: performance.now() - started };
  }
  function build() {
    const started = performance.now(), clock = now();
    if (cached && clock - cachedAt < 30000) return { ...cached, served_at: new Date(clock).toISOString(), cache_age_ms: clock - cachedAt };
    cachedAt = clock;
    cycleBytes = reader.metrics.bytes_read;
    const result = { schema_version: 'research-dashboard-v1', title: 'RESEARCH / DEVELOPMENT DASHBOARD', captured_at: new Date(clock).toISOString(),
      read_only: true, index_authority: 'DERIVED / REBUILDABLE', index_state: 'EMPTY', datasets: [], studies: [], trials: [], candidates: [], campaigns: [], portfolio_risk: [], backtests: [], issues: [], ledger_state: 'UNKNOWN',
      inspection_state: 'UNKNOWN', contamination_state: 'UNKNOWN', next_step: 'Index existing published datasets, studies and candidate evidence.',
      verification: 'Artifact display only; no admission, engine execution or scientific recomputation.' };
    if (!researchRoot) { result.index_state = 'NOT_CONFIGURED'; return cached = result; }
    const index = read(researchRoot, 'dashboard-index.json');
    if (!index.available) { result.index_state = 'UNKNOWN'; result.issues.push(index.error); return cached = result; }
    const data = index.data;
    if (data.schema_version !== 'research-dashboard-index-v1' || !Array.isArray(data.entries) || data.entries.length > MAX_ENTRIES) {
      result.index_state = 'INVALID'; result.issues.push('INDEX_SCHEMA_OR_LIMIT'); return cached = result;
    }
    result.index_state = 'AVAILABLE';
    const seen = new Set();
    for (const entry of data.entries) {
      try {
        if (!entry || typeof entry.id !== 'string' || entry.id.length > 160 || seen.has(`${entry.kind}:${entry.id}`)) throw new Error('DUPLICATE_OR_INVALID_ID');
        seen.add(`${entry.kind}:${entry.id}`);
        const root = contained(entry.path);
        if (entry.kind === 'event-backtest') {
          const manifest = read(root, 'manifest.json'), metrics = read(root, 'baseline/metrics.json');
          if (!manifest.available || !metrics.available || manifest.sha256 !== entry.manifest_sha256
              || metrics.sha256 !== entry.metrics_sha256 || manifest.data.run_id !== entry.id
              || manifest.data.run_type !== 'event-backtest' || manifest.data.final_run_status !== 'COMPLETE'
              || !manifest.data.labels?.includes('SYNTHETIC_EXECUTION_ONLY')) throw Error('BACKTEST_SCHEMA_OR_DIGEST');
          result.backtests.push({id:entry.id, state:'SYNTHETIC_EXECUTION_ONLY', labels:manifest.data.labels,
            metrics:bounded(metrics.data), assumptions:bounded(manifest.data.execution_assumptions),
            verification:'PINNED_BYTES_CHECKED; NOT_RECOMPUTED; NOT_LIVE_QUALIFICATION'});
        }
        else if (entry.kind === 'portfolio-risk') {
          const manifest = read(root, 'manifest.json').data, source = read(root, 'risk-evidence.json');
          const doc = source.data, p = doc?.payload;
          if (!native(manifest) || !native(doc) || doc.evidence_id !== entry.id || manifest.evidence_id !== entry.id
            || !entry.id.startsWith('multi-asset-risk-evidence:') || source.sha256 !== manifest.files?.['risk-evidence.json']
            || p?.fidelity !== 'SYNTHETIC_ONLY' || p?.executable_hedge_ready !== false
            || !['MEASURED', 'INSUFFICIENT_DATA', 'NOT_COMPUTABLE'].includes(p?.status)) throw new Error('RISK_SCHEMA_OR_DIGEST');
          result.portfolio_risk.push({ id: entry.id, state: p.status, verification: 'MEMBER_HASH_CHECKED; SEMANTIC_REPLAY_NOT_RUN',
            evidence: fields(p, 'portfolio_id fidelity return_dependence factor_exposures measured_vs_declared portfolio_risk_decomposition stress_dependence tail_co_loss risk_clusters hedge_scenarios residual_risk limitations reasons'),
            authority: 'SYNTHETIC RESEARCH ONLY; no realized hedge, allocation, or execution authority' });
        }
        else if (entry.kind === 'dataset') result.datasets.push({ id: entry.id, ...readPublication({ read }, root, clock) });
        else if (entry.kind === 'candidate') result.candidates.push(buildCandidate(entry, root));
        else if (entry.kind === 'preregistration') {
          const doc = read(root, 'campaign-metadata.json').data;
          if (!native(doc) || doc.registration_id !== entry.id || !/^campaign-preregistration:[0-9a-f]{64}$/.test(entry.id)
            || doc.status !== 'REGISTERED' || doc.execution_status !== 'NOT_EXECUTED' || doc.dataset_bound !== false
            || !Array.isArray(doc.studies) || doc.studies.length !== 3 || !Array.isArray(doc.blockers)
            || doc.planned_variant_count !== 13 || doc.studies.reduce((n, s) => n + s.planned_variant_count, 0) !== 13)
            throw new Error('PREREGISTRATION_SCHEMA_OR_ID');
          result.campaigns.push({ ...fields(doc, 'campaign registration_id status execution_status dataset_bound required_dataset selection_scope blockers planned_variant_count studies'),
            verification: 'DISPLAY_ONLY_NOT_ADMISSION', live_ready: false });
        }
        else if (entry.kind === 'study') {
          const source = read(root, 'inputs/study.json'), study = source.data, plan = read(root, 'inputs/execution-plan.json').data;
          if (!native(study) || study.study_id !== entry.id || (plan && !native(plan))) throw new Error('STUDY_SCHEMA_OR_ID');
          result.studies.push({ id: entry.id, ...fields(study, 'hypothesis_id feature_id dataset_snapshot_id created_at_utc evaluation_universe planned_split_policy'),
            execution_plan: fields(plan, 'execution_plan_id study_id dataset_snapshot_id outcome_specs split_spec stability_spec result_policy_version'),
            artifact_time: freshness(study.created_at_utc, clock, Infinity, 'StudyManifest creation time') });
        } else if (entry.kind === 'ledger') {
          const registrations = read(root, 'trials.jsonl', { records: 256 }), events = read(root, 'status-events.jsonl', { records: 512 });
          if (!registrations.available || !events.available) throw new Error(registrations.error ?? events.error);
          const unwrap = (rows, type) => rows.map((row, i) => {
            if (!native(row) || row.record_type !== type || !native(row.record) || row.sequence !== i + 1) throw new Error('LEDGER_SCHEMA_OR_SEQUENCE');
            return row.record;
          });
          const trials = unwrap(registrations.data, 'trial'), updates = unwrap(events.data, 'trial-status-event');
          if (updates.some(e => !trials.some(t => t.trial_id === e.trial_id))) throw new Error('UNJOINED_STATUS_EVENT');
          const rows = [];
          for (const [i, trial] of trials.entries()) {
            if (trial.trial_sequence !== i + 1 || !['REGISTERED', 'RUNNING', 'COMPLETED', 'INVALID', 'ABORTED'].includes(trial.status)) throw new Error('TRIAL_SCHEMA_OR_SEQUENCE');
            let status = trial.status, at = epoch(trial.registered_at_utc), started = trial.started_at_utc, completed = trial.completed_at_utc;
            if (!Number.isFinite(at)) throw new Error('INVALID_TRIAL_TIME');
            for (const event of updates.filter(e => e.trial_id === trial.trial_id)) {
              const allowed = status === 'REGISTERED' ? ['RUNNING', 'COMPLETED', 'INVALID', 'ABORTED'] : status === 'RUNNING' ? ['COMPLETED', 'INVALID', 'ABORTED'] : [];
              if (event.from_status !== status || !allowed.includes(event.to_status)) throw new Error('LEDGER_STATUS_DISCONTINUITY');
              if (!Number.isFinite(epoch(event.occurred_at_utc)) || epoch(event.occurred_at_utc) < at) throw new Error('LEDGER_TIME_REGRESSION');
              status = event.to_status;
              at = epoch(event.occurred_at_utc); started ??= event.occurred_at_utc;
              if (status !== 'RUNNING') completed = event.occurred_at_utc;
            }
            const latest = updates.filter(e => e.trial_id === trial.trial_id).at(-1);
            rows.push({ ...fields(trial, 'trial_id study_id trial_sequence registered_at_utc started_at_utc completed_at_utc'),
              status: latest?.to_status ?? trial.status, status_time: latest?.occurred_at_utc ?? trial.registered_at_utc,
              started_at_utc: started ?? null, completed_at_utc: completed ?? null,
              interpretation: 'Native INVALID/ABORTED failures retained; REGISTERED means unexecuted.', verification: 'HASH_CHAIN_NOT_REVERIFIED' });
          }
          result.trials.push(...rows); result.ledger_state = 'AVAILABLE';
        } else if (entry.kind === 'inspections') {
          const source = read(root, 'inspections.jsonl', { records: 256 });
          if (!source.available || !source.data.every(row => native(row) && native(row.record) && row.record_type === 'inspection')) throw new Error('INSPECTION_SCHEMA_OR_LIMIT');
          result.inspections = source.data.map(row => fields(row.record, 'inspection_id study_id dataset_snapshot_id inspected_at_utc inspection_kind purpose start_time end_time'));
          result.inspection_state = 'RECORDED'; result.contamination_state = 'INSPECTIONS_RETAINED_NOT_CLEAN_OOS';
        } else throw new Error('UNKNOWN_INDEX_KIND');
      } catch (error) { result.issues.push({ id: String(entry?.id ?? '').slice(0, 160), state: 'INVALID', reason: error.message }); }
    }
    result.trial_counts = Object.fromEntries(['REGISTERED', 'RUNNING', 'COMPLETED', 'INVALID', 'ABORTED', 'FAILED'].map(status => [status, result.ledger_state === 'AVAILABLE' ? result.trials.filter(t => t.status === status).length : null]));
    for (const candidate of result.candidates) {
      const shadow = candidate.sections?.shadow;
      const trial = result.trials.find(t => t.trial_id === shadow?.evidence?.trial_id);
      if (shadow?.state === 'REGISTERED' && trial) {
        shadow.state = trial.status === 'COMPLETED' ? 'UNKNOWN' : trial.status;
        shadow.evidence.current_lifecycle = trial.status;
        shadow.evidence.lifecycle_time = trial.status_time;
        candidate.validation.find(row => row.name === 'Shadow').state = shadow.state;
      }
    }
    result.history_scope = 'Only explicitly indexed, bounded complete ledgers; omitted roots are UNKNOWN, not zero.';
    if (result.candidates.length) result.next_step = `${result.candidates.length} indexed candidates. Inspect candidate verdict blockers, failed trials and missing evidence before the next governed research command.`;
    result.index_build_ms = performance.now() - started;
    result.bytes_read = reader.metrics.bytes_read - cycleBytes;
    return cached = result;
  }
  return { build, candidate(id) { return build().candidates.find(c => c.id === id) ?? null; } };
}
