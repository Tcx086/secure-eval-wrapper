import { atomicReplaceJson } from "./fs-safe.js";
import { LateEventIndex, readWatermarkDocument } from "./late-event-index.js";
import { semanticId } from "./identity.js";
import { continuityEvidence, continuityPolicy, SOURCE_CONTINUITY_POLICY_IDENTITY } from "./source-continuity.js";
import type { NormalizedPublicTrade, WatermarkState } from "./types.js";

export function laneId(event: Pick<NormalizedPublicTrade, "venue" | "market_type" | "symbol">): string {
  return `${event.venue}|${event.market_type}|${event.symbol}|TRADE`;
}

interface EvidenceWindowBaseline {
  diagnostics: WatermarkState["diagnostics"];
  sourceSequence: number | null;
  observedWatermark: string | null;
  identity: string;
}

export interface EvidenceWindowProvenance {
  evidence_window_id: string;
  start: string;
  activated_at: string;
  baseline_identities: Record<string, string>;
}

export class WatermarkManager {
  private readonly lanes = new Map<string, WatermarkState>();
  private readonly lateEvents: LateEventIndex;
  private evidenceWindow: {
    id: string;
    start: string;
    activatedAt: string;
    baselines: Map<string, EvidenceWindowBaseline>;
  } | null = null;
  private evidenceWindowRestored = false;
  private persistTail: Promise<void> = Promise.resolve();
  constructor(readonly stateFile: string) { this.lateEvents = new LateEventIndex(`${stateFile}.late-events.sqlite`); }

  registerLane(id: string, sourceChannel = "trades"): WatermarkState { return this.get(id, sourceChannel); }

  observe(event: NormalizedPublicTrade): WatermarkState {
    const id = laneId(event);
    const state = this.get(id, event.source_channel);
    if (state.observed_watermark !== null && Date.parse(event.exchange_event_time) < Date.parse(state.observed_watermark)) {
      const eventDiagnosticId = semanticId("event-order-diagnostic", {
        lane_id: id,
        source_channel: event.source_channel,
        source_event_key: event.source_event_key,
        exchange_event_time: event.exchange_event_time,
        received_time: event.received_time
      });
      if (this.lateEvents.add(eventDiagnosticId)) state.diagnostics.unique_late_events += 1;
    }
    advance(state, "observed_watermark", event.exchange_event_time);
    advance(state, "normalized_watermark", event.available_time);
    if (event.source_sequence !== undefined) {
      if (state.source_sequence_watermark !== null) {
        if (event.source_sequence === state.source_sequence_watermark) state.diagnostics.duplicate_sequences += 1;
        else if (event.source_sequence < state.source_sequence_watermark) state.diagnostics.sequence_regressions += 1;
        else if (event.source_sequence > state.source_sequence_watermark + 1) state.diagnostics.sequence_gaps += 1;
      }
      if (state.source_sequence_watermark === null || event.source_sequence > state.source_sequence_watermark) state.source_sequence_watermark = event.source_sequence;
    }
    if (Date.parse(event.exchange_event_time) > Date.parse(event.received_time)) state.diagnostics.exchange_clock_ahead_events += 1;
    return state;
  }

  transportSessionInterrupted(venue: string, marketType?: string): void {
    for (const state of this.lanes.values()) {
      if (!state.lane_id.startsWith(`${venue}|${marketType === undefined ? "" : `${marketType}|`}`) || state.observed_watermark === null) continue;
      state.diagnostics.transport_interruptions += 1;
    }
  }

  applyRawLanding(
    watermarks: Record<string, { max_available_time: string; max_exchange_event_time?: string }>,
    landingCompletedAt: string
  ): void {
    for (const [id, watermark] of Object.entries(watermarks)) {
      const state = this.get(id);
      advance(state, "landed_watermark", watermark.max_available_time);
      state.diagnostics.landing_lag_ms = Math.max(0, Date.parse(landingCompletedAt) - Date.parse(watermark.max_available_time));
    }
  }

  degrade(id: string, diagnostic: keyof WatermarkState["diagnostics"]): void {
    const state = this.get(id);
    state.quality = "DEGRADED";
    state.diagnostics[diagnostic] += 1;
  }

