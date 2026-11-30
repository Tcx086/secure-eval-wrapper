import assert from 'node:assert/strict';
import { mkdtempSync, readFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { test } from 'node:test';
import { createMicrostructureModel } from '../lib/microstructure-model.mjs';
import { writeFixture, NOW } from './microstructure-fixtures.mjs';

test('P2-01 actual producer audit fields survive compact projection without legacy aliases', () => {
  const root = mkdtempSync(join(tmpdir(), 'wave-c-dashboard-'));
  const { telemetry, status, write } = writeFixture(root);
  const audit = JSON.parse(readFileSync(new URL('./fixtures/wave-c-trade-audit.json', import.meta.url), 'utf8'));
  write('combined-report.json', { end: new Date(NOW).toISOString(), result: 'FAIL', capture_result: 'PASS', l2: status,
    trades: { ...telemetry.trades, audit: { ...audit, duplicate_native_ids: 999, identity_failures: 999 } } });
  const model = createMicrostructureModel({ runRoot: root, now: () => NOW }).build();
  assert.equal(model.trade_audit.result, 'FAIL');
  assert.equal(model.trade_audit.duplicate_native_identities, 1);
  assert.equal(model.trade_audit.invalid_files, 1);
  assert.equal(model.trade_audit.rows, 2);
  assert.equal(model.trade_audit.duplicate_native_ids, undefined);
  assert.equal(model.trade_audit.identity_failures, undefined);
  assert.equal(model.trade_audit.errors, undefined);
  assert.ok(model.alerts.some(alert => alert.code === 'IDENTITY_FAILED'));
});
