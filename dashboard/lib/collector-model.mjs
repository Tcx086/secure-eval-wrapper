import { createHourlyHistory, hourlyHistoryScope } from './hourly-history.mjs';
import { certificationHealth } from './certification-health.mjs';
import { readContinuousContract } from "./continuous-contract.mjs";
import { readSupplementary } from './supplementary-derivatives.mjs';
import { readMarketDetail } from './market-detail.mjs';
import { opendirSync, realpathSync } from 'node:fs';
import { join, relative, dirname, basename } from 'node:path';
import { performance } from 'node:perf_hooks';
import { createMicrostructureModel } from './microstructure-model.mjs';
import { createArtifactReader } from './microstructure-readers.mjs';
import { createPublicationIndex } from './publications.mjs';
import { bounded, epoch, freshness, pick } from './display.mjs';
import { whitelistedPath } from './readers.mjs';
import { createSourceTelemetry, telemetryCoverage, validSourceSnapshot } from './source-telemetry.mjs';
import { createStorageObservation } from './collector-storage.mjs';
import { createRunHistory } from './collector-history.mjs';
import { projectHourlyCertification, unavailableHours } from './hourly-certification.mjs';
import { projectAuditRecovery } from './audit-recovery.mjs';
import { projectHostObservation } from './host-observation.mjs';

