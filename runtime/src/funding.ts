import { randomUUID } from 'node:crypto';
import { mkdir, open, readFile, unlink } from 'node:fs/promises';
import path from 'node:path';
import { setTimeout as delay } from 'node:timers/promises';
import { PressureSource, type PressureConfig, type Spec } from './liquidation-pressure.js';
import { atomicReplaceJson, atomicWriteJson } from './fs-safe.js';
import { ProcessOwner } from './process-owner.js';
import { PythonBridge } from './python-bridge.js';
import { repoRoot } from './production-paths.js';

export function fundingSpecs(): Spec[] {
  return [
    { id: 'binance', venue: 'binance', channel: 'markPrice', cadence: 3000,
      url: 'wss://fstream.binance.com/market/ws', subscription: { method: 'SUBSCRIBE',
        params: ['btcusdt@markPrice', 'ethusdt@markPrice'], id: 1 } },
    { id: 'okx', venue: 'okx', channel: 'funding-rate', cadence: 90000,
      url: 'wss://ws.okx.com:8443/ws/v5/public', subscription: { op: 'subscribe', args:
        ['BTC-USDT-SWAP', 'ETH-USDT-SWAP'].map(instId => ({ channel: 'funding-rate', instId })) } }
  ];
}

export function fundingConfig(root: string, python: string): PressureConfig {
  return { schema_version: 'liquidation-pressure-config-v1', enabled: true, venues: {},
    instruments: ['BTCUSDT', 'ETHUSDT'], queue_rows: 512, queue_bytes: 4 * 1024 * 1024,
    spool_bytes: 64 * 1024 * 1024, spool_batches: 1024, landing_interval_ms: 60000,
    poll_interval_ms: 60000, request_timeout_ms: 20000, stale_after_ms: 180000, max_retries: 6,
    root, python_path: python };
}

export async function runFunding(root: string, python: string, durationMs: number, enabled = false) {
  if (!Number.isSafeInteger(durationMs) || durationMs <= 0 || durationMs > 86_400_000) throw new Error('funding duration must be 1ms to 24h');
  if (!enabled) return { enabled: false, sources: {} };
  root = path.resolve(root);
  const config = fundingConfig(root, python);
  await mkdir(root, { recursive: true });
  const lockPath = path.join(root, 'funding-owner.json');
  try {
    const previous = JSON.parse(await readFile(lockPath, 'utf8')) as { pid: number };
    try { process.kill(previous.pid, 0); throw new Error('funding root is already owned'); }
    catch (error) { if ((error as NodeJS.ErrnoException).code !== 'ESRCH') throw error; }
    await unlink(lockPath);
  } catch (error) { if ((error as NodeJS.ErrnoException).code !== 'ENOENT') throw error; }
  const lock = await open(lockPath, 'wx');
  await lock.writeFile(JSON.stringify({ pid: process.pid })); await lock.sync(); await lock.close();
  const owner = new ProcessOwner(randomUUID());
  const bridge = new PythonBridge({ paths: { backtest_root: path.join(repoRoot, 'backtest'), python_path: python } }, owner);
  const sources = fundingSpecs().map(spec => new PressureSource(spec, config, fetch, 'backtest.discovery.data.funding_v1'));
  // Passive inbox only: the existing market_state poll writes the optional Hyperliquid sidecar.
  const hyper = new PressureSource({ id: 'hyperliquid', venue: 'hyperliquid', channel: 'info/metaAndAssetCtxs',
    cadence: 60000, url: '' }, config, fetch, 'backtest.discovery.data.funding_v1');
  const all = [...sources, hyper];
  const started = Date.now();
  let stopping = false, nextSpool = 0, nextLanding = 0, nextStatus = 0;
  let landing: Promise<void> | undefined;
  const stop = () => { stopping = true; all.forEach(source => source.stop()); };
  process.once('SIGINT', stop); process.once('SIGTERM', stop);
  const status = () => ({ schema_version: 'funding-status-v1', dataset_version: 'supplementary-funding-v1',
    enabled: true, started_at_ms: started, observed_at_ms: Date.now(), rss_bytes: process.memoryUsage().rss,
    production_coverage_certified: false, sources: Object.fromEntries(all.map(s => [s.spec.id, s.snapshot()])) });
  const landAll = async () => {
    for (const source of all) {
      try { await source.recoverStats(); await source.land(bridge); }
      catch (error) {
        source.status.state = 'TERMINAL'; source.status.terminal_reason = `FUNDING_LANDING_FAILED:${String(error)}`;
        source.stop();
      }
    }
    try {
      const sidecar = JSON.parse(await readFile(path.join(hyper.root, 'sidecar-status.json'), 'utf8')) as { received_time_ms: number; error: string | null };
      hyper.status.last_received_time = sidecar.received_time_ms;
      hyper.status.last_error = sidecar.error;
      if (hyper.status.state !== 'TERMINAL') hyper.status.state = sidecar.error ? 'SIDECAR_FAILED' :
        Date.now() - sidecar.received_time_ms > config.stale_after_ms ? 'STALE' : 'LIVE';
    } catch (error) {
      if ((error as NodeJS.ErrnoException).code !== 'ENOENT') hyper.fail(`SIDECAR_STATUS_FAILED:${String(error)}`, true);
      else if (hyper.status.state !== 'TERMINAL') hyper.status.state = 'SOURCE_UNAVAILABLE';
    }
  };
  try {
    await landAll();
    while (!stopping && Date.now() - started < durationMs) {
      const now = Date.now();
      for (const source of sources) source.tick(now);
      if (now >= nextSpool) {
        for (const source of sources) {
          try { await source.spool(); } catch (error) { source.fail(String(error), true); }
        }
        nextSpool = now + 30000;
      }
      if (now >= nextLanding && !landing) {
        landing = landAll().finally(() => { landing = undefined; });
        nextLanding = now + 60000;
      }
      if (now >= nextStatus) { await atomicReplaceJson(path.join(root, 'status.json'), status()); nextStatus = now + 5000; }
      await delay(20);
    }
    stop(); await landing;
    for (const source of sources) {
      try {
        await source.land(bridge);
        while (source.queue.depth) {
          const before = source.queue.depth;
          await source.spool();
          if (source.queue.depth === before) throw new Error('funding shutdown spool made no progress');
          await source.land(bridge);
        }
      } catch (error) {
        source.status.state = 'TERMINAL'; source.status.terminal_reason = `FUNDING_SHUTDOWN_PERSISTENCE_FAILED:${String(error)}`;
      }
    }
    await landAll();
    const result = status();
    await atomicReplaceJson(path.join(root, 'status.json'), result);
    await atomicWriteJson(path.join(root, `funding-run-${started}-${owner.runtimeInstanceId}.json`), result);
    return result;
  } finally {
    stop(); owner.stopAllOwned(); process.removeListener('SIGINT', stop); process.removeListener('SIGTERM', stop);
    await unlink(lockPath);
  }
}
