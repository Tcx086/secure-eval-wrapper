import { EventEmitter } from 'node:events';
import { afterEach, expect, it, vi } from 'vitest';
import { runWsLiveSmoke } from './live-smoke-runner';
import { ConnectionEvidence } from './connection-evidence';

class Socket extends EventEmitter {
  ping() {}
  send() {}
  close(code = 1000, reason = 'local') { this.emit('close', code, reason); }
  terminate() { this.close(1006, 'fixture termination'); }
}
afterEach(() => { vi.clearAllTimers();vi.useRealTimers(); });

it.each(['missing-pong', 'frame-silence'] as const)('records %s watchdog evidence before local termination', async mode => {
  vi.useFakeTimers();vi.setSystemTime(100_000);
  const sockets: Socket[] = [], events: Record<string, unknown>[] = [], stop = new AbortController();
  const done = runWsLiveSmoke({ venues:['okx'],symbols:['BTC'],tradeOnly:true,operationalSession:true,
    sourceSilenceMs:{okx:mode==='missing-pong'?60_000:5_000}, maxRuntimeMs:120_000,closeGraceMs:0,
    signal:stop.signal,reconnectRandom:()=>0,diagnosticSink:e=>events.push(e),socketFactory:()=>{
      const socket=new Socket();sockets.push(socket);return socket;
    } });
  sockets[0]!.emit('open');
  await vi.advanceTimersByTimeAsync(mode==='missing-pong'?36_000:6_000);
  const stall=events.find(e=>e.event_type==='SOURCE_STALL');
  expect(stall).toMatchObject({phase:mode==='missing-pong'?'PONG_TIMEOUT':'FRAME_SILENCE',since_last_pong_ms:null});
  const related=events.filter(e=>e.connection_id===stall!.connection_id);
  const kinds=related.map(e=>e.event_type);
  expect(kinds.indexOf('SOURCE_STALL')).toBeLessThan(kinds.indexOf('WS_LOCAL_CLOSE_REQUEST'));
  expect(kinds.indexOf('WS_LOCAL_CLOSE_REQUEST')).toBeLessThan(kinds.indexOf('WS_CLOSE'));
  expect(related.find(e=>e.event_type==='WS_CLOSE')).toMatchObject({disconnect_origin:'LOCAL',local_close_reason:'reconnect',root_cause:'UNKNOWN'});
  expect(sockets.length).toBeGreaterThanOrEqual(2);
  stop.abort();await vi.advanceTimersByTimeAsync(1);await done;
  expect(vi.getTimerCount()).toBe(0);
});

it('keeps concurrent venue connections and rapid reconnect identities separate', async () => {
  vi.useFakeTimers();vi.setSystemTime(100_000);
  const sockets: Socket[] = [], events: Record<string, unknown>[] = [], stop = new AbortController();
  const done=runWsLiveSmoke({venues:['okx','deribit','binance'],symbols:['BTC'],tradeOnly:true,operationalSession:true,
    maxRuntimeMs:120_000,closeGraceMs:0,signal:stop.signal,reconnectRandom:()=>0,
    diagnosticSink:e=>events.push(e),socketFactory:()=>{const s=new Socket();sockets.push(s);return s;} });
  for(const s of sockets) s.emit('open');
  for(let i=0;i<4;i++) { sockets.at(-1)!.close(1006);await vi.advanceTimersByTimeAsync(16_000);sockets.at(-1)!.emit('open'); }
  const attempts=events.filter(e=>e.event_type==='WS_CONNECT_ATTEMPT');
  expect(new Set(attempts.map(e=>e.connection_id)).size).toBe(attempts.length);
  const identities=new Map(attempts.map(e=>[e.connection_id,e.venue]));
  for(const event of events) expect(event.venue).toBe(identities.get(event.connection_id));
  stop.abort();await vi.advanceTimersByTimeAsync(1);await done;
  expect(vi.getTimerCount()).toBe(0);
});

it('retains UNKNOWN and null ages when close evidence is missing', () => {
  for(const detail of [{},{close_code:1006}]) {
    const event=new ConnectionEvidence('incomplete',()=>123).event('WS_CLOSE',detail);
    expect(event).toMatchObject({disconnect_origin:'UNKNOWN',root_cause:'UNKNOWN',connection_lifetime_ms:null,since_last_valid_data_ms:null,since_last_pong_ms:null});
  }
});
