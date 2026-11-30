from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from backtest.discovery.identity import semantic_id
from backtest.discovery.validation import (
    DiscoveryValidationError,
    require_text,
    thaw_json,
    unique_text_tuple,
    utc_datetime,
    utc_text,
    validate_semantic_id,
)

from .diagnostics_common import immutable_mapping


@dataclass(frozen=True)
class RegimeConstructionSpec:
    """Immutable provenance for labels used by governed conditional diagnostics."""

    source_feature_spec_ids: tuple[str, ...] | Sequence[str]
    fit_period: tuple[str, str] | Sequence[str]
    threshold_policy: Mapping[str, Any]
    regime_available_time_policy: str
    frozen_thresholds: Mapping[str, Any] | None = None
    model_identity: str | None = None
    construction_spec_id: str = ""

    def __post_init__(self) -> None:
        features = unique_text_tuple(
            self.source_feature_spec_ids,
            field="source_feature_spec_ids",
            sort_values=True,
        )
        for feature_id in features:
            validate_semantic_id(
                feature_id, prefix="feature", field="source_feature_spec_ids[]"
            )
        if len(self.fit_period) != 2:
            raise DiscoveryValidationError("fit_period must contain start and end")
        start = utc_text(self.fit_period[0], field="fit_period.start")
        end = utc_text(self.fit_period[1], field="fit_period.end")
        if utc_datetime(start, field="fit_period.start") >= utc_datetime(
            end, field="fit_period.end"
        ):
            raise DiscoveryValidationError("regime fit period must have positive duration")
        thresholds = (
            None
            if self.frozen_thresholds is None
            else immutable_mapping(self.frozen_thresholds, field="frozen_thresholds")
        )
        model = None if self.model_identity is None else require_text(
            self.model_identity, field="model_identity"
        )
        if (thresholds is None) == (model is None):
            raise DiscoveryValidationError(
                "regime construction requires exactly one of frozen_thresholds or model_identity"
            )
        object.__setattr__(self, "source_feature_spec_ids", features)
        object.__setattr__(self, "fit_period", (start, end))
        object.__setattr__(
            self, "threshold_policy", immutable_mapping(self.threshold_policy, field="threshold_policy")
        )
        object.__setattr__(self, "frozen_thresholds", thresholds)
        object.__setattr__(self, "model_identity", model)
        object.__setattr__(
            self,
            "regime_available_time_policy",
            require_text(
                self.regime_available_time_policy,
                field="regime_available_time_policy",
            ),
        )
        expected = semantic_id("regime-construction-spec", self.semantic_payload())
        if self.construction_spec_id and self.construction_spec_id != expected:
            raise DiscoveryValidationError("regime construction identity mismatch")
        object.__setattr__(self, "construction_spec_id", expected)

    def semantic_payload(self) -> dict[str, Any]:
        return {
            "source_feature_spec_ids": list(self.source_feature_spec_ids),
            "fit_period": list(self.fit_period),
            "threshold_policy": thaw_json(self.threshold_policy),
            "frozen_thresholds": None
            if self.frozen_thresholds is None
            else thaw_json(self.frozen_thresholds),
            "model_identity": self.model_identity,
            "regime_available_time_policy": self.regime_available_time_policy,
        }

    def to_record(self) -> dict[str, Any]:
        return {**self.semantic_payload(), "construction_spec_id": self.construction_spec_id}
