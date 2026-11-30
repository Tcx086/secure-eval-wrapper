import { EventEmitter } from 'node:events';
import { PassThrough } from 'node:stream';
import { afterEach, expect, it, vi } from 'vitest';
import { PythonBridge } from '../src/python-bridge.js';
import { ProcessOwner } from '../src/process-owner.js';
import { mkdtemp, readFile, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { testConfig } from './helpers.js';

afterEach(() => vi.useRealTimers());
function rig() {
  vi.useFakeTimers();
  const child = Object.assign(new EventEmitter(), { stdout: new PassThrough(), stderr: new PassThrough(), kill: vi.fn(), exitCode: null, signalCode: null });
  const owner = { spawn: () => ({ child, owned_pid: 777 }), isOwned: () => true, stopExact: vi.fn() };
  const bridge = new PythonBridge({ paths: { python_path: 'mock', backtest_root: '.' } }, owner as any);
  const result = bridge.run([], 'test', 100).then(value => ({ value }), error => ({ error: String(error) }));
  return { child, owner, result };
}
it.each([1, null])('P2 nonzero/signal exit %s fails after close', async code => {
  const { child, result } = rig(); child.stdout.write('{}'); child.emit('exit', code); child.emit('close', code);
  expect(await result).toMatchObject({ error: expect.stringContaining('failed') }); expect(vi.getTimerCount()).toBe(0);
});
it('P3 timeout stops the exact child, awaits close, and never acts on a PID', async () => {
  const { child, owner, result } = rig(); let settled = false; void result.then(() => { settled = true; });
  await vi.advanceTimersByTimeAsync(100);
  expect(child.kill).toHaveBeenCalledExactlyOnceWith('SIGKILL'); expect(owner.stopExact).not.toHaveBeenCalled(); expect(settled).toBe(false);
  child.emit('close', null); expect(await result).toMatchObject({ error: expect.stringContaining('timeout') });
  await vi.advanceTimersByTimeAsync(1000); expect(child.kill).toHaveBeenCalledTimes(1); expect(vi.getTimerCount()).toBe(0);
});
it('the default child deadline is exactly 120 seconds and timeout cannot return JSON success', async () => {
  vi.useFakeTimers();
  const child = Object.assign(new EventEmitter(), { stdout: new PassThrough(), stderr: new PassThrough(), kill: vi.fn(), exitCode: null, signalCode: null });
  const bridge = new PythonBridge({ paths: { python_path: 'mock', backtest_root: '.' } }, { spawn: () => ({ child, owned_pid: 778 }) } as any);
  const result = bridge.runModule('fixture', [], 'turn').catch(error => String(error));
  child.stdout.write('{}');
  await vi.advanceTimersByTimeAsync(119999); expect(child.kill).not.toHaveBeenCalled();
  await vi.advanceTimersByTimeAsync(1); expect(child.kill).toHaveBeenCalledExactlyOnceWith('SIGKILL');
  child.emit('close', 0); expect(await result).toContain('timeout');
});
it('P4 stdout overflow fails even with valid partial JSON and zero close', async () => {
  const stream = 'stdout';
  const { child, result } = rig(); child.stdout.write('{}');
  child.stdout.write('x'.repeat(16 * 1024 * 1024 + 1));
  expect(child.kill).toHaveBeenCalledOnce(); child.emit('close', 0);
  expect(await result).toMatchObject({ error: expect.stringContaining(`${stream} output limit`) }); expect(vi.getTimerCount()).toBe(0);
});
it('bounded stderr retains the real exit classification beyond 1 MiB', async () => {
  const { child, result } = rig(); child.stdout.write('{}');
  child.stderr.write('x'.repeat(1024 * 1024 + 1)); child.stderr.write('HTTP_ERROR 502');
  expect(child.kill).not.toHaveBeenCalled(); child.emit('close', 23);
  expect(await result).toMatchObject({ error: expect.stringContaining('HTTP_ERROR 502') });
});
it('P5 malformed JSON is rejected only after clean close', async () => {
  const { child, result } = rig(); child.stdout.write('{'); child.emit('close', 0);
  expect(await result).toMatchObject({ error: expect.stringContaining('malformed JSON') }); expect(vi.getTimerCount()).toBe(0);
});
it('P6 successful close clears the timer and has no later process action', async () => {
  const { child, result } = rig(); child.stdout.write('{}'); child.emit('close', 0);
  expect(await result).toEqual({ value: {} }); expect(vi.getTimerCount()).toBe(0);
  await vi.advanceTimersByTimeAsync(1000); expect(child.kill).not.toHaveBeenCalled();
});
it('child error waits for close and clears timer', async () => {
  const { child, result } = rig(); child.emit('error', new Error('spawn failure')); child.emit('close', -1);
  expect(await result).toMatchObject({ error: expect.stringContaining('spawn failure') }); expect(vi.getTimerCount()).toBe(0);
});

it('timeout closes a real owned child without killing another owned job', async () => {
  vi.useRealTimers();
  const root = await mkdtemp(path.join(tmpdir(), 'bridge-timeout-'));
  const script = path.join(root, 'sleeper.cjs');
  await writeFile(script, 'process.stdout.write("{"); process.stderr.write("diagnostic"); setInterval(() => {}, 1000);');
  const owner = new ProcessOwner('timeout-regression');
  const other = owner.spawn('other', process.execPath, ['-e', 'setInterval(() => {}, 1000)']);
  const bridge = new PythonBridge({ paths: { python_path: process.execPath, backtest_root: root } }, owner);
  try {
    // Exercise the same private execution primitive with Node as a portable sleeping child.
    await expect((bridge as any).execute([script], 'timed-out', 300, 'trade audit', () => {}, 'timeout-fixture')).rejects.toThrow(/trade audit failed .*timeout/);
    expect(owner.ownedPids()).toEqual([other.owned_pid]);
    expect(other.child.exitCode).toBeNull();
  } finally {
    const closed = new Promise(resolve => other.child.once('close', resolve));
    other.child.kill('SIGKILL');
    await closed;
  }
});

it('the configured Python launcher leaves no interpreter behind after timeout', async () => {
  vi.useRealTimers();
  const root = await mkdtemp(path.join(tmpdir(), 'python-timeout-'));
  await writeFile(path.join(root, 'sleeper.py'), 'import os, time\nfrom pathlib import Path\nPath(__file__).with_suffix(".pid").write_text(str(os.getpid()))\ntime.sleep(60)\n');
  const config = testConfig(root);
  config.paths.backtest_root = path.join(root, 'backtest');
  const owner = new ProcessOwner('configured-python-timeout');
  const bridge = new PythonBridge(config, owner);
  await expect(bridge.runModule('sleeper', [], 'timed-out', 2000, 'trade audit')).rejects.toThrow(/trade audit failed .*timeout/);
  expect(owner.ownedPids()).toEqual([]);
  const interpreterPid = Number(await readFile(path.join(root, 'sleeper.pid'), 'utf8'));
  expect(() => process.kill(interpreterPid, 0)).toThrow();
}, 10_000);
