import { lstatSync, readFileSync } from "node:fs";
import path from "node:path";

/** The kernel monotonic clock and an administrator-owned finite lease are the
 * only lifetime authority. No socket, status read or child can renew it. */
export function continuousDeadline(env = process.env): (() => number) | undefined {
  if (env.MICROSTRUCTURE_CONTINUOUS !== "1") return undefined;
  if (env.MICROSTRUCTURE_MANAGED_LINUX !== "1" || env.MICROSTRUCTURE_ROLE !== "COLLECTOR"
      || !/^[a-f0-9]{64}$/.test(env.MICROSTRUCTURE_CAMPAIGN_SHA ?? "")
      || !/^[a-f0-9]{32}$/.test(env.MICROSTRUCTURE_CAMPAIGN_INVOCATION ?? "")) throw new Error("CONTINUOUS_OWNER_BINDING_REQUIRED");
  const file = "/etc/acquisition-maintenance/continuous-window.json";
  const boot = readFileSync("/proc/sys/kernel/random/boot_id", "utf8").trim();
  let lastGeneration = 0, lastEnd = 0, nextRead=0, cutoff=0;
  return () => {
    const tick=performance.now();
    if (tick<nextRead) return cutoff;
    for (let item = file;; item = path.dirname(item)) {
      const stat = lstatSync(item);
      if (stat.isSymbolicLink() || stat.uid !== 0 || (stat.mode & 0o022)) throw new Error("UNTRUSTED_CONTINUOUS_LEASE");
      if (item === "/") break;
    }
    const value = JSON.parse(readFileSync(file, "utf8"));
    const mono = Number(process.hrtime.bigint()) / 1e9;
    const issued = value.issued_monotonic, end = value.expires_monotonic, stop = value.stop_monotonic;
    const reserve = Number(env.MICROSTRUCTURE_FINALIZATION_SECONDS);
    if (value.version !== 1 || value.boot_id !== boot || value.config_sha256 !== env.MICROSTRUCTURE_CAMPAIGN_SHA
        || value.invocation_id !== env.MICROSTRUCTURE_CAMPAIGN_INVOCATION
        || !Number.isInteger(reserve) || reserve < 600 || reserve > 7200
        || ![issued, end, stop].every(Number.isFinite) || !(issued <= mono && mono < stop)
        || end-issued <= 0 || end-issued > 8*86400 || end-stop !== 300
        || !Number.isInteger(value.generation) || value.generation < lastGeneration
        || end < lastEnd) throw new Error("INVALID_OR_EXPIRED_CONTINUOUS_LEASE");
    lastGeneration = value.generation; lastEnd = end;
    // The shared monotonic cutoff reserves finalization before the guard drain.
    cutoff=Math.floor(Date.now() + (stop-reserve-150-mono)*1000);
    nextRead=tick+1000;
    return cutoff;
  };
}
