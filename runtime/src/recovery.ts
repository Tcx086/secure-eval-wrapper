import type { LandingCoordinator } from "./landing.js";
import { SpoolStore, type SpoolBatch } from "./spool.js";
import type { WatermarkManager } from "./watermarks.js";

export class RecoveryManager {
  constructor(readonly spool: SpoolStore) {}
  async recover(options: {
    landing?: LandingCoordinator;
    jobId?: string;
    watermarks?: WatermarkManager;
    onPending?: (batch: SpoolBatch) => void;
    onAcknowledged?: (batch: SpoolBatch) => void;
  } = {}): Promise<{
    removed_partials: string[];
    removed_orphan_metadata: string[];
    recovered_batches: string[];
    unrecovered_finalized_batches: string[];
    state: "RECOVERY_COMPLETE" | "RECOVERY_REQUIRED";
  }> {
    const partials = await this.spool.recoverPartials();
    const orphanMetadata = await this.spool.recoverOrphanMetadata();
    const pending = await this.spool.listFinalizedPending();
    for (const batch of pending) options.onPending?.(batch);
    const recoveredBatches: string[] = [];
    const unrecovered: string[] = [];
    for (const batch of pending) {
      if (!options.landing || !options.jobId) {
        unrecovered.push(batch.batch_id);
        continue;
      }
      const output = await options.landing.land(batch, options.jobId);
      options.watermarks?.applyRawLanding(output.watermarks_by_lane, new Date().toISOString());
      await this.spool.acknowledge(batch);
      options.onAcknowledged?.(batch);
      recoveredBatches.push(batch.batch_id);
    }
    if (options.watermarks) await options.watermarks.persist();
    return {
      removed_partials: partials,
      removed_orphan_metadata: orphanMetadata,
      recovered_batches: recoveredBatches,
      unrecovered_finalized_batches: unrecovered,
      state: unrecovered.length ? "RECOVERY_REQUIRED" : "RECOVERY_COMPLETE"
    };
  }
}
