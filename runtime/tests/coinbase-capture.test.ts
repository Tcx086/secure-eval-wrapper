import { mkdtemp, readFile, rm } from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import { afterEach, expect, test, vi } from "vitest";
import { CoinbaseSession, credentials, parseWire, runCoinbaseCapture, subscription } from "../src/coinbase-capture.js";
import { PythonBridge } from "../src/python-bridge.js";

const auth = { key: "fixture-key", passphrase: "fixture-passphrase", secret: Buffer.alloc(64, 1).toString("base64") };
const ack = { type: "subscriptions", channels: ["full", "heartbeat"].map(name => ({ name, product_ids: ["BTC-USD", "ETH-USD"] })) };
const event = (product_id: string, sequence: string, type = "open") => ({ raw: JSON.stringify({ type, product_id, sequence,
  time: "2026-10-01T00:00:01Z", order_id: `order-${sequence}`, side: "buy", price: "100", remaining_size: "2" }), received_ms: 100, occurrence: 1 });
afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals(); vi.unstubAllEnvs(); });

test("Exchange HMAC and explicit credentials; errors never include credential values", () => {
  expect(credentials({})).toBeNull();
  expect(() => credentials({ COINBASE_EXCHANGE_API_KEY: auth.key })).toThrow(/^COINBASE_CREDENTIAL_CONFIGURATION_INVALID$/);
  expect(credentials({ COINBASE_EXCHANGE_API_KEY: auth.key, COINBASE_EXCHANGE_API_SECRET: auth.secret,
    COINBASE_EXCHANGE_API_PASSPHRASE: auth.passphrase })).toEqual(auth);
  expect(subscription(auth, "1700000000")).toMatchObject({ channels: ["full", "heartbeat"],
    signature: "1P4wEuSdPMks6P4Tu6YwT7vGl2Bd+lXhkTkWvRq93H8=" });
  expect(parseWire('{"sequence":900719925474099312345}').sequence).toBe("900719925474099312345");
});

test.each(["BTC-USD", "ETH-USD"])("%s buffered bootstrap discards only snapshot prefix and reconnect resets frontier", instrument => {
  const applied: string[] = [];
  const state = new CoinbaseSession((_p, e) => applied.push(parseWire(e.raw).sequence));
  state.receive({ raw: JSON.stringify(ack), received_ms: 0, occurrence: 0 });
  for (const n of ["900719925474099312344", "900719925474099312345", "900719925474099312346"]) state.receive(event(instrument, n));
  state.seed(instrument, '{"sequence":900719925474099312345,"bids":[],"asks":[]}');
  expect(applied).toEqual(["900719925474099312346"]);
  expect(state.lanes.get(instrument)!.discarded).toBe(2);
  expect(() => state.receive(event(instrument, "900719925474099312348"))).toThrow("COINBASE_SEQUENCE_GAP");
  expect(state.frontiers()[instrument]).toBe("900719925474099312346");
  const recovery = new CoinbaseSession(() => {});
  recovery.receive({ raw: JSON.stringify(ack), received_ms: 0, occurrence: 0 });
  recovery.receive(event(instrument, "201"));
  recovery.seed(instrument, '{"sequence":200,"bids":[],"asks":[]}');
  expect(recovery.frontiers()[instrument]).toBe("201");
});

test("auth errors, subscription mismatch, private overlays and heartbeat gaps fail closed", () => {
  const state = new CoinbaseSession(() => {});
  const send = (value: unknown) => state.receive({ raw: JSON.stringify(value), received_ms: 0, occurrence: 0 });
  expect(() => send({ type: "error", message: auth.secret })).toThrow(/^COINBASE_AUTH_OR_SUBSCRIPTION_REJECTED$/);
  expect(() => send({ type: "subscriptions", channels: [] })).toThrow("COINBASE_SUBSCRIPTION_MISMATCH");
  send(ack);
  expect(() => send({ type: "activate", private: true, user_id: "hidden" })).not.toThrow();
  expect(() => send({ ...parseWire(event("BTC-USD", "1").raw), maker_profile_id: "hidden" })).toThrow("PRIVATE_OVERLAY");
  state.seed("BTC-USD", '{"sequence":0,"bids":[],"asks":[]}');
  expect(() => send({ type: "heartbeat", product_id: "BTC-USD", sequence: 1 })).toThrow("HEARTBEAT_FRONTIER_GAP");
});

