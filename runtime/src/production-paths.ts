import path from "node:path";
import { fileURLToPath } from "node:url";

export const compiled = import.meta.url.endsWith(".js");
export const repoRoot = fileURLToPath(new URL(compiled ? "../../../" : "../../", import.meta.url));

export function workstationWorkerArgs(root: string, entry: string): string[] {
  return compiled
    ? [path.join(root, "dist", `${entry}.mjs`)]
    : ["--import", "tsx", path.join(root, "apps", "collector", "src", `${entry}.ts`)];
}
