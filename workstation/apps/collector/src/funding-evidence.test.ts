import { expect, it } from 'vitest';
import { mkdtemp, readFile, readdir } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { saveFundingEvidence } from './funding-evidence';
import { pollHyperliquid } from './specialized-public-feed';

const raw = JSON.stringify([{ universe: [{ name: 'BTC' }, { name: 'ETH' }] }, [
  { funding: '-0.000000000000000001', openInterest: '10', premium: '0', markPx: '10', oraclePx: '10' },
  { funding: '0', openInterest: '10', premium: '0', markPx: '10', oraclePx: '10' }
]]);

it('preserves raw decimal strings from the existing poll without another API request', async () => {
  const root = await mkdtemp(path.join(tmpdir(), 'funding-sidecar-'));
  let requests = 0; const facts: unknown[] = [];
  await pollHyperliquid({ scheduledBoundary: '2026-10-10T00:00:00Z', emit: f => facts.push(f), timeoutMs: 1000,
    signal: new AbortController().signal, now: () => 1791590400010,
    fetch: (async () => { requests++; return new Response(raw); }) as typeof fetch,
    fundingEvidence: (body, received) => saveFundingEvidence(root, body, received) });
  expect(requests).toBe(1); expect(facts).toHaveLength(2);
  const pending = path.join(root, 'hyperliquid/spool/pending');
  const files = await readdir(pending); expect(files).toHaveLength(1);
  const document = JSON.parse(await readFile(path.join(pending, files[0]!), 'utf8'));
  expect(document.envelopes[0].raw_payload).toBe(raw);
  expect(document.envelopes[0].received_time).toBe(1791590400010);
  expect(document.envelopes[0].source_channel).toBe('info/metaAndAssetCtxs');
});

it('bounds the sidecar response and emits native market_state before sidecar failure', async () => {
  await expect(saveFundingEvidence('unused', 'x'.repeat(1024 * 1024 + 1), '2026-10-10T00:00:00Z')).rejects.toThrow('CAPACITY');
  const facts: unknown[] = [];
  await expect(pollHyperliquid({ scheduledBoundary: '2026-10-10T00:00:00Z', emit: f => facts.push(f), timeoutMs: 1000,
    signal: new AbortController().signal, fetch: (async () => new Response(raw)) as typeof fetch,
    fundingEvidence: async () => { throw new Error('disk failure'); } })).rejects.toThrow('disk failure');
  expect(facts).toHaveLength(2);
});
