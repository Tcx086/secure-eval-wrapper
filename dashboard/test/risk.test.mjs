import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, writeFileSync, mkdirSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, dirname, resolve } from 'node:path';
import { createHash } from 'node:crypto';
import { createResearchModel } from '../lib/research-model.mjs';
import { renderResearch } from '../public/research-app.js';

test('portfolio risk reader binds digest, preserves limitations and remains optional/read only', t => {
  const root = mkdtempSync(join(tmpdir(), 'portfolio-risk-'));
  t.after(() => { assert.equal(dirname(resolve(root)), resolve(tmpdir())); rmSync(root, { recursive: true, force: true }); });
  mkdirSync(join(root, 'risk'));
  const id = `multi-asset-risk-evidence:${'a'.repeat(64)}`;
  const doc = { schema_version: 1, evidence_id: id, payload: { status: 'MEASURED', portfolio_id: '<portfolio>',
    fidelity: 'SYNTHETIC_ONLY', executable_hedge_ready: false, limitations: ['NO_REALIZED_HEDGE'],
    residual_risk: { basis: 'UNKNOWN' }, portfolio_risk_decomposition: { variance: 0.1, component_variance: [0.2, -0.1] } } };
  const bytes = JSON.stringify(doc);
  writeFileSync(join(root, 'risk/risk-evidence.json'), bytes);
  writeFileSync(join(root, 'risk/manifest.json'), JSON.stringify({ schema_version: 1, evidence_id: id,
    files: { 'risk-evidence.json': createHash('sha256').update(bytes).digest('hex') } }));
  const writeIndex = entries => writeFileSync(join(root, 'dashboard-index.json'), JSON.stringify({ schema_version: 'research-dashboard-index-v1', entries }));
  writeIndex([{ id, kind: 'portfolio-risk', path: 'risk' }]);
  let model = createResearchModel({ researchRoot: root }).build();
  assert.equal(model.portfolio_risk.length, 1);
  assert.equal(model.read_only, true);
  assert.equal(model.portfolio_risk[0].evidence.portfolio_risk_decomposition.component_variance[1], -0.1);
  assert.match(renderResearch(model), /PORTFOLIO RISK/);
  assert.match(renderResearch(model), /&lt;portfolio&gt;/);
  assert.match(renderResearch(model), /SEMANTIC_REPLAY_NOT_RUN/);
  assert.match(renderResearch(model), /NO_REALIZED_HEDGE/);
  writeFileSync(join(root, 'risk/risk-evidence.json'), bytes.replace('0.1', '0.2'));
  model = createResearchModel({ researchRoot: root }).build();
  assert.equal(model.portfolio_risk.length, 0);
  assert.match(model.issues[0].reason, /RISK_SCHEMA_OR_DIGEST/);
  writeIndex([]);
  assert.doesNotMatch(renderResearch(createResearchModel({ researchRoot: root }).build()), /PORTFOLIO RISK/);
});
