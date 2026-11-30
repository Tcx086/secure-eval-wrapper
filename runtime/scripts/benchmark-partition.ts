import { mkdtemp } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { atomicWriteJson } from "../src/fs-safe.js";
import { semanticId } from "../src/identity.js";
import { SpoolStore } from "../src/spool.js";
import type { NormalizedPublicTrade, Venue } from "../src/types.js";

const values = process.argv.slice(2); const outputIndex = values.indexOf("--output");
if (outputIndex < 0 || !values[outputIndex + 1]) throw new Error("--output is required");
const output = path.resolve(values[outputIndex + 1]!);
const root = await mkdtemp(path.join(tmpdir(), "f0-partition-benchmark-"));
const store = new SpoolStore(path.join(root, "spool"), 32, 512 * 1024 * 1024); await store.initialize();
const venues: Venue[] = ["binance", "hyperliquid", "okx", "bybit", "bitget", "deribit"];
const records = Array.from({ length: 50_000 }, (_, index) => event(venues[index % venues.length]!, index));
const started = performance.now(); let bytes = 0; let batches = 0;
for (let offset = 0; offset < records.length; offset += 5000) {
  const batch = await store.finalize(records.slice(offset, offset + 5000), "runtime-instance:benchmark", "workstation:benchmark", "runtime:benchmark", "2026-08-14T00:00:00Z");
  bytes += batch.bytes; batches += 1;
}
const elapsedMs = performance.now() - started;
const semantic = {
  schema_version: "partition-benchmark-v1",
  synthetic_only: true,
  rows: records.length,
  batches,
  bytes,
  elapsed_ms: elapsedMs,
  rows_per_second: records.length / (elapsedMs / 1000),
  bytes_per_second: bytes / (elapsedMs / 1000),
  selected_policy: { window_minutes: 15, max_rows: 5000, max_bytes: 8388608 },
  selection_reason: "Bounded 15-minute event windows with 5,000-row/8-MiB ceilings avoid per-trade files and forever-open files while preserving prompt finalization."
};
await atomicWriteJson(output, { benchmark_id: semanticId("partition-benchmark", semantic), ...semantic });
process.stdout.write(`${JSON.stringify({ output, rows_per_second: semantic.rows_per_second, bytes_per_second: semantic.bytes_per_second, batches })}\n`);

function event(venue: Venue, index: number): NormalizedPublicTrade {
  return { schema_version: "workstation-normalized-public-trade-v1", venue, market_type: "perp", symbol: index % 2 ? "ETHUSDT" : "BTCUSDT", instrument_id: venue === "deribit" ? (index % 2 ? "ETH-PERPETUAL" : "BTC-PERPETUAL") : (index % 2 ? "ETHUSDT" : "BTCUSDT"), source: "websocket", source_channel: "trades", source_event_key: `${venue}-${index}`, source_sequence: index, exchange_event_time: new Date(Date.UTC(2026, 7, 14, 0, Math.floor(index / 4000), index % 60)).toISOString(), received_time: new Date(Date.UTC(2026, 7, 14, 0, Math.floor(index / 4000), index % 60, 10)).toISOString(), available_time: new Date(Date.UTC(2026, 7, 14, 0, Math.floor(index / 4000), index % 60, 11)).toISOString(), timing_provenance: "OBSERVED_LIVE", side: index % 2 ? "sell" : "buy", price: 60_000 + index / 100, size: 1 };
}
