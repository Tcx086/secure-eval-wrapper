// Optional browser validation using the existing Playwright/browser installation.
import assert from 'node:assert/strict';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { pathToFileURL } from 'node:url';
import { createCollectorServer } from '../collector-server.mjs';
import { hourlyFixture, NOW } from './hourly-fixtures.mjs';
const { chromium } = await import(process.env.DASHBOARD_PLAYWRIGHT_PATH ? pathToFileURL(process.env.DASHBOARD_PLAYWRIGHT_PATH).href : 'playwright');
const browser = await chromium.launch({ headless: true });
try {
  for (const scenario of ['boundary', 'full-hour-failure']) {
    const root = mkdtempSync(join(tmpdir(), 'hourly-browser-')), f = hourlyFixture(root), errors = [];
    if (scenario === 'full-hour-failure') { f.entries[16].state = 'FAILED'; f.entries[16].reason = 'EXACT_REPLAY_FAILED'; f.save(); }
    const server = createCollectorServer({ runRoot: root, now: () => NOW });
    await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
    const page = await browser.newPage({ viewport: { width: 1440, height: 1000 } });
    page.on('pageerror', e => errors.push(e.message));
    try {
      await page.goto(`http://127.0.0.1:${server.address().port}`, { waitUntil: 'networkidle' });
      await page.getByRole('heading', { name: 'Hourly certification', exact: true }).waitFor();
      assert.match(await page.locator('.overview-metric').filter({ has: page.locator('dt', { hasText: /^Campaign result$/ }) }).innerText(), /PENDING/);
      assert.equal(await page.locator('.hourly-table').first().locator('tbody > tr').count(), 3);
      assert.match(await page.locator('.hourly-table').first().innerText(), /PARTIAL BOUNDARY/);
      const passTotal = page.locator('.hourly-totals .overview-metric').filter({ has: page.locator('dt', { hasText: 'Full closed hours · PASS' }) });
      assert.match(await passTotal.innerText(), scenario === 'boundary' ? /PASS\s+1$/ : /PASS\s+0$/);
      await page.locator('[data-key="hour/1792090800000"] > summary').click();
      await page.waitForTimeout(3200);
      assert.equal(await page.locator('[data-key="hour/1792090800000"]').getAttribute('open'), '');
      assert.match(await page.locator('[data-key="hour/1792090800000"]').innerText(), /PRODUCER_FAILED/);
      if (scenario === 'full-hour-failure') {
        await page.locator('[data-key="hour/1792094400000"] > summary').click();
        assert.match(await page.locator('[data-key="hour/1792094400000"]').innerText(), /EXACT_REPLAY_FAILED/);
      }
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
      if (process.env.DASHBOARD_SCREENSHOT_ROOT) await page.screenshot({ path: join(process.env.DASHBOARD_SCREENSHOT_ROOT, `hourly-${scenario}.png`), fullPage: true });
      await page.setViewportSize({ width: 390, height: 844 });
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
      if (process.env.DASHBOARD_SCREENSHOT_ROOT) await page.screenshot({ path: join(process.env.DASHBOARD_SCREENSHOT_ROOT, `hourly-${scenario}-mobile.png`), fullPage: true });
      await page.route('**/api/collector', route => route.abort());
      await page.getByText('UNKNOWN · dashboard disconnected', { exact: true }).waitFor();
      assert.deepEqual(errors, []); assert.equal(await page.locator('form, input').count(), 0);
      console.log(`HOURLY_BROWSER_${scenario.toUpperCase()}=PASS`);
    } finally { await page.close(); await new Promise(resolve => server.close(resolve)); rmSync(root, { recursive: true, force: true }); }
  }
} finally { await browser.close(); }
