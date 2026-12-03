import { repoRoot } from "./production-paths.js";
import { randomUUID } from 'node:crypto';
import { mkdir, open, opendir, readFile, readdir, stat, unlink } from 'node:fs/promises';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { setImmediate as yieldTurn, setTimeout as delay } from 'node:timers/promises';
import { BoundedEventQueue } from './queue.js';
import { atomicWriteJson, atomicReplaceJson, readJson } from './fs-safe.js';
import { ProcessOwner } from './process-owner.js';
import { PythonBridge } from './python-bridge.js';

export interface PressureConfig {
  schema_version: 'liquidation-pressure-config-v1'; enabled: boolean;
  venues: Record<string, { liquidation: boolean; open_interest: boolean; derivative_state: boolean }>;
  instruments: string[]; queue_rows: number; queue_bytes: number; spool_bytes: number; spool_batches: number;
  landing_interval_ms: number; poll_interval_ms: number; request_timeout_ms: number; stale_after_ms: number;
  max_retries: number; root: string; python_path: string;
}
export interface Envelope {
  available_time: string; venue: string; source_channel: string; source_method: 'WS' | 'REST_POLL';
  source_cadence_ms: number | null; raw_payload: string; received_time: number; received_monotonic_ns: string;
  capture_session: string; message_ordinal: string; request_start_monotonic?: string; response_received_monotonic?: string;
  instrument_metadata?: Record<string, unknown>;
}
export interface Spec { id: string; venue: string; channel: string; cadence: number | null; url: string; subscription?: object; symbol?: string }
const SYMBOLS = ['BTCUSDT', 'ETHUSDT'];
export function sourceSpecs(c: PressureConfig): Spec[] {
  const output: Spec[] = [];
  for (const venue of ['binance', 'okx', 'bybit']) {
    const policy = c.venues[venue];
    if (!policy) continue;
    if (venue === 'binance') {
      for (const [channel, enabled, suffix, cadence] of [
        ['forceOrder', policy.liquidation, 'forceOrder', 1000],
        ['markPrice', policy.derivative_state, 'markPrice@1s', 1000]
      ] as const) if (enabled) output.push({ id: `${venue}-${channel}`, venue, channel, cadence,
        url: 'wss://fstream.binance.com/market/ws',
        subscription: { method: 'SUBSCRIBE', params: SYMBOLS.map(s => `${s.toLowerCase()}@${suffix}`), id: 1 } });
      if (policy.open_interest) for (const symbol of SYMBOLS) output.push({ id: `${venue}-oi-${symbol}`, venue,
        channel: 'openInterest', cadence: c.poll_interval_ms, symbol,
        url: `https://fapi.binance.com/fapi/v1/openInterest?symbol=${symbol}` });
    } else if (venue === 'okx') {
      if (policy.liquidation) output.push({ id: 'okx-liquidation', venue, channel: 'liquidation-orders', cadence: null,
        url: 'wss://ws.okx.com/ws/v5/public',
        subscription: { op: 'subscribe', args: [{ channel: 'liquidation-orders', instType: 'SWAP' }] } });
      if (policy.open_interest) output.push({ id: 'okx-oi', venue, channel: 'open-interest', cadence: 3000,
        url: 'wss://ws.okx.com/ws/v5/public', subscription: { op: 'subscribe',
          args: SYMBOLS.map(s => ({ channel: 'open-interest', instId: `${s.slice(0, -4)}-USDT-SWAP` })) } });
    } else {
      for (const [channel, enabled, cadence] of [['allLiquidation', policy.liquidation, 500],
        ['tickers', policy.open_interest || policy.derivative_state, 100]] as const)
        if (enabled) output.push({ id: `${venue}-${channel}`, venue, channel, cadence,
          url: 'wss://stream.bybit.com/v5/public/linear',
          subscription: { op: 'subscribe', args: SYMBOLS.map(s => `${channel}.${s}`), req_id: 'pressure-v1' } });
    }
  }
  return output;
}
export function validatePressureConfig(c: PressureConfig): void {
  if (c.schema_version !== 'liquidation-pressure-config-v1' || typeof c.enabled !== 'boolean'
    || JSON.stringify(c.instruments) !== JSON.stringify(SYMBOLS)) throw new Error('invalid pressure profile');
  for (const [key, value] of Object.entries(c.venues)) {
    if (!['binance', 'okx', 'bybit'].includes(key) || !value ||
      ['liquidation', 'open_interest', 'derivative_state'].some(k => typeof (value as any)[k] !== 'boolean'))
      throw new Error('invalid venue policy');
  }
  for (const k of ['queue_rows', 'queue_bytes', 'spool_bytes', 'spool_batches', 'landing_interval_ms',
    'poll_interval_ms', 'request_timeout_ms', 'stale_after_ms', 'max_retries'] as const)
    if (!Number.isSafeInteger(c[k]) || c[k] <= 0) throw new Error(`invalid ${k}`);
  if (c.poll_interval_ms < 5000 || c.request_timeout_ms > 60000 || c.max_retries > 24
    || c.queue_rows > 100000 || c.queue_bytes > 268435456 || c.spool_batches > 4096
    || c.spool_bytes < 16777216 || c.spool_bytes > 1073741824
    || c.landing_interval_ms > 300000 || c.stale_after_ms < c.poll_interval_ms)
    throw new Error('unsupported collection bounds');
  if (!c.root || !c.python_path) throw new Error('missing pressure paths');
}