export function createCollectorModel({ stateRoot, runRoot, lifecycleRoot, publicationRoot, hostHealthRoot, hostObservationRoot, historyConfig, auditRecoveryRoot, auditRecoveryVerifier, storageConfig = process.env.DASHBOARD_STORAGE_CONFIG ?? null, collectorId = 'local-collector', now = Date.now } = {}) {
  const runtime = createMicrostructureModel({ stateRoot, runRoot, now });
  const reader = createArtifactReader(), publications = createPublicationIndex(publicationRoot, now);
  const sourceTelemetry = createSourceTelemetry();
  const storageObservation = createStorageObservation();
  const historyObservation = createRunHistory();
  const history = createHourlyHistory();
  let prior, rates = {}, certDetails, certDetailsAt = -Infinity, certDetailsRoot, certDetailsContract;
  const read = (root, name, schema) => {
    if (!root) return null;
    const data = reader.read(root, name).data;
    return data && (!schema || data.schema_version === schema) ? data : null;
  };
  function certificationDetails(root, clock, contract) {
    if (certDetails && root === certDetailsRoot && contract?.start_ms === certDetailsContract && clock >= certDetailsAt && clock - certDetailsAt < 30000) return certDetails;
    certDetailsAt = clock; certDetailsRoot = root; certDetailsContract = contract?.start_ms;
    const unavailable = { detail_state: 'UNKNOWN', latest_certified_interval: null, last_completion: null, unresolved: [], hourly: unavailableHours('WORKER_STATES_UNAVAILABLE') };
    if (!root) return certDetails = unavailable;
    let dir;
    try {
      let rows;
      if (contract?.continuous_session) {
        const recent=reader.read(root,'certification-worker/recent-states.json',{limit:16*1024*1024}).data;
        if (recent?.schema_version!=='v2-recent-certification-states-v1' || !Array.isArray(recent.entries) || recent.entries.length>1024)
          return certDetails={...unavailable,detail_state:'RECENT_STATES_UNAVAILABLE'};
        rows=recent.entries.filter(row=>!(row?.job?.identity?.end_ms<=contract.start_ms || row?.job?.identity?.start_ms>=contract.end_ms));
      } else {
      const actual = realpathSync(join(root, 'certification-worker/states'));
      whitelistedPath(realpathSync(root), relative(realpathSync(root), actual));
      dir = opendirSync(actual);
      const names = [];
      for (let entry = dir.readSync(); entry; entry = dir.readSync()) {
        if (names.length === 4096) return certDetails = { ...unavailable, detail_state: 'LIMIT_EXCEEDED' };
        names.push(entry.name);
      }
      let bytes = 0;
      rows = names.filter(n => /^[a-f0-9]{64}\.json$/.test(n)).map(name => {
        if (bytes > 16 * 1024 * 1024) return null;
        const receipt = reader.read(root, `certification-worker/states/${name}`, { limit: 16384 });
        bytes += receipt.size ?? 0;
        return receipt.data ? { ...receipt.data, recorded_file: name } : null;
      });
      if (bytes > 16 * 1024 * 1024) return certDetails = { ...unavailable, detail_state: 'BYTE_LIMIT_EXCEEDED' };
      }
      if (rows.some(r => r?.schema_version !== 'v2-certification-state-v1')) return certDetails = { ...unavailable, detail_state: 'INVALID' };
      const completed = rows.filter(r => r.state === 'COMPLETED').sort((a, b) => epoch(b.updated_at) - epoch(a.updated_at));
      const latestInterval = rows.filter(r => r.state === 'COMPLETED').sort((a, b) => (b.job?.identity?.end_ms ?? 0) - (a.job?.identity?.end_ms ?? 0))[0];
      const recoveryReceipt = auditRecoveryRoot ? reader.read(auditRecoveryRoot, 'status.json', { limit: 4*1024*1024 }).data : null;
      const auditRecovery = projectAuditRecovery(contract, rows, recoveryReceipt, clock, auditRecoveryVerifier);
      return certDetails = { audit_recovery: auditRecovery, native_hourly: projectHourlyCertification(contract, rows, clock), detail_state: 'WORKER_REPORTED_NOT_REVERIFIED', last_completion: completed[0]?.updated_at ?? null,
        hourly: projectHourlyCertification(contract, rows, clock, auditRecovery),
        latest_certified_interval: latestInterval ? pick(latestInterval.job.identity, ['start_ms', 'end_ms', 'venue', 'product', 'instrument']) : null,
        unresolved: rows.filter(r => r.state !== 'COMPLETED').sort((a, b) => (a.job?.identity?.end_ms ?? 0) - (b.job?.identity?.end_ms ?? 0)).slice(0, 16)
          .map(r => ({ id: r.id, state: r.state, reason: bounded(r.reason), updated_at: r.updated_at, segment: pick(r.job?.identity, ['start_ms', 'end_ms', 'venue', 'product', 'instrument']) })) };
    } catch { return certDetails = unavailable; }
    finally { dir?.closeSync(); }
  }
  function build() {
    const started = performance.now(), clock = now(), base = runtime.build(), root = base.run_root;
    const v2 = readContinuousContract(reader,root,clock).data;
    const terminalReceipt = read(root, 'v2-acquisition-terminal.json', 'v2-acquisition-terminal-v1');
    const terminal = terminalReceipt?.run_id === (v2?.run_id ?? base.run.run_id) && (!v2 || terminalReceipt.contract_hash === v2.contract_hash) ? terminalReceipt : null;
    const cert = read(root, 'certification-worker/status.json', 'v2-certification-worker-status-v2') ?? terminal?.certification;
    const rawStatus = v2 && /^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$/.test(v2.run_id) ? read(root, `l2-state/${v2.run_id}/status.json`) : read(root, 'l2/status.json');
    const candidateSources = read(root, 'trade-state/source-telemetry.json', 'collector-source-telemetry-v1');
    const nativeSources = validSourceSnapshot(candidateSources, base.run.run_id) ? candidateSources : null;
    const sourceSnapshotFresh = nativeSources && freshness(nativeSources.observed_at, clock, 30000).state === 'FRESH';
    const hostHealth = read(hostHealthRoot, 'health.json');
    const hostReceipt = hostObservationRoot ? read(hostObservationRoot, 'host.json', 'dashboard-host-observation-v1') : undefined;
    const hostTelemetry = projectHostObservation(hostReceipt, clock);
    const disk = storageObservation(storageConfig ? read(dirname(storageConfig), basename(storageConfig)) : null, hostHealth, clock, hostReceipt);
    let attempt = lifecycleRoot;
    const pointer = read(lifecycleRoot, 'active.json');
    if (pointer && /^[a-f0-9]{32}$/.test(pointer.attempt)) attempt = join(lifecycleRoot, pointer.attempt);
    if (attempt) {
      try { whitelistedPath(realpathSync(lifecycleRoot), relative(realpathSync(lifecycleRoot), realpathSync(attempt))); }
      catch { attempt = null; }
    }
    const dispatch = read(attempt, 'dispatch.json');
    const lifecycleMatches = dispatch?.run_id === (v2?.run_id ?? base.run.run_id) && Boolean(dispatch?.run_id);
    const owner = lifecycleMatches ? read(attempt, 'owner.json') : null;
    const lifecycle = lifecycleMatches ? read(attempt, 'lifecycle.json') : null;
    const preflight = lifecycleMatches ? read(attempt, 'preflight.json') : null;
    // Static PID receipts establish identity, never liveness. No process probing or commands.
    const telemetry = root ? reader.read(root, 'telemetry.jsonl', { tail: true }).data : null;
    const processTimes = [telemetry?.at, rawStatus?.updated_at, ['RUNNING', 'DRAINING'].includes(nativeSources?.state) ? nativeSources.observed_at : null].map(epoch).filter(t => Number.isFinite(t) && Math.abs(t) <= 8640000000000000);
    const processTime = processTimes.length ? new Date(Math.max(...processTimes)).toISOString() : null;
    const processFreshness = freshness(processTime, clock, 30000, 'runtime telemetry/status observation');
    const stopped = ['COMPLETED', 'FAIL', 'FAILED', 'STOPPED'].includes(lifecycle?.status) || Boolean(terminal) || base.run.completed;
    const serviceState = stopped ? 'STOPPED' : processFreshness.state === 'FRESH' ? 'ONLINE' : 'UNKNOWN';
    const sourceLanes = sourceTelemetry({ ...base, service_state: serviceState }, v2, rawStatus, nativeSources, clock);
    const lanes = [...base.l2_lanes.map(l => ({ ...l, lane: 'L2' })), ...base.trade_lanes.map(l => ({ ...l, lane: 'TRADE' }))];
    const observed = lanes.map(l => epoch(l.last_event)).filter(Number.isFinite);
    const publicationIndex = publications.build(), latest = publicationIndex.publications.find(p => p.state === 'PUBLISHED') ?? null;
    const clocks = {
      machine_heartbeat: freshness(null, clock, 300000, 'external machine heartbeat NOT_CONFIGURED'),
      collector_process: processFreshness,
      market_observation: freshness(observed.length ? Math.max(...observed) : null, clock, 60000, 'last received market observation; NOT available_time'),
      market_available_time: freshness(Math.max(...sourceLanes.map(l => epoch(l.persisted_record.timestamp)).filter(Number.isFinite)) || null, clock, 360000, 'Latest landed record available_time; excludes buffered records'),
      persistence: freshness(Math.max(...[rawStatus?.last_persisted_time, ...sourceLanes.map(l=>l.durable_write.timestamp)].map(epoch).filter(Number.isFinite)), clock, 60000, 'Latest explicit producer durable-write acknowledgment; inspect lanes for independent freshness'),
      certification: freshness(cert?.last_progress_utc, clock, 3600000, 'certification worker state transition; NOT completion time'),
      publication: latest?.freshness ?? freshness(null, clock, 86400000, 'publication timestamp NOT_REPORTED'),
    };
    const certification = { state: cert?.state ?? 'UNKNOWN', expected_segments: Array.isArray(v2?.expected_segments) ? v2.expected_segments.length : null,
      certified_pass: cert?.completed ?? null, failed: cert?.durable_failed ?? null, blocked_predecessor: cert?.blocked_predecessor ?? null,
      terminal_uncertified: cert?.terminal_uncertified ?? null, pending: cert?.runnable_ready ?? null, active: cert?.runnable_active ?? null,
      debt: cert?.total_unresolved_debt ?? null, oldest_unresolved_age_ms: cert?.oldest_unresolved_debt_age_ms ?? null,
      age_basis: cert?.age_basis ?? null, latest_certified_interval: null, last_completion: null, last_progress: cert?.last_progress_utc ?? null,
      observed_at: cert?.as_of ?? null, sticky_failure: cert?.failure ?? null,
      blockers: bounded([...(terminal?.failures ?? []), ...(base.v2_observation?.readiness.blockers ?? [])]), note: 'Worker-reported counts; certificate contents are not reverified on poll.',
      ...certificationDetails(root, clock, v2) };
    certification.history_scope = hourlyHistoryScope(v2);
    certification.operational = certificationHealth(reader, root, v2, cert, clock);
    clocks.certification_completion = freshness(certification.last_completion, clock, 3600000, 'last recorded COMPLETED worker state');
    const alerts = [...base.alerts];
    const session=read(root,'continuous-session.json','v2-continuous-session-v1');
    const renewalReceipt=read(process.env.DASHBOARD_MAINTENANCE_ROOT ?? null,'continuous-status.json','continuous-maintenance-health-v1');
    const maintenance=session?.campaign_sha256 && renewalReceipt?.campaign_sha256===session.campaign_sha256 ? renewalReceipt : null;
    if (maintenance?.result==='BLOCKED') alerts.push({severity:'WARNING',code:'MAINTENANCE_RENEWAL_BLOCKED',message:'Maintenance protection renewal is blocked; acquisition will drain before protection expires.'});
    if (maintenance && freshness(maintenance.at,clock,120000).state!=='FRESH') alerts.push({severity:'WARNING',code:'MAINTENANCE_STATUS_STALE',message:'Maintenance protection observation is stale.'});
    if (nativeSources?.write_failure) alerts.push({ severity: 'CRITICAL', code: 'RAW_PERSISTENCE_FAILED', message: `Raw persistence: ${String(nativeSources.write_failure.message).slice(0, 240)}` });
    if (nativeSources && !sourceSnapshotFresh) alerts.push({ severity: 'WARNING', code: 'RAW_TELEMETRY_STALE', message: 'Producer snapshot is overdue or its clock is invalid; live source state and backlog are unconfirmed.' });
    const sourceProblems = sourceLanes.filter(l => ['FAILED', 'DISCONNECTED', 'STALE', 'CLOCK_SKEW'].includes(l.state));
    if (sourceProblems.length) alerts.push({ severity: 'WARNING', code: 'SOURCE_TELEMETRY_PROBLEM', message: sourceProblems.map(l => `${l.id}: ${l.state}`).join('; ').slice(0, 500) });
    for (const producer of base.v2_observation?.producers ?? []) if (producer.error || producer.exit_code || /FAILED|ERROR|FATAL/.test(producer.observation)) alerts.push({ severity: 'WARNING', code: 'PRODUCER_DIAGNOSTIC_ERROR', message: `${producer.producer}: ${String(producer.error ?? producer.observation).slice(0, 240)} (last recorded diagnostic)` });
    if (hostHealthRoot && !hostHealth) alerts.push({ severity: 'WARNING', code: 'HOST_HEALTH_UNAVAILABLE', message: 'Configured host storage monitor receipt is unavailable.' });
    if (hostHealth && hostHealth.result !== 'PASS') alerts.push({ severity: 'CRITICAL', code: 'HOST_STORAGE_FAILED', message: 'Independent host storage monitor reports a failure; inspect Host storage health.' });
    if (hostHealth && freshness(hostHealth.at, clock, 150000).state !== 'FRESH') alerts.push({ severity: 'WARNING', code: 'HOST_HEALTH_STALE', message: 'Host storage monitor observation is stale or has an invalid timestamp.' });
    if (attempt && !lifecycleMatches) alerts.push({ severity: 'WARNING', code: 'LIFECYCLE_RUN_UNKNOWN', message: 'Lifecycle dispatch does not match the selected run; machine/session evidence is unavailable.' });
    if (publicationIndex.publications.some(p => p.state !== 'PUBLISHED')) alerts.push({ severity: 'WARNING', code: 'PUBLICATION_METADATA_INVALID', message: 'Some indexed publication metadata is unavailable or invalid; inspect publication details.' });
    if (certification.operational.debt > 0) alerts.push({ severity: 'WARNING', code: 'CERTIFICATION_DEBT', message: `${certification.operational.debt} overdue or failed full-hour segments; inspect failed, predecessor-blocked and terminal-uncertified counts.` });
    if (certification.operational.failure) alerts.push({ severity: 'CRITICAL', code: 'CERTIFICATION_FAILED', message: String(certification.operational.failure).slice(0, 300) });
    if (v2?.continuous_session && certification.operational.state === 'UNKNOWN') alerts.push({ severity: 'WARNING', code: 'CERTIFICATION_METADATA_UNKNOWN', message: certification.operational.reason });
    if (latest?.coverage_freshness.state === 'STALE') alerts.push({ severity: 'WARNING', code: 'PUBLICATION_STALE', message: 'Latest indexed publication coverage is older than 24 hours.' });
    if (lifecycle?.status === 'FAIL' || terminal?.result === 'FAIL') alerts.push({ severity: 'CRITICAL', code: 'TERMINAL_FAILED', message: 'Collector recorded a terminal failure.' });
    const measuredLanes = base.v2_observation ? lanes.filter(l => l.lane === 'L2') : lanes;
    const count = key => measuredLanes.length && measuredLanes.every(l => typeof l[key] === 'number') ? measuredLanes.reduce((n, l) => n + l[key], 0) : null;
    const captured = count('captured'), persisted = count('persisted'), sampleAt = epoch(processTime);
    const rate = key => prior && sampleAt > prior.at && base.run.run_id === prior.run && captured != null && prior[key] != null
      && (key === 'captured' ? captured : persisted) >= prior[key] ? ((key === 'captured' ? captured : persisted) - prior[key]) / ((sampleAt - prior.at) / 1000) : null;
    if (Number.isFinite(sampleAt) && sampleAt !== prior?.at) rates = { events_per_second: rate('captured'), rows_per_second: rate('persisted') };
    const throughput = { scope: base.v2_observation ? 'L2 only; raw source persisted counts are shown separately from native landing receipts' : 'all lanes', events_per_second: !stopped && processFreshness.state === 'FRESH' ? rates.events_per_second ?? null : null, rows_per_second: !stopped && processFreshness.state === 'FRESH' ? rates.rows_per_second ?? null : null, rows_persisted: persisted,
      bytes_written: null, recent_five_minute_totals: null, last_hour_totals: null, observed_at: processTime,
      rate_basis: 'delta between distinct runtime snapshots; cumulative per-source counts in lane tables', summary_at: base.summary.at };
    if (Number.isFinite(sampleAt) && sampleAt !== prior?.at) prior = { at: sampleAt, run: base.run.run_id, captured, persisted };
    const clockState = preflight?.clock?.sync_state === 'Normal' ? 'SYNCED' : preflight?.clock?.sync_state ? 'UNSYNCED' : 'UNKNOWN';
    const hostCodes = new Set(['HOST_HEALTH_UNAVAILABLE', 'HOST_STORAGE_FAILED', 'HOST_HEALTH_STALE', 'LIFECYCLE_RUN_UNKNOWN', 'PUBLICATION_METADATA_INVALID']);
    const historicalAlerts = stopped ? alerts.filter(a => !hostCodes.has(a.code)).map(a => ({ ...a, scope: 'HISTORICAL_RUN', run_id: v2?.run_id ?? base.run.run_id })) : [];
    const currentAlerts = stopped ? alerts.filter(a => hostCodes.has(a.code)) : alerts;
    if (storageConfig && disk.state !== 'AVAILABLE') currentAlerts.push({ severity: 'WARNING', code: 'STORAGE_UNVERIFIED', message: `Hot filesystem capacity unavailable: ${disk.reason}. No root filesystem fallback.` });
    const overall = currentAlerts.some(a => a.severity === 'CRITICAL') ? 'DEGRADED' : stopped ? currentAlerts.some(a => a.severity === 'WARNING') ? 'DEGRADED' : 'STOPPED'
      : !root || (!v2 && !base.run.run_id) ? 'UNKNOWN'
      : processFreshness.state !== 'FRESH' || clocks.market_observation.state === 'STALE' || lanes.some(l => l.stale) ? 'STALE'
        : currentAlerts.some(a => a.severity === 'WARNING') ? 'DEGRADED' : serviceState === 'ONLINE' ? 'HEALTHY' : 'UNKNOWN';
    const liveClocks = Object.fromEntries(Object.entries(clocks).map(([key, observation]) => [key,
      stopped && ['collector_process', 'market_observation', 'market_available_time', 'persistence'].includes(key)
        ? { ...observation, observed_state: observation.state, state: 'STOPPED', meaning: `${observation.meaning}; retained observation, live updates not expected after recorded stop` } : observation]));
    const selectedRun = { ...base.run, run_id: v2?.run_id ?? base.run.run_id,
      ...(session && v2?.continuous_session && !stopped ? {
        acquisition_mode: 'CONTINUOUS', logical_run_id: v2.continuous_session.logical_run_id,
        session_start: new Date(session.start_ms).toISOString(),
        elapsed_ms: Math.max(0, clock - session.start_ms),
        requested_duration_ms: null, remaining_ms: null,
        logical_run_end: new Date(v2.end_ms).toISOString(),
      } : {}) };
    const historySettings = historyConfig ? read(dirname(historyConfig), basename(historyConfig)) : null;
    const runHistory = historyObservation(historyConfig ? historySettings?.roots : runRoot ? dirname(runRoot) : stateRoot ? join(stateRoot, 'microstructure-combined') : null, clock);
    const previousRuns = runHistory.runs.filter(run => run.run_id !== selectedRun.run_id);
    historicalAlerts.push(...previousRuns.flatMap(run => run.findings));
    const result = { ...base, schema_version: 'collector-dashboard-v1', title: 'COLLECTOR DASHBOARD', run_root: undefined,
      run: selectedRun, active_run: !stopped && serviceState === 'ONLINE' && selectedRun.run_id ? selectedRun : null,
      last_run: stopped ? { ...selectedRun, status: selectedRun.completed ? selectedRun.status : 'STOPPED', recorded_status: selectedRun.status } : previousRuns[0] ?? null,
      run_history: { ...runHistory, runs: runHistory.runs.map(({ findings, ...run }) => ({ ...run, failure_count: findings.length })) },
      run_context: stopped ? 'Recorded terminal/lifecycle evidence; no active run. Stop reason is not inferred.' : serviceState === 'ONLINE' ? 'Fresh runtime observation; process identity is not probed.' : 'Active run is unconfirmed; selected evidence is retained in Diagnostics.',
      historical_alerts: historicalAlerts, current_alerts: currentAlerts,
      overall_state: overall, service_state: serviceState,
      data_state: stopped ? 'STOPPED' : lanes.some(l => l.stale) || clocks.market_observation.state === 'STALE' ? 'STALE' : clocks.market_observation.state,
      machine: { lifecycle_state: lifecycle?.status ?? base.run.status, owner_pid: owner?.pid ?? null, owner_recorded_at: owner?.at ?? null,
        uptime_ms: null, restart_count: null, session: lifecycleMatches ? pointer?.attempt ?? dispatch?.dispatch_id : null, last_terminal_state: lifecycle?.status ?? terminal?.result ?? null,
        last_clean_shutdown: lifecycle?.status === 'COMPLETED' ? lifecycle.at : null, active_child_workers: cert?.active_workers ?? null,
        failed_child_workers: null, cpu: 'NOT_REPORTED', ram: 'NOT_REPORTED' },
      throughput, certification, publications: publicationIndex, latest_publication: latest, freshness: liveClocks,
      source_lanes: sourceLanes, source_telemetry: nativeSources?.run_id === base.run.run_id ? bounded(nativeSources) : null,
      supplementary_derivatives: readSupplementary(process.env.DASHBOARD_DERIVATIVES_CONFIG, clock),
      market_detail: readMarketDetail(process.env.DASHBOARD_MARKET_DETAIL_STATUS, clock),
      persistence: { ...base.persistence,
        trade_queue_rows: nativeSources ? sourceSnapshotFresh ? nativeSources.queue_rows ?? null : null : base.persistence.trade_queue_rows,
        trade_queue_bytes: nativeSources ? sourceSnapshotFresh ? nativeSources.queue_bytes ?? null : null : base.persistence.trade_queue_bytes,
        trade_spool_rows: nativeSources ? sourceSnapshotFresh ? nativeSources.spool_rows ?? null : null : base.persistence.trade_spool_rows,
        trade_spool_bytes: nativeSources ? sourceSnapshotFresh ? nativeSources.spool_bytes ?? null : null : base.persistence.trade_spool_bytes,
        raw_pending_records: sourceSnapshotFresh ? nativeSources.lanes.reduce((total, l) => total + l.received - l.persisted, 0) : null,
        raw_observation: freshness(nativeSources?.observed_at, clock, 30000, 'Raw supervisor queue and spool snapshot'),
        raw_last_durable_write: nativeSources?.last_durable_write ?? null,
        raw_write_failure: nativeSources?.write_failure ?? null,
        raw_writer_state: nativeSources?.write_failure ? 'FAILED' : sourceSnapshotFresh ? nativeSources.state === 'STOPPED' ? 'STOPPED' : 'REPORTED' : nativeSources ? 'STALE' : 'UNKNOWN' },
      storage: disk, host_telemetry: hostTelemetry,
      clock: { state: clockState, source: preflight?.clock ? 'Linux preflight clock check (historical)' : null,
        offset_seconds: preflight?.clock?.offset_seconds ?? null, last_check: hostTelemetry.observation.timestamp,
        current_state: hostTelemetry.clock.state, current_offset_seconds: hostTelemetry.clock.offset_seconds },
      integrity: { ...base.normalization, duplicate_conflicts: base.trade_audit?.duplicate_native_identities ?? null,
        persistence_failure: nativeSources?.write_failure || base.alerts.some(a => a.code === 'PERSISTENCE_FAILED') ? 'REPORTED' : 'UNKNOWN',
        sticky_failure: certification.sticky_failure, terminal_blockers: certification.blockers, zero_semantics: 'Zero is a reported counter, not a proof of no failure.' },
      host_health: hostHealth ? { observation: freshness(hostHealth.at, clock, 150000, 'independent read-only storage monitor'), result: hostHealth.result, failures: bounded(hostHealth.failures), mount: bounded(hostHealth.mount), free_bytes: hostHealth.free_bytes, devices: (hostHealth.devices ?? []).slice(0, 4).map(d => ({ name: d.name, temperature_c: d.temperature_c, critical_warning: d.smart?.critical_warning, media_errors: d.smart?.media_errors, available_spare_percent: d.smart?.avail_spare, percentage_used: d.smart?.percent_used })) } : { result: hostHealthRoot ? 'UNAVAILABLE' : 'NOT_CONFIGURED' },
      source_products: bounded(terminal?.products ?? v2?.manifest?.products ?? []),
      maintenance_protection: maintenance,
      event_feed: { history_state: 'UNSUPPORTED', current_alerts_only: true }, alerts };
    result.telemetry_coverage = telemetryCoverage(result);
    result.health = { schema_version: 'collector-health-v1', collector_id: collectorId.slice(0, 128), generated_at: result.captured_at,
      service_state: serviceState, run_id: result.active_run?.run_id ?? null, last_market_available_time: clocks.market_available_time.timestamp,
      last_persisted_time: clocks.persistence.timestamp, last_certified_time: certification.last_completion, last_published_time: null,
      spool_depth: terminal?.pending_spool ?? (nativeSources ? sourceSnapshotFresh && Number.isSafeInteger(nativeSources.spool_rows) && Number.isSafeInteger(base.persistence.spool_rows) ? nativeSources.spool_rows + base.persistence.spool_rows : null : base.persistence.spool_rows), certification_debt: certification.operational.debt,
      disk_free_bytes: disk.free_bytes, clock_state: hostTelemetry.clock.state, restart_count: null, overall_state: overall === 'STOPPED' ? 'UNKNOWN' : overall,
      last_market_observation_time: freshness(Math.max(...sourceLanes.map(l => epoch(l.last_event)).filter(Number.isFinite)), clock).timestamp, process_observed_at: processTime,
      required_lanes: [...(sourceSnapshotFresh ? nativeSources?.lanes ?? [] : []), ...(rawStatus?.lanes ?? [])]
        .filter(l => ['LIVE', 'RECOVERING', 'DOWN'].includes(l.health)).slice(0, 48)
        .map(l => ({ lane: `${l.venue}:${l.symbol}:${l.stream ?? 'MBP_L2'}`, health: l.health,
          last_fact_age_ms: l.last_fact_age_ms, recovery_duration_ms: l.recovery_duration_ms, down_duration_ms: l.down_duration_ms })),
      snapshot_authority: 'OBSERVABILITY_ONLY', heartbeat_reporting: 'NOT_CONFIGURED' };
    result.build_ms = performance.now() - started;
    return result;
  }
  return { build, hourlyHistory: date => history(runtime.build().run_root, date, now()) };
}
