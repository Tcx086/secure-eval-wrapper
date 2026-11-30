import { mkdtemp, readFile, writeFile, unlink, readdir } from 'node:fs/promises';
import path from 'node:path';
import { tmpdir } from 'node:os';
import { expect, it, vi } from 'vitest';
import { SpoolStore } from '../src/spool.js';
import { RecoveryManager } from '../src/recovery.js';
import { LandingCoordinator } from '../src/landing.js';
import { PythonBridge } from '../src/python-bridge.js';
import { ProcessOwner } from '../src/process-owner.js';
import { canonicalJson, sha256 } from '../src/identity.js';
import { testConfig, trade } from './helpers.js';

it('recovers the exact durable body preserved from the canonical failing probe', async () => {
  const root = await mkdtemp(path.join(tmpdir(), 'wave-b-saved-'));
  const spool = new SpoolStore(root, 32, 1024 * 1024); await spool.initialize();
  const doc = JSON.parse(await readFile(new URL('./fixtures/wave-b-durable-body.json', import.meta.url), 'utf8'));
  const data = Buffer.from(canonicalJson(doc) + '\n');
  await writeFile(path.join(spool.pendingRoot, doc.batch_id.split(':')[1] + '.json'), data);
  expect(await spool.listFinalizedPending()).toEqual([expect.objectContaining({ batch_id: doc.batch_id, sha256: sha256(data), bytes: data.length, rows: 1, coverage: doc.source_coverage })]);
});

it.each([false, true])('body without sidecar recovers through real landing/commit/ACK (already landed=%s)', async alreadyLanded => {
  const root = await mkdtemp(path.join(tmpdir(), 'wave-b-landing-'));
  const config = testConfig(root), owner = new ProcessOwner('wave-b');
  const bridge = new PythonBridge(config, owner), landing = new LandingCoordinator(config, bridge);
  const spool = new SpoolStore(path.join(root, 'spool'), 32, 1024 * 1024);
  const batch = await spool.finalize([{ ...trade('okx', 1), instrument_id: 'BTC-USDT-SWAP' }], 'trades:test', 'producer:test', 'release:test');
  if (alreadyLanded) await landing.land(batch, 'before-crash');
  await unlink(batch.metadata_path);
  const ack = vi.spyOn(spool, 'acknowledge');
  const recover = () => new RecoveryManager(spool).recover({ landing, jobId: 'restart' });
  expect(await recover()).toMatchObject({ state: 'RECOVERY_COMPLETE', recovered_batches: [batch.batch_id] });
  expect(await recover()).toMatchObject({ state: 'RECOVERY_COMPLETE', recovered_batches: [] });
  expect(ack).toHaveBeenCalledOnce(); expect(await readdir(spool.pendingRoot)).toEqual([]);
  expect(await bridge.runModule('backtest.discovery.data.microstructure_trade_audit', ['--root', landing.landingRoot], 'audit'))
    .toMatchObject({ result: 'PASS', rows: 1, duplicate_native_identities: 0 });
  expect(owner.ownedPids()).toEqual([]);
}, 60_000);

it.each(['schema', 'identity', 'rows', 'records', 'coverage', 'producer', 'runtime', 'canonical', 'sidecar', 'malformed-sidecar'])('fails closed on %s corruption without removing durable body', async kind => {
  const root = await mkdtemp(path.join(tmpdir(), 'wave-b-corrupt-'));
  const spool = new SpoolStore(root, 32, 1024 * 1024);
  const batch = await spool.finalize([trade()], 'trades:test', 'producer:test', 'release:test');
  const doc = JSON.parse(await readFile(batch.path, 'utf8'));
  if (kind === 'sidecar') await writeFile(batch.metadata_path, JSON.stringify({ ...JSON.parse(await readFile(batch.metadata_path, 'utf8')), coverage: ['false'] }));
  else if (kind === 'malformed-sidecar') await writeFile(batch.metadata_path, '{');
  else {
    await unlink(batch.metadata_path);
    if (kind === 'schema') doc.schema_version = 'unknown';
    if (kind === 'identity') doc.batch_id = 'spool-batch:../escape';
    if (kind === 'rows') doc.row_count++;
    if (kind === 'records') doc.records[0].price = 'bad';
    if (kind === 'coverage') doc.source_coverage = ['false'];
    if (kind === 'producer') doc.producer_release_identity = '';
    if (kind === 'runtime') doc.runtime_instance_id = null;
    await writeFile(batch.path, kind === 'canonical' ? JSON.stringify(doc, null, 2) : canonicalJson(doc) + '\n');
  }
  const body = await readFile(batch.path);
  await expect(spool.listFinalizedPending()).rejects.toThrow();
  expect(await readFile(batch.path)).toEqual(body);
});

it('absent pair, valid pair, orphan metadata and staging remnants recover safely', async () => {
  const root = await mkdtemp(path.join(tmpdir(), 'wave-b-states-'));
  const spool = new SpoolStore(root, 32, 1024 * 1024);
  expect(await spool.listFinalizedPending()).toEqual([]);
  const batch = await spool.finalize([trade()], 'trades:test', 'producer:test', 'release:test');
  expect(await spool.listFinalizedPending()).toEqual([batch]);
  const temporary = path.join(spool.pendingRoot, 'owned-crash.tmp'); await writeFile(temporary, 'partial');
  expect(await spool.recoverPartials()).toEqual([temporary]);
  expect(await spool.listFinalizedPending()).toEqual([batch]);
  await unlink(batch.path);
  expect(await spool.recoverOrphanMetadata()).toEqual([batch.metadata_path]);
  expect(await spool.listFinalizedPending()).toEqual([]);
});
