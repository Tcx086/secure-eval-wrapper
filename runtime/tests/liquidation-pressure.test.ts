import { expect, it, vi, afterEach } from 'vitest';
import { mkdir, mkdtemp, readFile, readdir, writeFile } from 'node:fs/promises';
import path from 'node:path';
import { setImmediate as yieldTurn } from 'node:timers/promises';
import { PressureSource, runPressure, sourceSpecs, type PressureConfig } from '../src/liquidation-pressure.js';
import { PythonBridge } from '../src/python-bridge.js';
import { ProcessOwner } from '../src/process-owner.js';
import { testConfig } from './helpers.js';
const fixtures = JSON.parse((await readFile('../backtest/tests/fixtures/liquidation-pressure-v1/sources.json','utf8')).replace(/^\uFEFF/,''));
const defaultConfig = JSON.parse((await readFile('config/liquidation-pressure-v1.json','utf8')).replace(/^\uFEFF/,'')) as PressureConfig;
async function setup() {
  await mkdir('../runtime-state', { recursive: true });
  const root = await mkdtemp(path.resolve('../runtime-state/lpv1-'));
  return { ...defaultConfig, root, python_path: testConfig(root).paths.python_path };
}
afterEach(() => vi.restoreAllMocks());
it('feature OFF creates no sources or files and leaves readiness configuration untouched', async () => {
  const c = await setup(), before = await readFile('config/research-first-capture-v2.json','utf8');
  const factory = vi.spyOn(globalThis, 'fetch');
  expect(await runPressure(c,100)).toEqual({enabled:false,sources:{}});
  expect(await readdir(c.root)).toEqual([]); expect(factory).not.toHaveBeenCalled();
  expect(await readFile('config/research-first-capture-v2.json','utf8')).toBe(before);
});
it('official subscriptions, acknowledgements, heartbeat replies and quiet-source liveness', async () => {
  const c = await setup(), specs = sourceSpecs(c);
  expect(specs).toHaveLength(8); expect(specs.find(s=>s.channel==='forceOrder')!.url).toContain('/market/ws');
  for (const venue of ['binance','okx','bybit']) {
    const spec = specs.find(s=>s.venue===venue && s.subscription)!, s = new PressureSource(spec,c);
    const arg = venue==='okx' ? {channel:'liquidation-orders',instType:'SWAP'} : null;
    (s as any).pendingSubscriptions = new Set([arg ? JSON.stringify(arg) : 'ack']);
    const ack = venue==='binance' ? {id:1,result:null} : venue==='okx' ? {event:'subscribe',arg} : {op:'subscribe',success:true,req_id:'pressure-v1'};
    s.onMessage(JSON.stringify(ack),Date.now(),'1');
    expect(s.status.subscription_confirmed).toBe(true); expect(s.status.state).toBe('LIVE'); expect(s.queue.depth).toBe(0);
    if(venue==='binance') s.onMessage(JSON.stringify({id:2,result:['btcusdt@forceOrder','ethusdt@forceOrder']}),Date.now(),'2');
    if(venue==='okx') s.onMessage('pong',Date.now(),'2');
    if(venue==='bybit') s.onMessage(JSON.stringify({op:'pong'}),Date.now(),'2');
    expect(s.queue.depth).toBe(0);
    const now=Date.now(); s.onMessage(JSON.stringify(fixtures[venue+'_liquidation']),now,'12345678901234567890');
    const [row] = s.queue.drain(1,1e7);
    expect(row?.received_time).toBe(now); expect(row?.received_monotonic_ns).toBe('12345678901234567890');
  }
});
it('REST clocks, timeout, HTTP failure, rate limiting, malformed response, retry and shutdown', async () => {
  const c = await setup(), spec = sourceSpecs(c).find(s=>s.symbol==='BTCUSDT')!;
  const peer = new PressureSource(sourceSpecs(c).find(s=>s.channel==='allLiquidation')!,c);
  for (const status of [500,429,418]) {
    const s = new PressureSource(spec,c,async()=>new Response('',{status,headers:{'retry-after':'120'}}));
    await s.pollOnce(); expect(s.status.state).toBe('RETRY_WAIT'); expect(s.status.retry_count).toBe(1); expect(s.queue.depth).toBe(0);
    if(status!==500) expect((s as any).nextAttempt-Date.now()).toBeGreaterThan(119000);
  }
  const timeout = new PressureSource(spec,c,async()=>{throw new DOMException('timeout','TimeoutError');});
  await timeout.pollOnce(); expect(timeout.status.last_error).toContain('timeout');
  const malformed = new PressureSource(spec,c,async()=>new Response('{bad'));
  await malformed.pollOnce(); expect(malformed.status.last_error).toBe('MALFORMED_OI_RESPONSE'); expect(malformed.queue.depth).toBe(1);
  const success = new PressureSource(spec,c,async()=>new Response(JSON.stringify(fixtures.binance_oi)));
  await success.pollOnce(); const row = success.queue.drain(1,1e7)[0]!;
  expect(BigInt(row.response_received_monotonic!)).toBeGreaterThanOrEqual(BigInt(row.request_start_monotonic!));
  expect(row.received_monotonic_ns).toBe(row.response_received_monotonic); expect(success.status.state).toBe('LIVE');
  for(let i=0;i<10;i++) timeout.fail('failed'); expect(timeout.status.state).toBe('TERMINAL');
  peer.capture(JSON.stringify(fixtures.bybit_liquidation),Date.now(),'3'); expect(peer.queue.depth).toBe(1); expect(peer.status.state).not.toBe('TERMINAL');
  success.stop(); await success.pollOnce(); expect(success.queue.depth).toBe(0);
});
it('stale sources and unconfirmed subscriptions fail independently; backpressure is explicit', async () => {
  const c = await setup(), spec = sourceSpecs(c).find(s=>s.channel==='forceOrder')!;
  const s = new PressureSource(spec,{...c,queue_rows:4});
  for(let i=0;i<3;i++) s.capture(JSON.stringify(fixtures.binance_liquidation),Date.now(),String(i));
  expect(s.queue.depth).toBe(3); expect(s.status.terminal_reason).toBe('LANDING_BACKPRESSURE_PAUSED_WITH_GAP');
  const stale = new PressureSource(spec,c); stale.socket = {close(){},readyState:0} as any; (stale as any).connectedAt = 1;
  stale.tick(Date.now()); expect(stale.status.last_error).toBe('SUBSCRIPTION_TIMEOUT');
  const heartbeat = new PressureSource(spec,c); heartbeat.socket={close(){},readyState:0} as any; heartbeat.status.subscription_confirmed=true;
  (heartbeat as any).lastTransport=1; heartbeat.tick(Date.now()); expect(heartbeat.status.last_error).toBe('TRANSPORT_STALE');
});
it('6000-message multi-venue cascade preserves FIFO, bounded queues, heartbeat, exact landing and restart', async () => {
  const c=await setup();
  const sources=['binance','okx','bybit'].map(venue=>new PressureSource(sourceSpecs(c).find(s=>s.venue===venue &&
    ['forceOrder','liquidation-orders','allLiquidation'].includes(s.channel))!,c));
  const owner=new ProcessOwner('pressure-burst'), bridge=new PythonBridge({paths:testConfig(c.root).paths},owner);
  let ticks=0,maxDelay=0,last=performance.now();
  const timer=setInterval(()=>{const now=performance.now();maxDelay=Math.max(maxDelay,now-last);last=now;ticks++;},5);
  try {
    for(const s of sources) {s.metadata=fixtures.okx_metadata;await s.recoverStats();}
    for(let i=0;i<6000;i++) {
      const s=sources[i%3]!, payload=structuredClone(fixtures[s.spec.venue+'_liquidation']);
      if(i%2===1 && s.spec.venue==='binance') payload.o.s='ETHUSDT';
      if(i%2===1 && s.spec.venue==='bybit') {payload.topic='allLiquidation.ETHUSDT';for(const p of payload.data)p.s='ETHUSDT';}
      s.capture(JSON.stringify(payload),1800000000200+i,process.hrtime.bigint().toString());
      if(i%256===255) await yieldTurn();
    }
    for(const s of sources) {
      expect(s.queue.depth).toBe(2000);
      const queued=s.queue.drain(2000,1e8);
      expect(queued.map(r=>Number(r.message_ordinal))).toEqual(Array.from({length:2000},(_,i)=>i+1));
      for(const row of queued)s.queue.enqueue(row);
      while(s.queue.depth) await s.spool(); await s.land(bridge);
      expect(s.status.spool_pending_rows).toBe(0); expect(s.status.normalization_rejections).toBe(0);
      expect(s.status.duplicates).toBe(0); expect(s.status.backpressure_rejections).toBe(0);
      expect(s.status.facts_normalized).toBe(s.spec.venue==='binance'?2000:6000);
      await s.recoverStats(); await s.land(bridge); expect(s.status.spool_pending_rows).toBe(0);
    }
    expect(ticks).toBeGreaterThan(10); expect(maxDelay).toBeLessThan(1000);
    const evidence={messages:6000,rows:14000,max_heartbeat_delay_ms:maxDelay,heartbeat_ticks:ticks,
      max_drain_turn_ms:Math.max(...sources.map(s=>s.queue.timing.max_drain_turn_ms)),drops:0,duplicates:0,
      high_water:sources.map(s=>s.queue.timing.high_water),pass:true};
    console.log('PRESSURE_BURST_EVIDENCE',JSON.stringify(evidence));
    if(process.env.PRESSURE_EVIDENCE_PATH) await writeFile(process.env.PRESSURE_EVIDENCE_PATH,JSON.stringify(evidence,null,2));
  } finally {clearInterval(timer);owner.stopAllOwned();}
},120000);

