import { EventEmitter } from "node:events";
import { PassThrough } from "node:stream";
import { describe, expect, it, vi } from "vitest";
import { ReconnectBudget } from "../src/reconnect.js";
import { Supervisor, type VenueWorkerResult } from "../src/supervisor.js";
import { trade } from "./helpers.js";
import { mkdtemp, rm } from "node:fs/promises";
import os from "node:os";
import path from "node:path";

const policy = { delays_ms: [0], max_delay_ms: 0, max_restarts_per_hour: 100, cooldown_ms: 0, terminal_failures: 3 };

describe("worker retry lifecycle", () => {
  it("enters cooldown after 24 consecutive unrecovered failures", () => {
    const budget = new ReconnectBudget({ ...policy, terminal_failures: 24 });
    for (let failure = 1; failure < 24; failure += 1) expect(budget.next(failure).state).toBe("RECONNECT");
    expect(budget.next(24).state).toBe("TERMINAL_DEGRADED");
  });

  it("starts later failures from a fresh budget after one valid event", async () => {
    const result = await runWorker([
      {},
      {},
      { event: true },
      {},
      { connected: true, stopReason: "max_runtime_reached" }
    ]);
    expect(result.attempts).toBe(5);
    // Retry-budget recovery alone supplies no deadline proof.
    expect(result.terminal_state).toBe("DEGRADED");
  });

  it("does not accumulate failures across multiple recovery cycles", async () => {
    const result = await runWorker([
      { connected: true, event: true },
      { connected: true, event: true },
      { connected: true, event: true },
      { connected: true, stopReason: "max_runtime_reached" }
    ]);
    expect(result.attempts).toBe(4);
    expect(result.events).toBe(3);
    // Retry-budget recovery alone supplies no deadline proof.
    expect(result.terminal_state).toBe("DEGRADED");
  });

  it("does not treat socket-open alone as recovery", async () => {
    const result = await runWorker([{ connected: true }, { connected: true }, { connected: true }]);
    expect(result.connected).toBe(true);
    expect(result.attempts).toBeGreaterThan(3);
  });

  it("keeps isolated reconnect budgets independent", () => {
    const firstSegment = new ReconnectBudget(policy);
    firstSegment.next(0); firstSegment.next(1);
    expect(firstSegment.next(2).state).toBe("TERMINAL_DEGRADED");

    const secondBudget = new ReconnectBudget(policy);
    expect(secondBudget.failureCount).toBe(0);
    expect(secondBudget.next(3).state).toBe("RECONNECT");
  });

  it("passes WatermarkManager sequences only to replacement Deribit workers", () => {
    const environments: NodeJS.ProcessEnv[] = [];
    const observedLanes = new Set(["deribit|perp|BTCUSDT|TRADE", "deribit|perp|ETHUSDT|TRADE"]);
    const supervisor = Object.assign(Object.create(Supervisor.prototype) as Record<string, unknown>, {
      config: {
        paths: { workstation_root: "workstation", node_path: "node" },
        required_lanes: ["deribit|perp|BTCUSDT|TRADE", "deribit|perp|ETHUSDT|TRADE", "okx|perp|BTCUSDT|TRADE"]
      },
      watermarks: { all: () => [
        { lane_id: "deribit|perp|BTCUSDT|TRADE", source_sequence_watermark: 100 },
        { lane_id: "deribit|perp|ETHUSDT|TRADE", source_sequence_watermark: 200 }
      ] },
      observedLanes,
      owner: { spawn: (_job: string, _node: string, _args: string[], options: { env: NodeJS.ProcessEnv }) => {
        environments.push(options.env); return {};
      } }
    }) as unknown as { spawnWorkstationWorker(venue: "deribit" | "okx", market: "perp", job: string, duration: number, attempt: number): unknown };

    supervisor.spawnWorkstationWorker("deribit", "perp", "initial", 1_000, 1);
    supervisor.spawnWorkstationWorker("deribit", "perp", "replacement", 1_000, 2);
    supervisor.spawnWorkstationWorker("okx", "perp", "other", 1_000, 2);
    observedLanes.clear();
    supervisor.spawnWorkstationWorker("deribit", "perp", "untrusted", 1_000, 2);

    expect(environments).toEqual([
      { WS_WORKER_ATTEMPT: "1", DERIBIT_SEQUENCE_BASELINES: undefined },
      { WS_WORKER_ATTEMPT: "2", DERIBIT_SEQUENCE_BASELINES: JSON.stringify({ BTCUSDT: 100, ETHUSDT: 200 }) },
      { WS_WORKER_ATTEMPT: "2", DERIBIT_SEQUENCE_BASELINES: undefined },
      { WS_WORKER_ATTEMPT: "2", DERIBIT_SEQUENCE_BASELINES: undefined }
    ]);
  });

  it("writes a terminal worker's direct reason to Runtime stderr", async () => {
    const stderr = vi.spyOn(console, "error").mockImplementation(() => undefined);
    try {
      const result = await runWorker([
        { stderr: "FAKE_TERMINAL_REASON", exitCode: 23 },
        { stderr: "FAKE_TERMINAL_REASON", exitCode: 23 },
        { stderr: "FAKE_TERMINAL_REASON", exitCode: 23 }
      ]);
      expect(result.attempts).toBeGreaterThan(3);
      const terminal = stderr.mock.calls.map(([line]) => String(line)).find((line) => line.startsWith("{"));
      expect(JSON.parse(terminal!)).toMatchObject({
        type: "WORKER_TERMINAL_FAILURE",
        worker: "deribit-perp",
        exit_code: 23,
        signal: null,
        reason: "FAKE_TERMINAL_REASON",
        stderr_tail: "FAKE_TERMINAL_REASON"
      });
    } finally {
      stderr.mockRestore();
    }
  });

  it("correlates socket error, close, worker exit, and reconnect without changing backoff", async () => {
    const stderr = vi.spyOn(console, "error").mockImplementation(() => undefined);
    try {
      await runWorker([
        { cycleId: "cycle-1", stderr: "direct failure" },
        { cycleId: "cycle-2", connected: true, stopReason: "max_runtime_reached" }
      ], { ...policy, delays_ms: [7], max_delay_ms: 7 });
      const diagnostics = stderr.mock.calls
        .map(([line]) => String(line))
        .filter((line) => line.startsWith("WS_SESSION_DIAG "))
        .map((line) => JSON.parse(line.slice("WS_SESSION_DIAG ".length)) as Record<string, unknown>);
      const firstCycle = diagnostics.filter((event) => event.cycle_id === "cycle-1" || event.previous_cycle_id === "cycle-1");
      expect(firstCycle.map((event) => event.event_type)).toEqual(expect.arrayContaining([
        "WS_CONNECT_ATTEMPT", "WS_ERROR", "WS_CLOSE", "WS_WORKER_EXIT", "WS_RECONNECT_SCHEDULED"
      ]));
      expect(firstCycle.filter((event) => event.event_type === "WS_CLOSE")).toHaveLength(1);
      expect(firstCycle.find((event) => event.event_type === "WS_RECONNECT_SCHEDULED")).toMatchObject({ next_attempt: 2, backoff_ms: 7 });
      expect(diagnostics.find((event) => event.event_type === "WS_CONNECT_ATTEMPT" && event.cycle_id === "cycle-2")).toBeDefined();
    } finally {
      stderr.mockRestore();
    }
  });
});

