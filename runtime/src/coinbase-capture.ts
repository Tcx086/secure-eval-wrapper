import { continuousDeadline } from "./continuous-deadline.js";
import { createHmac } from "node:crypto";
import path from "node:path";
import { unlink } from "node:fs/promises";
import { setTimeout as delay } from "node:timers/promises";
import { atomicWriteJson } from "./fs-safe.js";
import { PythonBridge } from "./python-bridge.js";

const PRODUCTS = ["BTC-USD", "ETH-USD"];
const HOUR = 3_600_000;
type Reception = { raw: string; received_ms: number; occurrence: number };
type Landed = { instrument: string; at: number; count: number; frontier: string;
  artifacts: Array<{ path: string; role: string }> };

export function credentials(env: NodeJS.ProcessEnv = process.env) {
  const key = env.COINBASE_EXCHANGE_API_KEY, secret = env.COINBASE_EXCHANGE_API_SECRET,
    passphrase = env.COINBASE_EXCHANGE_API_PASSPHRASE;
  if (!key && !secret && !passphrase) return null;
  if (!key || !secret || !passphrase || !/^[A-Za-z0-9+/]+={0,2}$/.test(secret)
    || Buffer.from(secret, "base64").length !== 64 || Buffer.from(secret, "base64").toString("base64") !== secret)
    throw new Error("COINBASE_CREDENTIAL_CONFIGURATION_INVALID");
  return { key, secret, passphrase };
}

export function subscription(auth: NonNullable<ReturnType<typeof credentials>>, timestamp = String(Date.now()/1000)) {
  return { type: "subscribe", product_ids: PRODUCTS, channels: ["full", "heartbeat"],
    key: auth.key, passphrase: auth.passphrase, timestamp,
    signature: createHmac("sha256", Buffer.from(auth.secret, "base64")).update(`${timestamp}GET/users/self/verify`).digest("base64") };
}

// Node 22 preserves the original numeric token in the reviver context. Feed
// bytes themselves are retained unchanged; no Number conversion of native IDs.
export function parseWire(raw: string): Record<string, any> {
  return JSON.parse(raw, ((key: string, value: unknown, context?: { source?: string }) =>
    ["sequence", "trade_id", "last_trade_id"].includes(key) && typeof value === "number" ? context?.source : value) as (key: string, value: any) => any);
}
function seq(value: unknown): bigint {
  if (typeof value !== "string" || !/^(0|[1-9][0-9]{0,99})$/.test(value)) throw new Error("COINBASE_SEQUENCE_INVALID");
  return BigInt(value);
}

/** A connection has its own snapshot frontier. Reconnect never reuses this state. */
export class CoinbaseSession {
  acknowledged = false;
  readonly lanes = new Map(PRODUCTS.map(p => [p, { frontier: null as bigint | null, buffer: [] as Reception[],
    bytes: 0, discarded: 0, applied: 0, heartbeat: 0 }]));
  constructor(readonly accept: (instrument: string, event: Reception) => void) {}
  get live() { return this.acknowledged && [...this.lanes.values()].every(l => l.frontier !== null); }
  frontiers() { return Object.fromEntries([...this.lanes].map(([p, l]) => [p, l.frontier?.toString() ?? null])); }
  receive(event: Reception): "ack" | undefined {
    if (Buffer.byteLength(event.raw) > 1_048_576) throw new Error("COINBASE_MESSAGE_BOUND");
    const message = parseWire(event.raw);
    if (message.type === "error") throw new Error("COINBASE_AUTH_OR_SUBSCRIPTION_REJECTED"); // Never echo server text.
    if (message.type === "subscriptions") {
      if (this.acknowledged || !["full", "heartbeat"].every(name => {
        const matches = message.channels?.filter((c: any) => c.name === name);
        return matches?.length === 1 && [...matches[0].product_ids].sort().join() === [...PRODUCTS].sort().join();
      })) throw new Error("COINBASE_SUBSCRIPTION_MISMATCH");
      this.acknowledged = true;
      return "ack";
    }
    // Private stop notifications have no public sequence. Never retain them.
    if (message.type === "activate" && message.private === true && message.sequence === undefined) return;
    if (message.private || Object.keys(message).some(k => /(?:user_id|profile_id|fee_rate)$/.test(k) || k === "client_oid"))
      throw new Error("COINBASE_PRIVATE_OVERLAY_UNSUPPORTED");
    const lane = this.lanes.get(message.product_id);
    if (!lane || !this.acknowledged) throw new Error("COINBASE_UNEXPECTED_MESSAGE");
    if (message.type === "heartbeat") {
      if (lane.frontier !== null && seq(message.sequence) !== lane.frontier) throw new Error("COINBASE_HEARTBEAT_FRONTIER_GAP");
      lane.heartbeat = event.received_ms;
      return;
    }
    if (!["received", "open", "done", "match", "change"].includes(message.type)) throw new Error("COINBASE_UNKNOWN_EVENT");
    const frontier = seq(message.sequence);
    if (lane.frontier === null) {
      lane.bytes += Buffer.byteLength(event.raw);
      if (lane.buffer.length >= 100_000 || lane.bytes > 32*1024*1024) throw new Error("COINBASE_BOOTSTRAP_BOUND");
      lane.buffer.push(event);
    } else {
      if (frontier !== lane.frontier+1n) throw new Error("COINBASE_SEQUENCE_GAP");
      this.accept(message.product_id, event);
      lane.frontier = frontier;
      lane.applied++;
    }
  }
  seed(instrument: string, raw: string) {
    const lane = this.lanes.get(instrument)!;
    if (!this.acknowledged || lane.frontier !== null) throw new Error("COINBASE_BOOTSTRAP_ORDER");
    const snapshot = parseWire(raw);
    if (snapshot.auction_mode === true) throw new Error("COINBASE_AUCTION_SNAPSHOT");
    lane.frontier = seq(snapshot.sequence);
    const buffered = lane.buffer;
    lane.buffer = []; lane.bytes = 0;
    for (const event of buffered) {
      if (seq(parseWire(event.raw).sequence) <= seq(snapshot.sequence)) lane.discarded++;
      else this.receive(event);
    }
  }
}

