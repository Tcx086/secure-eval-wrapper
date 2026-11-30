import { z } from "zod";

export const isoTimestampSchema = z.string().datetime({ offset: true });
export const nullableIsoTimestampSchema = isoTimestampSchema.nullable();
export const stringListSchema = z.array(z.string());
