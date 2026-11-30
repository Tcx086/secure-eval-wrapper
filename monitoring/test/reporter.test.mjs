import test from 'node:test';
import assert from 'node:assert/strict';
import { createServer } from 'node:http';
import { readFileSync } from 'node:fs';
import { HeartbeatReporter, reporterFromEnvironment, observeService } from '../reporter.mjs';
import { requestJson } from '../http.mjs';
import { sample, TOKEN, listen } from './fixtures.mjs';

test('reporter is disabled by default, including environment entrypoint', async () => {
  let called = false;
  const reporter = new HeartbeatReporter({ snapshot() { called = true; } });
  reporter.start(); await reporter.tick(); assert.equal(called, false);
  assert.equal(reporterFromEnvironment({}).telemetry.state, 'NOT_CONFIGURED');
});
test('reporter projects health metadata, permits one request, records failure without queue', async () => {
  let finish, calls = 0; const snapshot = sample().health, before = structuredClone(snapshot), logs = [];
  const reporter = new HeartbeatReporter({ enabled: true, url: 'https://example.invalid/heartbeat', token: TOKEN, collectorId: 'laptop-1',
    snapshot: () => ({ ...snapshot, environment: 'secret', market_rows: ['secret'] }), log: value => logs.push(value),
    transport: async (_url, options) => { calls++; assert.doesNotMatch(JSON.stringify(options.body), /secret|environment|market_rows/);
      await new Promise((_resolve, reject) => { finish = reject; }); } });
  const tick = reporter.tick(); await new Promise(resolve => setImmediate(resolve));
  await reporter.tick(); assert.equal(calls, 1);
  finish(new Error('failure including a secret')); await tick;
  assert.equal(reporter.telemetry.failures, 1); assert.equal(reporter.telemetry.state, 'DEGRADED');
  assert.doesNotMatch(JSON.stringify(logs), /secret/); assert.deepEqual(snapshot, before);
});
test('L: endpoint refusal, DNS failure and invalid auth are isolated', async t => {
  const refused = createServer(); const refusedUrl = await listen(refused); await new Promise(resolve => refused.close(resolve));
  const auth = createServer((_req, res) => { res.writeHead(401); res.end('{}'); }); const authUrl = await listen(auth, t);
  const lookup = (_host, _options, callback) => callback(Object.assign(new Error('DNS broken'), { code: 'ENOTFOUND' }));
  for (const [url, transport] of [[refusedUrl, requestJson], [authUrl, requestJson],
    ['https://collector.invalid', (url, options) => requestJson(url, { ...options, lookup })]]) {
    const reporter = new HeartbeatReporter({ enabled: true, url, token: TOKEN, snapshot: () => sample().health, transport, log() {} });
    await reporter.tick(); assert.equal(reporter.telemetry.failures, 1); assert.equal(reporter.busy, false);
  }
});
test('total timeout and connect timeout bound slow HTTP, TLS and DNS', async t => {
  const slow = createServer((_req, _res) => {}), url = await listen(slow, t);
  const before = Date.now();
  await assert.rejects(requestJson(url, { timeoutMs: 50, connectMs: 25 }), /REQUEST_TIMEOUT/);
  assert.ok(Date.now() - before < 1500);
  // Speaking TLS to a plain HTTP endpoint fails independently of certificate setup.
  await assert.rejects(requestJson(url.replace('http:', 'https:'), { timeoutMs: 100, connectMs: 50 }));
  await assert.rejects(requestJson('https://dns.invalid', { lookup() {}, connectMs: 25, timeoutMs: 50 }), /CONNECT_TIMEOUT/);
});
test('reporter resumes next interval after failure; logger failure is isolated', async () => {
  let count = 0;
  const reporter = new HeartbeatReporter({ enabled: true, url: 'https://example.invalid', token: TOKEN,
    snapshot: () => sample().health, transport: async () => { if (++count === 1) throw Error('down'); }, log() { throw Error('log failed'); } });
  await reporter.tick(); await reporter.tick();
  assert.equal(reporter.telemetry.failures, 1); assert.equal(reporter.telemetry.successes, 1); assert.equal(reporter.telemetry.state, 'HEALTHY');
});
test('service observation is read only, bounded, and does not manufacture clock/certification facts', async () => {
  const health = sample().health;
  const next = await observeService(health, 'microstructure-collector.service', async (command, args, limits) => {
    assert.equal(command, 'systemctl'); assert.equal(args[0], 'show'); assert.equal(limits.timeout, 1000);
    return { stdout: 'LoadState=loaded\nActiveState=failed\nNRestarts=2\n' };
  });
  assert.equal(next.service_state, 'FAILED'); assert.equal(next.restart_count, 2);
  assert.equal(health.service_state, 'ONLINE'); assert.equal(next.clock_state, 'UNKNOWN');
  assert.equal(next.last_certified_time, health.last_certified_time);
  assert.equal((await observeService(health, 'missing.service', async () => { throw Error(); })).service_state, 'UNKNOWN');
});
test('redirects, oversized responses and insecure off-host endpoints are rejected', async t => {
  assert.throws(() => new HeartbeatReporter({ enabled: true, url: 'http://remote.invalid', token: TOKEN, snapshot() {} }));
  const server = createServer((req, res) => {
    if (req.url === '/redirect') { res.writeHead(302, { Location: 'https://example.invalid' }); res.end(); }
    else res.end('x'.repeat(17000));
  }); const url = await listen(server, t);
  await assert.rejects(requestJson(`${url}/redirect`), /HTTP_302/);
  await assert.rejects(requestJson(url), /RESPONSE_LIMIT/);
});
test('systemd keeps reporter in its own read-only resource-limited service without capture dependency', () => {
  const unit = readFileSync(new URL('../../deploy/linux/systemd/microstructure-heartbeat.service', import.meta.url), 'utf8');
  const capture = readFileSync(new URL('../../deploy/linux/systemd/microstructure-collector.service', import.meta.url), 'utf8');
  assert.doesNotMatch(unit, /^(Requires|BindsTo|PartOf|ReadWritePaths)=/m);
  assert.match(unit, /^ProtectSystem=strict$/m); assert.match(unit, /^CPUQuota=10%$/m); assert.match(unit, /^MemoryMax=192M$/m);
  assert.doesNotMatch(capture, /heartbeat|monitoring/);
});

