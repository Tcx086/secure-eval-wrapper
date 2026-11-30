import { EventEmitter, once } from "node:events";
import { afterEach, expect, it, vi } from "vitest";
import { WebSocketServer } from "ws";
import { createServer } from "node:net";
import { createDefaultWebSocket, runWsLiveSmoke } from "./live-smoke-runner";

class Socket extends EventEmitter {
  terminated = false;
  send() {}
  ping = vi.fn();
  close() { this.emit("close", 1006, "test"); }
  terminate() { this.terminated = true; this.close(); }
}
afterEach(() => { vi.useRealTimers(); });

it("records TLS failure separately from a successful TCP connection", async () => {
  const server = createServer(peer => peer.on("data", () => peer.destroy()));
  server.listen(0, "127.0.0.1"); await once(server, "listening");
  const socket = createDefaultWebSocket(`wss://127.0.0.1:${(server.address() as { port: number }).port}`);
  const timings: any[] = [];
  socket.on("connection_timing", e => timings.push(e));
  try {
    await new Promise(resolve => socket.once("error", resolve));
    expect(timings[0]).toMatchObject({ dns_ms: 0, error_stage: "TLS_HANDSHAKE" });
    expect(timings[0].tcp_connect_ms).toBeGreaterThanOrEqual(0);
    expect(timings[0].tls_handshake_ms).toBeGreaterThanOrEqual(0);
  } finally { socket.terminate(); await new Promise<void>(resolve => server.close(() => resolve())); }
});

it.each([false, true])("silent 25-minute trade socket reconnects (ping supported=%s)", async ping => {
  vi.useFakeTimers(); vi.setSystemTime(100000);
  const sockets: Socket[] = [], events: any[] = [];
  const stop = new AbortController();
  const done = runWsLiveSmoke({ venues: ["binance"], symbols: ["BTC"], tradeOnly: true, operationalSession: true,
    maxRuntimeMs: 25 * 60_000, closeGraceMs: 0, signal: stop.signal, reconnectRandom: () => 0,
    diagnosticSink: e => events.push(e), socketFactory: () => {
      const socket = new Socket(); if (!ping) Object.assign(socket, { ping: undefined });
      sockets.push(socket); setTimeout(() => socket.emit("open"), 0); return socket;
    } });
  await vi.advanceTimersByTimeAsync(ping ? 36_002 : 61_002);
  expect(sockets[0]!.terminated).toBe(true);
  expect(sockets.length).toBeGreaterThan(1);
  expect(events.find(e => e.event_type === "SOURCE_STALL").phase).toBe(ping ? "PONG_TIMEOUT" : "FRAME_SILENCE");
  await vi.advanceTimersByTimeAsync(25 * 60_000);
  expect((await done).stopReason).toBe("max_runtime_reached");
  expect(vi.getTimerCount()).toBe(0);
});

it("handshake failures beyond 60 seconds recover with ACK and trades on the new connection", async () => {
  vi.useFakeTimers(); vi.setSystemTime(100000);
  const events: any[] = [], sockets: Socket[] = [];
  const stop = new AbortController();
  const done = runWsLiveSmoke({ venues: ["okx"], symbols: ["BTC"], tradeOnly: true, operationalSession: true,
    maxRuntimeMs: 300000, closeGraceMs: 0, signal: stop.signal, reconnectRandom: () => 0,
    diagnosticSink: e => events.push(e), socketFactory: () => {
      const socket = new Socket(); sockets.push(socket);
      setTimeout(() => {
        if (Date.now() < 180000) socket.emit("error", new Error("Opening handshake has timed out"));
        else {
          socket.emit("open");
          socket.emit("message", JSON.stringify({ event: "subscribe", arg: { channel: "trades", instId: "BTC-USDT-SWAP" } }));
          socket.emit("message", JSON.stringify({ arg: { channel: "trades", instId: "BTC-USDT-SWAP" }, data: [{ instId: "BTC-USDT-SWAP", tradeId: "1", px: "60000", sz: "1", side: "buy", ts: String(Date.now()) }] }));
        }
      }, 10_000); return socket;
    } });
  await vi.advanceTimersByTimeAsync(120000);
  expect(events.filter(e => e.event_type === "SOURCE_RECOVERY").map(e => e.result)).toEqual(["FAILED", "RECOVERED"]);
  stop.abort(); await vi.advanceTimersByTimeAsync(1); await done;
});

