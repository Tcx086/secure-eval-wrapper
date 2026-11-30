import assert from 'node:assert/strict';
import { mkdtempSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { test } from 'node:test';
import { createMicrostructureModel } from '../lib/microstructure-model.mjs';
import { writeFixture, NOW } from './microstructure-fixtures.mjs';

test('P1-07 valid trade traffic followed by fatal trade capture is explicit while L2 runs', () => {
  const root = mkdtempSync(join(tmpdir(), 'wave-b-dashboard-'));
  const { telemetry, status, write } = writeFixture(root);
  Object.assign(status, { capture_state: 'RUNNING', capture_result: 'PENDING' });
  Object.assign(telemetry.trades, { capture_state: 'CAPTURE_ABORTED', capture_result: 'FAIL', capture_error: 'injected trade fatal', capture_failed_at: new Date(NOW).toISOString(), terminal_reason: 'trade_pipeline' });
  write('l2/status.json', status); writeFileSync(join(root, 'telemetry.jsonl'), JSON.stringify(telemetry) + '\n');
  const model = createMicrostructureModel({ runRoot: root, now: () => NOW }).build();
  assert.equal(model.run.status, 'TRADE_CAPTURE_FAILED_L2_RUNNING');
  assert.equal(model.run.capture_error, 'injected trade fatal');
  assert.ok(model.trade_lanes.every(lane => lane.state === 'CAPTURE_ABORTED'));
  assert.ok(model.alerts.some(alert => alert.code === 'TRADE_CAPTURE_FAILED' && alert.message.includes('injected trade fatal')));
  Object.assign(status, { capture_state: 'CAPTURE_ABORTED', capture_result: 'FAIL' }); write('l2/status.json', status);
  assert.equal(createMicrostructureModel({ runRoot: root, now: () => NOW }).build().run.status, 'CAPTURE_FAILED');
  Object.assign(telemetry.trades, { capture_state: 'RUNNING', capture_result: 'PENDING', capture_error: null });
  writeFileSync(join(root, 'telemetry.jsonl'), JSON.stringify(telemetry) + '\n');
  assert.equal(createMicrostructureModel({ runRoot: root, now: () => NOW }).build().run.status, 'CAPTURE_FAILED_TRADES_RUNNING');
});
