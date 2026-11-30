import { EventEmitter } from "node:events";
import { PassThrough } from "node:stream";
import { afterEach, expect, it, vi } from "vitest";
import { Supervisor, requiredWorkerResults } from "../src/supervisor.js";
import { normalizationReadiness } from "../src/microstructure-capture.js";
import { NormalizationEvidence } from "../src/normalization-evidence.js";
import { mkdtemp, rm } from "node:fs/promises";
import os from "node:os";
import path from "node:path";
afterEach(() => vi.restoreAllMocks());

async function worker(attempts: any[]) {
  const root = await mkdtemp(path.join(os.tmpdir(), "worker-evidence-"));
  let clock = 1000, index = 0;
  vi.spyOn(Date, "now").mockImplementation(() => clock);
  vi.spyOn(console, "error").mockImplementation(() => {});
  const run: any = Object.assign(Object.create(Supervisor.prototype), {
    capturePids: new Set(),
    stopping: false, streams: new Set(), config: { paths: { state_root: root }, reconnect: { delays_ms: [0], max_delay_ms: 0, max_restarts_per_hour: 10, cooldown_ms: 0, terminal_failures: 2 } },
    watermarks: { transportSessionInterrupted() {} }, owner: { isOwned: () => false },
    spawnWorkstationWorker: () => {
      const a = attempts[index++] ?? { at: 61000 };
      if (a.spawnAt) clock = a.spawnAt;
      const child = Object.assign(new EventEmitter(), { stdout: new PassThrough(), stderr: new PassThrough() });
      setImmediate(() => {
        child.stdout.write(JSON.stringify({ type: "event", event: {} }) + "\n");
        for (const diagnostic of a.diagnostics ?? []) child.stderr.write("WS_SESSION_DIAG " + JSON.stringify(diagnostic) + "\n");
        clock = a.at;
        if (a.report) child.stderr.write(JSON.stringify({ type: "session_report", stdout_backpressure: a.backpressure ?? false, report: { rejected_invalid_event: 0, session: { startedAt: new Date(a.start ?? 1000).toISOString(), finishedAt: new Date(clock).toISOString(), durationMs: clock - (a.start ?? 1000), stopReason: a.reason ?? "max_runtime_reached", venues: [{ connected: true, normalizationErrors: a.errors ?? 0 }] } } }) + "\n");
        child.stdout.end(); child.stderr.end(); child.emit("close", a.code ?? 0, null);
      });
      return { child, owned_pid: index };
    }
  });
  const result = requiredWorkerResults(["okx|perp|BTCUSDT|TRADE"], [])[0]!;
  try { return await run.runWorker(result, "fixture", 61000, () => {}); }
  finally { await rm(root, { recursive: true, force: true }); }
}

const rejection = { event_type: "NORMALIZATION_REJECTED", cycle_id: "a", received_at: "1970-01-01T00:00:02Z", payload_sha256: "bad" };
it("P0-01 C: rejection survives missing terminal report and healthy replacement", async () => {
  const r = await worker([{ at: 2000, diagnostics: [rejection], code: 1 }, { at: 61000, start: 2000, report: true }]);
  expect(r.normalization_rejections).toBe(1);
  expect(normalizationReadiness(0, [r]).normalization_result).toBe("FAIL");
});
it("deduplicates live and terminal rejection totals", async () => {
  const r = await worker([{ at: 61000, diagnostics: [rejection], report: true, errors: 1 }]);
  expect(r.normalization_rejections).toBe(1);
});
it("P0-02: persisted fresh events do not prove early backpressure coverage", async () => {
  const r = await worker([{ at: 60000, report: true, reason: "user_interrupt", backpressure: true, code: 3 }]);
  expect(r.connected && r.events > 0).toBe(true);
  expect(r.terminal_state).not.toBe("COMPLETED");
});
it("requires complete normalization evidence even when no rejection was seen", async () => {
  const r = await worker([{ at: 2000, code: 1 }, { at: 61000, start: 2000, report: true }]);
  expect(normalizationReadiness(0, [r]).normalization_result).toBe("FAIL");
});
it("trade retry chain requires a terminal deadline and records each attempt", async () => {
  const r = await worker([{ at: 2000, report: true, reason: "connection_error", code: 1 }, { at: 61000, start: 2000, report: true }]);
  expect(r.coverage).toMatchObject({ requested_start: 1000, requested_deadline: 61000, result: "PASS" });
  expect(r.coverage.attempts.map((a: any) => a.terminal_reason)).toEqual(["WORKER_FAILED", "DEADLINE_REACHED"]);
  expect(r.normalization_evidence).toMatchObject({ state: "KNOWN_ZERO", complete: true });
});
it("a stale or missing deadline report cannot prove coverage", async () => {
  const r = await worker([{ at: 61000 }]);
  expect(r.coverage.result).toBe("FAIL");
  expect(r.normalization_evidence.state).toBe("INCOMPLETE_EVIDENCE");
});
it("L2 REST/live diagnostics and terminal lane totals use the same canonical aggregation", () => {
  const evidence = new NormalizationEvidence();
  evidence.start("binance-BTCUSDT"); evidence.start("okx-BTCUSDT");
  evidence.observe("binance-BTCUSDT", 1); evidence.observe("binance-BTCUSDT", 2);
  evidence.observe("binance-BTCUSDT", 2); // Duplicate diagnostic, not another rejection.
  evidence.observe("okx-BTCUSDT", 1);
  expect(evidence.summary()).toEqual({ count: 3, complete: false, state: "KNOWN_NONZERO" });
  evidence.finish("binance-BTCUSDT", 2); evidence.finish("okx-BTCUSDT", 1);
  expect(evidence.summary()).toEqual({ count: 3, complete: true, state: "KNOWN_NONZERO" });
});
