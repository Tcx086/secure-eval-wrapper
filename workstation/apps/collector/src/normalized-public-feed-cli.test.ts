import { Writable } from "node:stream";
import { afterEach, expect, it, vi } from "vitest";

const feed = vi.hoisted(() => vi.fn());
vi.mock("./ws/normalized-public-feed", () => ({ startNormalizedPublicFeed: feed }));
vi.mock("./ws/live-smoke-runner", () => ({ DEFAULT_WS_LIVE_SMOKE_VENUES: ["binance", "okx"] }));
afterEach(() => { vi.restoreAllMocks(); vi.unstubAllEnvs(); vi.resetModules(); });

it.each([false, true])("Trade CLI keeps facts ahead of barriers and reports bounded output failure (overflow=%s)", async overflow => {
  const chunks: string[] = [], diagnostics: string[] = [];
  const stream = new Writable({ highWaterMark: 1024, write(chunk, _encoding, done) { chunks.push(String(chunk)); setImmediate(done); } });
  vi.spyOn(process, "stdout", "get").mockReturnValue(stream as typeof process.stdout);
  vi.spyOn(process.stderr, "write").mockImplementation((chunk: any) => { diagnostics.push(String(chunk)); return true; });
  vi.stubEnv("V2_HOURLY_BARRIERS", "1");
  const argv = process.argv, exitCode = process.exitCode;
  process.argv = ["node", "cli", "--venue", "binance", "--market-type", "perp", "--symbols", "BTC", "--max-runtime-ms", "1000"];
  const stop = vi.fn();
  feed.mockImplementation(options => {
    const started = Date.now();
    for (let index = 0; index < (overflow ? 1 : 5000); index++) options.onEvent({ available_time: new Date(started).toISOString(), index,
      payload: "x".repeat(overflow ? 9 * 1024 * 1024 : 100) });
    return { stop, done: Promise.resolve({ session: { stopReason: "max_runtime_reached", finishedAt: new Date(started + 1).toISOString(),
      venues: [{ connected: true, connectionErrors: [] }] } }) };
  });
  try {
    await import("./normalized-public-feed-cli");
    const report = diagnostics.filter(line => line.startsWith("{")).map(line => JSON.parse(line)).find(item => item.type === "session_report");
    expect(process.exitCode).toBe(overflow ? 3 : 0);
    expect(report.stdout_backpressure).toBe(overflow);
    const messages = chunks.join("").trim().split("\n").filter(Boolean).map(line => JSON.parse(line));
    if (overflow) {
      expect(report.output_failure).toBe("JSON_OUTPUT_BUFFER_LIMIT");
      expect(stop).toHaveBeenCalled();
      expect(messages).toEqual([]);
    } else {
      expect(report.output_pressure.episodes).toBeGreaterThan(0);
      expect(messages.slice(0, -1).map(message => message.event.index)).toEqual(Array.from({ length: 5000 }, (_, index) => index));
      expect(messages.at(-1)).toMatchObject({ type: "hourly_barrier", result: "PASS", final: true });
      expect(stop).not.toHaveBeenCalled();
    }
  } finally { process.argv = argv; process.exitCode = exitCode; stream.destroy(); }
});

it.each(["complete", "missing-ack", "reconnect"])("Trade v2 requires current ACK plus facts for both lanes (%s)", async scenario => {
  const chunks: string[] = [];
  const stream = new Writable({ write(chunk, _encoding, done) { chunks.push(String(chunk)); done(); } });
  vi.spyOn(process, "stdout", "get").mockReturnValue(stream as typeof process.stdout);
  vi.spyOn(process.stderr, "write").mockImplementation(() => true);
  vi.stubEnv("V2_HOURLY_BARRIERS", "1"); vi.stubEnv("V2_PRODUCER_BARRIER_SCHEMA", "v2-producer-barrier-v2");
  const argv = process.argv, exitCode = process.exitCode, HOUR = 3_600_000;
  let now = 0;
  vi.spyOn(Date, "now").mockImplementation(() => now);
  process.argv = ["node", "cli", "--venue", "okx", "--market-type", "perp", "--symbols", "BTC,ETH", "--max-runtime-ms", String(3*HOUR)];
  feed.mockImplementation(options => {
    const diag = (event_type: string, cycle_id: string, symbol?: string) => options.diagnosticSink({ event_type, cycle_id, symbol, timestamp_utc: new Date(now++).toISOString() });
    const connect = (cycle: string) => {
      diag("WS_OPEN", cycle);
      diag("WS_SUBSCRIBE_ACK", cycle, "BTC");
      diag("WS_SUBSCRIBE_ACK", scenario === "missing-ack" ? "stale-cycle" : cycle, "ETH");
      for (const symbol of ["BTC", "ETH"]) options.onEvent({ symbol, available_time: new Date(now++).toISOString() });
    };
    connect("c1");
    if (scenario === "reconnect") { now = HOUR+10; diag("WS_CLOSE", "c1"); connect("c2"); }
    now = 3*HOUR;
    return { stop: vi.fn(), done: Promise.resolve({ session: { stopReason: "max_runtime_reached", finishedAt: new Date(now).toISOString(),
      venues: [{ connected: true, connectionErrors: [] }] } }) };
  });
  try {
    await import("./normalized-public-feed-cli");
    const barriers = chunks.join("").trim().split("\n").map(line => JSON.parse(line)).filter(row => row.type === "hourly_barrier");
    expect(barriers.map(row => row.result)).toEqual(scenario === "complete" ? ["FAIL", "PASS", "PASS"]
      : scenario === "reconnect" ? ["FAIL", "FAIL", "PASS"] : ["FAIL", "FAIL", "FAIL"]);
  } finally { process.argv = argv; process.exitCode = exitCode; stream.destroy(); }
});
