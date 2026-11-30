from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any, Mapping

from backtest.discovery.identity import semantic_id
from backtest.discovery.validation import (
    DiscoveryValidationError,
    require_mapping,
    require_text,
    thaw_json,
    utc_text,
    validate_schema_version,
    validate_semantic_id,
)


class ResearchClock(str, Enum):
    AVAILABLE_TIME = "AVAILABLE_TIME"
    RECEIVED_TIME = "RECEIVED_TIME"
    EXCHANGE_EVENT_TIME = "EXCHANGE_EVENT_TIME"


class QualityEligibilityPolicy(str, Enum):
    HEALTHY_ONLY = "HEALTHY_ONLY"
    HEALTHY_OR_DEGRADED_WITH_ALLOWED_REASONS = "HEALTHY_OR_DEGRADED_WITH_ALLOWED_REASONS"
    DESCRIPTIVE_ONLY = "DESCRIPTIVE_ONLY"


class AnnualizationConvention(str, Enum):
    NONE = "NONE"
    DAYS_365 = "365D"
    SECONDS_PER_YEAR_365 = "SECONDS_PER_YEAR_365"
    CUSTOM = "CUSTOM"


def enum_value(value: Any, kind: type[Enum], field: str) -> Enum:
    try:
        return kind(value)
    except (TypeError, ValueError) as exc:
        raise DiscoveryValidationError(
            f"unknown {field}={value!r}; allowed: {', '.join(item.value for item in kind)}"
        ) from exc


def positive_int(value: Any, field: str, *, allow_zero: bool = False) -> int:
    minimum = 0 if allow_zero else 1
    if type(value) is not int or value < minimum:
        raise DiscoveryValidationError(f"{field} must be an integer >= {minimum}")
    return value


@dataclass(frozen=True)
class AssumptionManifest:
    schema_version: int
    research_clock: ResearchClock | str
    return_convention: str
    timestamp_alignment_policy: str
    missing_outcome_policy: str
    quality_policy: Mapping[str, Any]
    minimum_sample_policy: Mapping[str, Any]
    overlap_policy: Mapping[str, Any]
    bootstrap_policy: Mapping[str, Any]
    multiple_testing_policy: Mapping[str, Any]
    model_assumptions: Mapping[str, Any]
    market_structure_assumptions: Mapping[str, Any]
    known_limitations: tuple[str, ...] | list[str]
    version: str
    created_at_utc: str
    annualization_convention: AnnualizationConvention | str | None = None
    assumption_manifest_id: str = ""

    def __post_init__(self) -> None:
        validate_schema_version(self.schema_version)
        object.__setattr__(self, "research_clock", enum_value(self.research_clock, ResearchClock, "research_clock"))
        if self.annualization_convention is not None:
            object.__setattr__(self, "annualization_convention", enum_value(self.annualization_convention, AnnualizationConvention, "annualization_convention"))
        for name in (
            "return_convention", "timestamp_alignment_policy", "missing_outcome_policy", "version"
        ):
            object.__setattr__(self, name, require_text(getattr(self, name), field=name))
        for name in (
            "quality_policy", "minimum_sample_policy", "overlap_policy", "bootstrap_policy",
            "multiple_testing_policy", "model_assumptions", "market_structure_assumptions",
        ):
            object.__setattr__(self, name, require_mapping(getattr(self, name), field=name, allow_empty=True))
        if isinstance(self.known_limitations, (str, bytes)):
            raise DiscoveryValidationError("known_limitations must be a sequence")
        limitations = tuple(require_text(value, field="known_limitations[]") for value in self.known_limitations)
        object.__setattr__(self, "known_limitations", limitations)
        object.__setattr__(self, "created_at_utc", utc_text(self.created_at_utc, field="created_at_utc"))
        expected = semantic_id("assumption-manifest", self.semantic_payload())
        if self.assumption_manifest_id:
            supplied = validate_semantic_id(self.assumption_manifest_id, prefix="assumption-manifest", field="assumption_manifest_id")
            if supplied != expected:
                raise DiscoveryValidationError("assumption_manifest_id does not match semantic assumptions")
        object.__setattr__(self, "assumption_manifest_id", expected)

    def semantic_payload(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "research_clock": self.research_clock.value,
            "return_convention": self.return_convention,
            "timestamp_alignment_policy": self.timestamp_alignment_policy,
            "missing_outcome_policy": self.missing_outcome_policy,
            "quality_policy": thaw_json(self.quality_policy),
            "minimum_sample_policy": thaw_json(self.minimum_sample_policy),
            "overlap_policy": thaw_json(self.overlap_policy),
            "bootstrap_policy": thaw_json(self.bootstrap_policy),
            "multiple_testing_policy": thaw_json(self.multiple_testing_policy),
            "annualization_convention": None if self.annualization_convention is None else self.annualization_convention.value,
            "model_assumptions": thaw_json(self.model_assumptions),
            "market_structure_assumptions": thaw_json(self.market_structure_assumptions),
            "known_limitations": list(self.known_limitations),
            "version": self.version,
        }

    def to_record(self) -> dict[str, Any]:
        return {**self.semantic_payload(), "assumption_manifest_id": self.assumption_manifest_id, "created_at_utc": self.created_at_utc}

    @classmethod
    def from_record(cls, record: Mapping[str, Any]) -> "AssumptionManifest":
        if not record.get("assumption_manifest_id"):
            raise DiscoveryValidationError("loaded AssumptionManifest is missing assumption_manifest_id")
        try:
            return cls(**dict(record))
        except TypeError as exc:
            raise DiscoveryValidationError("malformed AssumptionManifest") from exc