export class PressureSource {
  readonly queue: BoundedEventQueue<Envelope>;
  readonly session = randomUUID();
  readonly controller = new AbortController();
  socket: WebSocket | undefined;
  metadata: Record<string, unknown> = {};
  stopped = false;
  private ordinal = 0;
  private pendingSubscriptions = new Set<string>();
  private connectedAt = 0;
  private lastTransport = 0;
  private draining = false;
  private lastPing = 0;
  private pingAt = 0;
  private awaitingPong = false;
  private nextAttempt = 0;
  private polling = false;
  private writerBusy = false;
  private closedSockets = new WeakSet<WebSocket>();
  readonly status = { state: 'STARTING', events_received: 0, facts_normalized: 0, normalization_rejections: 0,
    reconnects: 0, retry_count: 0, last_event_time: null as number | null, last_received_time: null as number | null,
    terminal_reason: null as string | null, last_error: null as string | null, heartbeat_delay: 0,
    spool_pending_rows: 0, spool_pending_bytes: 0, spool_pending_batches: 0, landing_latency: 0,
    spool_high_water_bytes: 0, spool_high_water_batches: 0, pending_normalized_rows: 0,
    pending_normalized_bytes: 0, factual_acked_rows: 0, transport_inputs_disposed: 0,
    duplicates: 0, backpressure_rejections: 0, transport_messages: 0, subscription_confirmed: false,
    transport_notices: 0, last_transport_notice: null as string | null,
    instrument_freshness: {} as Record<string, number>, instrument_updates: {} as Record<string, number>,
    metadata_status: 'NOT_APPLICABLE', source_staleness: null as number | null };
  readonly landedInstruments: Record<string, { rows: number; last_received_time: number; durable_write_time: number }> = {};
  constructor(readonly spec: Spec, readonly config: PressureConfig, readonly fetcher = fetch,
    readonly landingModule = 'backtest.discovery.data.liquidation_landing_v1') {
    this.queue = new BoundedEventQueue(config.queue_rows, config.queue_bytes);
  }
  get root() { return path.join(this.config.root, this.spec.id); }
  get pending() { return path.join(this.root, 'spool', 'pending'); }
  snapshot(now = Date.now()) {
    return { ...this.status, landed_instruments: this.landedInstruments, queue_rows: this.queue.depth, queue_bytes: this.queue.bytes,
      queue_high_water: this.queue.timing.high_water, max_drain_turn_ms: this.queue.timing.max_drain_turn_ms,
      source_staleness: this.status.last_received_time === null ? null : now - this.status.last_received_time,
      transport_staleness: this.lastTransport ? now - this.lastTransport : null,
      source_cadence_ms: this.spec.cadence, source_method: this.spec.symbol ? 'REST_POLL' : 'WS',
      per_instrument_age_ms: Object.fromEntries(Object.entries(this.status.instrument_freshness).map(([s,t]) => [s, now-t])) };
  }
  fail(reason: string, terminal = false, now = Date.now()) {
    if (this.stopped || this.status.state === 'TERMINAL') return;
    this.status.last_error = reason.slice(0, 300);
    this.status.retry_count++;
    this.status.subscription_confirmed = false;
    if (terminal || this.status.retry_count > this.config.max_retries) {
      this.status.state = 'TERMINAL'; this.status.terminal_reason = this.status.last_error;
    } else {
      this.status.state = 'RETRY_WAIT';
      this.nextAttempt = now + Math.min(60000, 1000 * 2 ** (this.status.retry_count - 1));
    }
    const ws = this.socket; this.socket = undefined;
    if (ws) { this.closedSockets.add(ws); ws.close(); }
  }
  // Opt-in continuous supplementary supervision only. Persistence/capacity and
  // normalization failures cannot be turned back into transport retries.
  retryTransport(now = Date.now()) {
    if (this.stopped || this.status.state !== 'TERMINAL' || !/^(WEBSOCKET_|SUBSCRIPTION_|HEARTBEAT_|TRANSPORT_STALE|REST_FAILURE:|HTTP_)/.test(this.status.terminal_reason ?? '')) return false;
    this.status.state = 'RETRY_WAIT'; this.status.retry_count = 0;
    this.status.terminal_reason = null; this.nextAttempt = now + 60000;
    return true;
  }
  capture(raw: string, received: number, mono: string, requestStart?: string) {
    if (this.stopped || this.status.state === 'TERMINAL') return;
    if (Buffer.byteLength(raw) > 1048576) { this.fail('MAX_MESSAGE_BYTES', true); return; }
    const env: Envelope = { available_time: new Date(received).toISOString(), venue: this.spec.venue,
      source_channel: this.spec.channel, source_method: this.spec.symbol ? 'REST_POLL' : 'WS',
      source_cadence_ms: this.spec.cadence, raw_payload: raw, received_time: received, received_monotonic_ns: mono,
      capture_session: this.session, message_ordinal: String(++this.ordinal) };
    if (requestStart) { env.request_start_monotonic = requestStart; env.response_received_monotonic = mono; }
    if (this.spec.venue === 'okx' && this.spec.channel === 'liquidation-orders') env.instrument_metadata = this.metadata;
    try {
      const result = this.queue.enqueue(env);
      this.status.events_received++;
      this.status.last_received_time = received;
      if (result === 'LANDING_BACKPRESSURE') this.fail('LANDING_BACKPRESSURE_PAUSED_WITH_GAP', true);
    } catch (error) {
      this.status.backpressure_rejections++;
      this.fail(String(error), true);
    }
  }
  onMessage(raw: string, received: number, mono: string) {
    this.lastTransport = received; this.status.transport_messages++;
    if (raw === 'pong') { this.awaitingPong = false; this.status.heartbeat_delay = Math.max(this.status.heartbeat_delay, received - this.pingAt); return; }
    let p: any;
    try { p = JSON.parse(raw); } catch { this.capture(raw, received, mono); return; }
    if (!p || typeof p !== 'object') { this.capture(raw, received, mono); return; }
    if (this.spec.venue === 'binance' && p.id === 2 && Array.isArray(p.result)) return;
    if (p.op === 'pong' || (p.op === 'ping' && p.success)) {
      this.awaitingPong = false; this.status.heartbeat_delay = Math.max(this.status.heartbeat_delay, received - this.pingAt); return;
    }
    // OKX migration notices are control messages, not failed subscriptions or facts.
    // Only the documented advisory is accepted; unknown codes remain fail-closed.
    if (this.spec.venue === 'okx' && p.event === 'notice' && p.code === '64010') {
      this.status.transport_notices++;
      this.status.last_transport_notice = JSON.stringify(p).slice(0, 300);
      return;
    }
    if (p.event === 'error' || p.success === false || (p.code !== undefined && p.code !== 0 && p.code !== '0')) { this.fail(`SUBSCRIPTION_ERROR:${JSON.stringify(p).slice(0, 200)}`); return; }
    if (this.spec.venue === 'binance' && p.id === 1 && p.result === null) this.pendingSubscriptions.clear();
    else if (this.spec.venue === 'okx' && p.event === 'subscribe') this.pendingSubscriptions.delete(JSON.stringify(p.arg));
    else if (this.spec.venue === 'bybit' && p.op === 'subscribe' && p.success === true && p.req_id === 'pressure-v1') this.pendingSubscriptions.clear();
    else {
      // Bybit may deliver the initial snapshot before the subscribe ACK. Preserve it;
      // the subscription deadline still requires explicit acknowledgement.
      this.capture(raw, received, mono);
      // Bounded per-instrument liveness diagnostics only; authoritative validation is in the writer.
      const items = this.spec.venue === 'binance' ? [p.o ?? p] : Array.isArray(p.data) ? p.data : [p.data];
      for (const item of items ?? []) {
        const native = item?.s ?? item?.symbol ?? item?.instId;
        const symbol = SYMBOLS.find(s => native === s || native === `${s.slice(0,-4)}-USDT-SWAP`);
        const oiSource = ['openInterest','open-interest','tickers'].includes(this.spec.channel);
        const hasOI = item?.openInterest !== undefined || item?.oi !== undefined;
        if (symbol && (!oiSource || hasOI)) {
          this.status.instrument_freshness[symbol] = received;
          this.status.instrument_updates[symbol] = (this.status.instrument_updates[symbol] ?? 0) + 1;
        }
        const event = this.spec.channel === 'markPrice' ? p.E : item?.T ?? item?.ts ?? item?.details?.[0]?.ts ?? p.E ?? p.ts;
        if (Number.isSafeInteger(Number(event))) this.status.last_event_time = Number(event);
      }
      return;
    }
    if (!this.pendingSubscriptions.size) { this.status.subscription_confirmed = true; this.status.state = 'LIVE'; }
  }
  connect(now: number) {
    this.status.state = 'CONNECTING'; this.connectedAt = now; this.lastTransport = now;
    this.lastPing = now; this.awaitingPong = false;
    if (this.status.retry_count) this.status.reconnects++;
    const subscription = this.spec.subscription as any;
    this.pendingSubscriptions = new Set(this.spec.venue === 'okx' ? subscription.args.map((a: object) => JSON.stringify(a)) : ['ack']);
    const ws = new WebSocket(this.spec.url); this.socket = ws;
    ws.onopen = () => { if (this.socket === ws && !this.stopped) { this.status.state = 'SUBSCRIBING'; ws.send(JSON.stringify(subscription)); } };
    ws.onmessage = (message) => {
      const received = Date.now(), mono = process.hrtime.bigint().toString(); // Earliest callback entry, before parsing/queueing.
      if (this.socket !== ws || this.stopped) return;
      if (typeof message.data !== 'string') { this.fail('UNSUPPORTED_BINARY_FRAME', true); return; }
      this.onMessage(message.data, received, mono);
    };
    ws.onerror = () => { if (this.socket === ws) this.fail('WEBSOCKET_ERROR'); };
    ws.onclose = () => { if (!this.closedSockets.has(ws) && this.socket === ws) this.fail('WEBSOCKET_CLOSED'); };
  }
  async pollOnce(now = Date.now()) {
    if (this.polling || this.stopped || this.status.state === 'TERMINAL') return;
    this.polling = true; this.status.state = 'POLLING';
    const started = process.hrtime.bigint().toString();
    try {
      const response = await this.fetcher(this.spec.url, { signal: AbortSignal.any([this.controller.signal, AbortSignal.timeout(this.config.request_timeout_ms)]) });
      if (!response.ok) {
        if (response.status === 429 || response.status === 418) {
          this.fail(`HTTP_${response.status}`);
          const retry = response.headers.get('retry-after');
          const wait = retry && /^\d+$/.test(retry) ? Number(retry) * 1000 : retry ? Date.parse(retry) - Date.now() : 60000;
          this.nextAttempt = Date.now() + Math.max(60000, Number.isFinite(wait) ? wait : 60000);
        } else this.fail(`HTTP_${response.status}`);
        return;
      }
      const raw = await response.text();
      const received = Date.now(), mono = process.hrtime.bigint().toString();
      if (this.stopped) return;
      this.capture(raw, received, mono, started);
      let valid = false;
      try { const p = JSON.parse(raw); valid = p.symbol === this.spec.symbol && typeof p.openInterest === 'string' && /^\d+(\.\d+)?$/.test(p.openInterest) && Number.isSafeInteger(p.time);
        if (valid) { this.status.last_event_time = p.time; this.status.instrument_freshness[p.symbol] = received;
          this.status.instrument_updates[p.symbol] = (this.status.instrument_updates[p.symbol] ?? 0) + 1; } } catch {}
      if (!valid) this.fail('MALFORMED_OI_RESPONSE');
      else if (this.status.state !== 'TERMINAL') { this.status.state = 'LIVE'; this.status.subscription_confirmed = true; }
    } catch (error) { if (!this.stopped) this.fail(`REST_FAILURE:${String(error)}`); }
    finally { this.polling = false; this.nextAttempt = Math.max(this.nextAttempt, now + this.config.poll_interval_ms); }
  }
  tick(now = Date.now()) {
    if (this.stopped || this.status.state === 'TERMINAL') return;
    if (this.spec.symbol) {
      if (now >= this.nextAttempt) void this.pollOnce(now);
      return;
    }
    if (!this.socket) { if (now >= this.nextAttempt) this.connect(now); return; }
    if (!this.status.subscription_confirmed && now - this.connectedAt > this.config.request_timeout_ms) { this.fail('SUBSCRIPTION_TIMEOUT'); return; }
    if (!this.status.subscription_confirmed) return;
    if (this.awaitingPong && now - this.pingAt > this.config.request_timeout_ms) { this.fail('HEARTBEAT_TIMEOUT'); return; }
    if (now - this.lastPing >= 20000 && this.socket.readyState === WebSocket.OPEN) {
      this.lastPing = now; this.pingAt = now;
      if (this.spec.venue === 'okx') { this.awaitingPong = true; this.socket.send('ping'); }
      else if (this.spec.venue === 'bybit') { this.awaitingPong = true; this.socket.send(JSON.stringify({ op: 'ping' })); }
      else this.socket.send(JSON.stringify({ method: 'LIST_SUBSCRIPTIONS', id: 2 }));
    }
    // Binance protocol ping/pong is handled by Node's native WebSocket; LIST_SUBSCRIPTIONS provides an observable liveness reply.
    if (now - this.lastTransport > this.config.stale_after_ms) this.fail('TRANSPORT_STALE');
    if (['markPrice','open-interest','tickers','funding-rate'].includes(this.spec.channel)) {
      const stale = SYMBOLS.some(symbol => now - (this.status.instrument_freshness[symbol] ?? this.connectedAt) > this.config.stale_after_ms);
      if (this.socket) this.status.state = stale ? 'STALE' : 'LIVE';
    }
  }
  async loadMetadata() {
    if (this.spec.venue !== 'okx' || this.spec.channel !== 'liquidation-orders') return;
    try {
      const response = await this.fetcher('https://www.okx.com/api/v5/public/instruments?instType=SWAP',
        { signal: AbortSignal.timeout(this.config.request_timeout_ms) });
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const p = await response.json() as any;
      if (p.code !== '0' || !Array.isArray(p.data)) throw new Error('invalid instrument metadata');
      for (const symbol of SYMBOLS) {
        const native = `${symbol.slice(0, -4)}-USDT-SWAP`;
        const meta = p.data.find((v: any) => v.instId === native && v.instType === 'SWAP');
        if (!meta) throw new Error(`missing ${native}`);
        this.metadata[native] = meta;
      }
      this.status.metadata_status = 'AVAILABLE';
    } catch (error) { this.status.metadata_status = `SOURCE_UNAVAILABLE:${String(error).slice(0, 150)}`; }
  }
  async recoverStats() {
    await mkdir(this.pending, { recursive: true });
    const names: string[] = [];
    for await (const entry of await opendir(this.pending)) {
      if (!entry.name.endsWith('.json')) continue;
      names.push(entry.name);
      if (names.length > this.config.spool_batches) throw new Error('SPOOL_CAPACITY_ON_RECOVERY');
    }
    this.status.spool_pending_batches = names.length;
    this.status.spool_pending_bytes = 0; this.status.spool_pending_rows = 0;
    if (names.length > this.config.spool_batches) throw new Error('SPOOL_CAPACITY_ON_RECOVERY');
    for (const name of names) {
      const size = (await stat(path.join(this.pending, name))).size;
      if (size > 4 * 1024 * 1024) throw new Error('SPOOL_FILE_CAPACITY_ON_RECOVERY');
      this.status.spool_pending_bytes += size;
      if (this.status.spool_pending_bytes > this.config.spool_bytes) throw new Error('SPOOL_BYTE_CAPACITY_ON_RECOVERY');
      const doc = await readJson<{ envelopes: Envelope[] }>(path.join(this.pending, name));
      if (!Array.isArray(doc.envelopes) || doc.envelopes.length > 256) throw new Error('SPOOL_ROW_CAPACITY_ON_RECOVERY');
      this.status.spool_pending_rows += doc.envelopes.length;
    }
    if (this.status.spool_pending_bytes > this.config.spool_bytes) throw new Error('SPOOL_BYTE_CAPACITY_ON_RECOVERY');
    this.status.spool_high_water_bytes = Math.max(this.status.spool_high_water_bytes, this.status.spool_pending_bytes);
    this.status.spool_high_water_batches = Math.max(this.status.spool_high_water_batches, this.status.spool_pending_batches);
  }
  async spool() {
    if (!this.queue.depth || this.writerBusy || this.draining) return;
    if (this.status.spool_pending_batches >= this.config.spool_batches
      || this.status.spool_pending_bytes + 4 * 1024 * 1024 > this.config.spool_bytes) {
      this.fail('SPOOL_CAPACITY', true); return;
    }
    this.draining = true;
    const envelopes = await this.queue.drainCooperatively(256, 2 * 1024 * 1024);
    const name = path.join(this.pending, `${String(envelopes[0]!.received_time)}-${this.session}-${envelopes[0]!.message_ordinal}.json`);
    try {
      const result = await atomicWriteJson(name, { schema_version: 'liquidation-pressure-spool-v1', envelopes });
      this.status.spool_pending_batches++; this.status.spool_pending_rows += envelopes.length;
      this.status.spool_pending_bytes += result.bytes;
      this.status.spool_high_water_bytes = Math.max(this.status.spool_high_water_bytes, this.status.spool_pending_bytes);
      this.status.spool_high_water_batches = Math.max(this.status.spool_high_water_batches, this.status.spool_pending_batches);
    } catch (error) {
      // Retain the unpersisted batch in the bounded queue and stop acquisition visibly.
      for (const env of envelopes) this.queue.enqueue(env);
      this.fail(`SPOOL_WRITE_FAILED:${String(error)}`, true);
      throw error;
    } finally { this.draining = false; }
  }
  async land(bridge: PythonBridge, finalize = true) {
    if (!this.status.spool_pending_batches || this.writerBusy || this.draining) return;
    // Leave one scheduling interval of headroom in smaller configured inboxes.
    finalize ||= this.status.spool_pending_batches + 64 >= this.config.spool_batches
      || this.status.spool_pending_bytes + 8 * 1024 * 1024 >= this.config.spool_bytes;
    const started = performance.now();
    this.writerBusy = true;
    try {
    const result = await bridge.runModule(this.landingModule,
      ['--root', this.root, '--pending', this.pending, ...(finalize ? [] : ['--rolling'])], this.spec.id, 120000, 'liquidation landing');
    this.status.landing_latency = Math.max(this.status.landing_latency, performance.now() - started);
    this.status.facts_normalized += Number(result.rows_written);
    this.status.normalization_rejections += Number(result.rejections);
    this.status.duplicates += Number(result.duplicates);
    this.status.pending_normalized_rows = Number(result.pending_normalized_rows ?? 0);
    this.status.pending_normalized_bytes = Number(result.pending_normalized_bytes ?? 0);
    this.status.factual_acked_rows += Number(result.factual_acked_rows);
    this.status.transport_inputs_disposed += Number(result.transport_inputs_disposed);
    for (const [native, lane] of Object.entries((result.landed_instruments ?? {}) as Record<string, { rows: number; last_received_time: number }>)) {
      const symbol = native.replace('-USDT-SWAP', 'USDT');
      const prior = this.landedInstruments[symbol];
      this.landedInstruments[symbol] = { rows: (prior?.rows ?? 0) + lane.rows,
        last_received_time: Math.max(prior?.last_received_time ?? 0, lane.last_received_time), durable_write_time: Date.now() };
    }
    if (result.rejections) this.fail('NORMALIZATION_REJECTIONS', true);
    await this.recoverStats();
    } finally { this.writerBusy = false; }
  }
  stop() { this.stopped = true; this.controller.abort(); const ws = this.socket; this.socket = undefined; if (ws) ws.close(); }
}

