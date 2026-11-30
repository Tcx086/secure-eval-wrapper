import { afterEach, expect, it, vi } from 'vitest';
import { mkdtemp, readFile, readdir } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { setTimeout as delay } from 'node:timers/promises';
import { derivativesSources, runDerivatives } from '../src/supplementary-derivatives.js';
import { PressureSource } from '../src/liquidation-pressure.js';
import { fundingConfig, fundingSpecs } from '../src/funding.js';

afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals(); });
it('is opt-in, selects only eight Binance/OKX lanes and leaves native manifest unchanged', async () => {
  const root = await mkdtemp(path.join(tmpdir(), 'derivatives-off-'));
  const before = await readFile('config/microstructure-v2-sources.json', 'utf8');
  const network = vi.spyOn(globalThis, 'fetch');
  expect(await runDerivatives(root, 'unused')).toEqual({ enabled: false, sources: {} });
  expect(await readdir(root)).toEqual([]); expect(network).not.toHaveBeenCalled();
  const sources = derivativesSources(root, 'unused');
  expect(sources).toHaveLength(5);
  expect(sources.map(s=>s.spec.channel)).toEqual(['openInterest','openInterest','open-interest','markPrice','funding-rate']);
  expect(sources.every(s=>['binance','okx'].includes(s.spec.venue))).toBe(true);
  expect(await readFile('config/microstructure-v2-sources.json', 'utf8')).toBe(before);
});
it('recovers exhausted transport cycles but never resets storage or normalization failures', () => {
  const s = new PressureSource(fundingSpecs()[0]!, fundingConfig('unused', 'unused'));
  s.fail('WEBSOCKET_CLOSED', true, 1);
  expect(s.retryTransport(2)).toBe(true); expect(s.status.state).toBe('RETRY_WAIT');
  for (const reason of ['SPOOL_CAPACITY','LANDING_FAILED:corrupt','NORMALIZATION_REJECTIONS']) {
    s.fail(reason, true); expect(s.retryTransport()).toBe(false);
    s.status.state='STARTING';s.status.terminal_reason=null;
  }
  s.stop(); expect(s.retryTransport()).toBe(false);
});
it('runs continuously until operator abort, lands all eight lanes and drains safely without native I/O', async () => {
  const root = await mkdtemp(path.join(tmpdir(), 'derivatives-live-'));
  const controller = new AbortController();
  const before = await readFile('config/microstructure-v2-sources.json', 'utf8');
  vi.stubGlobal('fetch', vi.fn(async (url: string) => new Response(JSON.stringify({
    symbol: url.includes('ETHUSDT') ? 'ETHUSDT' : 'BTCUSDT', openInterest: '12.345', time: Date.now()
  }), { status: 200 })));
  class Socket {
    static OPEN = 1; readyState = 1;
    onopen?: () => void; onmessage?: (e: {data: string}) => void;
    constructor(readonly url: string) { queueMicrotask(()=>this.onopen?.()); }
    send(raw: string) {
      if (raw==='ping') { this.onmessage?.({data:'pong'});return; }
      const request = JSON.parse(raw), now=Date.now();
      const emit=(p: unknown)=>this.onmessage?.({data:JSON.stringify(p)});
      if (this.url.includes('binance')) {
        emit({id:1,result:null});
        for (const s of ['BTCUSDT','ETHUSDT']) emit({e:'markPriceUpdate',s,E:now,T:now+3600000,r:'-0.00001'});
      } else for (const arg of request.args) {
        emit({event:'subscribe',arg});
        emit({arg,data:[{instType:'SWAP',instId:arg.instId,ts:String(now),
          ...(arg.channel==='open-interest' ? {oi:'42',oiCcy:'0.42',oiUsd:'40000'} :
            {fundingTime:String(now+3600000),nextFundingTime:String(now+7200000),fundingRate:'0.00002'})}]});
      }
    }
    close() { this.readyState=3; }
  }
  vi.stubGlobal('WebSocket',Socket);
  let admitted = 0;
  const resultPromise = runDerivatives(root,process.env.RUNTIME_TEST_PYTHON??'python',{
    enabled:true,signal:controller.signal,admit:async()=>{admitted++;}
  });
  try {
    for (let i=0;i<100;i++) {
      try { if (JSON.parse(await readFile(path.join(root,'status.json'),'utf8')).state==='RUNNING') break; } catch {}
      await delay(20);
    }
    await expect(runDerivatives(root,'unused',{enabled:true})).rejects.toThrow('already owned');
    await delay(200); // No duration argument or automatic stop is supplied.
  } finally { controller.abort(); }
  const result = await resultPromise;
  if (!('state' in result)) throw new Error('enabled result missing');
  expect(result.mode).toBe('CONTINUOUS');expect(result.state).toBe('STOPPED');
  expect(result.native_certification_authority).toBe(false);expect(result.settled_funding_collected).toBe(false);
  expect(admitted).toBeGreaterThan(0);
  for (const [id,s] of Object.entries(result.sources)) {
    expect(s.queue_rows,id).toBe(0);expect(s.spool_pending_batches,id).toBe(0);
    expect(s.facts_normalized,id).toBeGreaterThan(0);
    const symbols=id==='binance-oi-BTCUSDT'?['BTCUSDT']:id==='binance-oi-ETHUSDT'?['ETHUSDT']:['BTCUSDT','ETHUSDT'];
    for (const symbol of symbols) expect(s.landed_instruments[symbol]?.rows,`${id}/${symbol}`).toBeGreaterThan(0);
    expect(await readdir(path.join(root,id,'spool/pending'))).toEqual([]);
  }
  const restarted = await runDerivatives(root,process.env.RUNTIME_TEST_PYTHON??'python',{
    enabled:true,signal:AbortSignal.abort(),admit:async()=>{}
  });
  expect('state' in restarted && restarted.state).toBe('STOPPED');
  expect(await readFile(path.join(root,'quality-events.jsonl'),'utf8')).toContain('previous_observed_at_ms');
  expect(await readFile('config/microstructure-v2-sources.json','utf8')).toBe(before);
},30000);
