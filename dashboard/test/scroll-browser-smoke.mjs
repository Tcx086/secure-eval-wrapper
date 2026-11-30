// Actual-browser regression for independent scroll areas across live refreshes.
import assert from 'node:assert/strict';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { pathToFileURL } from 'node:url';
import { createCollectorServer } from '../collector-server.mjs';
import { hourlyFixture, START, HOUR } from './hourly-fixtures.mjs';
const { chromium } = await import(process.env.DASHBOARD_PLAYWRIGHT_PATH ? pathToFileURL(process.env.DASHBOARD_PLAYWRIGHT_PATH).href : 'playwright');
const root = mkdtempSync(join(tmpdir(), 'scroll-browser-')), fixture = hourlyFixture(root, 24);
let clock = START + 12 * HOUR;
const server = createCollectorServer({ runRoot: root, now: () => clock });
await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
const browser = await chromium.launch({ headless: true, ignoreDefaultArgs: ['--hide-scrollbars'] });
try {
  const page = await browser.newPage({ viewport: { width: 900, height: 900 } }), errors = [];
  page.on('pageerror', error => errors.push(error.message));
  await page.goto(`http://127.0.0.1:${server.address().port}`, { waitUntil: 'networkidle' });
  await page.getByRole('heading', { name: 'Hourly certification', exact: true }).waitFor();
  await page.locator('[data-key="hourly/future"] > summary').click();
  const positions = () => page.evaluate(() => {
    const boxes = [...document.querySelectorAll('.hourly-certification .table-wrap')];
    const detail = document.querySelector('[data-key="hour/1792090800000"]');
    return [...boxes, detail].map(el => ({ top: el.scrollTop, left: el.scrollLeft, max: el.scrollHeight - el.clientHeight }));
  });
  const nextRefresh = async () => {
    const before = await page.locator('.refresh-status').textContent();
    await page.waitForFunction(previous => document.querySelector('.refresh-status').textContent !== previous, before);
  };
  // Keep the mouse held across a refresh; setting scrollTop alone cannot detect
  // a detached native scrollbar whose drag has been cancelled by a redraw.
  const observedTable = page.locator('[data-scroll-key="hourly/observed"]');
  await observedTable.scrollIntoViewIfNeeded();
  await observedTable.evaluate(el => {
    el.scrollTop = 0;
    window.retainedScrollArea = el;
    window.retainedSummary = el.querySelector('summary');
  });
  const track = await observedTable.evaluate(el => {
    const box = el.getBoundingClientRect();
    const gutter = el.offsetWidth - el.clientWidth;
    return { x: box.right - gutter / 2, y: box.top + 30, gutter };
  });
  assert.ok(track.gutter > 0, 'test must drag a visible native scrollbar');
  await page.mouse.move(track.x, track.y); await page.mouse.down();
  await page.mouse.move(track.x, track.y + 60, { steps: 6 });
  const held = await observedTable.evaluate(el => el.scrollTop);
  assert.ok(held > 0, 'native scrollbar drag must start');
  await nextRefresh();
  await page.mouse.move(track.x, track.y + 120, { steps: 6 });
  const continued = await observedTable.evaluate(el => el.scrollTop);
  assert.ok(continued > held + 20, 'held scrollbar must continue dragging after refresh');
  assert.equal(await observedTable.evaluate(el => el === window.retainedScrollArea && el.querySelector('summary') === window.retainedSummary), true, 'refresh must retain the live scrollbar and evidence summary nodes');
  await nextRefresh();
  await page.mouse.move(track.x, track.y + 160, { steps: 6 });
  assert.ok(await observedTable.evaluate(el => el.scrollTop) > continued, 'drag must survive a second refresh');
  await page.mouse.up();
  console.log('SCROLLBAR_HELD_ACROSS_REFRESH=PASS native mouse drag survives two refreshes');
  const setPositions = async (bottom = true) => page.evaluate(bottom => {
    const [observed, future] = document.querySelectorAll('.hourly-certification .table-wrap');
    const detail = document.querySelector('[data-key="hour/1792090800000"]'); detail.open = true;
    observed.scrollTop = bottom ? observed.scrollHeight : 110; observed.scrollLeft = 120;
    future.scrollTop = 150; future.scrollLeft = 40; detail.scrollTop = 70;
  }, bottom);
  await setPositions();
  let before = await positions(); assert.ok(before[0].max > 0 && before[1].max > 0); assert.ok(before[2].top > 0);
  for (let i = 0; i < 3; i++) {
    await nextRefresh(); const after = await positions();
    console.log(JSON.stringify({ scenario: 'independent-scroll', refresh: i + 1, before, after }));
    assert.equal(after[0].top, after[0].max, 'the observed table must stay at the bottom');
    for (let j = 0; j < 3; j++) { assert.equal(after[j].left, before[j].left); if (j) assert.equal(after[j].top, before[j].top); }
  }
  clock += HOUR;
  await nextRefresh();
  let after = await positions(); assert.ok(after[0].max > before[0].max, 'new closed/current hour grows observed table');
  assert.equal(after[0].top, after[0].max, 'bottom remains pinned when a new hourly row is added');
  await setPositions(false); before = await positions(); await nextRefresh(); after = await positions();
  assert.deepEqual(after.map(p => [p.top, p.left]), before.map(p => [p.top, p.left]), 'reading an earlier row must not jump to latest');
  await page.route('**/api/collector', route => route.abort()); await nextRefresh(); after = await positions();
  assert.deepEqual(after.map(p => [p.top, p.left]), before.map(p => [p.top, p.left]), 'disconnect redraw keeps independent positions');
  await page.unroute('**/api/collector'); await nextRefresh();
  after = await positions();
  assert.deepEqual(after.map(p => [p.top, p.left]), before.map(p => [p.top, p.left]), 'recovery redraw keeps independent positions');
  await page.evaluate(() => {
    document.querySelector('[data-key="hourly/future"]').open = false;
    const observed = document.querySelector('.hourly-certification .table-wrap'); observed.scrollTop = observed.scrollHeight;
  });
  await nextRefresh(); after = await positions();
  assert.equal(after[0].top, after[0].max, 'a hidden future table must not overwrite the observed position');
  assert.deepEqual(errors, []); assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
  if (process.env.DASHBOARD_SCREENSHOT_ROOT) await page.screenshot({ path: join(process.env.DASHBOARD_SCREENSHOT_ROOT, 'scroll-preserved.png'), fullPage: true });
  console.log('SCROLL_BROWSER_SMOKE=PASS independent areas, three refreshes, growing hours, earlier rows, disconnect/recovery, hidden future table');
} finally { await browser.close(); await new Promise(resolve => server.close(resolve)); rmSync(root, { recursive: true, force: true }); }
