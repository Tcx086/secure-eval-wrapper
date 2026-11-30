/** Canary-only absolute acquisition deadline. Ordinary production has no override. */
export function canaryDeadline(durationMs: number, env = process.env, now = Date.now()): number | undefined {
  const raw = env.MICROSTRUCTURE_CANARY_DEADLINE_MS;
  if (raw === undefined) return undefined;
  const deadline = Number(raw);
  if (env.MICROSTRUCTURE_MANAGED_LINUX !== "1" || !Number.isSafeInteger(deadline)
    || deadline <= now || deadline - now > durationMs) throw new Error("INVALID_CANARY_CAPTURE_WINDOW");
  return deadline;
}
