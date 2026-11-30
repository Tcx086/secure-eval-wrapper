import { mkdtemp, readFile, readdir, rm, stat } from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import { expect, test, vi } from "vitest";
import { DiagnosticJournal, DiagnosticLines } from "../src/diagnostics.js";
import { ProcessOwner } from "../src/process-owner.js";
import { PythonBridge } from "../src/python-bridge.js";
import { Supervisor, requiredWorkerResults } from "../src/supervisor.js";
import { LandingCoordinator } from "../src/landing.js";
import { testConfig } from "./helpers.js";

test.each(["normal", "timeout", "abnormal", "large-stderr"])("bridge persists %s evidence before supervisor shutdown", async mode => {
  const root = await mkdtemp(path.join(os.tmpdir(), "v2-diagnostic-"));
  const owner = new ProcessOwner("diagnostic-test"), spawn = owner.spawn.bind(owner);
  const code = mode === "timeout" ? "process.stderr.write('V2_STAGE '+JSON.stringify({stage:'WORK_START'})+'\\n');setInterval(()=>{},1000)"
    : mode === "abnormal" ? "process.stderr.write('source failure password=supersecret');process.exitCode=23"
    : mode === "large-stderr" ? "process.stderr.write('x'.repeat(2*1024*1024)+'\\n');process.stderr.write('HTTP_ERROR 502\\n');process.exitCode=9"
    : "process.stderr.write('V2_STAGE '+JSON.stringify({stage:'WORK_COMPLETE'})+'\\n');process.stdout.write(JSON.stringify({verdict:'PASS',certificate_hash:'a'.repeat(64)}))";
  vi.spyOn(owner, "spawn").mockImplementation(job => spawn(job, process.execPath, ["-e", code], { stdio: ["ignore", "pipe", "pipe"] }));
  const bridge = new PythonBridge({ paths: { python_path: process.execPath, backtest_root: root } }, owner, { directory: root, run_id: "diagnostic-run" });
  try {
    const result = bridge.runModule("diagnostic", ["turn"], "work", mode === "timeout" ? 500 : 5000, "test bridge",
      { operation_id: "stable-operation", segment: { start_ms: 0, end_ms: 3600000 }, deadline_monotonic_ms: performance.now() + 600000 });
    // Observe fast rejection before polling; the original promise is still asserted below.
    void result.catch(() => {});
    await vi.waitFor(async () => expect(await readFile(path.join(root, "bridge.jsonl"), "utf8")).toContain('"CALL_START"'));
    if (mode === "normal") expect(await result).toMatchObject({ verdict: "PASS" });
    else await expect(result).rejects.toThrow("failed");
    const text = await readFile(path.join(root, "bridge.jsonl"), "utf8");
    const events = text.trim().split("\n").map(line => JSON.parse(line));
    expect(events.every(event => event.operation_id === "stable-operation" && Number.isFinite(event.monotonic_ms) && Number.isFinite(Date.parse(event.utc)))).toBe(true);
    expect(events.map(event => event.stage)).toEqual(expect.arrayContaining(["PROCESS_CREATED", "EXIT_OBSERVED", "DRAIN_COMPLETE"]));
    if (mode === "timeout") expect(events.find(event => event.stage === "TIMEOUT")).toMatchObject({ termination_action: "KILL_OWNED_CHILD_HANDLE", classification: "timeout", last_child_stage: "WORK_START" });
    if (mode === "normal") expect(events.map(event => event.stage)).toEqual(expect.arrayContaining(["CHILD_STAGE", "PARSE_END", "CALL_END"]));
    if (mode === "large-stderr") expect(events.find(event => event.stage === "DRAIN_COMPLETE")).toMatchObject({ stderr_truncated: true, exit_code: 9, classification: "ABNORMAL_EXIT" });
    expect(text).not.toContain("supersecret");
    expect(text.length).toBeLessThan(20000);
    expect(owner.ownedPids()).toEqual([]);
    expect(() => owner.stopExact(process.pid)).toThrow("unowned PID");
  } finally { owner.stopAllOwned(); vi.restoreAllMocks(); await rm(root, { recursive: true, force: true }); }
});

test("producer line and durable journal stay bounded beyond 1 MiB, retaining classification", async () => {
  const root = await mkdtemp(path.join(os.tmpdir(), "v2-lines-"));
  const file = path.join(root, "events.jsonl"), journal = new DiagnosticJournal(file, 16384);
  const lines = new DiagnosticLines((prefix, discarded) => journal.append({ classification: "HTTP_ERROR", prefix, discarded_chars: discarded, truncated: discarded > 0 }));
  try {
    lines.push('SPECIALIZED_SOURCE_ERROR {"classification":"HTTP_ERROR","message":"password=private ');
    for (let n = 0; n < 128; n++) lines.push("x".repeat(16384));
    lines.push('"}\n');
    const event = JSON.parse((await readFile(file, "utf8")).trim().split("\n").at(-1)!);
    expect(event).toMatchObject({ classification: "HTTP_ERROR", truncated: true });
    expect(event.discarded_chars).toBeGreaterThan(1024 * 1024);
    expect(JSON.stringify(event)).not.toContain("private");
    for (let n = 0; n < 100; n++) journal.append({ classification: "HTTP_ERROR", message: "x".repeat(4000), api_key: "private" });
    const names = await readdir(root);
    expect(names).toHaveLength(2);
    for (const name of names) expect((await stat(path.join(root, name))).size).toBeLessThanOrEqual(16384);
  } finally { await rm(root, { recursive: true, force: true }); }
});

