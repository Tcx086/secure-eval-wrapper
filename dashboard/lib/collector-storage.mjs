import { readFileSync, realpathSync, statSync, statfsSync } from 'node:fs';
import { freshness } from './display.mjs';
import { observerStorage } from './host-observation.mjs';

const bytes = value => Number.isSafeInteger(value) && value >= 0;
const decode = value => value.replace(/\\(040|011|012|134)/g, (_, octal) => String.fromCharCode(parseInt(octal, 8)));

// This is a read-only observation, not Runtime storage admission or certification.
export function sampleStorage(config, io = { readFileSync, realpathSync, statSync, statfsSync }) {
  if (!config?.hot_root || !/^[a-zA-Z0-9-]+$/.test(config.hot_uuid ?? '') || !config.hot_fstype) throw Error('STORAGE_IDENTITY_NOT_CONFIGURED');
  const root = config.hot_root;
  if (root === '/' || !root.startsWith('/') || io.realpathSync(root) !== root) throw Error('INVALID_HOT_MOUNT_PATH');
  const identity = () => {
    const table = io.readFileSync('/proc/self/mountinfo', 'utf8');
    if (table.length > 256 * 1024) throw Error('MOUNT_TABLE_LIMIT');
    const matches = table.trim().split('\n').map(line => line.split(' ')).filter(fields => decode(fields[4] ?? '') === root);
    if (matches.length !== 1) throw Error('HOT_MOUNT_NOT_FOUND');
    const fields = matches[0], separator = fields.indexOf('-');
    const device = io.statSync(`/dev/disk/by-uuid/${config.hot_uuid}`), mounted = io.statSync(root);
    if (fields[3] !== '/' || fields[separator + 1] !== config.hot_fstype || !device.isBlockDevice() || device.rdev !== mounted.dev) throw Error('HOT_MOUNT_IDENTITY_MISMATCH');
    return `${fields[0]}:${fields[2]}:${config.hot_uuid}:${root}`;
  };
  const before = identity(), s = io.statfsSync(root);
  if (identity() !== before) throw Error('HOT_MOUNT_CHANGED');
  const total = s.blocks * s.bsize, free = s.bfree * s.bsize, available = s.bavail * s.bsize;
  if (![total, free, available].every(bytes) || total === 0 || available > free || free > total) throw Error('INVALID_FILESYSTEM_CAPACITY');
  return { identity: before, mount: root, uuid: config.hot_uuid, fstype: config.hot_fstype,
    total_bytes: total, used_bytes: total - free, free_bytes: available, available_bytes: available,
    reserved_bytes: free - available, utilization_percent: (total - free) / total * 100 };
}

export function createStorageObservation(sample = sampleStorage) {
  let cached, at = -Infinity, identity, samples = [];
  return (config, host, now, observer) => {
    if (observer !== undefined || !cached || now - at >= 30000 || now < at) {
      at = now;
      try {
        if (observer !== undefined) {
          cached = observerStorage(config, observer, now);
        } else {
          const current = sample(config);
          if (identity !== current.identity || now < (samples.at(-1)?.at ?? 0)) samples = [];
          identity = current.identity;
          if (!samples.length || now - samples.at(-1).at >= 300000) samples.push({ at: now, used: current.used_bytes });
          samples = samples.filter(s => now - s.at <= 25 * 3600000).slice(-301);
          const baseline = samples.findLast(s => s.at <= now - 86400000 && now - s.at <= 86700000);
          cached = { ...current, state: 'AVAILABLE', observed_at: new Date(now).toISOString(), reason: null,
            growth_24h_bytes: baseline ? current.used_bytes - baseline.used : null,
            growth_interval_ms: baseline ? now - baseline.at : null };
        }
      } catch (error) {
        cached = { state: 'UNKNOWN', reason: error.message, observed_at: null, total_bytes: null, used_bytes: null,
          free_bytes: null, available_bytes: null, utilization_percent: null, growth_24h_bytes: null, growth_interval_ms: null };
      }
    }
    const hostMatches = config && host?.mount?.uuid === config.hot_uuid && host?.mount?.fstype === config.hot_fstype;
    const hostFresh = freshness(host?.at, now, 150000).state === 'FRESH';
    const temperature = hostMatches && hostFresh ? host?.devices?.find(d => d.name === 'lexar')?.temperature_c : null;
    const footprints = cached.footprints;
    return { ...cached, scope: observer !== undefined ? 'Independent read-only observer verifies exact mount / UUID / filesystem before statvfs' : 'Verified configured hot filesystem on Dashboard host; no run-root fallback',
      temperature_c: Number.isFinite(temperature) ? temperature : null,
      temperature_reason: Number.isFinite(temperature) ? null : 'Fresh monitor sample with matching mount identity and Lexar temperature required',
      factual_root_usage: footprints?.factual?.allocated_bytes ?? null, staging_root_usage: footprints?.staging?.allocated_bytes ?? null,
      publication_root_usage: footprints?.published?.allocated_bytes ?? null,
      footprint_samples: footprints ? Object.fromEntries(Object.entries(footprints).map(([label, f]) => [label, f?.at ?? null])) : null,
      footprint_reason: footprints ? 'Allocated directory space at the last sample, refreshed up to every 15 minutes. Concurrent writes can change totals.' : 'No bounded directory-size inventory is emitted; no recursive scans are performed',
      growth_reason: cached.growth_24h_bytes == null ? observer !== undefined ? `Collecting a verified 24-hour baseline since ${cached.history_started_at ?? 'the first valid sample'}; persistent observer history survives Dashboard restarts.` : 'Requires same-mount samples spanning 24 hours (up to 5 minutes tolerance); history resets with Dashboard' : 'Filesystem used-byte delta; includes all writers and deletions, not Collector throughput' };
  };
}
