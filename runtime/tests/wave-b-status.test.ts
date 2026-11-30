import { testL2Config } from "./helpers.js";
import * as fs from 'node:fs/promises';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { spawn } from 'node:child_process';
import { once } from 'node:events';
import { afterEach, expect, it, vi } from 'vitest';
import * as safe from '../src/fs-safe.js';
import { L2CaptureRun } from '../src/l2-capture.js';

vi.mock('node:fs/promises', async original => ({ ...await original<typeof fs>() }));
afterEach(() => vi.restoreAllMocks());
const deferred = () => { let resolve!: () => void; const promise = new Promise<void>(done => { resolve = done; }); return { promise, resolve }; };
async function rig() {
  const root = await fs.mkdtemp(path.join(tmpdir(), 'wave-b-status-'));
  const config = await testL2Config(root);
  const run = new L2CaptureRun({ ...config, storage: { minimum_free_bytes: 0 }, paths: { ...config.paths, state_root: root, dataset_root: root } }, 'test', ['okx'], ['BTCUSDT']) as any;
  return { run, root, target: path.join(root, 'test/status.json') };
}

it('S2/S3 serializes delayed periodic, finalizer and terminal; late callbacks cannot publish', async () => {
  const { run, target } = await rig();
  const entered = deferred(), release = deferred();
  const replace = safe.atomicReplaceJson;
  let active = 0, peak = 0;
  const states: string[] = [];
  vi.spyOn(safe, 'atomicReplaceJson').mockImplementation(async (file, value: any) => {
    peak = Math.max(peak, ++active); states.push(value.maintenance_state);
    if (states.length === 1) { entered.resolve(); await release.promise; }
    try { return await replace(file, value); } finally { active--; }
  });
  const periodic = run.writeStatus(true); await entered.promise;
  run.periodicStatusStopped = true; run.maintenanceStopping = true; run.finalizing = true;
  const boundary = run.writeStatus();
  release.resolve(); await Promise.all([periodic, boundary]);
  run.finalizing = false; run.maintenanceResult = 'PASS';
  await Promise.all([run.writeStatus(), run.writeStatus(true)]);
  expect(peak).toBe(1); expect(states).toEqual(['PERIODIC', 'FINALIZING', 'PASS']);
  expect(JSON.parse(await fs.readFile(target, 'utf8'))).toMatchObject({ capture_state: 'CAPTURE_COMPLETE', maintenance_result: 'PASS' });
});

it.each([false, true])('S4/S5 status IO failure (completed=%s) never changes factual state', async completed => {
  const { run } = await rig();
  run.maintenanceStopping = completed; run.maintenanceResult = 'PASS';
  vi.spyOn(safe, 'atomicReplaceJson').mockRejectedValue(new Error('status disk IO'));
  await run.writeStatus();
  expect(run.report()).toMatchObject({ capture_result: 'PASS', maintenance_result: 'PASS', observability_result: 'FAIL', observability_error: expect.stringContaining('status disk IO'), readiness_result: 'FAIL' });
  expect(run.failure).toBeNull(); expect(run.unsafeDurability).toBe(false); expect(run.shutdownRequested).toBe(false);
});

it('S4 real offline acquisition/finalizer path survives failed terminal publication', async () => {
  const { run } = await rig();
  run.recover = async () => {}; run.scheduleIndexObservation = () => {};
  run.runWorker = async () => { for (const lane of run.lanes.values()) { lane.connectionEstablished = true; lane.liveEntries = 1; lane.counters.normalized_facts = 1; lane.counters.persisted_facts = 1; } };
  run.compactionRunner.finalize = vi.fn(async () => ({ maintenance_quiescent: true }));
  vi.spyOn(safe, 'atomicReplaceJson').mockRejectedValue(new Error('final status unavailable'));
  expect(await run.run(1)).toMatchObject({ capture_result: 'PASS', maintenance_result: 'PASS', observability_result: 'FAIL', readiness_result: 'FAIL' });
  expect(run.compactionRunner.finalize).toHaveBeenCalledOnce();
});

it.each(['write', 'rename', 'open'])('S6/S7 %s failure preserves old status and cleans only owned staging', async phase => {
  const root = await fs.mkdtemp(path.join(tmpdir(), 'wave-b-cleanup-'));
  const target = path.join(root, 'status.json');
  await safe.atomicReplaceJson(target, { old: true });
  const open = fs.open;
  let competing: string | undefined;
  if (phase === 'rename') vi.spyOn(fs, 'rename').mockRejectedValueOnce(new Error('rename failure'));
  else vi.spyOn(fs, 'open').mockImplementationOnce(async (name: any, flags: any) => {
    if (phase === 'open') {
      competing = String(name); await fs.writeFile(competing, 'unknown owner');
      throw Object.assign(new Error('competing staging'), { code: 'EEXIST' });
    }
    const handle = await open(name, flags);
    vi.spyOn(handle, 'writeFile').mockImplementationOnce(async () => { await handle.write('partial'); throw new Error('write failure'); });
    return handle;
  });
  await expect(safe.atomicReplaceJson(target, { next: true })).rejects.toThrow();
  expect(JSON.parse(await fs.readFile(target, 'utf8'))).toEqual({ old: true });
  expect((await fs.readdir(root)).filter(name => name.endsWith('.tmp'))).toEqual(competing ? [path.basename(competing)] : []);
  if (competing) expect(await fs.readFile(competing, 'utf8')).toBe('unknown owner');
  await safe.atomicReplaceJson(target, { recovered: true });
  expect(JSON.parse(await fs.readFile(target, 'utf8'))).toEqual({ recovered: true });
});

