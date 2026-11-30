import { createHash } from "node:crypto";

export function canonicalJson(value: unknown): string {
  return JSON.stringify(canonicalValue(value));
}

export function sha256(value: string | Buffer): string {
  return createHash("sha256").update(value).digest("hex");
}

export function semanticId(prefix: string, value: unknown): string {
  return `${prefix}:${sha256(canonicalJson(value))}`;
}

export function canonicalValue(value: unknown): unknown {
  if (Array.isArray(value)) return value.map(canonicalValue);
  if (value !== null && typeof value === "object") {
    const output: Record<string, unknown> = {};
    for (const key of Object.keys(value as Record<string, unknown>).sort()) {
      const member = (value as Record<string, unknown>)[key];
      if (member !== undefined) output[key] = canonicalValue(member);
    }
    return output;
  }
  if (typeof value === "number" && !Number.isFinite(value)) throw new Error("canonical JSON rejects non-finite numbers");
  return value;
}

export function assertSemanticId(value: string, prefix: string): void {
  if (!new RegExp(`^${prefix}:[0-9a-f]{64}$`).test(value)) throw new Error(`invalid ${prefix} identity`);
}
