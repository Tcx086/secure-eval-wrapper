import { heartbeat } from '../contract.mjs';
export const NOW = Date.parse('2026-10-07T12:00:00.000Z');
export function sample(time = NOW, changes = {}, id = `hb-${time}`) {
  return heartbeat({ schema_version: 'collector-health-v1', collector_id: 'laptop-1', generated_at: new Date(time).toISOString(),
    service_state: 'ONLINE', run_id: 'synthetic-run', last_market_available_time: new Date(time).toISOString(),
    last_persisted_time: null, last_certified_time: null, last_published_time: null, spool_depth: 0, certification_debt: 0,
    disk_free_bytes: 100000, clock_state: 'UNKNOWN', restart_count: 0, overall_state: 'HEALTHY',
    last_market_observation_time: null, process_observed_at: null, snapshot_authority: 'OBSERVABILITY_ONLY',
    heartbeat_reporting: 'ENABLED', ...changes }, 'laptop-1', id);
}
export const TOKEN = 'synthetic-test-token-not-a-secret';
export async function listen(server, t) {
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  t?.after(() => new Promise(resolve => { server.close(resolve); server.closeAllConnections(); }));
  return `http://127.0.0.1:${server.address().port}`;
}
