import { semanticId } from "./identity.js";
import type { SourceContinuityCapability, Venue, WatermarkState } from "./types.js";

export interface SourceContinuityPolicy {
  venue: Venue;
  source_channel: "trades";
  capability: SourceContinuityCapability;
  completeness_rule: string;
  evidence_eligibility: "REQUIRED" | "ALLOWED_NOT_APPLICABLE" | "INELIGIBLE";
}

export const SOURCE_CONTINUITY_POLICY_VERSION = "f1-trade-source-continuity-policy-v2";

export const SOURCE_CONTINUITY_POLICIES: readonly SourceContinuityPolicy[] = [
  { venue: "binance", source_channel: "trades", capability: "NATIVE_CONTIGUOUS_SEQUENCE", completeness_rule: "NATIVE_SEQUENCE_PRESENT_AND_NO_GAP_OR_REGRESSION", evidence_eligibility: "REQUIRED" },
  { venue: "hyperliquid", source_channel: "trades", capability: "TRANSPORT_SESSION_CONTINUITY", completeness_rule: "UNINTERRUPTED_TRANSPORT_SESSION_AND_NATIVE_EVENT_ID_DEDUPLICATION", evidence_eligibility: "REQUIRED" },
  { venue: "okx", source_channel: "trades", capability: "NATIVE_MONOTONIC_SEQUENCE_WITH_DOCUMENTED_GAPS", completeness_rule: "NATIVE_SEQUENCE_PRESENT_NO_REGRESSION_AND_UNINTERRUPTED_TRANSPORT;NUMERIC_GAPS_INFORMATIONAL", evidence_eligibility: "REQUIRED" },
  { venue: "bybit", source_channel: "trades", capability: "TRANSPORT_SESSION_CONTINUITY", completeness_rule: "UNINTERRUPTED_TRANSPORT_SESSION_AND_NATIVE_EVENT_ID_DEDUPLICATION", evidence_eligibility: "REQUIRED" },
  { venue: "bitget", source_channel: "trades", capability: "TRANSPORT_SESSION_CONTINUITY", completeness_rule: "UNINTERRUPTED_TRANSPORT_SESSION_AND_NATIVE_EVENT_ID_DEDUPLICATION;NO_FACTUAL_SEQUENCE_OBSERVED", evidence_eligibility: "REQUIRED" },
  { venue: "deribit", source_channel: "trades", capability: "NATIVE_MONOTONIC_SEQUENCE_WITH_DOCUMENTED_GAPS", completeness_rule: "NATIVE_TRADE_SEQUENCE_PRESENT_NO_REGRESSION_AND_UNINTERRUPTED_TRANSPORT;NUMERIC_GAPS_INFORMATIONAL", evidence_eligibility: "REQUIRED" }
] as const;

export const SOURCE_CONTINUITY_POLICY_IDENTITY = semanticId(
  "source-continuity-policy",
  { policy_version: SOURCE_CONTINUITY_POLICY_VERSION, policies: SOURCE_CONTINUITY_POLICIES }
);

export function continuityPolicy(laneId: string, sourceChannel: string): SourceContinuityPolicy {
  const venue = laneId.split("|")[0] as Venue | undefined;
  const policy = SOURCE_CONTINUITY_POLICIES.find((value) => value.venue === venue && value.source_channel === sourceChannel);
  return policy ?? { venue: venue ?? "okx", source_channel: "trades", capability: "UNAVAILABLE", completeness_rule: "NO_REGISTERED_SOURCE_CONTINUITY_CAPABILITY", evidence_eligibility: "INELIGIBLE" };
}

export function continuityEvidence(
  laneId: string,
  sourceChannel: string,
  diagnostics: Pick<WatermarkState["diagnostics"], "sequence_gaps" | "sequence_regressions" | "duplicate_sequences" | "transport_interruptions">,
  sourceSequenceObserved: boolean,
  sourceEventObserved: boolean,
  scope?: { evidence_window_id: string; start: string; end: string; baseline_identity: string }
): WatermarkState["continuity"] {
  const policy = continuityPolicy(laneId, sourceChannel);
  let proofState: WatermarkState["continuity"]["proof_state"] = "UNAVAILABLE";
  if (policy.capability === "NOT_APPLICABLE") proofState = "NOT_APPLICABLE";
  else if (policy.capability === "UNAVAILABLE") proofState = "UNAVAILABLE";
  else if (policy.capability === "NATIVE_CONTIGUOUS_SEQUENCE") {
    proofState = !sourceSequenceObserved ? "UNAVAILABLE" : diagnostics.sequence_gaps === 0 && diagnostics.sequence_regressions === 0 ? "PROVEN" : "FAILED";
  } else if (policy.capability === "NATIVE_MONOTONIC_SEQUENCE_WITH_DOCUMENTED_GAPS") {
    proofState = !sourceSequenceObserved ? "UNAVAILABLE" : diagnostics.sequence_regressions === 0 && diagnostics.transport_interruptions === 0 ? "PROVEN" : "FAILED";
  } else {
    proofState = !sourceEventObserved ? "UNAVAILABLE" : diagnostics.transport_interruptions === 0 ? "PROVEN" : "FAILED";
  }
  const semantic = {
    policy_version: SOURCE_CONTINUITY_POLICY_VERSION,
    policy_identity: SOURCE_CONTINUITY_POLICY_IDENTITY,
    lane_id: laneId,
    source_channel: sourceChannel,
    capability: policy.capability,
    completeness_rule: policy.completeness_rule,
    evidence_eligibility: policy.evidence_eligibility,
    proof_state: proofState,
    diagnostics,
    evidence_window: scope ?? null
  };
  return { source_channel: sourceChannel, capability: policy.capability, completeness_rule: policy.completeness_rule, evidence_eligibility: policy.evidence_eligibility, proof_state: proofState, evidence_id: semanticId("source-continuity-evidence", semantic) };
}
