// Optional actual-browser smoke using an existing Playwright installation; no production dependency.
import assert from 'node:assert/strict';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, resolve, join } from 'node:path';
import { pathToFileURL } from 'node:url';
import { createCollectorServer } from '../collector-server.mjs';
import { createResearchServer } from '../research-server.mjs';
import { collectorFixture, researchFixture, NOW } from './split-fixtures.mjs';
const { chromium } = await import(process.env.DASHBOARD_PLAYWRIGHT_PATH ? pathToFileURL(process.env.DASHBOARD_PLAYWRIGHT_PATH).href : 'playwright');
const root = mkdtempSync(join(tmpdir(), 'dashboard-browser-'));
collectorFixture(join(root, 'collector'), 'certification-debt'); researchFixture(join(root, 'research'));
const browser = await chromium.launch({ headless: true, ...(process.env.DASHBOARD_BROWSER_PATH ? { executablePath: process.env.DASHBOARD_BROWSER_PATH } : {}) });
try {
  for (const [kind, server, expected] of [
    ['collector', createCollectorServer({ runRoot: join(root, 'collector'), now: () => NOW }), 'Native certification'],
    ['research', createResearchServer({ researchRoot: join(root, 'research'), now: () => NOW }), 'Selection robustness'],
  ]) {
    await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
    const page = await browser.newPage({ viewport: { width: 1440, height: 1000 } }), errors = [], failures = [];
    page.on('pageerror', error => errors.push(error.message));
    page.on('response', response => { if (response.status() >= 400) failures.push(response.url()); });
    try {
      await page.goto(`http://127.0.0.1:${server.address().port}`, { waitUntil: 'networkidle' });
      await page.getByText(expected, { exact: false }).first().waitFor();
      assert.deepEqual(errors, []); assert.deepEqual(failures, []);
      assert.equal(await page.locator('form, input').count(), 0);
      assert.equal(await page.locator('button').count(), kind === 'collector' ? 4 : 0);
      assert.equal(await page.locator('h1').count(), 1);
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
      if (kind === 'collector') {
        for (const view of ['Overview', 'Sources', 'Host Health', 'Diagnostics']) {
          await page.getByRole('button', { name: view, exact: true }).click();
          await page.getByRole('heading', { name: `Collector ${view}`, exact: true }).waitFor();
          assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
        }
        assert.deepEqual(errors, []); assert.deepEqual(failures, []);
      }
      if (kind === 'research') {
        await page.locator('summary').first().click(); assert.ok(await page.locator('details[open]').count());
        await page.getByRole('link', { name: 'candidate-v2:shadow-passed', exact: true }).click();
        await page.getByText('L1_RESEARCH', { exact: false }).first().waitFor({ state: 'attached' });
      }
      if (process.env.DASHBOARD_SCREENSHOT_ROOT) await page.screenshot({ path: join(process.env.DASHBOARD_SCREENSHOT_ROOT, `${kind}.png`) });
      const bytes = await page.evaluate(() => [...performance.getEntriesByType('navigation'), ...performance.getEntriesByType('resource')].reduce((sum, entry) => sum + (entry.decodedBodySize || 0), 0));
      console.log(`${kind.toUpperCase()}_BROWSER_SMOKE=PASS INITIAL_PAYLOAD_BYTES=${bytes}`);
    } finally { await page.close(); await new Promise(resolve => server.close(resolve)); }
  }
} finally { await browser.close(); assert.equal(dirname(resolve(root)), resolve(tmpdir())); rmSync(root, { recursive: true, force: true }); }
