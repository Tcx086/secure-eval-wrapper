import { mkdir, open, opendir, rename, stat, unlink } from 'node:fs/promises';
import { randomUUID } from 'node:crypto';
import path from 'node:path';

/** Optional raw sidecar to the existing poll; bounded independently of native output. */
export async function saveFundingEvidence(root: string, raw: string, received: string) {
  if (Buffer.byteLength(raw) > 1024 * 1024) throw new Error('FUNDING_RESPONSE_CAPACITY');
  const pending = path.resolve(root, 'hyperliquid/spool/pending');
  await mkdir(pending, { recursive: true });
  let count = 0, bytes = 0;
  const directory = await opendir(pending);
  for await (const entry of directory) {
    if (!entry.name.endsWith('.json') && !entry.name.endsWith('.tmp')) continue;
    count++;
    try { bytes += (await stat(path.join(pending, entry.name))).size; }
    catch (error) { if ((error as NodeJS.ErrnoException).code !== 'ENOENT') throw error; }
    if (count >= 1024 || bytes + 4 * 1024 * 1024 > 64 * 1024 * 1024) throw new Error('FUNDING_SPOOL_CAPACITY');
  }
  const id = randomUUID(), target = path.join(pending, `${Date.parse(received)}-${id}.json`), temporary = target + '.tmp';
  const handle = await open(temporary, 'wx');
  try {
    await handle.writeFile(JSON.stringify({ schema_version: 'funding-spool-v1', envelopes: [{
      venue: 'hyperliquid', source_channel: 'info/metaAndAssetCtxs', source_method: 'REST_POLL',
      raw_payload: raw, received_time: Date.parse(received), capture_session: id, message_ordinal: '1'
    }] }));
    await handle.sync();
  } finally { await handle.close(); }
  try { await rename(temporary, target); }
  catch (error) { await unlink(temporary); throw error; }
  if (process.platform !== 'win32') {
    const parent = await open(pending, 'r');
    try { await parent.sync(); } finally { await parent.close(); }
  }
}

export async function fundingSidecarStatus(root: string, received: string, error: string | null) {
  const target = path.resolve(root, 'hyperliquid/sidecar-status.json');
  await mkdir(path.dirname(target), { recursive: true });
  const temporary = `${target}.${randomUUID()}.tmp`;
  const handle = await open(temporary, 'wx');
  try { await handle.writeFile(JSON.stringify({ received_time_ms: Date.parse(received), error })); await handle.sync(); }
  finally { await handle.close(); }
  await rename(temporary, target);
}
