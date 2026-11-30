import { execFile } from 'node:child_process';
import { promisify } from 'node:util';
import { fileURLToPath } from 'node:url';
import { resolve } from 'node:path';
import { createCollectorModel } from '../dashboard/lib/collector-model.mjs';
import { heartbeat, positive, validId } from './contract.mjs';
import { endpoint, requireToken, requestJson } from './http.mjs';

const execute = promisify(execFile);
export async function observeService(health, unit, run = execute) {
  if (!unit) return health;
  if (!/^[A-Za-z0-9_.@-]+\.service$/.test(unit)) throw new Error('INVALID_SERVICE_UNIT');
  try {
    const { stdout } = await run('systemctl', ['show', unit, '--property=LoadState,ActiveState,NRestarts'], { timeout: 1000, maxBuffer: 4096 });
    const properties = Object.fromEntries(stdout.trim().split('\n').map(line => line.trim().split('=')));
    const state = properties.LoadState !== 'loaded' ? 'UNKNOWN' : properties.ActiveState === 'failed' ? 'FAILED'
      : properties.ActiveState === 'inactive' ? 'STOPPED' : properties.ActiveState === 'active' ? 'ONLINE' : 'UNKNOWN';
    const restarts = /^\d+$/.test(properties.NRestarts ?? '') ? Number(properties.NRestarts) : null;
    return { ...health, service_state: state, restart_count: Number.isSafeInteger(restarts) ? restarts : null };
  } catch { return { ...health, service_state: 'UNKNOWN', restart_count: null }; }
}
// HeartbeatReporter owns no lifecycle handle, capture callback, lock, or write path.
export class HeartbeatReporter {
  constructor({ enabled = false, url, token, collectorId = 'local-collector', intervalMs = 300000,
    connectMs = 2000, timeoutMs = 5000, includeLaneDetails = false, snapshot, transport = requestJson, log = item => console.error(JSON.stringify(item)) } = {}) {
    this.enabled = enabled; this.snapshot = snapshot; this.transport = transport; this.log = log;
    this.collectorId = collectorId; this.intervalMs = intervalMs; this.connectMs = connectMs; this.timeoutMs = timeoutMs;
    this.includeLaneDetails = includeLaneDetails;
    this.busy = false; this.timer = null; this.stopped = true;
    this.telemetry = { state: enabled ? 'UNKNOWN' : 'NOT_CONFIGURED', successes: 0, failures: 0 };
    if (enabled) {
      this.url = endpoint(url); this.token = requireToken(token);
      if (!validId(collectorId) || typeof snapshot !== 'function') throw new Error('INVALID_REPORTER_CONFIGURATION');
      positive(intervalMs, 300000, 'INTERVAL'); positive(connectMs, 2000, 'CONNECT_TIMEOUT', 60000);
      positive(timeoutMs, 5000, 'REQUEST_TIMEOUT', 60000);
    }
  }
  async tick() {
    if (!this.enabled || this.busy) return;
    this.busy = true;
    try {
      const health = await this.snapshot();
      const body = heartbeat({ ...health, heartbeat_reporting: this.telemetry.state === 'DEGRADED' ? 'DEGRADED' : 'ENABLED' }, this.collectorId);
      // Optional V1 extensions require an explicitly upgraded receiver.
      if (!this.includeLaneDetails) delete body.health.required_lanes;
      await this.transport(this.url, { method: 'POST', token: this.token, body, connectMs: this.connectMs, timeoutMs: this.timeoutMs });
      this.telemetry.successes++; this.telemetry.state = 'HEALTHY';
    } catch {
      this.telemetry.failures++; this.telemetry.state = 'DEGRADED';
      // Never log URLs, tokens, bodies or raw network errors.
      try { this.log({ namespace: 'operational-monitoring-v1', event: 'HEARTBEAT_REPORT_FAILED', failures: this.telemetry.failures }); } catch { /* log failure is also isolated */ }
    } finally { this.busy = false; }
  }
  start() {
    if (!this.enabled || !this.stopped) return;
    this.stopped = false;
    const cycle = async () => {
      await this.tick();
      if (!this.stopped) this.timer = setTimeout(cycle, this.intervalMs);
    };
    void cycle();
  }
  stop() { this.stopped = true; clearTimeout(this.timer); }
}
export function reporterFromEnvironment(env = process.env) {
  if (env.COLLECTOR_HEARTBEAT_ENABLED !== 'true') return new HeartbeatReporter();
  const model = createCollectorModel({ collectorId: env.COLLECTOR_ID ?? 'local-collector', runRoot: env.MICROSTRUCTURE_RUN_ROOT,
    stateRoot: env.DASHBOARD_STATE_ROOT, lifecycleRoot: env.COLLECTOR_LIFECYCLE_ROOT, publicationRoot: env.COLLECTOR_PUBLICATION_ROOT });
  return new HeartbeatReporter({ enabled: true, url: env.COLLECTOR_HEARTBEAT_URL, token: env.COLLECTOR_HEARTBEAT_TOKEN,
    collectorId: env.COLLECTOR_ID ?? 'local-collector', intervalMs: positive(env.COLLECTOR_HEARTBEAT_INTERVAL_MS, 300000, 'INTERVAL'),
    connectMs: positive(env.COLLECTOR_HEARTBEAT_CONNECT_MS, 2000, 'CONNECT_TIMEOUT', 60000),
    timeoutMs: positive(env.COLLECTOR_HEARTBEAT_TIMEOUT_MS, 5000, 'REQUEST_TIMEOUT', 60000),
    includeLaneDetails: env.COLLECTOR_HEARTBEAT_LANE_DETAILS === 'true',
    snapshot: () => observeService(model.build().health, env.COLLECTOR_SERVICE_UNIT) });
}
if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  try {
    const reporter = reporterFromEnvironment(); reporter.start();
    for (const signal of ['SIGINT', 'SIGTERM']) process.once(signal, () => reporter.stop());
  } catch { console.error('HEARTBEAT_REPORTER_CONFIGURATION_FAILED'); process.exitCode = 1; }
}