it('Bybit snapshot preceding ACK is retained without inventing subscription confirmation', async()=>{
  const c=await setup(), spec=sourceSpecs(c).find(s=>s.channel==='tickers')!, source=new PressureSource(spec,c);
  (source as any).pendingSubscriptions=new Set(['ack']);
  source.onMessage(JSON.stringify(fixtures.bybit_oi),1800000000200,'9');
  expect(source.queue.depth).toBe(1); expect(source.status.subscription_confirmed).toBe(false);
  expect(source.status.retry_count).toBe(0);
  source.onMessage(JSON.stringify({op:'subscribe',success:true,req_id:'pressure-v1'}),1800000000201,'10');
  expect(source.status.subscription_confirmed).toBe(true); expect(source.queue.depth).toBe(1);
});

it('rolling defers publication but capacity pressure and shutdown force finalization', async()=>{
  const c=await setup(), source=new PressureSource(sourceSpecs(c)[0]!,c);
  await source.recoverStats();
  source.capture(JSON.stringify(fixtures.binance_liquidation),Date.now(),'1');
  await source.spool();
  const runModule=vi.fn(async(_module: string, _args: string[])=>({rows_written:0,rejections:0,duplicates:0,factual_acked_rows:0,transport_inputs_disposed:0}));
  const bridge={runModule} as unknown as PythonBridge;
  await source.land(bridge,false);
  expect(runModule.mock.calls[0]![1]).toContain('--rolling');
  source.status.spool_pending_batches=c.spool_batches-64;
  await source.land(bridge,false);
  expect(runModule.mock.calls[1]![1]).not.toContain('--rolling');
  await source.land(bridge,true);
  expect(runModule.mock.calls[2]![1]).not.toContain('--rolling');
});

it('clean shutdown combines queued transport batches before final publication', async()=>{
  const c=await setup();
  c.enabled=true; c.venues={bybit:{liquidation:true,open_interest:false,derivative_state:false}};
  let injected=false;
  vi.spyOn(PressureSource.prototype,'tick').mockImplementation(function(this: PressureSource) {
    if(injected) return; injected=true;
    for(let i=0;i<512;i++) this.capture(JSON.stringify(fixtures.bybit_liquidation),Date.now(),String(i));
  });
  const result=await runPressure(c,150);
  const source=Object.values(result.sources)[0]!;
  expect(source.facts_normalized).toBe(1536); expect(source.spool_pending_rows).toBe(0);
  expect((await readdir(path.join(c.root,'bybit-allLiquidation','commits'))).filter(n=>n.endsWith('.json'))).toHaveLength(1);
},15000);
