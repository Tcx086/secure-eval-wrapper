// Synthetic host-observer wiring, stale/disconnected values, and responsive views.
import assert from 'node:assert/strict';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { pathToFileURL } from 'node:url';
import { createCollectorServer } from '../collector-server.mjs';
import { hourlyFixture, START, HOUR } from './hourly-fixtures.mjs';
import { collectorFixture, writer } from './split-fixtures.mjs';
const { chromium } = await import(process.env.DASHBOARD_PLAYWRIGHT_PATH ? pathToFileURL(process.env.DASHBOARD_PLAYWRIGHT_PATH).href : 'playwright');
const root = mkdtempSync(join(tmpdir(), 'host-browser-'));
hourlyFixture(root, 24);
const write = writer(root);
let clock = START + 12 * HOUR;
write('storage.json', { hot_root: '/hot', hot_uuid: 'fixture-uuid', hot_fstype: 'ext4' });
const older = join(root, 'history', 'older'), old = collectorFixture(older);
writer(older)('run-contract.json', { ...old.contract, run_id: 'retained-old-failure' });
writer(older)('combined-report.json', { run_id: 'retained-old-failure', end: new Date(clock - HOUR).toISOString(), result: 'FAIL', readiness_result: 'FAIL' });
write('history.json', { roots: [join(root, 'history')] });
const update = temperature => {
  const at = new Date(clock).toISOString();
  write('observer/host.json', { schema_version: 'dashboard-host-observation-v1', authority: 'READ_ONLY_HOST_OBSERVATION', at,
    cpu: { at, usage_percent: 18.5, package_c: temperature, package_power_w: 12.5, thermal_active: false },
    memory: { total_bytes: 32 * 1024 ** 3, available_bytes: 28 * 1024 ** 3 }, ac_online: true,
    network: [{ name: 'eth0', kind: 'Ethernet', state: 'up' }], clock: { state: 'SYNCED', offset_seconds: 0.0002 },
    heartbeat_reporter: { state: 'ACTIVE', restarts: 0 },
    storage: { state: 'AVAILABLE', mount: '/hot', uuid: 'fixture-uuid', fstype: 'ext4', observed_at: at,
      total_bytes: 1000, used_bytes: 200, available_bytes: 700, reserved_bytes: 100 },
    footprints: { factual: { state: 'AVAILABLE', allocated_bytes: 123, at } } });
};
update(64);
const server = createCollectorServer({ runRoot: root, now: () => clock, hostObservationRoot: join(root, 'observer'),
  storageConfig: join(root, 'storage.json'), historyConfig: join(root, 'history.json') });
await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
const browser = await chromium.launch({ headless: true });
try {
  const page = await browser.newPage({ viewport: { width: 1440, height: 1000 } }), errors = [];
  page.on('pageerror', e => errors.push(e.message));
  await page.goto(`http://127.0.0.1:${server.address().port}`, { waitUntil: 'networkidle' });
  assert.ok((await page.locator('.historical-findings').innerText()).includes('retained-old-failure'));
  await page.getByRole('button', { name: 'Host Health', exact: true }).click();
  const telemetry = page.locator('.host-grid section').filter({ has: page.getByRole('heading', { name: 'Host telemetry', exact: true }) });
  const next = async () => {
    const previous = await page.locator('.refresh-status').textContent();
    await page.waitForFunction(value => document.querySelector('.refresh-status').textContent !== value, previous);
  };
  assert.match(await telemetry.innerText(), /64\.0 °C/);
  assert.match(await telemetry.innerText(), /18\.5%/);
  assert.match(await telemetry.innerText(), /4\.00 \/ 32\.00 GiB/);
  assert.match(await telemetry.innerText(), /Remote status reader not connected/);
  assert.match(await page.locator('.host-grid').innerText(), /Collecting 24-hour baseline/);
  for (const width of [1440, 390]) {
    await page.setViewportSize({ width, height: 1000 });
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
  }
  clock += 91000; await next();
  assert.doesNotMatch(await telemetry.innerText(), /64\.0 °C|18\.5%|12\.5 W/);
  update(62); await next(); assert.match(await telemetry.innerText(), /62\.0 °C/);
  await page.route('**/api/collector', route => route.abort()); await next();
  assert.doesNotMatch(await telemetry.innerText(), /62\.0 °C|18\.5%|12\.5 W/);
  await page.unroute('**/api/collector'); await next(); assert.match(await telemetry.innerText(), /62\.0 °C/);
  assert.deepEqual(errors, []);
  console.log('HOST_BROWSER=PASS live fields, retained history, desktop/mobile, stale observer, disconnect/recovery');
} finally {
  await browser.close(); await new Promise(resolve => server.close(resolve)); rmSync(root, { recursive: true, force: true });
}
