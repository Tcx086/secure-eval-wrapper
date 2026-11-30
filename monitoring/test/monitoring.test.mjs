import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, readFileSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { HeartbeatStore } from '../store.mjs';
import { RemoteHealthEvaluator } from '../evaluator.mjs';
import { RecordingAlertSink } from '../alerts.mjs';
import { timestamp, validateHeartbeat, heartbeat } from '../contract.mjs';
import { createReceiver, receiverFromEnvironment } from '../receiver.mjs';
import { requestJson } from '../http.mjs';
import { NOW, sample, TOKEN, listen } from './fixtures.mjs';

function setup(policy = {}, options = {}) {
  let clock = NOW;
  const store = new HeartbeatStore({ collectorIds: ['laptop-1', 'laptop-2'], ...options }), sink = new RecordingAlertSink();
  const evaluator = new RemoteHealthEvaluator({ store, sink, now: () => clock, policy });
  return { store, sink, evaluator, time: value => { clock = value; }, status: () => evaluator.evaluate('laptop-1') };
}
const settle = () => new Promise(resolve => setImmediate(resolve));
test('required lane down for over five minutes alerts while healthy peers still advance', async () => {
  const f = setup();
  const lane = { lane: 'binance:BTCUSDT:TRADE', health: 'DOWN', last_fact_age_ms: 360000, recovery_duration_ms: 360000, down_duration_ms: 300000 };
  f.evaluator.receive(sample(NOW, { required_lanes: [lane] }));
  assert.equal(f.status().state, 'HEALTHY');
  f.time(NOW + 1);
  f.evaluator.receive(sample(NOW + 1, { required_lanes: [{ ...lane, down_duration_ms: 300001 }] }));
  assert.equal(f.status().state, 'DEGRADED');
  assert.ok(f.status().reasons.includes('REQUIRED_LANE_DOWN'));
  await settle();
  assert.equal(f.sink.events.length, 1);
  f.time(NOW + 2);
  f.evaluator.receive(sample(NOW + 2, { required_lanes: [{ ...lane, health: 'LIVE', recovery_duration_ms: 0, down_duration_ms: 0, last_fact_age_ms: 0 }] }));
  assert.ok(!f.status().reasons.includes('REQUIRED_LANE_DOWN'));
  assert.throws(() => sample(NOW, { required_lanes: [{ ...lane, down_duration_ms: -1 }] }), /INVALID_LANE_DURATION/);
});
test('A: healthy sequence, UNKNOWN before first receipt and collector separation', async () => {
  const f = setup(); assert.equal(f.status().state, 'UNKNOWN');
  for (let i = 0; i < 5; i++) {
    f.time(NOW + i * 300000); f.evaluator.receive(sample(NOW + i * 300000));
    assert.equal(f.status().state, 'HEALTHY');
  }
  await settle(); assert.equal(f.sink.events.length, 0);
  assert.equal(f.evaluator.evaluate('laptop-2').state, 'UNKNOWN');
});
test('B/C/D/E: warning, offline, hourly reminders, single recovery and dedup', async () => {
  const f = setup(); f.evaluator.receive(sample());
  f.time(NOW + 600000); assert.equal(f.status().state, 'STALE'); await settle();
  f.status(); f.status(); assert.equal(f.sink.events.filter(e => e.event === 'STALE').length, 1);
  f.time(NOW + 900000); assert.equal(f.status().state, 'HOST_OR_NETWORK_OFFLINE'); await settle();
  const offline = f.status().offline_since; f.status();
  assert.equal(f.sink.events.filter(e => e.event === 'OFFLINE').length, 1);
  f.time(NOW + 4500000); f.status(); await settle(); f.status();
  assert.equal(f.sink.events.filter(e => e.event === 'REMINDER').length, 1);
  f.time(NOW + 8100000); f.status(); await settle();
  assert.equal(f.sink.events.filter(e => e.event === 'REMINDER').length, 2);
  const returning = sample(NOW + 8100001); f.time(NOW + 8100001); f.evaluator.receive(returning); await settle();
  assert.equal(f.status().state, 'RECOVERED'); assert.equal(f.status().offline_since, null);
  assert.equal(f.sink.events.filter(e => e.event === 'RECOVERED').length, 1);
  f.evaluator.receive(returning); f.status(); await settle();
  assert.equal(f.sink.events.filter(e => e.event === 'RECOVERED').length, 1);
  assert.equal(offline, new Date(NOW + 900000).toISOString());
  f.time(NOW + 8200000); f.evaluator.receive(sample(NOW + 8200000)); assert.equal(f.status().state, 'HEALTHY');
});
test('F: visible stopped/failed service is COLLECTOR_DOWN; restart alone is informational', async () => {
  const f = setup(); f.evaluator.receive(sample(NOW, { service_state: 'FAILED' })); await settle();
  assert.equal(f.status().state, 'COLLECTOR_DOWN'); assert.equal(f.sink.events[0].event, 'COLLECTOR_DOWN');
  f.time(NOW + 1); f.evaluator.receive(sample(NOW + 1, { restart_count: 1, run_id: 'next-run' })); await settle();
  assert.equal(f.status().state, 'RECOVERED');
  f.time(NOW + 2); f.evaluator.receive(sample(NOW + 2, { restart_count: 2, run_id: 'another-run' }));
  assert.equal(f.status().state, 'HEALTHY');
  assert.equal(f.store.get('laptop-1').events.filter(e => e.event === 'COLLECTOR_RESTARTED').length, 2);
});
test('G: continuing heartbeats with frozen market time degrade, never host offline', () => {
  const f = setup();
  for (let i = 0; i < 5; i++) {
    f.time(NOW + i * 300000); f.evaluator.receive(sample(NOW + i * 300000, { last_market_available_time: new Date(NOW).toISOString() }));
  }
  assert.equal(f.status().state, 'DEGRADED'); assert.ok(f.status().reasons.includes('DATA_STALE'));
  assert.equal(f.status().market_age_ms, 1200000);
});
test('H: debt, certification age, disk threshold and unsynced clock are operational degradation', () => {
  for (const [changes, reason] of [[{ certification_debt: 3 }, 'CERTIFICATION_STALE'],
    [{ last_certified_time: new Date(NOW - 3600000).toISOString() }, 'CERTIFICATION_STALE'],
    [{ disk_free_bytes: 50 }, 'DISK_LOW'], [{ clock_state: 'UNSYNCED' }, 'CLOCK_UNSYNCED']]) {
    const f = setup({ diskWarningBytes: 100 }); f.evaluator.receive(sample(NOW, changes));
    assert.equal(f.status().state, 'DEGRADED'); assert.ok(f.status().reasons.includes(reason));
  }
  const f = setup(); f.evaluator.receive(sample()); assert.equal(f.status().state, 'HEALTHY');
});
test('I/J: duplicate, older and equal timestamp cannot refresh arrival time or recovery', () => {
  const f = setup(); const body = sample(); f.evaluator.receive(body);
  const initial = f.store.get('laptop-1'); f.time(NOW + 1000);
  assert.equal(f.evaluator.receive(body).reason, 'DUPLICATE');
  assert.equal(f.evaluator.receive(sample(NOW - 1)).reason, 'OLDER_OR_EQUAL');
  assert.equal(f.evaluator.receive(sample(NOW, {}, 'other-id')).reason, 'OLDER_OR_EQUAL');
  assert.deepEqual(f.store.get('laptop-1'), initial);
});
test('arrival time, malformed dates, bounded skew, strict metadata allowlist', () => {
  const f = setup(); f.evaluator.receive(sample(NOW + 120000));
  assert.equal(f.status().last_seen, new Date(NOW).toISOString());
  assert.throws(() => validateHeartbeat(sample(NOW + 120001), NOW));
  assert.throws(() => validateHeartbeat(sample(NOW - 600001), NOW));
  for (const value of ['2026-02-30T12:00:00Z', '2026-10-07T12:00:00', 'nope', '2026-13-01T00:00:00Z']) assert.throws(() => timestamp(value));
  assert.equal(timestamp('2026-10-07T08:00:00-04:00'), NOW);
  const body = sample(); body.health.api_key = 'forbidden'; assert.throws(() => validateHeartbeat(body, NOW));
  const projected = heartbeat({ ...sample().health, market_rows: ['private'], api_key: 'private' });
  assert.doesNotMatch(JSON.stringify(projected), /private|api_key|market_rows/);
});
test('retention and JSON reload preserve outage/dedup and latest state', () => {
  const root = mkdtempSync(join(tmpdir(), 'monitor-store-'));
  try {
    const file = join(root, 'state.json'), f = setup({}, { file, eventLimit: 8 });
    for (let i = 0; i < 150; i++) { f.time(NOW + i); f.evaluator.receive(sample(NOW + i)); }
    assert.equal(f.store.get('laptop-1').events.length, 8); assert.equal(f.store.get('laptop-1').heartbeat_ids.length, 128);
    f.time(NOW + 1000000); f.status();
    const loaded = setup({}, { file, eventLimit: 8 }); loaded.time(NOW + 1000000);
    assert.equal(loaded.status().state, 'HOST_OR_NETWORK_OFFLINE');
    assert.equal(loaded.sink.events.length, 0); assert.ok(readFileSync(file).length < 30000);
  } finally { rmSync(root, { recursive: true, force: true }); }
});
test('missed evaluation loops still detect recovery and failing sink never prevents state writes', async () => {
  const f = setup(); f.evaluator.sink = { send() { throw new Error('unavailable'); } };
  f.evaluator.receive(sample()); f.time(NOW + 1000000); f.evaluator.receive(sample(NOW + 1000000));
  await settle(); assert.equal(f.status().state, 'RECOVERED'); assert.equal(f.evaluator.alertFailures, 1);
  assert.equal(f.store.get('laptop-1').events.filter(e => e.event === 'RECOVERED').length, 1);
});
test('store write failure cannot acknowledge a heartbeat or send its alert', () => {
  const f = setup(); f.store.put = () => { throw new Error('disk failure'); };
  assert.throws(() => f.evaluator.receive(sample(NOW, { service_state: 'DOWN' })));
  assert.equal(f.store.get('laptop-1').last_seen, null); assert.equal(f.sink.events.length, 0);
});
test('K: receiver rejects invalid auth, protects reads, exposes only bounded operational events', async t => {
  const f = setup(), server = createReceiver({ evaluator: f.evaluator, token: TOKEN });
  const url = await listen(server, t);
  await assert.rejects(requestJson(`${url}/heartbeat`, { method: 'POST', token: 'incorrect', body: sample() }), /HTTP_401/);
  assert.equal(f.status().state, 'UNKNOWN');
  await assert.rejects(requestJson(`${url}/collectors/laptop-1/status`), /HTTP_401/);
  assert.equal((await requestJson(`${url}/heartbeat`, { method: 'POST', token: TOKEN, body: sample() })).accepted, true);
  assert.equal((await requestJson(`${url}/collectors/laptop-1/status`, { token: TOKEN })).state, 'HEALTHY');
  assert.equal((await requestJson(`${url}/events`, { token: TOKEN })).events[0].event, 'AUTH_REJECTED');
  assert.equal((await requestJson(`${url}/collectors/laptop-1/events`, { token: TOKEN })).events[0].event, 'HEARTBEAT_RECEIVED');
  assert.equal((await requestJson(`${url}/health`)).state, 'HEALTHY');
  const invalid = sample(); invalid.health.environment = {};
  await assert.rejects(requestJson(`${url}/heartbeat`, { method: 'POST', token: TOKEN, body: invalid }), /HTTP_400/);
});
test('periodic external evaluation runs without a status reader', async t => {
  const f = setup(); f.evaluator.receive(sample());
  const server = createReceiver({ evaluator: f.evaluator, token: TOKEN, evaluationMs: 10 }); await listen(server, t);
  f.time(NOW + 900000);
  await new Promise(resolve => setTimeout(resolve, 35));
  assert.equal(f.store.get('laptop-1').state, 'HOST_OR_NETWORK_OFFLINE');
  assert.equal(f.sink.events.filter(e => e.event === 'OFFLINE').length, 1);
});
test('invalid configuration fails closed and unknown collectors cannot grow storage', () => {
  assert.throws(() => setup({ offlineMs: 1 }));
  assert.throws(() => new HeartbeatStore({ collectorIds: ['a', 'a'] }));
  const f = setup(), body = sample(); body.health.collector_id = 'intruder';
  assert.throws(() => f.evaluator.receive(body), /UNKNOWN_COLLECTOR/);
  assert.deepEqual(f.store.ids(), ['laptop-1', 'laptop-2']);
});
test('empty read-token config falls back to protected reads; separate read token cannot write', async t => {
  const root = mkdtempSync(join(tmpdir(), 'monitor-auth-')); t.after(() => rmSync(root, { recursive: true, force: true }));
  const server = receiverFromEnvironment({ MONITOR_STORE_FILE: join(root, 'state.json'), MONITOR_TOKEN: TOKEN, MONITOR_READ_TOKEN: '' });
  const url = await listen(server, t);
  await assert.rejects(requestJson(`${url}/collectors/local-collector/status`), /HTTP_401/);
  assert.equal((await requestJson(`${url}/collectors/local-collector/status`, { token: TOKEN })).state, 'UNKNOWN');
  assert.equal(new HeartbeatStore({ file: join(root, 'state.json') }).securityEvents[0].event, 'AUTH_REJECTED');
  const f = setup(), readToken = 'separate-synthetic-read-only-token';
  const separate = await listen(createReceiver({ evaluator: f.evaluator, token: TOKEN, readToken }), t);
  await assert.rejects(requestJson(`${separate}/heartbeat`, { method: 'POST', token: readToken, body: sample() }), /HTTP_401/);
  assert.equal((await requestJson(`${separate}/collectors/laptop-1/status`, { token: readToken })).state, 'UNKNOWN');
});
