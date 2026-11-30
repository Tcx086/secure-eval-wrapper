import { opendirSync } from 'node:fs';
import { join } from 'node:path';
import { createArtifactReader } from './microstructure-readers.mjs';
import { freshness, pick } from './display.mjs';

export const PUBLICATION_VERSION = 'certified-dataset-interface-v1';
export function readPublication(reader, root, now) {
  const marker = reader.read(root, 'PUBLISHED.json');
  const manifest = reader.read(root, 'manifests/dataset.json', { limit: 2 * 1024 * 1024 });
  const p = marker.data, m = manifest.data;
  if (!p || !m) return { state: 'UNKNOWN', error: marker.error ?? manifest.error };
  if (p.interface_version !== PUBLICATION_VERSION || m.interface_version !== PUBLICATION_VERSION || p.state !== 'PUBLISHED'
    || !/^[a-f0-9]{64}$/.test(p.publication_id) || !Array.isArray(m.members) || m.members.length > 8192
    || !Array.isArray(m.segments) || m.segments.length > 4096 || !Array.isArray(m.datasets)) return { state: 'INVALID', error: 'PUBLICATION_SCHEMA_OR_LIMIT' };
  if (p.manifest !== 'manifests/dataset.json' || p.sha256 !== manifest.sha256 || p.bytes !== manifest.size) return { state: 'INVALID', error: 'PUBLICATION_METADATA_MISMATCH' };
  const segments = m.segments;
  const starts = segments.map(s => s.start_ms).filter(Number.isFinite), ends = segments.map(s => s.end_ms).filter(Number.isFinite);
  return { state: 'PUBLISHED', publication_id: p.publication_id, datasets: m.datasets.slice(0, 32).map(d => pick(d, ['dataset_id', 'generation'])),
    coverage_start: starts.length ? new Date(Math.min(...starts)).toISOString() : null,
    coverage_end: ends.length ? new Date(Math.max(...ends)).toISOString() : null,
    venues: [...new Set(segments.map(s => s.identity?.venue).filter(Boolean))].slice(0, 32),
    products: [...new Set(segments.map(s => s.identity?.product).filter(Boolean))].slice(0, 32),
    file_count: m.members.length + 2,
    bytes: m.members.every(s => Number.isSafeInteger(s.bytes) && s.bytes >= 0) ? m.members.reduce((n, s) => n + s.bytes, marker.size + manifest.size) : null,
    certification_state: 'PUBLISHED_CERTIFIED_INTERFACE_CLAIM', research_admission_state: 'REQUIRES_PORTABLE_VERIFICATION',
    portable_verification: 'UNKNOWN', publication_time: null,
    freshness: freshness(marker.mtime, now, 86400000, 'PUBLISHED.json file mtime; NOT publication time'),
    coverage_freshness: freshness(ends.length ? Math.max(...ends) : null, now, 86400000, 'certified coverage end'),
    last_publication_failure: null };
}
export function createPublicationIndex(root, now = Date.now) {
  const reader = createArtifactReader();
  let cache, builtAt = -Infinity;
  return { build() {
    if (cache && now() - builtAt < 30000) return cache;
    builtAt = now();
    if (!root) return cache = { state: 'NOT_CONFIGURED', publications: [] };
    let dir;
    try {
      dir = opendirSync(root);
      const names = [];
      let seen = 0;
      for (let entry = dir.readSync(); entry; entry = dir.readSync()) {
        if (++seen > 128) return cache = { state: 'LIMIT_EXCEEDED', publications: [] };
        if (entry.isDirectory() && /^[a-f0-9]{64}$/.test(entry.name)) names.push(entry.name);
      }
      const publications = [], initialBytes = reader.metrics.bytes_read;
      for (const name of names) {
        if (reader.metrics.bytes_read - initialBytes >= 8 * 1024 * 1024) return cache = { state: 'LIMIT_EXCEEDED', publications: [] };
        publications.push(readPublication(reader, join(root, name), now()));
      }
      publications.sort((a, b) => (b.freshness?.timestamp ?? '').localeCompare(a.freshness?.timestamp ?? ''));
      return cache = { state: publications.length ? 'AVAILABLE' : 'EMPTY', latest_basis: 'PUBLISHED.json file mtime', publications };
    } catch { return cache = { state: 'UNKNOWN', publications: [] }; }
    finally { dir?.closeSync(); }
  } };
}
