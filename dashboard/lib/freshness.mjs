const iso = value => {
  const ms = Date.parse(value);
  return Number.isFinite(ms) ? new Date(ms).toISOString() : null;
};

export function describeSource(source, now = Date.now(), staleAfterMs = Number.POSITIVE_INFINITY) {
  if (!source?.available) {
    return {
      state: 'UNAVAILABLE',
      captured_at: null,
      file_mtime: source?.mtime ?? null,
      age_ms: null,
      error: source?.error ?? 'source unavailable'
    };
  }

  const capturedAt = iso(source.data?.timestamp) ?? iso(source.data?.captured_at) ?? iso(source.mtime);
  const ageMs = capturedAt ? Math.max(0, now - Date.parse(capturedAt)) : null;
  return {
    state: ageMs !== null && ageMs > staleAfterMs ? 'STALE' : 'AVAILABLE',
    captured_at: capturedAt,
    file_mtime: iso(source.mtime),
    age_ms: ageMs,
    error: null
  };
}
