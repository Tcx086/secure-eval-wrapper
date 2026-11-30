import { z } from "zod";
import { isoTimestampSchema } from "./quality";

export const apiResponseSourceSchema = z.enum(["live", "mock", "partial", "unavailable"]);

export const apiResponseMetaSchema = z.strictObject({
  timestamp: isoTimestampSchema,
  source: apiResponseSourceSchema,
  missingFields: z.array(z.string())
});

export function createApiResponseSchema<TDataSchema extends z.ZodType>(dataSchema: TDataSchema) {
  return z.strictObject({
    success: z.boolean(),
    data: dataSchema.nullable(),
    error: z.string().nullable(),
    meta: apiResponseMetaSchema
  });
}

export const apiResponseSchema = createApiResponseSchema(z.unknown());

export type ApiSource = z.infer<typeof apiResponseSourceSchema>;
export type ApiResponseMeta = z.infer<typeof apiResponseMetaSchema>;
export type ApiResponse<TData = unknown> = Omit<z.infer<typeof apiResponseSchema>, "data"> & {
  data: TData | null;
};

// PascalCase aliases preserve the public API used by the existing applications.
export const ApiSourceSchema = apiResponseSourceSchema;
export const ApiResponseSchema = apiResponseSchema;