  block(id: string): void { this.get(id).quality = "BLOCKED"; }
  beginQualityWindow(start: string): void {
    this.beginEvidenceWindow(semanticId("evidence-window", { start: new Date(start).toISOString() }), start);
  }
  beginEvidenceWindow(evidenceWindowId: string, start: string, activatedAt = start): "ACTIVATED" | "RESTORED" {
    const normalized = new Date(start).toISOString();
    const normalizedActivation = new Date(activatedAt).toISOString();
    if (!evidenceWindowId) throw new Error("evidence window identity is required");
    if (Date.parse(normalizedActivation) < Date.parse(normalized)) throw new Error("evidence baseline cannot activate before its governed start");
    if (this.evidenceWindow !== null) {
      if (this.evidenceWindow.id === evidenceWindowId && this.evidenceWindow.start === normalized) return "RESTORED";
      throw new Error("F1_EVIDENCE_BASELINE_MISMATCH: a different evidence window is already active");
    }
    const baselines = new Map<string, EvidenceWindowBaseline>();
    for (const state of this.lanes.values()) {
      state.quality = "HEALTHY";
      state.quality_window_started_at = normalized;
      baselines.set(state.lane_id, baselineFor(state, evidenceWindowId, normalized, normalizedActivation));
    }
    this.evidenceWindow = { id: evidenceWindowId, start: normalized, activatedAt: normalizedActivation, baselines };
    this.evidenceWindowRestored = false;
    return "ACTIVATED";
  }
  assertEvidenceWindow(evidenceWindowId: string, start: string): EvidenceWindowProvenance | null {
    if (this.evidenceWindow === null) return null;
    const normalized = new Date(start).toISOString();
    if (this.evidenceWindow.id !== evidenceWindowId || this.evidenceWindow.start !== normalized) {
      throw new Error(`F1_EVIDENCE_BASELINE_MISMATCH: restored ${this.evidenceWindow.id}/${this.evidenceWindow.start} but requested ${evidenceWindowId}/${normalized}`);
    }
    for (const lane of this.lanes.keys()) if (!this.evidenceWindow.baselines.has(lane)) throw new Error(`F1_EVIDENCE_BASELINE_MISSING: restored lane ${lane} has no frozen START baseline`);
    return this.evidenceWindowProvenance();
  }
  evidenceWindowProvenance(): EvidenceWindowProvenance | null {
    if (this.evidenceWindow === null) return null;
    return {
      evidence_window_id: this.evidenceWindow.id,
      start: this.evidenceWindow.start,
      activated_at: this.evidenceWindow.activatedAt,
      baseline_identities: Object.fromEntries([...this.evidenceWindow.baselines.entries()].sort(([left], [right]) => left.localeCompare(right)).map(([lane, baseline]) => [lane, baseline.identity]))
    };
  }
  recoverLane(id: string, verifiedThrough: string): void {
    const state = this.get(id);
    if (state.verified_watermark === null || Date.parse(state.verified_watermark) < Date.parse(verifiedThrough)) throw new Error(`lane ${id} is not verified through recovery cutoff`);
    if (state.quality === "BLOCKED") throw new Error(`blocked lane ${id} requires explicit integrity remediation`);
    state.quality = "HEALTHY";
  }
  all(): WatermarkState[] {
    for (const state of this.lanes.values()) syncInstrumentation(state);
    return [...this.lanes.values()].sort((a, b) => a.lane_id.localeCompare(b.lane_id));
  }
  evidenceAt(end: string): WatermarkState[] {
    if (this.evidenceWindow === null) throw new Error("evidence window baseline is not initialized");
    const normalizedEnd = new Date(end).toISOString();
    if (Date.parse(normalizedEnd) <= Date.parse(this.evidenceWindow.start)) throw new Error("evidence window checkpoint must follow its baseline");
    return this.all().map((state) => {
      const baseline = this.evidenceWindow!.baselines.get(state.lane_id);
      if (!baseline) throw new Error(`F1_EVIDENCE_BASELINE_MISSING: lane ${state.lane_id} has no frozen START baseline`);
      const diagnostics = diagnosticDelta(state.diagnostics, baseline.diagnostics);
      const sequenceObserved = state.source_sequence_watermark !== baseline.sourceSequence;
      const eventObserved = state.observed_watermark !== baseline.observedWatermark;
      const scope = { evidence_window_id: this.evidenceWindow!.id, start: this.evidenceWindow!.start, end: normalizedEnd, baseline_identity: baseline.identity };
      const continuity = continuityEvidence(state.lane_id, state.continuity.source_channel, diagnostics, sequenceObserved, eventObserved, scope);
      const clone: WatermarkState = JSON.parse(JSON.stringify(state)) as WatermarkState;
      clone.continuity = continuity;
      clone.evidence_window = {
        evidence_window_id: scope.evidence_window_id,
        start: scope.start,
        end: scope.end,
        baseline_activated_at: this.evidenceWindow!.activatedAt,
        baseline_identity: scope.baseline_identity,
        baseline_diagnostics: baseline.diagnostics,
        window_diagnostics: diagnostics,
        baseline_source_sequence_watermark: baseline.sourceSequence,
        baseline_observed_watermark: baseline.observedWatermark,
        continuity_policy_identity: SOURCE_CONTINUITY_POLICY_IDENTITY,
        evidence_id: semanticId("lane-evidence-window", { ...scope, lane_id: state.lane_id, diagnostics, continuity_evidence_id: continuity.evidence_id })
      };
      syncInstrumentation(clone, diagnostics, sequenceObserved, eventObserved, scope);
      return clone;
    });
  }
  identity(): string { return semanticId("watermark-state", this.all()); }
  async persist(): Promise<void> {
    const operation = this.persistTail.then(async () => {
      const active = this.evidenceWindow === null ? null : {
        id: this.evidenceWindow.id,
        start: this.evidenceWindow.start,
        activated_at: this.evidenceWindow.activatedAt,
        baselines: Object.fromEntries([...this.evidenceWindow.baselines.entries()].sort(([left], [right]) => left.localeCompare(right)))
      };
      const lateEventCheckpoint = this.lateEvents.checkpoint();
      await atomicReplaceJson(this.stateFile, { schema_version: "watermarks-v5", lanes: this.all(), late_event_checkpoint: lateEventCheckpoint, active_evidence_window: active });
    });
    this.persistTail = operation.catch(() => undefined);
    await operation;
  }
  async restore(): Promise<void> {
    try {
      this.lateEvents.close();
      let migrated = false;
      const document = await readWatermarkDocument<{ schema_version: string; lanes: Array<WatermarkState & { diagnostics: WatermarkState["diagnostics"] & { late_arrivals?: number } }>; late_event_checkpoint?: number; active_evidence_window?: { id: string; start: string; activated_at?: string; baselines: Record<string, EvidenceWindowBaseline> } | null }>(this.stateFile, id => {
        if (!migrated) { this.lateEvents.beginMigration(); migrated = true; }
        this.lateEvents.add(id);
      });
      if (!["watermarks-v1", "watermarks-v2", "watermarks-v3", "watermarks-v4", "watermarks-v5"].includes(document.schema_version)) throw new Error("unsupported watermark state");
      if (document.schema_version === "watermarks-v5" && migrated) throw new Error('v5 watermark state contains legacy identities');
      for (const value of document.lanes) {
        const legacy = value.diagnostics.late_arrivals ?? 0;
        const diagnostics = {
          ...value.diagnostics,
          sequence_regressions: value.diagnostics.sequence_regressions ?? 0,
          duplicate_sequences: value.diagnostics.duplicate_sequences ?? 0,
          transport_interruptions: value.diagnostics.transport_interruptions ?? 0,
          unique_late_events: value.diagnostics.unique_late_events ?? legacy,
          watermark_regression_attempts: value.diagnostics.watermark_regression_attempts ?? legacy
        };
        delete (diagnostics as Record<string, unknown>).late_arrivals;
        this.lanes.set(value.lane_id, {
          ...value,
          quality_window_started_at: value.quality_window_started_at ?? null,
          diagnostics,
          instrumentation: value.instrumentation ?? defaultInstrumentation(),
          continuity: value.continuity ?? continuityEvidence(value.lane_id, "trades", diagnostics, value.source_sequence_watermark !== null, value.observed_watermark !== null),
          evidence_window: value.evidence_window ?? null
        });
      }
      if (document.active_evidence_window) {
        if (!document.active_evidence_window.activated_at) throw new Error("F1_EVIDENCE_BASELINE_MISSING: activation provenance is absent");
        const start = new Date(document.active_evidence_window.start).toISOString();
        const activatedAt = new Date(document.active_evidence_window.activated_at).toISOString();
        if (Date.parse(activatedAt) < Date.parse(start)) throw new Error("F1_EVIDENCE_BASELINE_MISMATCH: activation precedes governed START");
        const baselines = new Map(Object.entries(document.active_evidence_window.baselines));
        for (const [lane, baseline] of baselines) {
          const expected = baselineIdentity(lane, document.active_evidence_window.id, start, activatedAt, baseline.diagnostics, baseline.sourceSequence, baseline.observedWatermark);
          if (baseline.identity !== expected) throw new Error(`F1_EVIDENCE_BASELINE_MISMATCH: baseline identity is invalid for lane ${lane}`);
        }
        this.evidenceWindow = { id: document.active_evidence_window.id, start, activatedAt, baselines };
        this.evidenceWindowRestored = true;
      }
      if (document.schema_version === "watermarks-v5") this.lateEvents.restore(document.late_event_checkpoint!);
      else {
        if (!migrated) this.lateEvents.restore(0);
        await this.persist();
      }
    } catch (error) {
      this.lateEvents.close();
      if ((error as NodeJS.ErrnoException).code !== "ENOENT") throw error;
      this.lateEvents.restore(0);
    }
  }