test("a diagnostic write failure after spawn closes the owned child", async () => {
  const root = await mkdtemp(path.join(os.tmpdir(), "bridge-journal-failure-"));
  const owner = new ProcessOwner("journal-failure"), spawn = owner.spawn.bind(owner);
  vi.spyOn(owner, "spawn").mockImplementation(job => spawn(job, process.execPath, ["-e", "setInterval(()=>{},1000)"], { stdio: ["ignore", "pipe", "pipe"] }));
  const append = DiagnosticJournal.prototype.append;
  vi.spyOn(DiagnosticJournal.prototype, "append").mockImplementation(function(this: DiagnosticJournal, event) {
    if (event.stage === "PROCESS_CREATED") throw new Error("DISK_WRITE_FAILED");
    append.call(this, event);
  });
  try {
    const bridge = new PythonBridge({ paths: { python_path: process.execPath, backtest_root: root } }, owner, { directory: root, run_id: "fixture" });
    await expect(bridge.runModule("fixture", [], "turn")).rejects.toThrow("DISK_WRITE_FAILED");
    expect(owner.ownedPids()).toEqual([]);
    expect(await readFile(path.join(root, "bridge.jsonl"), "utf8")).toContain('"CALL_FAILED"');
  } finally { vi.restoreAllMocks(); owner.stopAllOwned(); await rm(root, { recursive: true, force: true }); }
});

test.each(["hyperliquid", "okx", "deribit"] as const)("%s diagnostics are durable at the supervisor's receipt boundary", async venue => {
  const root = await mkdtemp(path.join(os.tmpdir(), "v2-producer-journal-")), config = testConfig(root);
  const owner = new ProcessOwner("producer-diagnostic-test"), spawn = owner.spawn.bind(owner);
  const events = venue === "hyperliquid" ? [
    { event_type: "SOURCE_ERROR", classification: "HTTP_ERROR", http_status: 502, request_id: "req-1", cycle_id: "cycle-1", endpoint: "api.hyperliquid.xyz/info" },
    { event_type: "SOURCE_ERROR", classification: "REQUEST_TIMEOUT", http_status: null, request_id: "req-2", cycle_id: "cycle-2" }
  ] : venue === "okx" ? [
    { event_type: "WS_CLOSE", close_code: 1006, cycle_id: "old" },
    { event_type: "SOURCE_RECOVERY", capability: "TRADE_TAPE", result: "RECOVERED", cycle_id: "new", evidence: "CURRENT_CONNECTION_ACK_AND_TRADES" }
  ] : [
    { event_type: "WS_CLOSE", classification: "EVENT_CHANNEL_DISCONNECTED", shared_session_id: "six-products", connection_id: "old" },
    { event_type: "WS_SUBSCRIBE_ACK", reconnect_result: "ACKNOWLEDGED", shared_session_id: "six-products", connection_id: "new" }
  ];
  const payload = events.map(event => `SOURCE_DIAG ${JSON.stringify({ utc: new Date().toISOString(), source: venue, ...event })}\n`).join("");
  vi.spyOn(owner, "spawn").mockImplementation(job => spawn(job, process.execPath, ["-e",
    `process.stderr.write(${JSON.stringify(payload)});process.stderr.write('SOURCE_DIAG {"classification":"ORIGINAL_ERROR","message":"'+'x'.repeat(2*1024*1024)+'"}\\n');setTimeout(()=>process.exit(9),400)`], { stdio: ["ignore", "pipe", "pipe"] }));
  const bridge = new PythonBridge(config, owner), supervisor = new Supervisor(config, new LandingCoordinator(config, bridge, root), owner);
  const result = requiredWorkerResults(config.required_lanes, config.specialized_workers).find(worker => worker.venue === venue)!;
  try {
    const running = (supervisor as any).runWorker(result, "diagnostic-run", Date.now()+300, () => {}, () => {});
    const file = path.join(config.paths.state_root, "producer-diagnostics", `${venue}-${result.market_type}.jsonl`);
    await vi.waitFor(async () => {
      const records = (await readFile(file, "utf8")).trim().split("\n").map(line => JSON.parse(line));
      expect(records.some(record => record.event_type === events[0]!.event_type)).toBe(true);
      expect(records.some(record => record.event_type === "PRODUCER_EXIT")).toBe(false);
    }, { timeout: 1000, interval: 10 });
    await running;
    const text = await readFile(file, "utf8"), records = text.trim().split("\n").map(line => JSON.parse(line));
    for (const event of events) expect(records).toEqual(expect.arrayContaining([expect.objectContaining(event)]));
    expect(records).toEqual(expect.arrayContaining([expect.objectContaining({ event_type: "STDERR_TRUNCATED", classification: "ORIGINAL_ERROR" })]));
    expect(Buffer.byteLength(text)).toBeLessThan(32768);
    expect(result.coverage?.result).toBe("FAIL");
  } finally { owner.stopAllOwned(); vi.restoreAllMocks(); await rm(root, { recursive: true, force: true }); }
});
