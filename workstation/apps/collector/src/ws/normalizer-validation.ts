export function finiteNumber(value: unknown, context: string): number {
  const numeric = typeof value === "string" && value.trim() === "" ? Number.NaN : Number(value);
  if (!Number.isFinite(numeric)) {
    throw new Error(`${context} must be a finite number`);
  }
  return numeric;
}

export function positiveNumber(value: unknown, context: string): number {
  const numeric = finiteNumber(value, context);
  if (numeric <= 0) {
    throw new Error(`${context} must be a positive number`);
  }
  return numeric;
}

export function nonEmptyString(value: unknown, context: string): string {
  if (typeof value !== "string" || value.trim() === "") {
    throw new Error(`${context} must be a non-empty string`);
  }
  return value.trim();
}

export function optionalSequence(value: unknown): string | number | null {
  if (value === undefined || value === null || value === "") {
    return null;
  }
  if (typeof value === "number") {
    if (!Number.isFinite(value)) {
      throw new Error("sequence must be a finite number or non-empty string");
    }
    return value;
  }
  if (typeof value === "string") {
    const trimmed = value.trim();
    return trimmed === "" ? null : trimmed;
  }
  throw new Error("sequence must be a finite number or non-empty string");
}

export function parseTimestamp(value: unknown, fallbackIso: string, context: string): string {
  if (value === undefined || value === null || value === "") {
    return fallbackIso;
  }

  if (typeof value === "string" || typeof value === "number") {
    const numeric = Number(value);
    if (Number.isFinite(numeric)) {
      return new Date(numeric).toISOString();
    }

    if (typeof value === "string") {
      const parsed = Date.parse(value);
      if (Number.isFinite(parsed)) {
        return new Date(parsed).toISOString();
      }
    }
  }

  throw new Error(`${context} must be a valid timestamp`);
}