  private get(id: string, sourceChannel = "trades"): WatermarkState {
    let state = this.lanes.get(id);
    if (!state) {
      if (this.evidenceWindow !== null && this.evidenceWindowRestored) throw new Error(`F1_EVIDENCE_BASELINE_MISSING: restored state has no original START baseline for lane ${id}`);
      state = {
        lane_id: id,
        observed_watermark: null,
        normalized_watermark: null,
        landed_watermark: null,
        verified_watermark: null,
        source_sequence_watermark: null,
        quality: "HEALTHY",
        quality_window_started_at: null,
        diagnostics: { connection_downtime_ms: 0, source_gaps: 0, sequence_gaps: 0, sequence_regressions: 0, duplicate_sequences: 0, transport_interruptions: 0, duplicates: 0, conflicts: 0, rejected_invalid_events: 0, exchange_clock_ahead_events: 0, unique_late_events: 0, watermark_regression_attempts: 0, landing_lag_ms: 0, spool_backlog_bytes: 0 },
        instrumentation: defaultInstrumentation(),
        continuity: continuityEvidence(id, sourceChannel, { sequence_gaps: 0, sequence_regressions: 0, duplicate_sequences: 0, transport_interruptions: 0 }, false, false),
        evidence_window: null
      };
      this.lanes.set(id, state);
      if (this.evidenceWindow !== null) this.evidenceWindow.baselines.set(id, baselineForEmpty(id, this.evidenceWindow.id, this.evidenceWindow.start, this.evidenceWindow.activatedAt));
    }
    return state;
  }
}

