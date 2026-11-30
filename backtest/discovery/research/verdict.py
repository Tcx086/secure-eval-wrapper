from __future__ import annotations

import math
from dataclasses import dataclass
from enum import Enum
from typing import Any, Mapping

from backtest.discovery.validation import DiscoveryValidationError, require_text


class ResearchVerdict(str, Enum):
    FAIL = "FAIL"
    WEAK = "WEAK"
    INTERESTING = "INTERESTING"
    ROBUST_EFFECT_CANDIDATE = "ROBUST_EFFECT_CANDIDATE"


class EvidenceState(str, Enum):
    PASS = "PASS"
    FAIL = "FAIL"
    INSUFFICIENT_DATA = "INSUFFICIENT_DATA"


@dataclass(frozen=True)
class VerdictEvidence:
    causal_validation: EvidenceState | str
    snapshot_verification: EvidenceState | str
    quality_eligibility: EvidenceState | str
    trial_provenance: EvidenceState | str
    minimum_sample: EvidenceState | str
    oos_persistence: EvidenceState | str
    falsification: EvidenceState | str
    monotonicity: EvidenceState | str
    stability: EvidenceState | str
    multiple_testing: EvidenceState | str
    effect_magnitude: float | None
    confidence_lower: float | None
    confidence_upper: float | None

    def __post_init__(self) -> None:
        for name in ("causal_validation", "snapshot_verification", "quality_eligibility", "trial_provenance",
                     "minimum_sample", "oos_persistence", "falsification", "monotonicity", "stability", "multiple_testing"):
            try: object.__setattr__(self, name, EvidenceState(getattr(self, name)))
            except (TypeError, ValueError) as exc: raise DiscoveryValidationError(f"unknown evidence state for {name}") from exc
        for name in ("effect_magnitude", "confidence_lower", "confidence_upper"):
            value = getattr(self, name)
            if value is not None and (type(value) not in (int, float) or not math.isfinite(float(value))):
                raise DiscoveryValidationError(f"{name} must be finite or null")
        if (self.confidence_lower is None) != (self.confidence_upper is None):
            raise DiscoveryValidationError("confidence bounds must be both present or both absent")
        if self.confidence_lower is not None and self.confidence_lower > self.confidence_upper:
            raise DiscoveryValidationError("confidence bounds are reversed")


@dataclass(frozen=True)
class VerdictResult:
    verdict: ResearchVerdict
    evidence_state: EvidenceState
    policy_version: str
    reasons: tuple[str, ...]

    def to_record(self) -> dict[str, Any]:
        return {"verdict": self.verdict.value, "evidence_state": self.evidence_state.value,
                "policy_version": self.policy_version, "reasons": list(self.reasons)}


def evaluate_verdict(
    evidence: VerdictEvidence, *, policy_version: str,
    minimum_effect_magnitude: float,
) -> VerdictResult:
    require_text(policy_version, field="policy_version")
    if minimum_effect_magnitude < 0 or not math.isfinite(minimum_effect_magnitude):
        raise DiscoveryValidationError("minimum_effect_magnitude must be finite and non-negative")
    hard = {
        "causal_validation": evidence.causal_validation,
        "snapshot_verification": evidence.snapshot_verification,
        "quality_eligibility": evidence.quality_eligibility,
        "trial_provenance": evidence.trial_provenance,
        "minimum_sample": evidence.minimum_sample,
        "oos_persistence": evidence.oos_persistence,
        "falsification": evidence.falsification,
    }
    failed = tuple(name for name, state in hard.items() if state is EvidenceState.FAIL)
    insufficient = tuple(name for name, state in hard.items() if state is EvidenceState.INSUFFICIENT_DATA)
    if failed:
        return VerdictResult(ResearchVerdict.FAIL, EvidenceState.FAIL, policy_version,
                             tuple(f"{name}=FAIL" for name in failed))
    if insufficient:
        return VerdictResult(ResearchVerdict.FAIL, EvidenceState.INSUFFICIENT_DATA, policy_version,
                             tuple(f"{name}=INSUFFICIENT_DATA" for name in insufficient))
    effect_ok = evidence.effect_magnitude is not None and abs(evidence.effect_magnitude) >= minimum_effect_magnitude
    interval_ok = evidence.confidence_lower is not None and (
        evidence.confidence_lower > 0 or evidence.confidence_upper < 0
    )
    supporting = (evidence.monotonicity, evidence.stability, evidence.multiple_testing)
    if effect_ok and interval_ok and all(state is EvidenceState.PASS for state in supporting):
        return VerdictResult(ResearchVerdict.ROBUST_EFFECT_CANDIDATE, EvidenceState.PASS,
                             policy_version, ("all pre-declared robust-effect gates passed",))
    if effect_ok and interval_ok and evidence.multiple_testing is not EvidenceState.FAIL:
        return VerdictResult(ResearchVerdict.INTERESTING, EvidenceState.PASS, policy_version,
                             ("effect clears magnitude and uncertainty gates but robust gates are incomplete",))
    return VerdictResult(ResearchVerdict.WEAK, EvidenceState.PASS, policy_version,
                         ("pre-declared effect or uncertainty threshold not met",))