test("production capture lands both snapshots and events before a durable final barrier", async () => {
  const root = await mkdtemp(path.join(os.tmpdir(), "coinbase-wire-"));
  for (const [suffix, value] of Object.entries({ KEY: auth.key, SECRET: auth.secret, PASSPHRASE: auth.passphrase }))
    vi.stubEnv(`COINBASE_EXCHANGE_API_${suffix}`, value);
  const subscriptions: unknown[] = [];
  let socket!: Socket;
  class Socket extends EventTarget {
    constructor() { super(); socket = this; queueMicrotask(() => this.dispatchEvent(new Event("open"))); }
    send(raw: string) {
      subscriptions.push(JSON.parse(raw));
      this.dispatchEvent(new MessageEvent("message", { data: JSON.stringify(ack) }));
      for (const instrument of ["BTC-USD", "ETH-USD"])
        this.dispatchEvent(new MessageEvent("message", { data: event(instrument, "1").raw }));
    }
    close() { this.dispatchEvent(new Event("close")); }
  }
  vi.stubGlobal("WebSocket", Socket);
  vi.stubGlobal("fetch", vi.fn(async () => new Response('{"sequence":0,"bids":[],"asks":[]}')));
  const landed: any[] = [], barriers: any[] = [], missing: string[] = [];
  const bridge = { runModule: async (_module: string, args: string[]) => {
    const document = JSON.parse(await readFile(args[3]!, "utf8"));
    // Bootstrap may outlast the old 100 ms fixture window on a busy runner.
    if (document.kind === "snapshot") await new Promise(resolve => setTimeout(resolve, 150));
    expect(JSON.stringify(document)).not.toContain(auth.key);
    return { instrument: document.instrument ?? parseWire(document.events[0].raw).product_id,
      at: document.received_ms ?? document.events[0].received_ms, count: document.events?.length ?? 0,
      frontier: document.kind === "snapshot" ? "0" : "1", artifacts: [] };
  } } as unknown as PythonBridge;
  const start = Date.now(), end = start + 60_000;
  const capture = runCoinbaseCapture(root, start, end, bridge, async value => { landed.push(value); },
    async value => { barriers.push(value); }, reason => missing.push(reason));
  try {
    await vi.waitFor(async () => { await readFile(path.join(root, "mbo-recovery/0.json")); }, { timeout: 3000 });
    vi.spyOn(Date, "now").mockReturnValue(end - 1);
    for (const instrument of ["BTC-USD", "ETH-USD"]) {
      socket.dispatchEvent(new MessageEvent("message", { data: JSON.stringify({ type: "heartbeat", product_id: instrument, sequence: 1 }) }));
    }
    vi.spyOn(Date, "now").mockReturnValue(end);
    for (const instrument of ["BTC-USD", "ETH-USD"])
      socket.dispatchEvent(new MessageEvent("message", { data: event(instrument, "2").raw }));
    await capture;
    expect(subscriptions).toHaveLength(1);
    expect(landed.map(v => v.count)).toEqual([0,0,1,1]);
    expect(barriers.at(-1)).toMatchObject({ producer: "coinbase", result: "PASS", durable_barrier: "PASS", final: true });
    expect(barriers.at(-1).collector_state.frontier).toEqual({ "BTC-USD": "1", "ETH-USD": "1" });
    expect(missing).toEqual([]);
  } finally {
    vi.spyOn(Date, "now").mockReturnValue(end);
    socket.close();
    try { await capture; }
    finally { await rm(root, { recursive: true, force: true }); }
  }
});

test("production reconnect publishes a new snapshot frontier while retaining run failure", async () => {
  const root = await mkdtemp(path.join(os.tmpdir(), "coinbase-reconnect-"));
  for (const [suffix, value] of Object.entries({ KEY: auth.key, SECRET: auth.secret, PASSPHRASE: auth.passphrase }))
    vi.stubEnv(`COINBASE_EXCHANGE_API_${suffix}`, value);
  let connections = 0;
  class Socket extends EventTarget {
    readonly epoch = connections++;
    constructor() { super(); queueMicrotask(() => this.dispatchEvent(new Event("open"))); }
    send() {
      this.dispatchEvent(new MessageEvent("message", { data: JSON.stringify(ack) }));
      setTimeout(async () => {
        await vi.waitFor(async () => { await readFile(path.join(root, `mbo-recovery/${this.epoch}.json`)); });
        for (const p of ["BTC-USD", "ETH-USD"]) {
          this.dispatchEvent(new MessageEvent("message", { data: event(p, this.epoch ? "101" : "1").raw }));
          this.dispatchEvent(new MessageEvent("message", { data: JSON.stringify({ type: "heartbeat", product_id: p, sequence: this.epoch ? 101 : 1 }) }));
        }
        if (!this.epoch) this.close();
      }, 20);
    }
    close() { this.dispatchEvent(new Event("close")); }
  }
  vi.stubGlobal("WebSocket", Socket);
  vi.stubGlobal("fetch", vi.fn(async () => new Response(JSON.stringify({ sequence: connections > 1 ? 100 : 0, bids: [], asks: [] }))));
  const barriers: any[] = [], missing: string[] = [], seeds: string[] = [];
  const bridge = { runModule: async (_module: string, args: string[]) => {
    const d = JSON.parse(await readFile(args[3]!, "utf8"));
    if (d.kind === "snapshot") seeds.push(parseWire(d.raw).sequence);
    return { instrument: d.instrument ?? parseWire(d.events[0].raw).product_id, at: d.received_ms ?? d.events[0].received_ms,
      count: d.events?.length ?? 0, frontier: d.kind === "snapshot" ? parseWire(d.raw).sequence : parseWire(d.events.at(-1).raw).sequence, artifacts: [] };
  } } as unknown as PythonBridge;
  try {
    const start = Date.now();
    await runCoinbaseCapture(root,start,start+1800,bridge,async () => {},async b => { barriers.push(b); },r => missing.push(r));
    expect(connections).toBe(2);
    expect(seeds).toEqual(["0","0","100","100"]);
    expect(barriers.every(b => b.result === "FAIL")).toBe(true);
    expect(missing).toContain("COINBASE_DISCONNECTED");
    expect(JSON.parse(await readFile(path.join(root,"mbo-recovery/1.json"),"utf8"))).toMatchObject({
      previous_frontiers: { "BTC-USD": "1", "ETH-USD": "1" }, continuity: "NEW_RECOVERY_FRONTIER_RUN_FAILED" });
  } finally { await rm(root,{recursive:true,force:true}); }
});
