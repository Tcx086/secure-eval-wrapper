import { Writable } from "node:stream";
import { afterEach, expect, it, vi } from "vitest";

const polls = vi.hoisted(() => ({ run: vi.fn(), emit: vi.fn() }));
vi.mock("./specialized-public-feed", async original => ({
  ...await original<typeof import("./specialized-public-feed")>(),
  runCadencedPoll: polls.run,
  pollDeribitOptions: polls.emit,
  runDeribitOptionTrades: async (options: any) => { options.onConnected(); }
}));
afterEach(() => { vi.restoreAllMocks(); vi.resetModules(); });

it.each([2, 500, 6000])("options CLI handles a %i ms consumer with bounded output", async consumerDelay => {
  const stalled = consumerDelay > 5000;
  const rowCount = consumerDelay === 2 ? 100 : 3;
  const chunks: string[] = [], diagnostics: string[] = [];
  const stream = new Writable({ highWaterMark: 1024, write(chunk, _encoding, done) {
    chunks.push(String(chunk)); if (!stalled) setTimeout(done, consumerDelay);
  } });
  vi.spyOn(process, "stdout", "get").mockReturnValue(stream as typeof process.stdout);
  vi.spyOn(process.stderr, "write").mockImplementation((chunk: any) => { diagnostics.push(String(chunk)); return true; });
  let signal!: AbortSignal;
  polls.run.mockImplementation(async options => {
    try { await options.task(new Date().toISOString()); } catch (error) { options.onError(error); }
  });
  polls.emit.mockImplementation(async options => {
    signal = options.signal;
    for (let index = 0; index < rowCount; index++) {
      await options.emit({ available_time: new Date().toISOString(), index, payload: "x".repeat(100000) });
    }
  });
  const argv = process.argv, exitCode = process.exitCode;
  process.argv = ["node", "fixture", "--source", "deribit", "--max-runtime-ms", "10000", "--interval-ms", "1000", "--timeout-ms", "1000"];
  try {
    await import("./specialized-public-feed-cli");
    const report = diagnostics.filter(line => line.startsWith("{")).map(line => JSON.parse(line)).find(row => row.type === "session_report");
    expect(report.stdout_backpressure).toBe(stalled);
    expect(signal.aborted).toBe(stalled);
    if (!stalled) await new Promise<void>(resolve => stream.write("", () => resolve()));
    const messages = chunks.join("").trim().split("\n").map(line => JSON.parse(line));
    expect(messages.filter(m => m.type === "event").map(m => m.event.index)).toEqual(stalled ? [0] : Array.from({ length: rowCount }, (_, i) => i));
    expect(messages.some(m => m.type === "status")).toBe(!stalled);
    if (stalled) expect(report.output_failure).toBe("JSON_OUTPUT_DRAIN_TIMEOUT");
  } finally { process.argv = argv; process.exitCode = exitCode; stream.destroy(); }
}, 12000);
