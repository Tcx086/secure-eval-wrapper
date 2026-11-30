import { spawnSync } from "node:child_process";
import path from "node:path";
import { pathToFileURL } from "node:url";
import { expect, test } from "vitest";

test.each(["foreground", "preflight"])("%s requires a local profile before acquisition", command => {
  const result = spawnSync(process.execPath, [
    "--import", pathToFileURL(path.resolve("node_modules/tsx/dist/loader.mjs")).href,
    "src/cli.ts", command,
  ], { encoding: "utf8", timeout: 10000 });
  expect(result.error).toBeUndefined();
  expect(result.status).not.toBe(0);
  expect(result.stderr).toContain("missing --config");
});