test('optional lane details do not break the original strict V1 receiver by default', async () => {
  const baselineFields = new Set(['schema_version', 'collector_id', 'generated_at', 'service_state', 'run_id',
    'last_market_available_time', 'last_persisted_time', 'last_certified_time', 'last_published_time',
    'spool_depth', 'certification_debt', 'disk_free_bytes', 'clock_state', 'restart_count', 'overall_state',
    'last_market_observation_time', 'process_observed_at', 'snapshot_authority', 'heartbeat_reporting']);
  const health = { ...sample().health, required_lanes: [{ lane: 'binance:BTCUSDT:MBP_L2', health: 'LIVE',
    recovery_duration_ms: 0, down_duration_ms: 0, last_fact_age_ms: 1 }] };
  const original = structuredClone(health);
  let calls = 0;
  const reporter = new HeartbeatReporter({ enabled: true, url: 'https://example.invalid/heartbeat', token: TOKEN,
    snapshot: () => health, transport: async (_url, { body }) => {
      calls++; assert.ok(Object.keys(body.health).every(k => baselineFields.has(k)));
      assert.deepEqual(new Set(Object.keys(body.health)), baselineFields);
    } });
  await reporter.tick(); assert.equal(calls, 1); assert.equal(reporter.telemetry.successes, 1);
  assert.deepEqual(health, original);
});
test('lane details require an explicit receiver capability opt-in', async () => {
  const lanes = [{ lane: 'binance:BTCUSDT:MBP_L2', health: 'LIVE', recovery_duration_ms: 0, down_duration_ms: 0, last_fact_age_ms: 1 }];
  const reporter = new HeartbeatReporter({ enabled: true, url: 'https://example.invalid/heartbeat', token: TOKEN,
    includeLaneDetails: true, snapshot: () => ({ ...sample().health, required_lanes: lanes }),
    transport: async (_url, { body }) => assert.deepEqual(body.health.required_lanes, lanes) });
  await reporter.tick(); assert.equal(reporter.telemetry.successes, 1);
});
