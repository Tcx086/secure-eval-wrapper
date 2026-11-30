import path from "node:path";
import { tmpdir } from "node:os";
import { mkdtemp, readFile } from "node:fs/promises";
import { afterEach, expect, it, vi } from "vitest";
import { configIdentity } from "../src/config.js";
import { admitL2Paths } from "../src/path-admission.js";
import { testConfig, testL2Config } from "./helpers.js";

afterEach(() => vi.unstubAllEnvs());

it("uses the explicit host Python for real L2 path admission without changing the production profile", async () => {
  const root = await mkdtemp(path.join(tmpdir(), "l2-host-"));
  const file = "config/l2-research-capture-v1.json";
  const before = await readFile(file, "utf8");
  const production = JSON.parse(before);
  const python = testConfig(root).paths.python_path;
  vi.stubEnv("RUNTIME_TEST_PYTHON", python);
  const config = await testL2Config(root);
  expect(config.paths.python_path).toBe(python);
  expect(config.paths.node_path).toBe(process.execPath);
  expect(Object.values(config.paths).every(value => path.isAbsolute(value))).toBe(true);
  expect(config.paths.state_root).toBe(path.join(root, "state"));
  expect(config.paths.dataset_root).toBe(path.join(root, "database"));
  expect(config.config_identity).toBe(configIdentity({ ...config }));
  expect({ ...config, paths: production.paths, config_identity: production.config_identity }).toEqual(production);
  if (process.platform !== "win32") {
    expect(path.isAbsolute(production.paths.python_path)).toBe(false);
    expect(config.paths.python_path).not.toBe(production.paths.python_path);
  }
  // Execute the real stdlib-only admission child: retaining the Windows path fails on POSIX.
  expect(admitL2Paths(config, "s").result).toBe("PASS");
  config.capture.max_batch_rows++;
  expect((await testL2Config(root)).capture.max_batch_rows).toBe(production.capture.max_batch_rows);
  expect(await readFile(file, "utf8")).toBe(before);
});

it.each(["relative-python", path.join(tmpdir(), "missing-l2-python", "python")])(
  "rejects an invalid explicit Python override without falling back: %s", async python => {
    vi.stubEnv("RUNTIME_TEST_PYTHON", python);
    await expect(testL2Config(tmpdir())).rejects.toThrow("RUNTIME_TEST_PYTHON must be an absolute existing executable");
  }
);
