import path from "node:path";
import { describe, expect, it } from "vitest";
import { HARD_MAX_WS_LIVE_SMOKE_RUNTIME_MS } from "./ws/live-smoke-runner";
import { parseWsLiveSmokeArgs, resolveWsLiveSmokeReportPath, validateWsLiveSmokeGuards } from "./ws-live-smoke-cli";

describe("ws live smoke CLI", () => {
  it("refuses without CONFIRM_WS_LIVE_SMOKE=YES", () => {
    expect(() => validateWsLiveSmokeGuards({})).toThrow(/CONFIRM_WS_LIVE_SMOKE=YES/);
  });

  it("refuses in CI unless explicitly overridden", () => {
    expect(() => validateWsLiveSmokeGuards({ CONFIRM_WS_LIVE_SMOKE: "YES", CI: "true" })).toThrow(/ALLOW_WS_SMOKE_IN_CI=YES/);
    expect(() => validateWsLiveSmokeGuards({ CONFIRM_WS_LIVE_SMOKE: "YES", CI: "true", ALLOW_WS_SMOKE_IN_CI: "YES" })).not.toThrow();
  });

  it("clamps max-runtime-ms to the hard cap", () => {
    const options = parseWsLiveSmokeArgs(["--max-runtime-ms", "999999"]);
    expect(options.maxRuntimeMs).toBe(HARD_MAX_WS_LIVE_SMOKE_RUNTIME_MS);
  });

  it("rejects private credential arguments", () => {
    expect(() => parseWsLiveSmokeArgs(["--api-key", "abc"])).toThrow(/Private credentials/);
  });

  it("accepts Bitget, Deribit, and all six live smoke venues", () => {
    expect(parseWsLiveSmokeArgs(["--venue", "okx"]).venues).toEqual(["okx"]);
    expect(parseWsLiveSmokeArgs(["--venue", "bybit"]).venues).toEqual(["bybit"]);
    expect(parseWsLiveSmokeArgs(["--venue", "bitget"]).venues).toEqual(["bitget"]);
    expect(parseWsLiveSmokeArgs(["--venue", "deribit"]).venues).toEqual(["deribit"]);
    expect(parseWsLiveSmokeArgs(["--venue", "all"]).venues).toEqual(["binance", "hyperliquid", "okx", "bybit", "bitget", "deribit"]);
  });

  it("resolves workspace-script report writes under root reports/ws-smoke only", () => {
    const collectorCwd = path.resolve("apps", "collector");
    const reportDir = path.resolve("reports", "ws-smoke");
    const reportPath = resolveWsLiveSmokeReportPath(collectorCwd);

    expect(reportPath.startsWith(reportDir)).toBe(true);
    expect(reportPath).toBe(path.join(reportDir, "PHASE_6_3_WS_LIVE_SMOKE_REPORT.md"));
  });
});
