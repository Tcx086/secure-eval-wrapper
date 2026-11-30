import { expect, it, vi, afterEach } from 'vitest';
import { mkdir, mkdtemp, readFile, readdir, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { fundingConfig, fundingSpecs, runFunding } from '../src/funding.js';
import { PressureSource } from '../src/liquidation-pressure.js';
import { PythonBridge } from '../src/python-bridge.js';
import { ProcessOwner } from '../src/process-owner.js';

afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals(); });
it('funding is opt-in and uses only two dedicated live sockets', async () => {
  const root = await mkdtemp(path.join(tmpdir(), 'funding-off-'));
  const network = vi.spyOn(globalThis, 'fetch');
  expect(await runFunding(root, 'unused', 100)).toEqual({ enabled: false, sources: {} });
  expect(await readdir(root)).toEqual([]); expect(network).not.toHaveBeenCalled();
  expect(fundingSpecs().map(s => s.venue)).toEqual(['binance', 'okx']);
  expect((fundingSpecs()[0]!.subscription as any).params).toEqual(['btcusdt@markPrice', 'ethusdt@markPrice']);
  expect((fundingSpecs()[1]!.subscription as any).args).toEqual([
    { channel: 'funding-rate', instId: 'BTC-USDT-SWAP' }, { channel: 'funding-rate', instId: 'ETH-USDT-SWAP' }]);
});

it('uses the bounded queue, durable landing and restart deduplication for funding', async () => {
  const root = await mkdtemp(path.join(tmpdir(), 'funding-live-'));
  const python = process.env.RUNTIME_TEST_PYTHON ?? 'python';
  const config = fundingConfig(root, python), spec = fundingSpecs()[0]!;
  const bridge = new PythonBridge({ paths: { backtest_root: path.resolve('../backtest'), python_path: python } }, new ProcessOwner('funding-fixture'));
  const source = new PressureSource(spec, config, fetch, 'backtest.discovery.data.funding_v1');
  const raw = JSON.stringify({ e: 'markPriceUpdate', s: 'BTCUSDT', E: 1791590400000, T: 1791594000000, r: '-0.000000000000001' });
  await source.recoverStats();
  source.onMessage(raw, 1791590400010, '1');
  await source.spool();
  await source.land(bridge);
  expect(source.status.factual_acked_rows).toBe(1);
  const markerName = (await readdir(path.join(source.root, 'commits')))[0]!;
  const marker = JSON.parse(await readFile(path.join(source.root, 'commits', markerName), 'utf8'));
  expect(marker.dataset_version).toBe('supplementary-funding-v1');
  const restarted = new PressureSource(spec, config, fetch, 'backtest.discovery.data.funding_v1');
  await restarted.recoverStats(); restarted.onMessage(raw, 1791590400020, '2');
  await restarted.spool(); await restarted.land(bridge);
  expect(restarted.status.duplicates).toBe(1);
  expect(restarted.status.facts_normalized).toBe(0);
});

it('reports silent per-instrument OKX funding even while transport pongs arrive', () => {
  const source = new PressureSource(fundingSpecs()[1]!, fundingConfig('unused', 'unused'));
  const state = source as any;
  state.connectedAt = 1000; state.lastTransport = 200000; state.pendingSubscriptions = new Set();
  source.status.subscription_confirmed = true;
  source.socket = { readyState: 1, send: () => {}, close: () => {} } as unknown as WebSocket;
  source.onMessage('pong', 200000, '1'); source.tick(200001);
  expect(source.status.state).toBe('STALE');
  source.stop();
});

it('rejects an oversized recovery input before loading or parsing it', async () => {
  const root = await mkdtemp(path.join(tmpdir(), 'funding-capacity-'));
  const source = new PressureSource(fundingSpecs()[0]!, fundingConfig(root, 'unused'));
  await mkdir(source.pending, { recursive: true });
  await writeFile(path.join(source.pending, 'oversized.json'), 'x'.repeat(4 * 1024 * 1024 + 1));
  await expect(source.recoverStats()).rejects.toThrow('SPOOL_FILE_CAPACITY_ON_RECOVERY');
});

it('runs the complete bounded funding lifecycle with synthetic sockets and no Hyperliquid request', async () => {
  class Socket {
    static OPEN = 1;
    readyState = 1;
    onopen?: () => void;
    onmessage?: (event: { data: string }) => void;
    constructor(readonly url: string) { queueMicrotask(() => this.onopen?.()); }
    send(raw: string) {
      const request = JSON.parse(raw);
      const send = (value: unknown) => this.onmessage?.({ data: JSON.stringify(value) });
      if (this.url.includes('binance')) {
        send({ id: 1, result: null });
        const now = Date.now();
        for (let i = 0; i < 300; i++) send({ e: 'markPriceUpdate', s: i % 2 ? 'BTCUSDT' : 'ETHUSDT',
          E: now + i, T: now + 3600000, r: '0.0000' });
      } else for (const arg of request.args) {
        send({ event: 'subscribe', arg });
        send({ arg, data: [{ instId: arg.instId, instType: 'SWAP', ts: String(Date.now()),
          fundingTime: String(Date.now() + 3600000), nextFundingTime: String(Date.now() + 7200000), fundingRate: '-0.00001' }] });
      }
    }
    close() { this.readyState = 3; }
  }
  vi.stubGlobal('WebSocket', Socket);
  const network = vi.spyOn(globalThis, 'fetch');
  const root = await mkdtemp(path.join(tmpdir(), 'funding-lifecycle-'));
  const result = await runFunding(root, process.env.RUNTIME_TEST_PYTHON ?? 'python', 250, true);
  if (!('production_coverage_certified' in result)) throw new Error('enabled funding result required');
  expect(network).not.toHaveBeenCalled();
  expect(result.sources.binance!.facts_normalized).toBe(300);
  expect(result.sources.okx!.facts_normalized).toBe(2);
  expect(result.sources.hyperliquid!.state).toBe('SOURCE_UNAVAILABLE');
  for (const venue of ['binance', 'okx']) {
    expect(result.sources[venue]!.queue_rows).toBe(0);
    expect(await readdir(path.join(root, venue, 'spool/pending'))).toEqual([]);
    expect((await readdir(path.join(root, venue, 'commits'))).length).toBeGreaterThan(0);
  }
});
