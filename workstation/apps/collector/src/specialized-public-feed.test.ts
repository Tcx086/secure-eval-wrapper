import { describe, expect, it, vi } from "vitest";
import { EventEmitter } from "node:events";
import WebSocket from "ws";
import {
  parseDeribitInstrument,
  parseDeribitLifecycle,
  parseDeribitOptionState,
  parseDeribitOptionTrade,
  parseHyperliquidStates,
  pollDeribitOptions,
  pollHyperliquid,
  sourceErrorDiagnostic,
  runCadencedPoll,
  runDeribitOptionTrades,
  DERIBIT_OPTION_CHANNELS,
  type SourceFactV2
} from "./specialized-public-feed";

const RECEIVED = "2026-08-30T12:00:08.000Z";
const AVAILABLE = "2026-08-30T12:00:08.010Z";

describe("research-first V2 specialized acquisition", () => {
  it.each(["502", "timeout"])("preserves Hyperliquid %s request identity and classification", async mode => {
    const failures: Record<string, unknown>[] = [];
    await runCadencedPoll({ intervalMs: 60000, maxRuns: 1, signal: new AbortController().signal,
      onError: error => failures.push(sourceErrorDiagnostic(error)), task: scheduledBoundary => pollHyperliquid({
        scheduledBoundary, signal: new AbortController().signal, timeoutMs: 5, emit: () => { throw new Error("unexpected fact"); },
        fetch: mode === "502" ? async () => new Response("upstream", { status: 502 }) : async (_url, init) => new Promise((_resolve, reject) => {
          const signal = init!.signal!; signal.addEventListener("abort", () => reject(signal.reason), { once: true });
        }) }) });
    expect(failures).toHaveLength(1);
    expect(failures[0]).toMatchObject({ classification: mode === "502" ? "HTTP_ERROR" : "REQUEST_TIMEOUT", http_status: mode === "502" ? 502 : null,
      endpoint: "api.hyperliquid.xyz/info", request_id: expect.any(String), cycle_id: expect.any(String), utc: expect.any(String), retry_result: "FAILED" });
  });
  it("parses source-native Deribit option trades and contract semantics", () => {
    const fact = parseDeribitOptionTrade({ instrument_name: "BTC-25SEP26-100000-C", timestamp: 1_788_768_001_000, trade_id: "t-1", trade_seq: 42, direction: "buy", price: 0.05, amount: 1.2 }, RECEIVED, AVAILABLE, "trades.option.BTC.raw");
    expect(fact).toMatchObject({ source_family: "option_trade", symbol: "BTC", expiry_time: "2026-09-25T08:00:00.000Z", strike: 100_000, option_type: "call", price: 0.05, amount: 1.2, direction: "buy", trade_id: "t-1", trade_sequence: 42 });
    expect(Date.parse(fact.available_time)).toBeGreaterThanOrEqual(Date.parse(fact.received_time));
  });

  it("parses Deribit instrument lifecycle and full-state fields", () => {
    const instrument = parseDeribitInstrument(deribitInstrument("ETH-25SEP26-5000-P"), RECEIVED, AVAILABLE, "snapshot:1");
    const state = parseDeribitOptionState({ instrument_name: "ETH-25SEP26-5000-P", open_interest: 12.5, mark_iv: 61.2, mark_price: 0.04, underlying_price: 4900, underlying_index: "ETH-25SEP26" }, RECEIVED, AVAILABLE, "snapshot:1", "open");
    expect(instrument).toMatchObject({ source_family: "option_instrument", underlying: "ETH", expiry_time: "2026-09-25T08:00:00.000Z", strike: 5000, option_type: "put", active: true, instrument_state: "open" });
    expect(state).toMatchObject({ source_family: "option_state", open_interest: 12.5, mark_iv: 61.2, instrument_state: "open", mark_price: 0.04, underlying_price: 4900 });
    const lifecycle = parseDeribitLifecycle({ instrument_name: "ETH-25SEP26-5000-P", state: "delivered", timestamp: Date.parse("2026-09-25T08:00:00.000Z") }, RECEIVED, AVAILABLE, "instrument.state.option.ETH");
    expect(lifecycle).toMatchObject({ source_family: "option_instrument", instrument_state: "delivered", native_event_time: "2026-09-25T08:00:00.000Z" });
    for (const fact of [instrument, state, lifecycle]) expect(Date.parse(fact.available_time)).toBeGreaterThanOrEqual(Date.parse(fact.received_time));
  });

  it("keeps every option returned by the full-universe endpoints", async () => {
    const names = ["BTC-25SEP26-50000-C", "BTC-25SEP26-100000-C", "ETH-25SEP26-2500-P", "ETH-25SEP26-5000-P"];
    const replies = [
      { result: names.slice(0, 2).map(deribitInstrument) }, { result: names.slice(0, 2).map(deribitState) },
      { result: names.slice(2).map(deribitInstrument) }, { result: names.slice(2).map(deribitState) }
    ];
    let call = 0; let clock = Date.parse(RECEIVED); const facts: SourceFactV2[] = [];
    await pollDeribitOptions({ scheduledBoundary: "2026-08-30T12:00:00.000Z", emit: (fact) => facts.push(fact), timeoutMs: 1000, signal: new AbortController().signal, now: () => clock += 1, fetch: async () => new Response(JSON.stringify(replies[call++]!), { status: 200 }) });
    expect(facts.filter((fact) => fact.source_family === "option_instrument").map((fact) => fact.instrument_id)).toEqual(names);
    expect(facts.filter((fact) => fact.source_family === "option_state").map((fact) => fact.instrument_id)).toEqual(names);
  });

  it("waits for snapshot output drain before requesting the next endpoint", async () => {
    let release!: () => void;
    const drained = new Promise<void>(resolve => { release = resolve; });
    let entered!: () => void;
    const emitting = new Promise<void>(resolve => { entered = resolve; });
    const requests: string[] = [];
    const facts: SourceFactV2[] = [];
    const task = pollDeribitOptions({ scheduledBoundary: RECEIVED, timeoutMs: 1000,
      signal: new AbortController().signal, emit: async fact => {
        entered(); await drained; facts.push(fact);
      }, fetch: async url => {
        requests.push(String(url));
        const result = requests.length === 1 ? [deribitInstrument("BTC-25SEP26-50000-C")] : [];
        return new Response(JSON.stringify({ result }), { status: 200 });
      } });
    await emitting;
    expect(requests).toHaveLength(1);
    expect(facts).toHaveLength(0);
    release(); await task;
    expect(requests).toHaveLength(4);
    expect(facts).toHaveLength(1);
  });

  it("parses BTC and ETH Hyperliquid funding, OI, premium, mark and oracle", () => {
    const facts = parseHyperliquidStates([{ universe: [{ name: "BTC" }, { name: "ETH" }, { name: "SOL" }] }, [hyper("100", "99"), hyper("50", "49"), hyper("20", "19")]], RECEIVED, AVAILABLE, "snapshot:hl");
    expect(facts).toHaveLength(2);
    expect(facts.map((fact) => fact.symbol)).toEqual(["BTC", "ETH"]);
    expect(facts[0]).toMatchObject({ funding: 0.0001, open_interest: 12.5, premium: 0.002, mark_price: 100, oracle_price: 99, mark_oracle_spread: 1 });
    for (const fact of facts) expect(Date.parse(fact.available_time)).toBeGreaterThanOrEqual(Date.parse(fact.received_time));
    expect(() => parseHyperliquidStates([{ universe: [{ name: "BTC" }, { name: "BTC" }] }, [hyper("100","99"),hyper("100","99")]], RECEIVED,AVAILABLE,"missing")).toThrow("omitted or duplicated");
  });

  it("verifies exact Deribit ack, live option event, disconnect and half-open failure", async () => {
    vi.useFakeTimers();
    const controller = new AbortController();
    const errors: string[] = [], facts: SourceFactV2[] = [], diagnostics: Record<string, unknown>[] = [];
    let acknowledgements = 0, disconnects = 0;
    class Socket extends EventEmitter {
      readyState = WebSocket.OPEN;
      sent: any[] = [];
      send(value: string) { this.sent.push(JSON.parse(value)); }
      ping() {}
      close() { this.emit("close"); }
      terminate() { this.close(); }
    }
    const sockets: Socket[] = [];
    const task = runDeribitOptionTrades({ signal: controller.signal, emit: f => facts.push(f), onError: e => errors.push(String(e)),
      sessionId: "shared-six-product-session", onDiagnostic: event => diagnostics.push(event),
      onConnected: () => { acknowledgements++; }, onDisconnected: () => { disconnects++; },
      socketFactory: () => { const socket = new Socket(); sockets.push(socket); return socket as unknown as WebSocket; } });
    try {
      const first = sockets[0]!;
      first.emit("open");
      expect(first.sent[0].params.channels).toEqual(DERIBIT_OPTION_CHANNELS);
      first.emit("pong");expect(diagnostics.some(event => event.event_type === "WS_HEARTBEAT")).toBe(false);
      first.emit("message", JSON.stringify({ id: 1, result: [...DERIBIT_OPTION_CHANNELS] }));
      expect(acknowledgements).toBe(1);
      first.emit("pong");expect(diagnostics.find(event => event.event_type === "WS_HEARTBEAT")).toMatchObject({ evidence: "SUBSCRIBED_SOCKET_PONG" });
      expect(facts).toHaveLength(0);
      first.emit("message", JSON.stringify({ method: "subscription", params: { channel: DERIBIT_OPTION_CHANNELS[0],
        data: [{ instrument_name: "BTC-30OCT26-60000-C", timestamp: Date.now(), trade_id: "trade", trade_seq: 1, direction: "buy", price: .1, amount: 1 }] } }));
      expect(facts).toHaveLength(1);
      first.close();
      await vi.advanceTimersByTimeAsync(1000);
      expect(disconnects).toBe(1);
      sockets[1]!.emit("open");
      sockets[1]!.emit("message", JSON.stringify({ id: 1, result: [...DERIBIT_OPTION_CHANNELS] }));
      await vi.advanceTimersByTimeAsync(25_000);
      expect(errors.some(e => e.includes("EVENT_CHANNEL_STALL"))).toBe(true);
      expect(disconnects).toBe(2);
      expect(new Set(diagnostics.map(event => event.shared_session_id))).toEqual(new Set(["shared-six-product-session"]));
      expect(new Set(diagnostics.filter(event => event.event_type === "WS_CONNECT_ATTEMPT").map(event => event.connection_id)).size).toBeGreaterThanOrEqual(2);
      expect(diagnostics.filter(event => event.event_type === "WS_SUBSCRIBE_ACK")).toHaveLength(2);
      expect(diagnostics.find(event => event.event_type === "WS_CLOSE")).toMatchObject({ classification: "EVENT_CHANNEL_DISCONNECTED", channels: DERIBIT_OPTION_CHANNELS });
      expect(diagnostics.find(event => event.event_type === "SOURCE_STALL")).toMatchObject({ phase: "PONG_TIMEOUT" });
      expect(diagnostics.find(event => event.event_type === "WS_LOCAL_CLOSE_REQUEST")).toMatchObject({ reason: "PONG_TIMEOUT", action: "terminate" });
      expect(diagnostics.filter(event => event.event_type === "WS_CLOSE")[1]).toMatchObject({ disconnect_origin: "LOCAL", root_cause: "UNKNOWN" });
      expect(diagnostics.filter(event => event.event_type === "WS_CONNECT_ATTEMPT")[1]).toMatchObject({ previous_connection_id: diagnostics[0]!.connection_id, reconnect_delay_ms: 1000 });
    } finally { controller.abort(); await task; vi.useRealTimers(); }
  });

  it("rejects a failed Deribit state poll without reporting completion", async () => {
    await expect(pollDeribitOptions({ scheduledBoundary: RECEIVED, emit: () => {}, timeoutMs: 1000,
      signal: new AbortController().signal, fetch: async () => new Response("unavailable", { status: 503 }) })).rejects.toThrow("HTTP 503");
  });

  it("runs aligned 1m/5m cadence without overlap and recovers after a transient failure", async () => {
    let now = 0; let active = 0; let peak = 0; let attempts = 0; const boundaries: string[] = []; const errors: unknown[] = [];
    await runCadencedPoll({ intervalMs: 60_000, signal: new AbortController().signal, maxRuns: 3, now: () => now, wait: async (ms) => { now += ms; }, onError: (error) => errors.push(error), task: async (boundary) => {
      active += 1; peak = Math.max(peak, active); attempts += 1; boundaries.push(boundary);
      try { if (attempts === 1) throw new Error("transient"); } finally { active -= 1; }
    } });
    expect(peak).toBe(1);
    expect(attempts).toBe(3);
    expect(errors).toHaveLength(1);
    expect(boundaries).toEqual(["1970-01-01T00:00:00.000Z", "1970-01-01T00:01:00.000Z", "1970-01-01T00:02:00.000Z"]);

    const controller = new AbortController(); let fiveMinuteRuns = 0;
    await runCadencedPoll({ intervalMs: 300_000, signal: controller.signal, now: () => now, wait: async (ms) => { now += ms; }, task: async () => { fiveMinuteRuns += 1; controller.abort(); } });
    expect(fiveMinuteRuns).toBe(1);
  });
});

function deribitInstrument(instrument_name: string) {
  const [base, , strike, side] = instrument_name.split("-");
  return { instrument_name, base_currency: base, expiration_timestamp: Date.parse("2026-09-25T08:00:00.000Z"), strike: Number(strike), option_type: side === "C" ? "call" : "put", creation_timestamp: Date.parse("2026-01-01T00:00:00.000Z"), is_active: true, state: "open", settlement_period: "month", settlement_currency: base };
}
function deribitState(instrument_name: string) { return { instrument_name, open_interest: 1, mark_iv: 50, mark_price: 0.01, underlying_price: 90_000, underlying_index: "index_price" }; }
function hyper(mark: string, oracle: string) { return { funding: "0.0001", openInterest: "12.5", premium: "0.002", markPx: mark, oraclePx: oracle }; }
