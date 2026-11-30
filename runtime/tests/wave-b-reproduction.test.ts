import { EventEmitter } from 'node:events';
import { PassThrough } from 'node:stream';
import { mkdtemp, readFile, unlink } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { afterEach, expect, it, vi } from 'vitest';
import { atomicReplaceJson } from '../src/fs-safe.js';
import { SpoolStore } from '../src/spool.js';
import { PythonBridge } from '../src/python-bridge.js';
import { L2CaptureRun } from '../src/l2-capture.js';
import { testL2Config, trade } from './helpers.js';

afterEach(() => { vi.restoreAllMocks(); vi.useRealTimers(); });

it('P1-01 same millisecond overlapping mutable replacements', async () => {
  const root = await mkdtemp(path.join(tmpdir(), 'wave-b-collision-'));
  vi.spyOn(Date, 'now').mockReturnValue(12345);
  const results = await Promise.allSettled([atomicReplaceJson(path.join(root, 'status.json'), { n: 1 }), atomicReplaceJson(path.join(root, 'status.json'), { n: 2 })]);
  expect(results.map(r => r.status)).toEqual(['fulfilled', 'fulfilled']);
});

it('P1-01 final status IO failure must preserve capture and durability', async () => {
  const root = await mkdtemp(path.join(tmpdir(), 'wave-b-verdict-'));
  const config = await testL2Config(root);
  const run = new L2CaptureRun({ ...config, storage: { minimum_free_bytes: 0 }, paths: { ...config.paths, state_root: root, dataset_root: root } }, 'probe') as any;
  run.maintenanceStopping = true; run.maintenanceResult = 'PASS';
  await run.fail(new Error('injected final status IO'), 'final_status');
  expect(run.report()).toMatchObject({ capture_result: 'PASS', maintenance_result: 'PASS', observability_result: 'FAIL', readiness_result: 'FAIL' });
  expect(run.unsafeDurability).toBe(false);
});

it('P1-02 durable body without sidecar recovers exact metadata', async () => {
  const root = await mkdtemp(path.join(tmpdir(), 'wave-b-body-'));
  const spool = new SpoolStore(root, 32, 1024 * 1024);
  const batch = await spool.finalize([trade()], 'runtime:test', 'producer:test', 'release:test');
  const metadata = await readFile(batch.metadata_path, 'utf8');
  await unlink(batch.metadata_path); // Exact durable-body / pre-sidecar crash boundary.
  expect(await new SpoolStore(root, 32, 1024 * 1024).listFinalizedPending()).toEqual([batch]);
  expect(await readFile(batch.metadata_path, 'utf8')).toBe(metadata);
});

it('P1-04 exit before final stdout and close must wait for the streams', async () => {
  const child = Object.assign(new EventEmitter(), { stdout: new PassThrough(), stderr: new PassThrough(), kill: vi.fn() });
  const owner = { spawn: () => ({ child, owned_pid: 123 }), isOwned: () => true, stopExact: vi.fn() };
  const bridge = new PythonBridge({ paths: { python_path: 'mock', backtest_root: '.' } }, owner as any);
  const result = bridge.run([], 'probe').then(value => ({ value }), error => ({ error: String(error) }));
  child.stdout.write('{"ok":'); child.emit('exit', 0, null);
  await new Promise(resolve => setImmediate(resolve));
  child.stdout.end('true}'); child.emit('close', 0, null);
  expect(await result).toEqual({ value: { ok: true } });
});
