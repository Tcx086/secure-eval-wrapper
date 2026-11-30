import * as fs from "node:fs/promises";
import path from "node:path";
import { tmpdir } from "node:os";
import { afterEach, expect, it, vi } from "vitest";
import { atomicWriteJson, atomicReplaceJson } from "../src/fs-safe.js";
import { L2SpoolStore, makeControl } from "../src/l2-persistence.js";

vi.mock("node:fs/promises", async (original) => {
  const actual = await original<typeof import("node:fs/promises")>();
  return { ...actual, readFile: vi.fn(actual.readFile), readdir: vi.fn(actual.readdir), unlink: vi.fn(actual.unlink) };
});

afterEach(async () => {
  const actual = await vi.importActual<typeof import("node:fs/promises")>("node:fs/promises");
  vi.mocked(fs.readFile).mockReset().mockImplementation(actual.readFile);
  vi.mocked(fs.readdir).mockReset().mockImplementation(actual.readdir);
  vi.mocked(fs.unlink).mockReset().mockImplementation(actual.unlink);
});

const control = () => makeControl({ venue: "okx", market_type: "perpetual", symbol: "BTCUSDT", venue_symbol: "BTC-USDT-SWAP", cycle_id: "test", stream_ordinal: "1", event_type: "CONNECT", observed_time: 1000, reason_code: null, related_source_frame_id: null, applied_through_source_frame_id: null });

it.each(["EPERM", "EBUSY"])("bounds %s recovery and keeps persistent access failures fatal", async (code) => {
  const root = await fs.mkdtemp(path.join(tmpdir(), "l2-transient-"));
  const spool = new L2SpoolStore(root);
  const batch = await spool.finalize([control()]);
  const error = Object.assign(new Error("access failure"), { code, path: batch.path });
  vi.mocked(fs.readFile).mockRejectedValueOnce(error);
  if (process.platform !== "win32") { await expect(spool.listPending()).rejects.toBe(error); return; }
  expect(await spool.listPending()).toHaveLength(1);
  expect(spool.observation.bounded_retry_successes).toBe(1);
  vi.mocked(fs.readFile).mockRejectedValueOnce(error).mockRejectedValueOnce(Object.assign(new Error("gone"), { code: "ENOENT" }));
  expect(await spool.listPending()).toEqual([]);
  expect(spool.observation.concurrent_ack_disappearance).toBe(1);
  vi.mocked(fs.readFile).mockClear().mockRejectedValue(error);
  await expect(spool.listPending()).rejects.toBe(error);
  expect(fs.readFile).toHaveBeenCalledTimes(4);
  expect(spool.observation.persistent_filesystem_failures).toBe(1);
});

it("rejects readable corruption and identity hash mismatch", async () => {
  const spool = new L2SpoolStore(await fs.mkdtemp(path.join(tmpdir(), "l2-corrupt-")));
  const batch = await spool.finalize([control()]);
  const original = await fs.readFile(batch.path, "utf8");
  await fs.writeFile(batch.path, "{");
  await expect(spool.listPending()).rejects.toThrow();
  const changed = JSON.parse(original);
  changed.records[0].observed_time++;
  await fs.writeFile(batch.path, JSON.stringify(changed));
  await expect(spool.listPending()).rejects.toThrow("hash mismatch");
  expect(await fs.readFile(batch.path, "utf8")).toBe(JSON.stringify(changed));
});

it("records native Windows deletion overlap and a deterministic real listPending/ACK race", async () => {
  const actual = await vi.importActual<typeof import("node:fs/promises")>("node:fs/promises");
  const root = await fs.mkdtemp(path.join(tmpdir(), "phase4c4-1-race-"));
  const errors: Array<Record<string, unknown>> = [];
  const record = (variant: string, error: unknown) => {
    const e = error as NodeJS.ErrnoException;
    errors.push({ variant, code: e.code, errno: e.errno, syscall: e.syscall, path: e.path, message: e.message, stack: e.stack });
  };
  for (let index = 0; index < 128; index++) {
    const target = path.join(root, `held-${index}`);
    await fs.writeFile(target, "pending");
    const handle = await fs.open(target, "r");
    try {
      await handle.readFile();
      const deletion = actual.unlink(target).catch((e) => record("A1-unlink", e));
      await actual.readFile(target).catch((e) => record("A1-read", e));
      await deletion;
      await actual.readFile(target).catch((e) => record("A1-after-unlink-held-handle", e));
    } finally { await handle.close(); }
  }
  const scanRoot = path.join(root, "scan");
  await fs.mkdir(scanRoot);
  for (let index = 0; index < 1000; index++) {
    const target = path.join(scanRoot, `${index}.json`);
    await fs.writeFile(target, "pending");
    const names = await actual.readdir(scanRoot);
    await Promise.all([actual.unlink(target), ...names.map((name) => actual.readFile(path.join(scanRoot, name)).catch((e) => record("A2", e)))]);
  }
  const spool = new L2SpoolStore(path.join(root, "spool"));
  const batch = await spool.finalize([makeControl({ venue: "okx", market_type: "perpetual", symbol: "BTCUSDT", venue_symbol: "BTC-USDT-SWAP", cycle_id: "repro", stream_ordinal: "1", event_type: "CONNECT", observed_time: 1000, reason_code: null, related_source_frame_id: null, applied_through_source_frame_id: null })]);
  const marker = path.join(root, "commit.json");
  const written = await atomicWriteJson(marker, { batch_id: batch.batch_id, spool_sha256: batch.sha256 });
  const lifecycle: string[] = [];
  vi.mocked(fs.unlink).mockImplementation(async (target) => {
    if (target === batch.path) lifecycle.push("before_unlink");
    await actual.unlink(target);
    if (target === batch.path) lifecycle.push("after_unlink");
  });
  vi.mocked(fs.readdir).mockImplementationOnce((async (target: string) => {
    const names = await actual.readdir(target);
    expect(names).toContain(path.basename(batch.path));
    lifecycle.push("after_readdir");
    await spool.acknowledge(batch, { schema_version: "l2-parquet-landing-output-v1", batch_id: batch.batch_id, spool_sha256: batch.sha256, rows_written: batch.rows, files: [], commit_marker: marker, commit_marker_sha256: written.sha256 });
    return names;
  }) as typeof fs.readdir);
  vi.mocked(fs.readFile).mockImplementation((async (...args: Parameters<typeof actual.readFile>) => {
    try { return await actual.readFile(...args); }
    catch (error) { if (args[0] === batch.path) { lifecycle.push("read_after_unlink"); record("A3", error); } throw error; }
  }) as typeof fs.readFile);
  try {
    expect(await spool.listPending()).toEqual([]);
    expect(lifecycle).toEqual(["after_readdir", "before_unlink", "after_unlink", "read_after_unlink"]);
    expect(errors.some((e) => e.variant === "A3" && ["ENOENT", "EPERM", "EBUSY"].includes(String(e.code)))).toBe(true);
    await atomicReplaceJson(path.resolve("../phase4c4-1-windows-spool-race-repro.json"), { classification: "RACE_REPRODUCED", platform: process.platform, timestamp: new Date().toISOString(), native_error_injected: false, a1_iterations: 128, a2_iterations: 1000, lifecycle, errors });
  } finally { vi.mocked(fs.readFile).mockImplementation(actual.readFile); vi.mocked(fs.unlink).mockImplementation(actual.unlink); }
}, 60_000);