function advance(state: WatermarkState, field: "observed_watermark" | "normalized_watermark" | "landed_watermark" | "verified_watermark", candidate: string): void {
  const current = state[field];
  if (current !== null && Date.parse(candidate) < Date.parse(current)) {
    state.diagnostics.watermark_regression_attempts += 1;
    return;
  }
  state[field] = candidate;
}

function defaultInstrumentation(): WatermarkState["instrumentation"] {
  return {
    connection_downtime_ms: { state: "NOT_INSTRUMENTED", value: null },
    source_gaps: { state: "NOT_INSTRUMENTED", value: null },
    sequence_gaps: { state: "MEASURED_ZERO", value: 0 },
    sequence_regressions: { state: "MEASURED_ZERO", value: 0 },
    duplicate_sequences: { state: "MEASURED_ZERO", value: 0 },
    transport_interruptions: { state: "MEASURED_ZERO", value: 0 },
    duplicates: { state: "NOT_INSTRUMENTED", value: null },
    conflicts: { state: "NOT_INSTRUMENTED", value: null },
    rejected_invalid_events: { state: "MEASURED_ZERO", value: 0 },
    unique_late_events: { state: "MEASURED_ZERO", value: 0 },
    watermark_regression_attempts: { state: "MEASURED_ZERO", value: 0 },
    exchange_clock_ahead_events: { state: "MEASURED_ZERO", value: 0 },
    spool_backlog_bytes: { state: "MEASURED_ZERO", value: 0 }
  };
}

