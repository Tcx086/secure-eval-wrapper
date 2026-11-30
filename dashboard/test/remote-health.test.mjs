import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, rmSync } from 'node:fs';
import { join } from 'node:path';
import { tmpdir } from 'node:os';
import { createRemoteHealthReader } from '../lib/remote-health.mjs';
import { createCollectorServer } from '../collector-server.mjs';
import { createResearchServer } from '../research-server.mjs';
import { renderDiagnostics as renderCollector } from '../public/collector-app.js';
import { collectorFixture, NOW } from './split-fixtures.mjs';
import { HeartbeatStore } from '../../monitoring/store.mjs';
import { RemoteHealthEvaluator } from '../../monitoring/evaluator.mjs';
import { createReceiver } from '../../monitoring/receiver.mjs';
import { sample, TOKEN, listen } from '../../monitoring/test/fixtures.mjs';

test('remote reader disabled/unreachable/invalid never claims local offline', async () => {
  assert.equal((await createRemoteHealthReader().read()).configured, 'NO');
  for (const request of [async () => { throw Error('token secret'); }, async () => ({ state: 'HOST_OR_NETWORK_OFFLINE' })]) {
    const value = await createRemoteHealthReader({ url: 'https://example.invalid/status', request }).read();
    assert.equal(value.state, 'UNKNOWN'); assert.equal(value.availability, 'UNAVAILABLE');
    assert.doesNotMatch(JSON.stringify(value), /secret|OFFLINE/);
  }
});
test('remote reader caches/coalesces observer result and rejects expired or mismatched snapshots', async () => {
  const evaluator = new RemoteHealthEvaluator({ store: new HeartbeatStore({ collectorIds: ['laptop-1'] }), now: () => NOW });
  evaluator.receive(sample(NOW)); const status = evaluator.evaluate('laptop-1');
  let requests = 0, clock = NOW;
  const reader = createRemoteHealthReader({ url: 'https://example.invalid', collectorId: 'laptop-1', now: () => clock,
    request: async () => { requests++; return status; } });
  const [a, b] = await Promise.all([reader.read(), reader.read()]); assert.deepEqual(a, b);
  await reader.read(); assert.equal(requests, 1);
  clock += 180000; assert.equal((await reader.read()).availability, 'UNAVAILABLE');
  assert.equal((await createRemoteHealthReader({ url: 'https://example.invalid', collectorId: 'other', now: () => NOW,
    request: async () => status }).read()).state, 'UNKNOWN');
});
test('Collector API renders local HEALTHY alongside external OFFLINE with separate clocks; Research stays separate', async t => {
  const root = mkdtempSync(join(tmpdir(), 'remote-dashboard-')); t.after(() => rmSync(root, { recursive: true, force: true }));
  collectorFixture(root);
  const evaluator = new RemoteHealthEvaluator({ store: new HeartbeatStore({ collectorIds: ['laptop-1'] }), now: () => NOW });
  evaluator.receive(sample(NOW - 1000000), NOW - 1000000);
  const receiver = await listen(createReceiver({ evaluator, token: TOKEN }), t);
  const collector = await listen(createCollectorServer({ runRoot: root, now: () => NOW, collectorId: 'laptop-1',
    remoteStatusUrl: `${receiver}/collectors/laptop-1/status`, remoteReadToken: TOKEN }), t);
  const result = await (await fetch(`${collector}/api/collector`)).json();
  assert.equal(result.service_state, 'ONLINE'); assert.equal(result.overall_state, 'HEALTHY');
  assert.equal(result.remote_health.state, 'HOST_OR_NETWORK_OFFLINE'); assert.equal(result.remote_health.heartbeat_age_ms, 1000000);
  assert.ok(result.remote_health.offline_since); assert.equal(result.remote_health.last_recovery, null);
  assert.equal(result.health.schema_version, 'collector-health-v1'); assert.doesNotMatch(JSON.stringify(result.health), /OFFLINE/);
  assert.doesNotMatch(JSON.stringify(result), new RegExp(TOKEN));
  const html = renderCollector(result); assert.match(html, /LOCAL OBSERVATION/); assert.match(html, /REMOTE HEALTH · EXTERNAL OBSERVATION/);
  assert.match(html, /last seen|heartbeat age ms|offline since|last recovery|last reminder/);
  assert.equal((await fetch(`${collector}/api/collector/remote-health`, { method: 'POST' })).status, 405);
  const research = await listen(createResearchServer(), t);
  assert.equal((await fetch(`${research}/api/collector/remote-health`)).status, 404);
  assert.doesNotMatch(await (await fetch(`${research}/app.js`)).text(), /remote_health|HOST_OR_NETWORK_OFFLINE/);
});
test('local health endpoint never waits for the remote status reader', async t => {
  const server = await listen(createCollectorServer({ remoteStatusUrl: 'https://not-used.invalid' }), t);
  const result = await (await fetch(`${server}/api/collector/health`)).json();
  assert.equal(result.schema_version, 'collector-health-v1'); assert.equal(result.service_state, 'UNKNOWN');
});