type Attempt = { event?: boolean; connected?: boolean; stopReason?: string; stderr?: string; exitCode?: number; cycleId?: string };

async function runWorker(attempts: Attempt[], reconnect = policy): Promise<VenueWorkerResult> {
  const root = await mkdtemp(path.join(os.tmpdir(), "worker-diagnostics-"));
  let attemptIndex = 0;
  const supervisor = Object.assign(Object.create(Supervisor.prototype) as Record<string, unknown>, {
    stopping: false,
    capturePids: new Set(),
    streams: new Set(),
    config: { reconnect, paths: { state_root: root } },
    watermarks: { transportSessionInterrupted() {} },
    owner: { isOwned: () => false, stopExact: () => false },
    spawnWorkstationWorker: () => {
      const attempt = attempts[attemptIndex++] ?? {};
      const stdout = new PassThrough();
      const stderr = new PassThrough();
      const child = Object.assign(new EventEmitter(), { stdout, stderr });
      setImmediate(() => {
        if (attempt.cycleId) {
          for (const event_type of ["WS_CONNECT_ATTEMPT", ...(attempt.stopReason ? [] : ["WS_ERROR", "WS_CLOSE"])]) {
            stderr.write(`WS_SESSION_DIAG ${JSON.stringify({ event_type, cycle_id: attempt.cycleId, direct_reason: event_type === "WS_CLOSE" ? "fake close" : undefined })}\n`);
          }
        }
        if (attempt.event) stdout.write(`${JSON.stringify({ type: "event", event: trade("deribit", attemptIndex) })}\n`);
        if (attempt.connected || attempt.stopReason) stderr.write(`${JSON.stringify({ type: "session_report", report: { session: { stopReason: attempt.stopReason, venues: [{ connected: attempt.connected === true }] } } })}\n`);
        if (attempt.stderr) stderr.write(attempt.stderr);
        if (attempt.stopReason === "max_runtime_reached") (supervisor as any).stopping = true;
        stdout.end(); stderr.end(); child.emit("exit", attempt.exitCode ?? 1, null); child.emit("close", attempt.exitCode ?? 1, null);
      });
      return { child, owned_pid: attemptIndex };
    }
  }) as unknown as {
    runWorker(result: VenueWorkerResult, jobId: string, endAt: number, onEvent: (event: unknown) => void): Promise<VenueWorkerResult>;
  };
  try { return await supervisor.runWorker(workerResult(), "retry-test", Date.now() + 1_000, () => {}); }
  finally { await rm(root, { recursive: true, force: true }); }
}

function workerResult(): VenueWorkerResult {
  return {
    venue: "deribit", market_type: "perp", attempts: 0, exit_codes: [], events: 0, connected: false,
    source_identity_blocked: 0, normalization_rejections: 0, subscription_acknowledgements: 0,
    subscription_channels_sent: [], subscription_channels_acknowledged: [], subscription_errors: 0,
    transport_interruptions: 0, connection_errors: 0, stop_reasons: [], terminal_state: "DEGRADED", session_reports: []
  };
}
