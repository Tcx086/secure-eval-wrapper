import { afterEach, describe, expect, it, vi } from "vitest";
import type { LiveWebSocketLike } from "./live-smoke-runner";
import { MAX_DERIBIT_RECOVERY_BUFFERED_FACTS, parseDeribitSequenceBaselines, startNormalizedPublicFeed, type NormalizedPublicTradeV1 } from "./normalized-public-feed";

const BASE = Date.parse("2026-08-14T12:00:00.000Z");

afterEach(() => {
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

describe("Deribit replacement-worker sequence recovery", () => {
  it("treats malformed, unsafe, and unrelated baseline environments as untrusted", () => {
    const parse = (raw: string) => parseDeribitSequenceBaselines(raw, "deribit", 2, ["BTCUSDT", "ETHUSDT"]);
    expect(parse("not-json")).toBeUndefined();
    expect(parse("[]")).toBeUndefined();
    expect(parse(JSON.stringify({ BTCUSDT: -1 }))).toBeUndefined();
    expect(parse(JSON.stringify({ BTCUSDT: 1.5 }))).toBeUndefined();
    expect(parse(JSON.stringify({ DOGEUSDT: 100 }))).toBeUndefined();
    expect(parse(JSON.stringify({ BTCUSDT: 100, DOGEUSDT: 200 }))).toBeUndefined();
    expect(parseDeribitSequenceBaselines(JSON.stringify({ BTCUSDT: 100 }), "deribit", 1, ["BTCUSDT"])).toBeUndefined();
    expect(parseDeribitSequenceBaselines(JSON.stringify({ BTCUSDT: 100 }), "okx", 2, ["BTCUSDT"])).toBeUndefined();
    expect(parse(JSON.stringify({ BTCUSDT: 100 }))).toEqual({ BTCUSDT: 100 });
  });

  it("makes no REST request for a contiguous reconnect, an initial attempt, or no trusted baseline", async () => {
    const fetcher = vi.fn();
    vi.stubGlobal("fetch", fetcher);
    const contiguous = startRig([{ instrument: "BTC-PERPETUAL", sequences: [101], at: BASE + 1_000 }], { BTCUSDT: 100 });
    await contiguous.done;
    const initial = startRig([{ instrument: "BTC-PERPETUAL", sequences: [104], at: BASE + 2_000 }], { BTCUSDT: 100 }, 1);
    await initial.done;
    const noBaseline = startRig([{ instrument: "BTC-PERPETUAL", sequences: [104], at: BASE + 3_000 }]);
    await noBaseline.done;
    const regression = startRig([{ instrument: "BTC-PERPETUAL", sequences: [100], at: BASE + 4_000 }], { BTCUSDT: 100 });
    await regression.done;
    const older = startRig([{ instrument: "BTC-PERPETUAL", sequences: [99], at: BASE + 5_000 }], { BTCUSDT: 100 });
    await older.done;

    expect(fetcher).not.toHaveBeenCalled();
    expect(contiguous.records.map((event) => event.source_sequence)).toEqual([101]);
    expect(initial.records.map((event) => event.source_sequence)).toEqual([104]);
    expect(noBaseline.records.map((event) => event.source_sequence)).toEqual([104]);
    expect(regression.records.map((event) => event.source_sequence)).toEqual([100]);
    expect(older.records.map((event) => event.source_sequence)).toEqual([99]);
  });

  it("holds M, preserves causal clocks, buffers its lane, and does not block ETH", async () => {
    let resolveBody!: (value: string) => void;
    const body = new Promise<string>((resolve) => { resolveBody = resolve; });
    const fetcher = vi.fn(async () => ({ ok: true, status: 200, text: () => body } as Response));
    vi.stubGlobal("fetch", fetcher);
    const rig = startRig([
      { instrument: "BTC-PERPETUAL", sequences: [104], at: BASE + 1_000 },
      { instrument: "ETH-PERPETUAL", sequences: [201], at: BASE + 2_000 },
      { instrument: "BTC-PERPETUAL", sequences: [105, 106], at: BASE + 2_500 }
    ], { BTCUSDT: 100, ETHUSDT: 200 });

    await vi.waitFor(() => expect(fetcher).toHaveBeenCalledTimes(1));
    expect(rig.records.map((event) => event.source_sequence)).toEqual([201]);
    rig.setNow(BASE + 3_000);
    resolveBody(rpc([101, 102, 103], "BTC-PERPETUAL", false));
    await Promise.resolve();
    rig.setNow(BASE + 4_000);
    await rig.done;

    expect(rig.records.map((event) => event.source_sequence)).toEqual([201, 101, 102, 103, 104, 105, 106]);
    const btc = rig.records.filter((event) => event.symbol === "BTCUSDT");
    expect(btc.map((event) => [event.source_sequence, event.source])).toEqual([
      [101, "rest"], [102, "rest"], [103, "rest"], [104, "websocket"], [105, "websocket"], [106, "websocket"]
    ]);
    expect(btc.slice(0, 3).every((event) => event.received_time === iso(BASE + 3_000) && event.available_time === iso(BASE + 4_000))).toBe(true);
    expect(btc[3]).toMatchObject({ received_time: iso(BASE + 1_000), available_time: iso(BASE + 4_000) });
    expect(btc.slice(4).every((event) => event.received_time === iso(BASE + 2_500) && event.available_time === iso(BASE + 4_000))).toBe(true);
    expect(btc.slice(0, 3).every((event) => event.source_channel === "public/get_last_trades_by_instrument")).toBe(true);
  });

  it.each([
    ["invalid JSON", "not-json"],
    ["incomplete page", rpc([101, 103], "BTC-PERPETUAL", false)],
    ["wrong instrument", rpc([101, 102, 103], "ETH-PERPETUAL", false)],
    ["reversed sequence", rpc([102, 101, 103], "BTC-PERPETUAL", false)],
    ["duplicate sequence", rpc([101, 101, 102], "BTC-PERPETUAL", false)],
    ["has_more inconsistency", rpc([101], "BTC-PERPETUAL", false)],
    ["10028", JSON.stringify({ jsonrpc: "2.0", error: { code: 10028, message: "too_many_requests" } })]
  ])("discards every REST candidate and releases native M after %s", async (_name, responseBody) => {
    vi.stubGlobal("fetch", vi.fn(async () => ({ ok: true, status: 200, text: async () => responseBody } as Response)));
    const rig = startRig([{ instrument: "BTC-PERPETUAL", sequences: [104], at: BASE + 1_000 }], { BTCUSDT: 100 });
    await rig.done;
    expect(rig.records).toEqual([expect.objectContaining({ source_sequence: 104, source: "websocket" })]);
    expect(rig.diagnostics.find((event) => event.event_type === "DERIBIT_SEQUENCE_RECOVERY_UNRESOLVED")).toMatchObject({ baseline: 100, first_sequence: 104 });
  });

  it("treats HTTP errors and over-bound ranges as unresolved without retrying", async () => {
    const fetcher = vi.fn(async () => ({ ok: false, status: 503, text: async () => "unavailable" } as Response));
    vi.stubGlobal("fetch", fetcher);
    const http = startRig([{ instrument: "BTC-PERPETUAL", sequences: [104], at: BASE + 1_000 }], { BTCUSDT: 100 });
    await http.done;
    const overBound = startRig([{ instrument: "BTC-PERPETUAL", sequences: [10_102], at: BASE + 2_000 }], { BTCUSDT: 100 });
    await overBound.done;
    expect(fetcher).toHaveBeenCalledTimes(1);
    expect(http.records.map((event) => event.source_sequence)).toEqual([104]);
    expect(overBound.records.map((event) => event.source_sequence)).toEqual([10_102]);
  });

  it("paginates only the exact range with ascending bounded requests", async () => {
    const urls: URL[] = [];
    vi.stubGlobal("fetch", vi.fn(async (input: URL) => {
      const url = new URL(input);
      urls.push(url);
      const start = Number(url.searchParams.get("start_seq"));
      const end = Math.min(1_103, start + 999);
      return { ok: true, status: 200, text: async () => rpc(range(start, end), "BTC-PERPETUAL", end < 1_103) } as Response;
    }));
    const rig = startRig([{ instrument: "BTC-PERPETUAL", sequences: [1_104], at: BASE + 1_000 }], { BTCUSDT: 100 });
    await rig.done;

    expect(urls).toHaveLength(2);
    expect(urls.map((url) => [url.searchParams.get("start_seq"), url.searchParams.get("end_seq"), url.searchParams.get("count"), url.searchParams.get("sorting")])).toEqual([
      ["101", "1103", "1000", "asc"], ["1101", "1103", "3", "asc"]
    ]);
    expect(rig.records).toHaveLength(1_004);
    expect(rig.records[0]?.source_sequence).toBe(101);
    expect(rig.records.at(-1)?.source_sequence).toBe(1_104);
  });

  it("stops after ten pages without emitting partial REST data", async () => {
    const fetcher = vi.fn(async (input: URL) => {
      const start = Number(new URL(input).searchParams.get("start_seq"));
      return { ok: true, status: 200, text: async () => rpc([start], "BTC-PERPETUAL", true) } as Response;
    });
    vi.stubGlobal("fetch", fetcher);
    const rig = startRig([{ instrument: "BTC-PERPETUAL", sequences: [112], at: BASE + 1_000 }], { BTCUSDT: 100 });
    await rig.done;
    expect(fetcher).toHaveBeenCalledTimes(10);
    expect(rig.records.map((event) => event.source_sequence)).toEqual([112]);
  });

  it("rejects a duplicate page immediately instead of accepting a non-advancing cursor", async () => {
    const fetcher = vi.fn(async () => ({ ok: true, status: 200, text: async () => rpc([101], "BTC-PERPETUAL", true) } as Response));
    vi.stubGlobal("fetch", fetcher);
    const rig = startRig([{ instrument: "BTC-PERPETUAL", sequences: [103], at: BASE + 1_000 }], { BTCUSDT: 100 });
    await rig.done;
    expect(fetcher).toHaveBeenCalledTimes(2);
    expect(rig.records.map((event) => event.source_sequence)).toEqual([103]);
  });

  it("aborts at the ten-second total deadline and keeps collecting", async () => {
    vi.useFakeTimers();
    vi.stubGlobal("fetch", vi.fn((_input: URL, init: RequestInit) => new Promise<Response>((_resolve, reject) => {
      init.signal?.addEventListener("abort", () => reject(new Error("request timed out")));
    })));
    const rig = startRig([{ instrument: "BTC-PERPETUAL", sequences: [104], at: BASE + 1_000 }], { BTCUSDT: 100 });
    await Promise.resolve();
    await vi.advanceTimersByTimeAsync(10_000);
    await rig.done;
    expect(rig.records.map((event) => event.source_sequence)).toEqual([104]);
  });

  it("bounds the same-lane buffer at 10,000 and releases every native fact on abort", async () => {
    const fetcher = vi.fn((_input: URL, init: RequestInit) => new Promise<Response>((_resolve, reject) => {
      init.signal?.addEventListener("abort", () => reject(new Error("aborted")));
    }));
    vi.stubGlobal("fetch", fetcher);
    const sequences = range(104, 104 + MAX_DERIBIT_RECOVERY_BUFFERED_FACTS);
    const rig = startRig([{ instrument: "BTC-PERPETUAL", sequences, at: BASE + 1_000 }], { BTCUSDT: 100 });
    await rig.done;
    expect(rig.records).toHaveLength(MAX_DERIBIT_RECOVERY_BUFFERED_FACTS + 1);
    expect(rig.records.every((event) => event.source === "websocket")).toBe(true);
    expect(rig.diagnostics.find((event) => event.event_type === "DERIBIT_SEQUENCE_RECOVERY_UNRESOLVED")).toMatchObject({ failure_reason: "recovery buffer bound exceeded" });
  });
});

interface Message {
  instrument: "BTC-PERPETUAL" | "ETH-PERPETUAL";
  sequences: number[];
  at: number;
}

function startRig(messages: Message[], sequenceBaselines?: Record<string, number>, attempt = 2) {
  let current = BASE;
  const socket = new FakeSocket();
  const records: NormalizedPublicTradeV1[] = [];
  const diagnostics: Record<string, unknown>[] = [];
  const session = startNormalizedPublicFeed({
    venue: "deribit",
    marketType: "perp",
    symbols: ["BTCUSDT", "ETHUSDT"],
    maxRuntimeMs: 20_000,
    maxMessages: messages.length,
    closeGraceMs: 0,
    attempt,
    sequenceBaselines,
    now: () => current,
    diagnosticSink: (event) => diagnostics.push(event),
    socketFactory: () => {
      queueMicrotask(() => {
        socket.emit("open");
        for (const message of messages) {
          current = message.at;
          socket.emit("message", JSON.stringify(notification(message.instrument, message.sequences)));
        }
      });
      return socket;
    },
    onEvent: (event) => records.push(event)
  });
  return { done: session.done, records, diagnostics, setNow: (value: number) => { current = value; } };
}

function notification(instrument: string, sequences: number[]) {
  return {
    jsonrpc: "2.0",
    method: "subscription",
    params: {
      channel: `trades.${instrument}.raw`,
      data: sequences.map((sequence) => rawTrade(sequence, instrument))
    }
  };
}

function rawTrade(sequence: number, instrument: string) {
  return {
    timestamp: BASE - 1_000 + sequence,
    instrument_name: instrument,
    trade_id: `${instrument}-${sequence}`,
    trade_seq: sequence,
    direction: "buy",
    price: 50_000 + sequence,
    amount: 0.1
  };
}

function rpc(sequences: number[], instrument: string, hasMore: boolean): string {
  return JSON.stringify({ jsonrpc: "2.0", result: { trades: sequences.map((sequence) => rawTrade(sequence, instrument)), has_more: hasMore } });
}

function range(start: number, end: number): number[] {
  return Array.from({ length: end - start + 1 }, (_, index) => start + index);
}

function iso(value: number): string { return new Date(value).toISOString(); }

type Listener = (...args: unknown[]) => void;

class FakeSocket implements LiveWebSocketLike {
  private readonly listeners = new Map<string, Listener[]>();
  on(event: string, listener: Listener): this { this.listeners.set(event, [...(this.listeners.get(event) ?? []), listener]); return this; }
  send(): void {}
  close(): void { this.emit("close", 1000, "test complete"); }
  emit(event: string, ...args: unknown[]): void { for (const listener of this.listeners.get(event) ?? []) listener(...args); }
}
