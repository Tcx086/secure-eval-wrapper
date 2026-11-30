import assert from 'node:assert/strict';
import { mkdtempSync, readFileSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, dirname, resolve } from 'node:path';
import { createHash } from 'node:crypto';
import { createMicrostructureServer } from '../microstructure-server.mjs';
import { writeFixture } from './microstructure-fixtures.mjs';

const temporary = mkdtempSync(join(tmpdir(), 'microstructure-dashboard-smoke-'));
writeFixture(temporary, 'completed');
const root = process.env.MICROSTRUCTURE_RUN_ROOT ?? temporary;
const contract = join(root, 'run-contract.json');
const hash = () => createHash('sha256').update(readFileSync(contract)).digest('hex');
const before = hash(), server = createMicrostructureServer({ runRoot: root });
await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
try {
  const url = `http://127.0.0.1:${server.address().port}`;
  const model = await (await fetch(`${url}/api/dashboard`)).json();
  assert.equal(model.read_only, true); assert.equal(model.l2_lanes.length, 6); assert.equal(model.trade_lanes.length, 6);
  assert.equal(model.active_index.authority, 'DERIVED / REBUILDABLE'); assert.equal(hash(), before);
  assert.match(await (await fetch(url)).text(), /MICROSTRUCTURE DISCOVERY FACTORY/);
  console.log(`MICROSTRUCTURE_SMOKE=PASS\nREAD_ONLY=YES\nL2_LANES=6\nTRADE_LANES=6\nRUN_STATUS=${model.run.status}`);
} finally { await new Promise(resolve => server.close(resolve)); assert.equal(dirname(resolve(temporary)), resolve(tmpdir())); rmSync(temporary, { recursive: true, force: true }); }
