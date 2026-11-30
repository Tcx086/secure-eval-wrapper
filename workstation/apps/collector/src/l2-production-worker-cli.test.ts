import { Writable } from "node:stream";
import { afterEach, expect, it, vi } from "vitest";

const smoke = vi.hoisted(() => vi.fn());
vi.mock("./ws/live-smoke-runner", () => ({ runWsLiveSmoke: smoke }));
afterEach(() => { vi.restoreAllMocks(); vi.resetModules(); });

it.each([false, true])("L2 CLI preserves ordered output and aborts on overflow (%s)", async overflow => {
  const chunks: string[] = [], diagnostics: string[] = [];
  const stream = new Writable({ highWaterMark: 1024, write(chunk, _encoding, done) {
    chunks.push(String(chunk)); setImmediate(done);
  } });
  vi.spyOn(process, "stdout", "get").mockReturnValue(stream as typeof process.stdout);
  vi.spyOn(process, "disconnect").mockImplementation(() => {});
  vi.spyOn(process.stderr, "write").mockImplementation((chunk: any) => { diagnostics.push(String(chunk)); return true; });
  let signal!: AbortSignal;
  smoke.mockImplementation(async options => {
    signal = options.signal;
    for (let index = 0; index < (overflow ? 1 : 100); index++) {
      options.diagnosticSink({ event_type: "FIXTURE", index, payload: "x".repeat(overflow ? 9 * 1024 * 1024 : 2048) });
    }
    return { startedAt: new Date().toISOString(), finishedAt: new Date().toISOString(),
      durationMs: 1000, stopReason: "max_runtime_reached", sourceLiveAtStop: ["binance:BTCUSDT"] };
  });
  const exitCode = process.exitCode;
  try {
    const { main } = await import("./l2-production-worker-cli");
    const run = main(["--venue", "binance", "--symbols", "BTCUSDT", "--duration-ms", "1000"]);
    if (overflow) {
      await expect(run).rejects.toThrow("JSON_OUTPUT_BUFFER_LIMIT");
      expect(signal.aborted).toBe(true);
      expect(diagnostics.join("")).toContain("L2_OUTPUT_FAILED JSON_OUTPUT_BUFFER_LIMIT");
      expect(chunks.join("")).not.toContain("worker_complete");
    } else {
      await run;
      const messages = chunks.join("").trim().split("\n").map(line => JSON.parse(line));
      expect(messages[0].type).toBe("worker_started");
      expect(messages.filter(m => m.type === "transport_diagnostic").map(m => m.index)).toEqual(Array.from({ length: 100 }, (_, i) => i));
      expect(messages.at(-1).type).toBe("worker_complete");
      expect(signal.aborted).toBe(false);
      expect(diagnostics).toEqual([]);
    }
  } finally { process.exitCode = exitCode; stream.destroy(); }
});

it("keeps the planned deadline listener until pending output has drained", async () => {
  const previous=process.listenerCount("SIGUSR2"), exitCode=process.exitCode;
  let release: (()=>void)|undefined, hold=true;
  const stream=new Writable({highWaterMark:1,write(_chunk,_encoding,done){if(hold)release=done;else done();}});
  vi.spyOn(process,"stdout","get").mockReturnValue(stream as typeof process.stdout);
  vi.spyOn(process,"disconnect").mockImplementation(()=>{});
  vi.stubEnv("MICROSTRUCTURE_MANAGED_LINUX","1");
  const deadline=Date.now()+500;
  vi.stubEnv("MICROSTRUCTURE_CANARY_DEADLINE_MS",String(deadline));
  smoke.mockImplementation(async()=>({startedAt:new Date().toISOString(),finishedAt:new Date(deadline).toISOString(),
    durationMs:500,stopReason:"max_runtime_reached",sourceLiveAtStop:["binance:BTCUSDT"]}));
  try {
    const {main}=await import("./l2-production-worker-cli");
    const done=main(["--venue","binance","--symbols","BTCUSDT","--duration-ms","1000"]);
    await new Promise(resolve=>setImmediate(resolve));
    expect(process.listenerCount("SIGUSR2")).toBe(previous+1);
    expect(process.emit("SIGUSR2")).toBe(true);
    hold=false;const held=release;release=undefined;held?.();await done;
    expect(process.listenerCount("SIGUSR2")).toBe(previous);
  } finally {vi.unstubAllEnvs();hold=false;release?.();stream.destroy();process.exitCode=exitCode;}
});
