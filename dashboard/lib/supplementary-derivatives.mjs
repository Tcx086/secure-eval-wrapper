import { lstatSync, readFileSync, realpathSync } from 'node:fs';
import { dirname, join, resolve } from 'node:path';

const ids = { binance: ['binance-oi-BTCUSDT', 'binance-oi-ETHUSDT', 'binance-funding'], okx: ['okx-oi', 'okx-funding'] };
export function supplementaryProjection(snapshot, now, configured = false) {
  const valid = snapshot?.schema_version === 'supplementary-derivatives-status-v1'
    && Number.isFinite(snapshot.observed_at_ms) && ['RUNNING', 'STOPPED', 'STOPPED_WITH_ERRORS'].includes(snapshot.state)
    && snapshot.sources && Object.keys(snapshot.sources).length <= 5;
  const fresh = valid && now >= snapshot.observed_at_ms && now - snapshot.observed_at_ms <= 30000;
  const stopped = valid && snapshot.state.startsWith('STOPPED');
  const lanes = ['binance', 'okx'].flatMap(venue => ['BTCUSDT', 'ETHUSDT'].flatMap(symbol => ['OPEN_INTEREST', 'FUNDING'].map(stream => {
    const id = stream === 'FUNDING' ? `${venue}-funding` : venue === 'binance' ? `binance-oi-${symbol}` : 'okx-oi';
    const s = valid && ids[venue].includes(id) ? snapshot.sources[id] : null;
    const last = s?.instrument_freshness?.[symbol], landed = s?.landed_instruments?.[symbol];
    const age = Number.isFinite(last) ? now - last : null;
    const state = stopped ? 'STOPPED' : !fresh ? valid ? 'STALE' : configured ? 'NOT_STARTED' : 'NOT_CONFIGURED'
      : !s ? 'UNKNOWN' : s.state === 'TERMINAL' ? 'FAILED' : age === null ? 'AWAITING_DATA' : age < 0 ? 'CLOCK_SKEW' : age > 180000 ? 'STALE' : stream === 'OPEN_INTEREST' && venue === 'binance' ? 'POLLING_OK' : 'LIVE';
    return { venue, symbol, stream, state, received: s?.instrument_updates?.[symbol] ?? null,
      persisted: s ? landed?.rows ?? 0 : null, received_at: last ?? null,
      durable_write_at: landed?.durable_write_time ?? null, error: s?.terminal_reason ?? s?.last_error ?? null,
      oi_unit: stream === 'OPEN_INTEREST' ? venue === 'okx' ? 'CONTRACT; separate base quantity and USD value' : 'UNKNOWN native unit; no conversion' : null };
  })));
  return { state: valid ? snapshot.state : configured ? 'NOT_STARTED' : 'NOT_CONFIGURED',
    observed_at_ms: valid ? snapshot.observed_at_ms : null, runtime_instance_id: valid ? snapshot.runtime_instance_id : null,
    count_scope: 'SUPPLEMENTARY_PROCESS', native_certification_authority: false,
    funding_observation_type: 'LIVE_FUNDING_OBSERVATION', settled_funding_collected: false, lanes };
}

export function readSupplementary(configPath, now) {
  if (!configPath) return supplementaryProjection(null, now);
  try {
    const file = resolve(configPath);
    for (let p = file;; p = dirname(p)) {
      const info = lstatSync(p);
      if (info.isSymbolicLink() || info.uid !== 0 || info.mode & 0o022) throw new Error('Untrusted supplementary config');
      if (dirname(p) === p) break;
    }
    if (lstatSync(file).size > 16384) throw new Error('Oversized supplementary config');
    const config = JSON.parse(readFileSync(file, 'utf8'));
    if (!/^\/srv\/microstructure\/hot\/supplementary-derivatives-v1\/sessions\/[A-Za-z0-9._-]+\/published$/.test(config.root)
        || realpathSync(config.root) !== config.root) throw new Error('Invalid supplementary root');
    const status = join(config.root, 'status.json');
    if (lstatSync(status).size > 131072 || realpathSync(status) !== status) throw new Error('Invalid supplementary status');
    return supplementaryProjection(JSON.parse(readFileSync(status, 'utf8')), now, true);
  } catch (error) {
    return { ...supplementaryProjection(null, now, true), reason: error.code === 'ENOENT' ? 'No supplementary process snapshot yet' : 'Supplementary observation unavailable' };
  }
}