it.skipIf(process.platform !== 'win32').each(['EPERM', 'EBUSY'])('retries transient Windows %s without exposing partial JSON', async code => {
  const { target } = await rig();
  await safe.atomicReplaceJson(target, { old: true });
  const rename = fs.rename;
  const calls = vi.spyOn(fs, 'rename').mockImplementationOnce(async (source, destination) => {
    expect(JSON.parse(await fs.readFile(destination, 'utf8'))).toEqual({ old: true });
    expect(JSON.parse(await fs.readFile(source, 'utf8'))).toEqual({ next: true });
    throw Object.assign(new Error('transient contention'), { code });
  }).mockImplementation(rename);
  await safe.atomicReplaceJson(target, { next: true });
  expect(calls).toHaveBeenCalledTimes(2);
  expect(JSON.parse(await fs.readFile(target, 'utf8'))).toEqual({ next: true });
  expect((await fs.readdir(path.dirname(target))).filter(name => name.endsWith('.tmp'))).toEqual([]);
});

it.skipIf(process.platform !== 'win32')('exhausted Windows retry preserves the first error and sticky observability failure', async () => {
  const { run, target } = await rig();
  const original = Object.assign(new Error('first persistent lock'), { code: 'EPERM' });
  const later = Object.assign(new Error('later persistent lock'), { code: 'EPERM' });
  const calls = vi.spyOn(fs, 'rename').mockRejectedValueOnce(original).mockRejectedValue(later);
  await run.writeStatus();
  expect(calls).toHaveBeenCalledTimes(5);
  expect(run.report()).toMatchObject({ observability_result: 'FAIL', observability_error: String(original) });
  expect((await fs.readdir(path.dirname(target))).filter(name => name.endsWith('.tmp'))).toEqual([]);
  calls.mockRestore();
  await run.writeStatus();
  expect(JSON.parse(await fs.readFile(target, 'utf8'))).toMatchObject({ observability_result: 'FAIL', observability_error: String(original) });
  expect(run.report().observability_result).toBe('FAIL');
});

it('does not retry a non-transient rename error or lose its identity', async () => {
  const { target } = await rig();
  const error = Object.assign(new Error('invalid destination'), { code: 'ENOENT' });
  const calls = vi.spyOn(fs, 'rename').mockRejectedValue(error);
  await expect(safe.atomicReplaceJson(target, {})).rejects.toBe(error);
  expect(calls).toHaveBeenCalledOnce();
});

it.skipIf(process.platform !== 'win32')('keeps same-target publication serialized throughout Windows backoff', async () => {
  const { target } = await rig();
  const rename = fs.rename;
  const seen: number[] = [];
  vi.spyOn(fs, 'rename').mockImplementation(async (source, destination) => {
    seen.push(JSON.parse(await fs.readFile(source, 'utf8')).n);
    if (seen.length === 1) throw Object.assign(new Error('reader lock'), { code: 'EPERM' });
    await rename(source, destination);
  });
  await Promise.all([safe.atomicReplaceJson(target, { n: 1 }), safe.atomicReplaceJson(target, { n: 2 })]);
  expect(seen).toEqual([1, 1, 2]);
  expect(JSON.parse(await fs.readFile(target, 'utf8'))).toEqual({ n: 2 });
});

it.skipIf(process.platform !== 'win32')('recovers a real Windows reader handle denying delete/rename without a sticky failure', async () => {
  const { run, target } = await rig();
  await run.writeStatus();
  const command = "$h=[IO.File]::Open($env:CLOSURE_LOCK_PATH,'Open','Read','Read'); [Console]::WriteLine('LOCKED'); [Console]::Out.Flush(); [Console]::ReadLine() | Out-Null; $h.Dispose()";
  const child = spawn('powershell.exe', ['-NoProfile', '-NonInteractive', '-EncodedCommand', Buffer.from(command, 'utf16le').toString('base64')],
    { windowsHide: true, env: { ...process.env, CLOSURE_LOCK_PATH: target }, stdio: ['pipe', 'pipe', 'pipe'] });
  const exited = once(child, 'exit');
  const nativeErrors: string[] = [];
  try {
    expect(String((await once(child.stdout, 'data'))[0])).toContain('LOCKED');
    const rename = fs.rename;
    vi.spyOn(fs, 'rename').mockImplementation(async (source, destination) => {
      try { await rename(source, destination); }
      catch (error) {
        nativeErrors.push((error as NodeJS.ErrnoException).code!);
        child.stdin.end('\n');
        throw error;
      }
    });
    await run.writeStatus();
    expect(nativeErrors.length).toBeGreaterThan(0);
    expect(nativeErrors.every(code => ['EPERM', 'EBUSY'].includes(code))).toBe(true);
    expect(run.report().observability_result).toBe('PASS');
    expect(JSON.parse(await fs.readFile(target, 'utf8')).observability_result).toBe('PASS');
    expect((await fs.readdir(path.dirname(target))).filter(name => name.endsWith('.tmp'))).toEqual([]);
    console.log(JSON.stringify({ native_windows_contention: true, injected_error: false, nativeErrors }));
  } finally {
    if (!child.stdin.writableEnded) child.stdin.end('\n');
    if (child.exitCode === null) child.kill();
    await exited;
  }
}, 30000);
