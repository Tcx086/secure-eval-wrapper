import { build } from "esbuild";
import { fileURLToPath } from "node:url";

await build({
  absWorkingDir: fileURLToPath(new URL("../", import.meta.url)),
  entryPoints: ["normalized-public-feed-cli", "specialized-public-feed-cli", "l2-production-worker-cli"]
    .map(name => `apps/collector/src/${name}.ts`),
  outdir: "dist", outExtension: { ".js": ".mjs" },
  bundle: true, platform: "node", format: "esm", target: "node22",
  external: ["ws", "zod"],
});
