import { defineConfig } from "vitest/config";
import { mkdirSync } from "node:fs";
import { fileURLToPath } from "node:url";

const temp = fileURLToPath(new URL('../runtime-state/wt/', import.meta.url));
mkdirSync(temp, { recursive: true });
process.env.TEMP = process.env.TMP = process.env.TMPDIR = temp;
process.env.TSX_DISABLE_CACHE = '1';

export default defineConfig({
  cacheDir: fileURLToPath(new URL('../runtime-state/vite-cache/workstation/', import.meta.url)),
  test: {
    cache: false,
    include: [
      "packages/contracts/src/**/*.test.ts",
      "packages/shared/src/**/*.test.ts",
      "apps/collector/src/**/*.test.ts"
    ],
    environment: "node"
  },
  resolve: {
    alias: {
      "@oml/contracts": new URL("./packages/contracts/src/index.ts", import.meta.url).pathname,
      "@oml/shared": new URL("./packages/shared/src/index.ts", import.meta.url).pathname
    }
  }
});
