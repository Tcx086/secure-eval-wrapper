import { defineConfig } from "vitest/config";
import { mkdirSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { tmpdir } from "node:os";

// Generated production paths must fit even when this checkout is deeply nested.
const temp = process.env.RUNTIME_TEST_TEMP ?? (process.platform === "win32" ? tmpdir() : fileURLToPath(new URL('../runtime-state/rt/', import.meta.url)));
mkdirSync(temp, { recursive: true });
process.env.TEMP = process.env.TMP = process.env.TMPDIR = temp;
process.env.TSX_DISABLE_CACHE = '1';

export default defineConfig({
  cacheDir: fileURLToPath(new URL('../runtime-state/vite-cache/runtime/', import.meta.url)),
  test: {
    maxWorkers: process.platform === "win32" ? 2 : 4,
    testTimeout: 15000,
    cache: false,
    exclude: ["dist/**", "node_modules/**"]
  }
});