function syncInstrumentation(
  state: WatermarkState,
  diagnostics: WatermarkState["diagnostics"] = state.diagnostics,
  sequenceObserved = state.source_sequence_watermark !== null,
  eventObserved = state.observed_watermark !== null,
  scope?: { evidence_window_id: string; start: string; end: string; baseline_identity: string }
): void {
  for (const name of ["sequence_gaps", "sequence_regressions", "duplicate_sequences", "transport_interruptions", "rejected_invalid_events", "unique_late_events", "watermark_regression_attempts", "exchange_clock_ahead_events", "spool_backlog_bytes"] as const) {
    const value = diagnostics[name];
    state.instrumentation[name] = { state: value === 0 ? "MEASURED_ZERO" : "MEASURED_VALUE", value };
  }
  const policy = continuityPolicy(state.lane_id, state.continuity.source_channel);
  const sourceGapValue = policy.capability === "NATIVE_CONTIGUOUS_SEQUENCE"
    ? diagnostics.sequence_gaps
    : diagnostics.transport_interruptions;
  const sourceCapabilityObserved = policy.capability === "NATIVE_CONTIGUOUS_SEQUENCE" || policy.capability === "NATIVE_MONOTONIC_SEQUENCE_WITH_DOCUMENTED_GAPS" ? sequenceObserved : eventObserved;
  state.instrumentation.source_gaps = !sourceCapabilityObserved
    ? { state: "UNAVAILABLE", value: null }
    : { state: sourceGapValue === 0 ? "MEASURED_ZERO" : "MEASURED_VALUE", value: sourceGapValue };
  if (!scope) state.diagnostics.source_gaps = sourceGapValue;
  state.continuity = continuityEvidence(
    state.lane_id,
    state.continuity.source_channel,
    diagnostics,
    sequenceObserved,
    eventObserved,
    scope
  );
}

function baselineFor(state: WatermarkState, evidenceWindowId: string, start: string, activatedAt: string): EvidenceWindowBaseline {
  return { diagnostics: structuredClone(state.diagnostics), sourceSequence: state.source_sequence_watermark, observedWatermark: state.observed_watermark, identity: baselineIdentity(state.lane_id, evidenceWindowId, start, activatedAt, state.diagnostics, state.source_sequence_watermark, state.observed_watermark) };
}

function baselineForEmpty(laneId: string, evidenceWindowId: string, start: string, activatedAt: string): EvidenceWindowBaseline {
  const diagnostics = emptyDiagnostics();
  return { diagnostics, sourceSequence: null, observedWatermark: null, identity: baselineIdentity(laneId, evidenceWindowId, start, activatedAt, diagnostics, null, null) };
}

function baselineIdentity(laneId: string, evidenceWindowId: string, start: string, activatedAt: string, diagnostics: WatermarkState["diagnostics"], sourceSequence: number | null, observedWatermark: string | null): string {
  return semanticId("evidence-window-baseline", { evidence_window_id: evidenceWindowId, start, activated_at: activatedAt, lane_id: laneId, diagnostics, source_sequence_watermark: sourceSequence, observed_watermark: observedWatermark });
}

function emptyDiagnostics(): WatermarkState["diagnostics"] {
  return { connection_downtime_ms: 0, source_gaps: 0, sequence_gaps: 0, sequence_regressions: 0, duplicate_sequences: 0, transport_interruptions: 0, duplicates: 0, conflicts: 0, rejected_invalid_events: 0, exchange_clock_ahead_events: 0, unique_late_events: 0, watermark_regression_attempts: 0, landing_lag_ms: 0, spool_backlog_bytes: 0 };
}

function diagnosticDelta(current: WatermarkState["diagnostics"], baseline: WatermarkState["diagnostics"]): WatermarkState["diagnostics"] {
  const output = emptyDiagnostics();
  for (const key of Object.keys(output) as Array<keyof WatermarkState["diagnostics"]>) output[key] = Math.max(0, current[key] - baseline[key]);
  output.landing_lag_ms = current.landing_lag_ms;
  output.spool_backlog_bytes = current.spool_backlog_bytes;
  return output;
}
