import { mkdir, mkdtemp, readFile, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { describe, expect, it } from "vitest";
import { LandingCoordinator } from "../src/landing.js";
import { createResearchRunContract, prepareResearchRun, researchPhase, researchVerdict, runResearchRun, specializedFreshness, type ResearchRunContract } from "../src/research-run.js";
import { parseSpecializedPollError, type SupervisorResult } from "../src/supervisor.js";
import { testConfig } from "./helpers.js";

const START = "2026-09-02T00:00:00.000Z";
const END = "2026-09-09T00:00:00.000Z";

describe("explicit research run", () => {
  it("prepares an immutable contract without scheduler or acquisition plumbing", async () => {
    const rig = await setup("prepare");
    const prepared = await prepareResearchRun(rig.config, rig.contract, { diskFree: async () => 100 * 1024 ** 3, canonicalCommit: async () => rig.contract.canonical_commit });
    expect(prepared).toMatchObject({ status: "PREPARED", contract: rig.contract });
    expect(JSON.parse(await readFile(path.join(rig.contract.state_root, "contract.json"), "utf8"))).toEqual(rig.contract);
    const script = await readFile(path.resolve("operations", "prepare-research-run.ps1"), "utf8");
    expect(script).not.toMatch(/ScheduledTask|AtStartup|StartWhenAvailable|CalendarTrigger/u);
    expect(script).toContain("start-research-run.ps1");
  });

  it("uses absolute [start,end) phases without shifting on restart", () => {
    const window = { formal_start: START, formal_end: END };
    expect(researchPhase(window, Date.parse(START) - 1)).toBe("BEFORE_WINDOW");
    expect(researchPhase(window, Date.parse(START))).toBe("IN_WINDOW");
    expect(researchPhase(window, Date.parse(END) - 1)).toBe("IN_WINDOW");
    expect(researchPhase(window, Date.parse(END))).toBe("AFTER_WINDOW");
    expect(window.formal_end).toBe(END);
  });

  it("waits before start and passes only the remaining absolute duration", async () => {
    const rig = await setup("boundary");
    let clock = Date.parse(START) - 60_000;
    let acquired = 0;
    await runResearchRun(rig.config, rig.contract, {
      now: () => clock,
      wait: async (milliseconds: number) => { clock += milliseconds; },
      diskFree: async () => 100 * 1024 ** 3,
      acquire: async (config: typeof rig.config, contract: ResearchRunContract, duration: number) => {
        acquired += 1;
        expect(config.paths.state_root).toBe(contract.state_root);
        expect(duration).toBe(Date.parse(END) - Date.parse(START));
        return success(contract, duration);
      },
      freeze: async () => ({ manifest_id: "research-capture-manifest:test" })
    });
    expect(acquired).toBe(1);
  });

  it("persists one contract across failed and successful process launches", async () => {
    const rig = await setup("restart");
    const observed: ResearchRunContract[] = [];
    const common = { now: () => Date.parse(START), diskFree: async () => 100 * 1024 ** 3, freeze: async () => ({ manifest_id: "research-capture-manifest:test" }) };
    await expect(runResearchRun(rig.config, rig.contract, { ...common, acquire: async (_config: typeof rig.config, contract: ResearchRunContract) => { observed.push(contract); throw new Error("transient crash"); } })).rejects.toThrow("transient crash");
    await runResearchRun(rig.config, rig.contract, { ...common, acquire: async (_config: typeof rig.config, contract: ResearchRunContract, duration: number) => { observed.push(contract); return success(contract, duration); } });
    expect(observed).toEqual([rig.contract, rig.contract]);
    expect(JSON.parse(await readFile(path.join(rig.contract.state_root, "recovery", "process-launches.json"), "utf8"))).toMatchObject({ count: 2 });
  });

  it.each([
    ["run_id", "research-conflicting-run"],
    ["config_identity", "config:conflicting"],
    ["canonical_commit", "1111111111111111111111111111111111111111"],
    ["formal_start", "2026-09-02T00:01:00.000Z"],
    ["formal_end", "2026-09-08T23:59:00.000Z"]
  ] as const)("rejects a manual resume with conflicting %s", async (field, value) => {
    const rig = await setup(`conflict-${field.replaceAll("_", "-")}`);
    await prepareResearchRun(rig.config, rig.contract, { diskFree: async () => 100 * 1024 ** 3, canonicalCommit: async () => rig.contract.canonical_commit });
    let acquired = false;
    await expect(runResearchRun(rig.config, { ...rig.contract, [field]: value }, { diskFree: async () => 100 * 1024 ** 3, acquire: async () => { acquired = true; throw new Error("must not run"); } })).rejects.toThrow("contract identity mismatch");
    expect(acquired).toBe(false);
  });

  it("does not acquire after the formal end or through a fatal continuation latch", async () => {
    const after = await setup("after");
    let acquired = false;
    expect(await runResearchRun(after.config, after.contract, { now: () => Date.parse(END), diskFree: async () => 100 * 1024 ** 3, recover: async () => undefined, acquire: async () => { acquired = true; throw new Error("must not run"); } })).toMatchObject({ status: "FINALIZATION_NEEDED" });
    expect(acquired).toBe(false);

    const fatal = await setup("fatal");
    await writeFile(path.join(fatal.contract.state_root, "fatal.json"), "{}", "utf8");
    expect(await runResearchRun(fatal.config, fatal.contract, { acquire: async () => { acquired = true; throw new Error("must not run"); } })).toMatchObject({ status: "TERMINAL_FATAL_NOOP" });
    expect(acquired).toBe(false);
  });

  it("keeps explicit V2 output isolated while the legacy landing default is unchanged", async () => {
    const rig = await setup("paths");
    expect(rig.contract.state_root).toContain(rig.contract.run_id);
    expect(rig.contract.landing_root).toBe(path.join(rig.root, "database", "microstructure", rig.contract.run_id, "raw-parquet"));
    expect(new LandingCoordinator(rig.config, {} as never).landingRoot).toBe(path.join(rig.config.paths.database_root, "microstructure", "raw-capture-v1"));
  });

  it("treats gaps as quality evidence and only narrow fatal errors as failure", () => {
    expect(researchVerdict([], ["TRADE_DELIVERY_GAP:okx"])).toMatchObject({ result: "CAPTURE_COMPLETED" });
    expect(researchVerdict(["UNRECOVERABLE_DURABILITY_FAILURE"], [])).toMatchObject({ result: "CAPTURE_FAILED" });
    expect(researchVerdict(["CONFIG_IDENTITY_MISMATCH"], [])).toMatchObject({ result: "CAPTURE_FAILED" });
  });

  it("evaluates specialized freshness without depending on option trades", () => {
    const now = Date.parse("2026-09-02T00:10:00.000Z");
    const value = specializedFreshness({
      deribit_full_state: { completed_at: "2026-09-02T00:00:00.000Z", row_count: 2500, snapshot_id: "deribit-options:1" },
      hyperliquid_market_state: { BTC: "2026-09-02T00:07:00.000Z", ETH: "2026-09-02T00:06:59.999Z" }
    }, now);
    expect(value.deribit).toMatchObject({ state: "FRESH", latest_full_state_row_count: 2500 });
    expect(value.hyperliquid.BTC.state).toBe("FRESH");
    expect(value.hyperliquid.ETH.state).toBe("STALE");
    expect(specializedFreshness({ deribit_full_state: null, hyperliquid_market_state: { BTC: null, ETH: null } }, now).deribit.state).toBe("UNKNOWN");
    expect(parseSpecializedPollError('SPECIALIZED_SOURCE_ERROR {"source":"deribit","message":"HTTP 503"}', "deribit")).toBe("HTTP 503");
    expect(parseSpecializedPollError('SPECIALIZED_SOURCE_ERROR {"source":"hyperliquid","message":"timeout"}', "deribit")).toBeNull();
  });
});

async function setup(name: string) {
  const root = await mkdtemp(path.join(tmpdir(), `research-${name}-`));
  const config = testConfig(root);
  const run_id = `research-${name}-run`;
  const state_root = path.join(root, "state", run_id);
  const landing_root = path.join(root, "database", "microstructure", run_id, "raw-parquet");
  await mkdir(state_root, { recursive: true });
  const configPath = path.join(root, "research-v2.json");
  await writeFile(configPath, JSON.stringify(config), "utf8");
  const contract = createResearchRunContract({ run_id, config: configPath, canonical_commit: "824e9ca7465622fe8ac4cbc86f844e3d5c341eb5", formal_start: START, formal_end: END, state_root, landing_root }, config);
  return { root, config, contract };
}

function success(contract: ResearchRunContract, duration: number) {
  return {
    runtime_instance_id: "research:test", started_at: contract.formal_start, finished_at: contract.formal_end, duration_ms: duration,
    workers: [], events: 0, bytes: 0, spool_batches: [], landed_files: [], watermarks: [], disk_free_bytes: 100 * 1024 ** 3,
    max_queue_depth: 0, max_landing_latency_ms: 0, state: "HEALTHY" as SupervisorResult["state"], pending_spool_batches: 0, parquet_files_verified: 0
  };
}
