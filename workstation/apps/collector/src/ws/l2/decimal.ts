import { L2Error } from "./types";

export interface ExactDecimal {
  readonly coefficient: bigint;
  readonly scale: number;
  readonly canonicalText: string;
}

const decimalPattern = /^\d+(?:\.\d+)?$/;

export function parseExactDecimal(text: string): ExactDecimal {
  if (typeof text !== "string" || !decimalPattern.test(text)) {
    throw new L2Error("INVALID_DECIMAL", `Invalid decimal: ${String(text)}`);
  }
  const [integer, fraction = ""] = text.split(".");
  const canonicalInteger = integer.replace(/^0+(?=\d)/, "");
  const canonicalFraction = fraction.replace(/0+$/, "");
  const scale = canonicalFraction.length;
  const coefficient = BigInt(`${canonicalInteger}${canonicalFraction}`);
  return {
    coefficient,
    scale,
    canonicalText: scale === 0 ? canonicalInteger : `${canonicalInteger}.${canonicalFraction}`
  };
}

export function compareExact(left: ExactDecimal, right: ExactDecimal): number {
  if (left.scale === right.scale) return left.coefficient < right.coefficient ? -1 : left.coefficient > right.coefficient ? 1 : 0;
  const scale = Math.max(left.scale, right.scale);
  const leftValue = left.coefficient * 10n ** BigInt(scale - left.scale);
  const rightValue = right.coefficient * 10n ** BigInt(scale - right.scale);
  return leftValue < rightValue ? -1 : leftValue > rightValue ? 1 : 0;
}

export function parsePrice(text: string): ExactDecimal {
  if (typeof text === "string" && /^-\d+(?:\.\d+)?$/.test(text)) throw new L2Error("INVALID_PRICE", `Price must be positive: ${text}`);
  const value = parseExactDecimal(text);
  if (value.coefficient <= 0n) throw new L2Error("INVALID_PRICE", `Price must be positive: ${text}`);
  return value;
}

export function parseSize(text: string): ExactDecimal {
  if (typeof text === "string" && /^-\d+(?:\.\d+)?$/.test(text)) throw new L2Error("INVALID_SIZE", `Size must be non-negative: ${text}`);
  return parseExactDecimal(text);
}

export function parseInteger(text: string): bigint {
  if (typeof text !== "string" || !/^-?\d+$/.test(text)) throw new L2Error("PROTOCOL_VIOLATION", `Invalid integer: ${String(text)}`);
  return BigInt(text);
}