export async function runPressure(config: PressureConfig, durationMs: number) {
  validatePressureConfig(config);
  if (!config.enabled) return { enabled: false, sources: {} }; // No I/O, callbacks or core readiness changes.
  config = { ...config, root: path.resolve(config.root) };
  await mkdir(config.root, { recursive: true });
  const lockPath = path.join(config.root, 'owner.json');
  try {
    const old = await readJson<{ pid: number }>(lockPath);
    let alive = true;
    try { process.kill(old.pid, 0); } catch (e) { if ((e as NodeJS.ErrnoException).code === 'ESRCH') alive = false; }
    if (alive) throw new Error('pressure root already owned; refusing unsafe stale-lock takeover');
    await unlink(lockPath);
  } catch (e) { if ((e as NodeJS.ErrnoException).code !== 'ENOENT') throw e; }
  const lock = await open(lockPath, 'wx');
  await lock.writeFile(JSON.stringify({ pid: process.pid, token: randomUUID() })); await lock.sync(); await lock.close();
  const owner = new ProcessOwner(randomUUID());
  const bridge = new PythonBridge({ paths: { backtest_root: path.join(repoRoot, "backtest"), python_path: config.python_path } }, owner);
  const sources = sourceSpecs(config).map(s => new PressureSource(s, config));
  const started = Date.now(); let stopping = false, maxHeartbeatDelay = 0, lastTick = performance.now();
  let acquisitionEnded: number | undefined;
  const stop = () => { acquisitionEnded ??= Date.now(); stopping = true; sources.forEach(s => s.stop()); };
  process.once('SIGINT', stop); process.once('SIGTERM', stop);
  let landing: Promise<void> | undefined;
  const status = () => ({ schema_version: 'liquidation-pressure-status-v1', enabled: true, started_at: started,
    observed_at: Date.now(), elapsed_ms: Date.now() - started, max_heartbeat_delay_ms: maxHeartbeatDelay,
    acquisition_ended_at: acquisitionEnded,
    rss_bytes: process.memoryUsage().rss, sources: Object.fromEntries(sources.map(s => [s.spec.id, s.snapshot()])) });
  try {
    for (const source of sources) {
      try { await source.recoverStats(); await source.land(bridge, false); await source.loadMetadata(); }
      catch (error) { source.fail('RECOVERY_FAILED:' + String(error), true); }
    }
    lastTick = performance.now();
    let nextLanding = Date.now() + config.landing_interval_ms, nextSpool = 0, nextStatus = 0;
    while (!stopping && Date.now() - started < durationMs) {
      const now = Date.now(), tick = performance.now();
      maxHeartbeatDelay = Math.max(maxHeartbeatDelay, tick - lastTick - 20); lastTick = tick;
      for (const source of sources) source.tick(now);
      if (now >= nextSpool) {
        for (const source of sources) {
          try { await source.spool(); } catch (e) { source.fail(String(e), true); }
          await yieldTurn();
        }
        nextSpool = now + 1000;
      }
      if (now >= nextLanding && !landing) {
        landing = (async () => {
          for (const source of sources) {
            try { await source.land(bridge, false); } catch (e) { source.fail(`LANDING_FAILED:${String(e)}`, true); }
          }
        })().finally(() => { landing = undefined; });
        nextLanding = now + config.landing_interval_ms;
      }
      if (now >= nextStatus) { await atomicReplaceJson(path.join(config.root, 'status.json'), status()); nextStatus = now + 5000; }
      await delay(20);
    }
    stop(); await landing;
    for (const source of sources) {
      try {
        while (source.queue.depth) {
          await source.spool();
          if (source.status.spool_pending_batches + 1 >= config.spool_batches
            || source.status.spool_pending_bytes + 4 * 1024 * 1024 > config.spool_bytes) await source.land(bridge);
        }
        while (source.status.spool_pending_batches) await source.land(bridge);
      } catch (e) { source.status.state = 'TERMINAL'; source.status.terminal_reason = `SHUTDOWN_PERSISTENCE_FAILED:${String(e)}`; }
    }
    const result = status();
    await atomicReplaceJson(path.join(config.root, 'status.json'), result);
    await atomicWriteJson(path.join(config.root, `run-${started}.json`), result);
    return result;
  } finally {
    stop(); owner.stopAllOwned(); process.removeListener('SIGINT', stop); process.removeListener('SIGTERM', stop);
    await unlink(lockPath);
  }
}
