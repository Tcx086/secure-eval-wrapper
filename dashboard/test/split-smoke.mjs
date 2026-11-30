import assert from 'node:assert/strict';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, resolve, join } from 'node:path';
import { createCollectorServer } from '../collector-server.mjs';
import { createResearchServer } from '../research-server.mjs';
import { collectorFixture, researchFixture, NOW } from './split-fixtures.mjs';
import { renderCollector } from '../public/collector-app.js';
import { renderResearch } from '../public/research-app.js';
const root = mkdtempSync(join(tmpdir(), 'dashboard-split-smoke-'));
collectorFixture(join(root, 'collector')); researchFixture(join(root, 'research'));
try {
  for (const [server, api, render] of [
    [createCollectorServer({ runRoot: join(root, 'collector'), now: () => NOW }), '/api/collector', renderCollector],
    [createResearchServer({ researchRoot: join(root, 'research'), now: () => NOW }), '/api/research', renderResearch],
  ]) {
    await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
    try {
      const url = `http://127.0.0.1:${server.address().port}`, model = await (await fetch(url + api)).json();
      assert.equal(model.read_only, true); assert.ok(render(model).includes('<section'));
      assert.equal((await fetch(url)).status, 200);
      console.log(`${api}: PASS, API_BYTES=${Buffer.byteLength(JSON.stringify(model))}, RENDER_BYTES=${Buffer.byteLength(render(model))}`);
    } finally { await new Promise(resolve => server.close(resolve)); }
  }
} finally { assert.equal(dirname(resolve(root)), resolve(tmpdir())); rmSync(root, { recursive: true, force: true }); }
