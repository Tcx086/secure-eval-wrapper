// Deterministic, tiny native-shaped artifact excerpts. SYNTHETIC UI ONLY; no market evidence.
import { mkdirSync, writeFileSync, utimesSync, statSync } from 'node:fs';
import { join, dirname } from 'node:path';
import { createHash } from 'node:crypto';
import { writeFixture, NOW } from './microstructure-fixtures.mjs';
export { NOW };
export function writer(root) {
  return (name, data) => { const path = join(root, name); mkdirSync(dirname(path), { recursive: true });
    const text = JSON.stringify(data) + '\n'; writeFileSync(path, text); utimesSync(path, NOW / 1000, NOW / 1000);
    return createHash('sha256').update(text).digest('hex'); };
}
export function publicationFixture(root, end = NOW) {
  const write = writer(root), id = 'a'.repeat(64);
  const manifest = { interface_version: 'certified-dataset-interface-v1', datasets: [{ dataset_id: 'fixture-dataset', generation: 'b'.repeat(64) }],
    segments: [{ segment_id: 'fixture-segment', identity: { venue: 'binance', product: 'perpetual_trades' }, start_ms: end - 3600000, end_ms: end }],
    members: [{ path: 'authority/facts.parquet', bytes: 42, role: 'data' }] };
  const sha256 = write('manifests/dataset.json', manifest);
  write('PUBLISHED.json', { interface_version: manifest.interface_version, state: 'PUBLISHED', publication_id: id, manifest: 'manifests/dataset.json', sha256, bytes: statSync(join(root, 'manifests/dataset.json')).size });
  return id;
}
export function collectorFixture(root, scenario = 'healthy') {
  const fixture = writeFixture(root, scenario === 'source-degraded' ? 'reconnect' : scenario === 'unknown' ? 'missing-source' : 'healthy');
  const write = writer(root);
  write('certification-worker/status.json', { schema_version: 'v2-certification-worker-status-v2', as_of: new Date(NOW).toISOString(),
    state: 'HEALTHY', completed: 4, durable_failed: 0, blocked_predecessor: scenario === 'certification-debt' ? 2 : 0,
    terminal_uncertified: scenario === 'certification-debt' ? 1 : 0, runnable_ready: 0, runnable_active: 0,
    total_unresolved_debt: scenario === 'certification-debt' ? 3 : 0, oldest_unresolved_debt_age_ms: 4000,
    age_basis: 'ELAPSED_SINCE_SEGMENT_END', last_progress_utc: new Date(NOW).toISOString(), failure: null });
  const publicationRoot = join(root, 'publications'); publicationFixture(join(publicationRoot, 'a'.repeat(64)), scenario === 'stale-publication' ? NOW - 86400001 : NOW);
  return { ...fixture, publicationRoot };
}
export function researchFixture(root) {
  const write = writer(root), entries = [], stamp = new Date(NOW).toISOString();
  publicationFixture(join(root, 'dataset')); entries.push({ kind: 'dataset', id: 'published', path: 'dataset' });
  write('study/inputs/study.json', { schema_version: 1, study_id: 'study:fixture', dataset_snapshot_id: 'dataset:fixture', created_at_utc: stamp, evaluation_universe: { venues: ['binance'], symbols: ['BTCUSDT'], start_time: stamp, end_time: stamp } });
  write('study/inputs/execution-plan.json', { schema_version: 1, execution_plan_id: 'plan:fixture', study_id: 'study:fixture', stability_spec: {} });
  entries.push({ kind: 'study', id: 'study:fixture', path: 'study' });
  const envelope = (record, sequence, record_type) => ({ schema_version: 1, sequence, record_type, record, previous_entry_sha256: null, entry_sha256: 'fixture-not-authenticated' });
  const trials = ['COMPLETED', 'INVALID', 'ABORTED', 'REGISTERED'].map((status, i) => ({ schema_version: 1, trial_id: `trial:${i}`, trial_sequence: i + 1,
    study_id: 'study:fixture', status: 'REGISTERED', registered_at_utc: stamp, final: status }));
  mkdirSync(join(root, 'ledger'), { recursive: true });
  writeFileSync(join(root, 'ledger/trials.jsonl'), trials.map(({ final, ...r }, i) => JSON.stringify(envelope(r, i + 1, 'trial'))).join('\n') + '\n');
  writeFileSync(join(root, 'ledger/status-events.jsonl'), trials.slice(0, 3).map((r, i) => JSON.stringify(envelope({ schema_version: 1,
    trial_id: r.trial_id, from_status: 'REGISTERED', to_status: r.final, occurred_at_utc: stamp }, i + 1, 'trial-status-event'))).join('\n') + '\n');
  entries.push({ kind: 'ledger', id: 'all-trials', path: 'ledger' });
  for (const [i, name] of ['measured', 'not-applicable', 'crowded', 'execution-crowding', 'shadow-passed'].entries()) {
    const id = `candidate-v2:${name}`, dir = `candidates/${name}`, artifacts = {};
    write(`${dir}/candidate/candidate-v2.json`, { schema_version: 2, candidate_v2_id: id, payload: { references: { evaluation_dataset: 'dataset:fixture', model_artifact: 'model:fixture', search_variant: `variant:${i}` }, contamination_class: 'PREVIOUSLY_SEEN', labels: ['SYNTHETIC_UI_ONLY'] } });
    write(`${dir}/decision/promotion.json`, { schema_version: 1, payload: { stage: 'EVIDENCE_INCOMPLETE', blocking_requirements: ['ECONOMICS'], deferred: ['LIVE'], ceiling: ['RESEARCH_ONLY'] } });
    write(`${dir}/resolved/evidence.json`, { schema_version: 1, payload: { coverage: [{ evidence_type: 'CAUSALITY', status: 'SUPPORTED', blocking_reason: null }], contamination_class: 'PREVIOUSLY_SEEN' } });
    const applicable = name !== 'not-applicable'; artifacts.selection = `${dir}/selection`;
    write(`${dir}/selection/selection-evidence.json`, { schema_version: 1, evidence_id: 'selection-robustness-evidence:fixture', payload: {
      selected_candidate: id, return_statistics: { sharpe: 0.4 }, psr: { status: 'MEASURED', probability: 0.95 },
      dsr: { status: applicable ? 'MEASURED' : 'NOT_APPLICABLE', probability: applicable ? 0.87 : null, selected_sharpe: 0.4, benchmark_sharpe: applicable ? 0.2 : null,
        raw_trial_count: 17, effective_trial_count: 8, raw_sample_count: 240, effective_sample_count: 120, reason: applicable ? null : 'Selection objective is not Sharpe' },
      pbo: { status: applicable ? 'MEASURED' : 'NOT_APPLICABLE', probability: applicable ? 0.1 : null }, applicability: { scope_status: 'COMPLETE' },
      warnings: ['SYNTHETIC UI ONLY; not market evidence'], selection_scope: { schema_version: 1, payload: {
        raw_trial_history_count: 17, programs: [{ stage: 'SCREEN' }, { stage: 'SWEEP', parent: 'SCREEN' }, { stage: 'CONTINUATION', parent: 'SWEEP' }],
        audit: { attempts: [{ status: 'INVALID', trial_id: 'trial:1' }], contamination: [{ study_id: 'study:fixture' }] } } } } });
    if (name.includes('crowd')) {
      artifacts.ecology = `${dir}/ecology`;
      write(`${dir}/ecology/alpha-ecology.json`, { schema_version: 1, evidence_id: 'alpha-ecology-evidence:fixture', payload: { candidate_id: id,
        metrics: { copyability: { value: 'HIGH', evidence_taxonomy: 'STRUCTURAL' }, market_synchronization: { value: 0.8, evidence_taxonomy: 'MARKET_DERIVED_PROXY' } },
        ttc: { payload: { range: [2, 20], confidence: 'LOW', evidence_taxonomy: 'MODEL_INFERENCE' } }, competitor_capital: null } });
      write(`${dir}/ecology/competition-ecology.json`, { schema_version: 1, evidence_id: 'competition-ecology-evidence:fixture', payload: { candidate_id: id,
        results: [{ FlowGamma: { value: 0.7, evidence_taxonomy: 'SIMULATED' }, FlowConvexity: { value: 0.3, evidence_taxonomy: 'SIMULATED' }, phase_transition: 'SIMULATED', forced_unwind: 'HYPOTHESIS_ONLY' }],
        unknowns: ['REAL_COMPETITOR_CAPITAL'], observability_matrix: { competitor_capital: { evidence_taxonomy: 'UNOBSERVABLE' } }, research_only: true } });
    }
    if (name === 'shadow-passed') {
      const bundle = (kind, bundleId, docs) => {
        artifacts[kind] = `${dir}/${kind}`;
        const files = Object.fromEntries(Object.entries(docs).map(([file, doc]) => [file, write(`${dir}/${kind}/${file}`, doc)]));
        write(`${dir}/${kind}/manifest.json`, { [bundleId]: `${kind}-bundle:fixture`, files });
      };
      bundle('distinctness', 'm9_bundle_id', {
        'decision/distinctness.json': { schema_version: 1, payload: { stage: 'ALPHA_EXPRESSION_DISTINCTNESS_EVALUATED', candidate_id: id,
          panel_family: 'PREDICTION', scopes: { NORMAL: { classification: 'DISTINCT', raw_correlation: 0.2, incremental_oos_mse: 0.03 }, STRESS: { classification: 'INSUFFICIENT_EVIDENCE' } }, aggregation: 'NONE_NO_GLOBAL_DISTINCTNESS_OR_LIBRARY_ADMISSION' } },
        'diagnostics/conditional.json': { scopes: { prediction: { mean_correlation: 0.2 }, raw_alpha: { mean_correlation: 0.4 } } },
      });
      bundle('economics', 'm11_bundle_id', {
        'evidence/m11-evidence.json': { stage: 'ECONOMICS_INCOMPLETE', execution_fidelity: 'L1_RESEARCH', cost_scope: 'ENTRY_ONLY', full_costs_and_capacity_complete: false, orders: 0 },
        'economics/net-edge.json': [{ schema_version: 1, payload: { gross_alpha_bps: 4, known_cost_bps: 2, net_scoped_edge_bps: 2 } }],
        'capacity/capacity-evidence.json': [{ schema_version: 1, payload: { capacity_proxy: 1000, status: 'SYNTHETIC_PROXY', impact_assumption: 'DECLARED_NOT_EXECUTABLE' } }],
      });
      bundle('portfolio', 'm12_bundle_id', {
        'evidence/m12-evidence.json': { stage: 'PORTFOLIO_RESEARCH_ONLY', execution_fidelity: 'L1_RESEARCH', capital_semantics: 'RESEARCH_CAPITAL', round_trip_cost_completeness: 'INCOMPLETE' },
        'portfolio/intents.json': [{ schema_version: 1, payload: { channels: ['alpha-1'], desired_exposure: 0.2, budgets: { alpha: 1 }, constraints: ['GROSS_CAP'], netting: 0.1 } }],
        'execution/rebalance-requests.json': [{ status: 'SIMULATED', quantity: 0.1 }],
      });
      artifacts.shadow = `${dir}/shadow`;
      const sha = write(`${dir}/shadow/decision/shadow-verdict.json`, { schema_version: 1, record_id: 'verdict:fixture', payload: { status: 'SHADOW_PASSED', live_ready: false, metrics: { missing_fraction: 0, mature_predictions: 50 }, labels: ['SYNTHETIC_UI_ONLY'] } });
      write(`${dir}/shadow/manifest.json`, { shadow_bundle_id: 'shadow-bundle:fixture', files: { 'decision/shadow-verdict.json': sha } });
    }
    entries.push({ kind: 'candidate', id, path: dir, artifacts });
  }
  write('dashboard-index.json', { schema_version: 'research-dashboard-index-v1', entries });
  return { entries, write };
}