it("preserves frame-based liveness while recording missing Pong evidence separately", async () => {
  vi.useFakeTimers(); vi.setSystemTime(100000);
  const socket = new Socket(), events: any[] = [], stop = new AbortController();
  const done = runWsLiveSmoke({ venues: ["binance"], symbols: ["BTC"], tradeOnly: true, operationalSession: true,
    signal: stop.signal, maxRuntimeMs: 60000, closeGraceMs: 0, diagnosticSink: e => events.push(e), socketFactory: () => socket });
  socket.emit("open");
  for (let i = 0; i < 36; i++) { socket.emit("message", "{}"); await vi.advanceTimersByTimeAsync(1000); }
  expect(events.find(e => e.event_type === "SOURCE_STALL")).toBeUndefined();
  stop.abort(); await vi.advanceTimersByTimeAsync(1); await done;
  expect(events.find(e => e.event_type === "WS_CLOSE")).toMatchObject({ root_cause: "UNKNOWN", local_close_requested: true, since_last_pong_ms: null });
  expect(events.every(e => e.connection_id === e.cycle_id)).toBe(true);
});

it("local WebSocket server supplies pong and separate connection timing diagnostics", async () => {
  const server = new WebSocketServer({ port: 0, host: "127.0.0.1" });
  await once(server, "listening");
  const address = server.address() as { port: number };
  const socket = createDefaultWebSocket(`ws://127.0.0.1:${address.port}`);
  const timings: any[] = [];
  socket.on("connection_timing", e => timings.push(e));
  try {
    await once(socket as EventEmitter, "open");
    const pong = once(socket as EventEmitter, "pong"); socket.ping!(); await pong;
    expect(timings).toHaveLength(1);
    expect(timings[0]).toMatchObject({ dns_ms: 0, tls_handshake_ms: null, error_stage: null });
    expect(timings[0].tcp_connect_ms).toBeGreaterThanOrEqual(0);
  } finally {
    socket.terminate!();
    for (const peer of server.clients) peer.terminate();
    await new Promise<void>(resolve => server.close(() => resolve()));
  }
});

it("terminates a real local socket with missing pong and reconnects", async () => {
  const server = new WebSocketServer({ port: 0, host: "127.0.0.1", autoPong: false });
  await once(server, "listening");
  let clock = Date.now();
  const events: any[] = [];
  const stop = new AbortController();
  const connected = once(server, "connection");
  const done = runWsLiveSmoke({ venues: ["binance"], symbols: ["BTC"], tradeOnly: true, operationalSession: true,
    now: () => clock, maxRuntimeMs: 120000, signal: stop.signal, closeGraceMs: 0, reconnectRandom: () => 0,
    diagnosticSink: e => events.push(e), socketFactory: () => createDefaultWebSocket(`ws://127.0.0.1:${(server.address() as { port: number }).port}`) });
  try {
    const [peer] = await connected;
    await vi.waitFor(() => expect(events.some(e => e.event_type === "WS_OPEN")).toBe(true));
    const ping = once(peer, "ping"); clock += 15000; await ping;
    const replacement = once(server, "connection"); clock += 20000; await replacement;
    expect(events.find(e => e.event_type === "SOURCE_STALL")).toMatchObject({ phase: "PONG_TIMEOUT" });
    expect(events.some(e => e.event_type === "WS_RECONNECT_ATTEMPT")).toBe(true);
    const link = events.find(e => e.event_type === "WS_RECONNECT_LINK");
    const scheduled = events.find(e => e.event_type === "WS_RECONNECT_SCHEDULED");
    expect(link.reconnect_delay_ms).toBe(Date.parse(link.timestamp_utc)-Date.parse(scheduled.timestamp_utc));
    expect(link.scheduled_delay_ms).toBeGreaterThanOrEqual(1000);
  } finally {
    stop.abort(); await done;
    for (const peer of server.clients) peer.terminate();
    await new Promise<void>(resolve => server.close(() => resolve()));
  }
}, 10000);
