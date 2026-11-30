import { randomUUID } from 'node:crypto';
import { mkdir, open, readFile, unlink } from 'node:fs/promises';
import path from 'node:path';
import { setTimeout as delay } from 'node:timers/promises';
import { fundingConfig, fundingSpecs } from './funding.js';
import { PressureSource, sourceSpecs } from './liquidation-pressure.js';
import { atomicReplaceJson, atomicWriteJson } from './fs-safe.js';
import { ProcessOwner } from './process-owner.js';
import { PythonBridge } from './python-bridge.js';
import { repoRoot } from './production-paths.js';

export function derivativesSources(root: string, python: string) {
  const config = { ...fundingConfig(root, python), poll_interval_ms: 10000, request_timeout_ms: 10000,
    venues: { binance: { liquidation: false, open_interest: true, derivative_state: false },
      okx: { liquidation: false, open_interest: true, derivative_state: false } } };
  return [...sourceSpecs(config).map(spec => new PressureSource(spec, config, fetch, 'backtest.discovery.data.supplementary_oi_v1')),
    ...fundingSpecs().map(spec => new PressureSource({ ...spec, id: `${spec.id}-funding` }, config, fetch, 'backtest.discovery.data.funding_v1'))];
}

export async function runDerivatives(root: string, python: string, options: {
  enabled?: boolean; signal?: AbortSignal; admit?: () => Promise<void>;
} = {}) {
  if (!options.enabled) return { enabled: false, sources: {} };
  root = path.resolve(root);
  await mkdir(root, { recursive: true });
  const lockPath = path.join(root, 'owner.json');
  try {
    const previous = JSON.parse(await readFile(lockPath, 'utf8')) as { pid: number };
    try { process.kill(previous.pid, 0); throw new Error('supplementary root already owned'); }
    catch (error) { if ((error as NodeJS.ErrnoException).code !== 'ESRCH') throw error; }
    await unlink(lockPath);
  } catch (error) { if ((error as NodeJS.ErrnoException).code !== 'ENOENT') throw error; }
  const token = randomUUID(), lock = await open(lockPath, 'wx');
  await lock.writeFile(JSON.stringify({ pid: process.pid, token })); await lock.sync(); await lock.close();
  const owner = new ProcessOwner(token);
  const bridge = new PythonBridge({ paths: { backtest_root: path.join(repoRoot, 'backtest'), python_path: python } }, owner);
  const sources = derivativesSources(root, python), started = Date.now();
  let stopping = false, ended: number | null = null, reason = 'OPERATOR_STOP', landing: Promise<void> | undefined;
  let failed = false;
  const stop = () => { stopping = true; ended ??= Date.now(); sources.forEach(s => s.stop()); };
  const journal = async (event: object) => {
    const f = await open(path.join(root, 'quality-events.jsonl'), 'a', 0o640);
    try { await f.writeFile(JSON.stringify({ observed_at_ms: Date.now(), runtime_instance_id: token, ...event }) + '\n'); await f.sync(); }
    finally { await f.close(); }
  };
  const snapshot = () => ({ schema_version: 'supplementary-derivatives-status-v1', enabled: true,
    mode: 'CONTINUOUS', state: stopping ? failed ? 'STOPPED_WITH_ERRORS' : 'STOPPED' : 'RUNNING',
    started_at_ms: started, observed_at_ms: Date.now(), acquisition_ended_at_ms: ended,
    runtime_instance_id: token, stop_reason: stopping ? reason : null, rss_bytes: process.memoryUsage().rss,
    production_coverage_certified: false, native_certification_authority: false,
    funding_observation_type: 'LIVE_FUNDING_OBSERVATION', settled_funding_collected: false,
    sources: Object.fromEntries(sources.map(s => [s.spec.id, { venue: s.spec.venue,
      stream: s.spec.channel === 'markPrice' || s.spec.channel === 'funding-rate' ? 'FUNDING' : 'OPEN_INTEREST', ...s.snapshot() }])) });
  const landAll = async () => {
    for (const source of sources) {
      try { await source.land(bridge); }
      catch (error) { source.status.state = 'TERMINAL'; source.status.terminal_reason = `LANDING_FAILED:${String(error)}`; source.stop(); failed = true; }
    }
  };
  process.once('SIGINT', stop); process.once('SIGTERM', stop); options.signal?.addEventListener('abort', stop, { once: true });
  try {
    await options.admit?.();
    if (options.signal?.aborted) stop();
    // A restart is an explicit observation gap, never inferred live continuity.
    let previous: { observed_at_ms?: number } | undefined;
    try { previous = JSON.parse(await readFile(path.join(root, 'status.json'), 'utf8')); }
    catch (error) { if ((error as NodeJS.ErrnoException).code !== 'ENOENT') throw error; }
    await journal({ event: 'SESSION_START', previous_observed_at_ms: previous?.observed_at_ms ?? null, coverage: 'UNKNOWN_UNTIL_NEW_FACT', interpolation: false });
    for (const s of sources) {
      try { await s.recoverStats(); }
      catch (error) { s.fail(`RECOVERY_FAILED:${String(error)}`, true); failed = true; }
    }
    await landAll();
    let nextSpool = 0, nextLanding = 0, nextStatus = 0, nextAdmission = 0;
    const states = new Map<string, string>();
    while (!stopping) {
      const now = Date.now();
      if (now >= nextAdmission) {
        try { await options.admit?.(); }
        catch (error) { reason = `ADMISSION_LOST:${String(error)}`; failed = true; stop(); break; }
        nextAdmission = now + 10000;
      }
      for (const s of sources) {
        if (s.retryTransport(now)) await journal({ event: 'TRANSPORT_RETRY_CYCLE', source: s.spec.id, coverage: 'GAP_OR_UNKNOWN' });
        s.tick(now);
      }
      if (now >= nextSpool) {
        for (const s of sources) {
          try { await s.spool(); }
          catch (error) { s.status.state = 'TERMINAL'; s.status.terminal_reason = String(error); s.stop(); failed = true; }
        }
        nextSpool = now + 1000;
      }
      if (now >= nextLanding && !landing) { landing = landAll().finally(() => { landing = undefined; }); nextLanding = now + 60000; }
      if (now >= nextStatus) {
        const status = snapshot();
        for (const [id, value] of Object.entries(status.sources)) {
          const instrumentQuality = Object.fromEntries(['BTCUSDT','ETHUSDT'].map(symbol => {
            const last = value.instrument_freshness[symbol];
            return [symbol, !last ? 'UNKNOWN' : now < last ? 'CLOCK_SKEW' : now-last > 180000 ? 'STALE' : 'OBSERVED'];
          }));
          const quality = JSON.stringify([value.state, instrumentQuality]);
          if (states.get(id) !== quality) {
            await journal({ event: 'SOURCE_QUALITY_CHANGE', source: id, state: value.state,
              per_instrument_last_received: value.instrument_freshness, error: value.terminal_reason ?? value.last_error,
              instrument_quality: instrumentQuality,
              coverage: 'OBSERVATIONS_ONLY_NO_INTERPOLATION' });
            states.set(id, quality);
          }
        }
        await atomicReplaceJson(path.join(root, 'status.json'), status);
        nextStatus = now + 5000;
      }
      await delay(20);
    }
    stop(); await landing;
    for (const s of sources) {
      try {
        // First recover/land any full spool, then drain the bounded queue.
        await s.recoverStats(); await s.land(bridge);
        while (s.queue.depth) {
          const before = s.queue.depth; await s.spool(); await s.land(bridge);
          if (s.queue.depth >= before) throw new Error('shutdown spool made no progress');
        }
        while (s.status.spool_pending_batches) {
          const before = s.status.spool_pending_batches; await s.land(bridge);
          if (s.status.spool_pending_batches >= before) throw new Error('shutdown landing made no progress');
        }
      } catch (error) { s.status.state = 'TERMINAL'; s.status.terminal_reason = `SHUTDOWN_PERSISTENCE_FAILED:${String(error)}`; failed = true; }
    }
    failed ||= sources.some(s => s.status.state === 'TERMINAL');
    const result = snapshot();
    await journal({ event: 'SESSION_STOP', reason, failed, acquisition_ended_at_ms: ended });
    await atomicReplaceJson(path.join(root, 'status.json'), result);
    await atomicWriteJson(path.join(root, `run-${started}-${token}.json`), result);
    return result;
  } finally {
    stop(); await landing; owner.stopAllOwned(); process.removeListener('SIGINT', stop); process.removeListener('SIGTERM', stop);
    options.signal?.removeEventListener('abort', stop);
    await unlink(lockPath);
  }
}
