/** Explicit Linux Canary handoff; never infer a planned cutoff from SIGTERM. */
export function canaryDeadline(durationMs: number, env = process.env, now = Date.now()): number | undefined {
  const raw = env.MICROSTRUCTURE_CANARY_DEADLINE_MS;
  if (raw === undefined) return undefined;
  const deadline = Number(raw);
  // The parent passes remaining duration before spawning; process startup consumes it.
  if (env.MICROSTRUCTURE_MANAGED_LINUX !== "1" || !Number.isSafeInteger(deadline)
    || deadline <= now || deadline - now > durationMs) throw new Error("INVALID_CANARY_CAPTURE_WINDOW");
  return deadline;
}
