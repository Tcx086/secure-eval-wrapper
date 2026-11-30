import { openSync, closeSync, fstatSync, readSync, realpathSync, statSync, opendirSync } from 'node:fs';
import { relative, join } from 'node:path';
import { whitelistedPath } from './readers.mjs';
import { createHash } from 'node:crypto';

export const TAIL_BYTES = 256 * 1024;
// Seven days of canonical hourly identities exceed the ordinary artifact cap.
// Keep the larger finite allowance exclusive to the immutable native contract.
export const V2_CONTRACT_BYTES = 2 * 1024 * 1024;

export function createArtifactReader() {
  const cache = new Map();
  const metrics = { bytes_read: 0, opens: 0, closes: 0, cache_entries: 0 };
  function read(root, name, { tail = false, limit = name === 'v2-run-contract.json' ? V2_CONTRACT_BYTES : TAIL_BYTES, records = 0, history = 0, array = false, project = value => value } = {}) {
    let fd;
    try {
      const filename = whitelistedPath(root, name);
      const actual = realpathSync(filename);
      whitelistedPath(realpathSync(root), relative(realpathSync(root), actual));
      const stat = statSync(actual);
      const key = `${actual}:${tail}:${limit}:${records}:${history}:${array}`;
      const identity = `${stat.ino}:${stat.size}:${stat.mtimeMs}:${stat.ctimeMs}`;
      if (cache.get(key)?.identity === identity) return cache.get(key).value;
      if (!stat.isFile() || (!tail && stat.size > limit)) throw new Error('ARTIFACT_TOO_LARGE_OR_NOT_FILE');
      fd = openSync(actual, 'r'); metrics.opens++;
      const current = fstatSync(fd);
      if (!tail && current.size > limit) throw new Error('ARTIFACT_TOO_LARGE');
      const start = tail ? Math.max(0, current.size - limit) : 0;
      const buffer = Buffer.alloc(Math.min(current.size, limit));
      const bytes = readSync(fd, buffer, 0, buffer.length, start);
      metrics.bytes_read += bytes;
      let data;
      if (tail || records) {
        if (records && !bytes) return { available: true, data: [], mtime: current.mtime.toISOString(), size: 0, error: null };
        const content = buffer.subarray(0, bytes);
        const first = start ? content.indexOf(10) + 1 : 0;
        const last = content.lastIndexOf(10);
        if (last < first || (start && !first)) throw new Error('NO_COMPLETE_RECORD_IN_BOUNDED_TAIL');
        if (records && last !== bytes - 1) throw new Error('INCOMPLETE_JOURNAL');
        const lines = content.subarray(first, last).toString('utf8').split('\n');
        if (records) {
          if (lines.length > records) throw new Error('RECORD_LIMIT');
          data = lines.map(line => JSON.parse(line));
        }
        if (history) data = lines.slice(-history).flatMap(line => {
          try { const row = JSON.parse(line); return row && typeof row === 'object' && !Array.isArray(row) ? [row] : []; } catch { return []; }
        });
        for (let i = lines.length - 1; !records && !history && i >= 0; i--) {
          try { const value = JSON.parse(lines[i]); if (value && typeof value === 'object' && !Array.isArray(value)) { data = value; break; } } catch { /* incomplete/invalid trailing record */ }
        }
        if (!data) throw new Error('NO_COMPLETE_RECORD_IN_BOUNDED_TAIL');
      } else data = JSON.parse(buffer.subarray(0, bytes).toString('utf8'));
      if (!data || typeof data !== 'object' || (Array.isArray(data) && !array && !records && !history)) throw new Error('INVALID_ARTIFACT_OBJECT');
      const value = { available: true, data: project(data), mtime: current.mtime.toISOString(), size: current.size, error: null,
        sha256: tail ? null : createHash('sha256').update(buffer.subarray(0, bytes)).digest('hex') };
      if (cache.size >= 12 && !cache.has(key)) cache.delete(cache.keys().next().value);
      cache.set(key, { identity, value }); metrics.cache_entries = cache.size;
      return value;
    } catch (error) {
      return { available: false, data: null, mtime: null, size: null, error: error.code ?? error.message };
    } finally { if (fd !== undefined) { closeSync(fd); metrics.closes++; } }
  }
  return { read, metrics };
}

export function findLatestRun(stateRoot) {
  const base = join(stateRoot, 'microstructure-combined');
  let directory;
  let latest = null, modified = -Infinity;
  try {
    directory = opendirSync(base);
    let count = 0;
    for (let entry = directory.readSync(); entry; entry = directory.readSync()) {
      if (++count > 512) return null; // ponytail: pin --run-root when shallow discovery exceeds 512 entries.
      if (!entry.isDirectory()) continue;
      try {
        const filename = whitelistedPath(base, entry.name, 'run-contract.json');
        const time = statSync(filename).mtimeMs;
        if (time > modified) { modified = time; latest = join(base, entry.name); }
      } catch { /* incomplete run directory */ }
    }
  } catch { /* no runs yet */ } finally { directory?.closeSync(); }
  return latest;
}
