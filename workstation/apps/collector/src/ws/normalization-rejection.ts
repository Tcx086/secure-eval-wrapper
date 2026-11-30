import { createHash } from "node:crypto";

export function normalizationRejection(payload: unknown, error: unknown, receivedAt: string) {
  const bytes = Buffer.isBuffer(payload) ? payload : payload instanceof ArrayBuffer ? Buffer.from(payload)
    : Array.isArray(payload) && payload.every(Buffer.isBuffer) ? Buffer.concat(payload) : Buffer.from(String(payload));
  let channel: unknown = null;
  try { const data = JSON.parse(bytes.toString("utf8")); channel = data.topic ?? data.arg?.channel ?? data.stream ?? data.channel ?? data.e ?? null; } catch { /* Malformed JSON is rejection evidence. */ }
  return {
    received_at: receivedAt, channel: typeof channel === "string" ? channel.slice(0, 256) : null,
    error_type: error instanceof Error ? error.name : typeof error,
    error_code: String((error as { code?: unknown } | null)?.code ?? "").slice(0, 100) || null,
    error_message: (error instanceof Error ? error.message : String(error)).slice(0, 1000),
    payload_bytes: bytes.length, payload_sha256: createHash("sha256").update(bytes).digest("hex")
  };
}