async function snapshot(instrument: string, signal: AbortSignal): Promise<string> {
  const response = await fetch(`https://api.exchange.coinbase.com/products/${instrument}/book?level=3`,
    { signal, redirect: "error" });
  if (!response.ok || !response.body) throw new Error("COINBASE_SNAPSHOT_HTTP_FAILURE");
  const chunks: Uint8Array[] = []; let bytes = 0;
  for await (const chunk of response.body as any as AsyncIterable<Uint8Array>) {
    bytes += chunk.byteLength;
    if (bytes > 24*1024*1024) throw new Error("COINBASE_SNAPSHOT_BOUND");
    chunks.push(chunk);
  }
  return Buffer.concat(chunks).toString("utf8");
}

export async function runCoinbaseCapture(root: string, start: number, end: number, bridge: PythonBridge,
  onLanded: (value: Landed) => Promise<void>, onBarrier: (value: Record<string, unknown>) => Promise<void>,
  onUnavailable: (reason: string) => void) {
  const renewable=continuousDeadline();
  const boundary=()=>renewable?.() ?? end;
  let auth: ReturnType<typeof credentials>;
  try { auth = credentials(); } catch { onUnavailable("COINBASE_CREDENTIAL_CONFIGURATION_INVALID"); return; }
  if (!auth) { onUnavailable("BLOCKED_BY_CREDENTIALS"); return; }
  let occurrence = 0, publication = 0, pendingBytes = 0, failed = false, through = Math.floor(start/HOUR)*HOUR;
  let pending = new Map<string, Reception[]>(), work = Promise.resolve(), reason = "";
  let session!: CoinbaseSession;
  const stop = new AbortController();
  const signalStop = () => { failed = true; reason = "COINBASE_INTERRUPTED"; stop.abort(); };
  process.once("SIGINT", signalStop); process.once("SIGTERM", signalStop);
  const fail = (code: string) => { failed = true; reason ||= code; };
  const land = async (document: Record<string, unknown>) => {
    const file = path.join(root, "mbo-spool", `${++publication}.json`);
    await atomicWriteJson(file, document);
    // Only public market bytes enter this process. Credentials never enter files,
    // command arguments, exceptions, manifests, or evidence.
    const result = await bridge.runModule("backtest.discovery.data.coinbase_mbo", ["--root", root, "--input", file], `coinbase-land:${publication}`);
    await onLanded(result as Landed);
    await unlink(file); // Ack only after marker publication and ledger acceptance.
  };
  const flush = (now: number, final = false) => {
    const batch = pending; pending = new Map();
    const healthy = session?.live && [...session.lanes.values()].every(l => now-l.heartbeat <= 10_000 && l.applied > 0);
    const frontier = session?.frontiers();
    work = work.then(async () => {
      for (const events of batch.values()) for (let i = 0; i < events.length; i += 10_000) {
        const selected = events.slice(i, i+10_000);
        await land({ kind: "events", events: selected });
        pendingBytes -= selected.reduce((n, e) => n+Buffer.byteLength(e.raw), 0);
      }
      const next = final ? now : Math.floor(now/HOUR)*HOUR;
      if (next > through && (healthy || final || failed)) {
        await onBarrier({ schema_version: "v2-producer-barrier-v1", producer: "coinbase", started_ms: start,
          through_ms: next, published_ms: Date.now(), durable_barrier: "PASS", result: !failed && healthy ? "PASS" : "FAIL",
          collector_state: { state: healthy ? "LIVE" : "INCOMPLETE", frontier, reason }, final });
        through = next;
      }
    }).catch(() => { fail("COINBASE_DURABLE_LANDING_FAILED"); stop.abort(); });
    return work;
  };
  try {
    for (let epoch = 0; epoch < 3 && Date.now() < boundary() && !stop.signal.aborted; epoch++) {
      const previous = session?.frontiers() ?? null;
      const connectedAt = Date.now();
      let lastFlush = connectedAt;
      session = new CoinbaseSession((instrument, event) => {
        if (event.received_ms < start || event.received_ms >= boundary()) return;
        pendingBytes += Buffer.byteLength(event.raw);
        if (pendingBytes > 64*1024*1024) throw new Error("COINBASE_LANDING_BACKPRESSURE");
        const key = `${instrument}:${Math.floor(event.received_ms/HOUR)}`;
        const events = pending.get(key) ?? []; events.push(event); pending.set(key, events);
      });
      const current = session;
      const connection = new AbortController();
      let bootstrap = Promise.resolve(), bootstrapStarted = false;
      const ws = new WebSocket("wss://ws-feed.exchange.coinbase.com");
      const finish = new Promise<void>(resolve => {
        const endConnection = () => { connection.abort(); ws.close(); resolve(); };
        connection.signal.addEventListener("abort", () => { ws.close(); resolve(); }, { once: true });
        stop.signal.addEventListener("abort", endConnection, { once: true });
        ws.addEventListener("open", () => ws.send(JSON.stringify(subscription(auth!))));
        ws.addEventListener("message", event => {
          try {
            const received = Date.now();
            if (received >= boundary() || connection.signal.aborted) { endConnection(); return; }
            if (typeof event.data !== "string") throw new Error("COINBASE_BINARY_MESSAGE");
            const ack = current.receive({ raw: event.data, received_ms: received, occurrence: ++occurrence });
            if (ack === "ack") {
              bootstrapStarted = true;
              bootstrap = (async () => {
                for (const instrument of PRODUCTS) {
                  const raw = await snapshot(instrument, AbortSignal.any([connection.signal, AbortSignal.timeout(20_000)]));
                  const received = Date.now();
                  // Serialize seed publication with older event batches.
                  work = work.then(() => land({ kind: "snapshot", instrument, raw, received_ms: received }));
                  await work;
                  if (connection.signal.aborted) return;
                  current.seed(instrument, raw);
                }
                await atomicWriteJson(path.join(root, "mbo-recovery", `${epoch}.json`), { epoch, previous_frontiers: previous,
                  snapshot_frontiers: current.frontiers(), continuity: epoch ? "NEW_RECOVERY_FRONTIER_RUN_FAILED" : "INITIAL_BOOTSTRAP",
                  discarded: Object.fromEntries([...current.lanes].map(([p, l]) => [p, l.discarded])) });
              })().catch(() => { fail("COINBASE_BOOTSTRAP_FAILED"); endConnection(); });
            }
          } catch (error) {
            // Only our fixed error codes are observable; never external payloads.
            fail(error instanceof Error && /^COINBASE_[A-Z_]+$/.test(error.message) ? error.message : "COINBASE_PROTOCOL_FAILURE");
            endConnection();
          }
        });
        ws.addEventListener("error", () => { fail("COINBASE_TRANSPORT_FAILURE"); endConnection(); });
        ws.addEventListener("close", () => {
          if (Date.now() < boundary() && !stop.signal.aborted) fail("COINBASE_DISCONNECTED");
          connection.abort(); resolve();
        });
      });
      const timer = setInterval(() => {
        const now = Date.now();
        if (current.live && (now >= boundary() || now-lastFlush >= 5000)) { lastFlush = now; void flush(Math.min(now, boundary())); }
        if (now >= boundary()) connection.abort();
        else if ((!bootstrapStarted && now >= connectedAt+10_000) || (current.live && [...current.lanes.values()].some(l => now-Math.max(l.heartbeat, connectedAt) > 10_000))) {
          fail("COINBASE_SOURCE_STALL"); connection.abort();
        }
      }, 1000);
      try { await finish; await bootstrap; await flush(Math.min(Date.now(), boundary())); }
      finally { clearInterval(timer); }
      if (Date.now() < boundary() && !stop.signal.aborted) await delay(Math.min(1000, boundary()-Date.now()));
    }
    if (Date.now() < boundary()) { fail("COINBASE_CAPTURE_INCOMPLETE"); onUnavailable(reason); }
    await flush(Math.min(Date.now(), boundary()), true);
    if (failed) onUnavailable(reason);
  } finally { process.off("SIGINT", signalStop); process.off("SIGTERM", signalStop); }
}
