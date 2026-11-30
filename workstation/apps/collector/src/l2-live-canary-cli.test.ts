import { describe, expect, it } from "vitest";
import { parseL2LiveCanaryArgs, validateL2LiveCanaryGuards } from "./l2-live-canary-cli";

describe("guarded L2 live canary CLI", () => {
  it("requires explicit live confirmation", () => {
    expect(() => validateL2LiveCanaryGuards({})).toThrow("CONFIRM_L2_LIVE_CANARY=YES");
  });

  it("does not run in CI without the separate override", () => {
    expect(() => validateL2LiveCanaryGuards({ CONFIRM_L2_LIVE_CANARY: "YES", CI: "true" })).toThrow("ALLOW_L2_CANARY_IN_CI=YES");
  });

  it("fixes the universe and clamps hard bounds", () => {
    expect(parseL2LiveCanaryArgs(["--venue", "all", "--max-runtime-ms", "999999", "--max-messages", "999999"])).toMatchObject({
      venues: ["binance", "okx", "bybit"],
      maxRuntimeMs: 120_000,
      maxMessages: 10_000
    });
  });

  it("accepts only the three public canary venues", () => {
    expect(() => parseL2LiveCanaryArgs(["--venue", "deribit"])).toThrow("Unsupported");
  });

  it("rejects credential-like arguments", () => {
    expect(() => parseL2LiveCanaryArgs(["--api-key", "x"])).toThrow("credentials");
  });
});
