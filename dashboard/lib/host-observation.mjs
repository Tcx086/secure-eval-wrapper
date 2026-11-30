import { freshness } from './display.mjs';

const number = (value, min = 0, max = Number.MAX_SAFE_INTEGER) => Number.isFinite(value) && value >= min && value <= max ? value : null;
const boolean = value => typeof value === 'boolean' ? value : null;

// Projection only. The privileged observer has no capture lifecycle authority;
// the HTTP process reads a bounded, explicitly configured receipt.
export function projectHostObservation(receipt, now) {
  const valid = receipt?.schema_version === 'dashboard-host-observation-v1' && receipt.authority === 'READ_ONLY_HOST_OBSERVATION';
  const observation = freshness(valid ? receipt.at : null, now, 90000, 'independent Dashboard host observer');
  const fresh = valid && observation.state === 'FRESH';
  const cpuObservation = freshness(valid ? receipt.cpu?.at : null, now, 45000, 'existing independent campaign guard sample');
  const cpu = fresh && cpuObservation.state === 'FRESH' ? receipt.cpu : {};
  const memory = fresh ? receipt.memory : null;
  const total = number(memory?.total_bytes), available = number(memory?.available_bytes);
  const memoryValid = total > 0 && available !== null && available <= total;
  return { observation, cpu_observation: cpuObservation,
    cpu: { usage_percent: number(cpu.usage_percent, 0, 100), package_c: number(cpu.package_c, -30, 150),
      package_power_w: number(cpu.package_power_w, 0, 1000), thermal_active: boolean(cpu.thermal_active),
      new_throttling: boolean(cpu.new_throttling) },
    memory: memoryValid ? { total_bytes: total, available_bytes: available, used_bytes: total - available,
      used_percent: (total - available) / total * 100 } : null,
    ac_online: fresh ? boolean(receipt.ac_online) : null,
    network: fresh && Array.isArray(receipt.network) ? receipt.network.slice(0, 32)
      .filter(n => /^[A-Za-z0-9_.:-]{1,64}$/.test(n.name) && ['Ethernet', 'Wi-Fi'].includes(n.kind) && ['up', 'down', 'unknown', 'dormant', 'lowerlayerdown', 'notpresent', 'testing'].includes(n.state))
      .map(({ name, kind, state }) => ({ name, kind, state })) : [],
    clock: { source: fresh && ['chrony tracking', 'kernel NTP synchronization'].includes(receipt.clock?.source) ? receipt.clock.source : 'UNKNOWN',
      state: fresh && ['SYNCED', 'UNSYNCED'].includes(receipt.clock?.state) ? receipt.clock.state : 'UNKNOWN',
      offset_seconds: fresh ? number(receipt.clock?.offset_seconds, -86400, 86400) : null },
    heartbeat_reporter: { state: fresh && ['ACTIVE', 'INACTIVE', 'FAILED', 'ACTIVATING', 'DEACTIVATING'].includes(receipt.heartbeat_reporter?.state) ? receipt.heartbeat_reporter.state : 'UNKNOWN',
      restarts: fresh ? number(receipt.heartbeat_reporter?.restarts) : null },
    errors: valid && Array.isArray(receipt.errors) ? receipt.errors.filter(e => typeof e === 'string' && /^[A-Z_]{1,80}$/.test(e)).slice(0, 16) : [] };
}

export function observerStorage(config, receipt, now) {
  const valid = receipt?.schema_version === 'dashboard-host-observation-v1' && receipt.authority === 'READ_ONLY_HOST_OBSERVATION';
  const s = receipt?.storage;
  if (!valid || freshness(receipt.at, now, 90000).state !== 'FRESH') throw Error('HOST_OBSERVER_UNAVAILABLE_OR_STALE');
  if (!config || s?.state !== 'AVAILABLE' || s.uuid !== config.hot_uuid || s.mount !== config.hot_root || s.fstype !== config.hot_fstype)
    throw Error('HOST_OBSERVER_STORAGE_IDENTITY_MISMATCH');
  const capacity = ['total_bytes', 'used_bytes', 'available_bytes', 'reserved_bytes'];
  if (capacity.some(k => !Number.isSafeInteger(s[k]) || s[k] < 0) || s.total_bytes <= 0
      || s.used_bytes + s.available_bytes + s.reserved_bytes !== s.total_bytes
      || freshness(s.observed_at, now, 90000).state !== 'FRESH') throw Error('HOST_OBSERVER_INVALID_CAPACITY');
  const footprints = {};
  for (const label of ['factual', 'staging', 'published']) {
    const f = receipt.footprints?.[label];
    footprints[label] = f?.state === 'AVAILABLE' && Number.isSafeInteger(f.allocated_bytes) && f.allocated_bytes >= 0
      && freshness(f.at, now, 1800000).state === 'FRESH' ? { allocated_bytes: f.allocated_bytes, at: f.at } : null;
  }
  const growthValid = Number.isSafeInteger(s.growth_24h_bytes) && Number.isSafeInteger(s.growth_interval_ms)
    && s.growth_interval_ms >= 86400000 && s.growth_interval_ms <= 86700000;
  return { state: 'AVAILABLE', reason: null, mount: s.mount, uuid: s.uuid, fstype: s.fstype,
    observed_at: s.observed_at, total_bytes: s.total_bytes, used_bytes: s.used_bytes,
    free_bytes: s.available_bytes, available_bytes: s.available_bytes, reserved_bytes: s.reserved_bytes,
    utilization_percent: s.used_bytes / s.total_bytes * 100,
    growth_24h_bytes: growthValid ? s.growth_24h_bytes : null, growth_interval_ms: growthValid ? s.growth_interval_ms : null,
    history_started_at: typeof s.history_started_at === 'string' ? s.history_started_at : null, footprints };
}
