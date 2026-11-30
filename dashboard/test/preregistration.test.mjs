import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, rmSync, mkdirSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, dirname, resolve } from 'node:path';
import { createResearchModel } from '../lib/research-model.mjs';

test('preregistration metadata preserves unexecuted studies and blockers without admission', t => {
  const root = mkdtempSync(join(tmpdir(), 'campaign-reader-'));
  t.after(() => { assert.equal(dirname(resolve(root)), resolve(tmpdir())); rmSync(root, { recursive: true, force: true }); });
  const id = `campaign-preregistration:${'a'.repeat(64)}`;
  mkdirSync(join(root, 'campaign'));
  const write = (file, data) => writeFileSync(join(root, file), JSON.stringify(data));
  write('dashboard-index.json', { schema_version: 'research-dashboard-index-v1', entries: [{ kind: 'preregistration', id, path: 'campaign' }] });
  const metadata = { schema_version: 1, registration_id: id, campaign: 'FIRST_REAL_MICROSTRUCTURE_CAMPAIGN_V1',
    status: 'REGISTERED', execution_status: 'NOT_EXECUTED', dataset_bound: false, planned_variant_count: 13,
    required_dataset: { symbols: ['BTCUSDT', 'ETHUSDT'] }, selection_scope: { dsr: { status: 'NOT_APPLICABLE' } },
    blockers: ['NO_CERTIFIED_DATASET'], studies: [3, 6, 4].map((n, i) => ({ study: `study-${i}`, hypothesis: 'frozen hypothesis', planned_variant_count: n })) };
  write('campaign/campaign-metadata.json', metadata);
  let model = createResearchModel({ researchRoot: root }).build();
  assert.equal(model.campaigns.length, 1);
  assert.equal(model.campaigns[0].studies.length, 3);
  assert.deepEqual(model.campaigns[0].blockers, ['NO_CERTIFIED_DATASET']);
  assert.equal(model.campaigns[0].live_ready, false);
  assert.equal(model.campaigns[0].verification, 'DISPLAY_ONLY_NOT_ADMISSION');
  write('campaign/campaign-metadata.json', { ...metadata, execution_status: 'COMPLETED' });
  model = createResearchModel({ researchRoot: root }).build();
  assert.equal(model.campaigns.length, 0);
  assert.equal(model.issues[0].reason, 'PREREGISTRATION_SCHEMA_OR_ID');
});
