from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Mapping, Sequence

from backtest.discovery.identity import semantic_id
from backtest.discovery.validation import (
    DiscoveryValidationError,
    require_text,
    utc_datetime,
    utc_text,
    validate_schema_version,
    validate_semantic_id,
)


@dataclass(frozen=True)
class CausalObservation:
    """One input with distinct upstream, receipt, and causal availability times."""

    schema_version: int
    source_reference: str
    exchange_event_time: str
    received_time: str
    available_time: str
    observation_id: str = ""

    def __post_init__(self) -> None:
        validate_schema_version(self.schema_version)
        object.__setattr__(
            self,
            "source_reference",
            require_text(self.source_reference, field="source_reference"),
        )
        for name in ("exchange_event_time", "received_time", "available_time"):
            object.__setattr__(self, name, utc_text(getattr(self, name), field=name))
        received = utc_datetime(self.received_time, field="received_time")
        available = utc_datetime(self.available_time, field="available_time")
        if available < received:
            raise DiscoveryValidationError("available_time must not precede received_time")
        expected = semantic_id("observation", self.semantic_payload())
        if self.observation_id:
            normalized = validate_semantic_id(
                self.observation_id, prefix="observation", field="observation_id"
            )
            if normalized != expected:
                raise DiscoveryValidationError(
                    "observation_id does not match canonical observation semantics"
                )
            object.__setattr__(self, "observation_id", normalized)
        else:
            object.__setattr__(self, "observation_id", expected)

    def semantic_payload(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "source_reference": self.source_reference,
            "exchange_event_time": self.exchange_event_time,
            "received_time": self.received_time,
            "available_time": self.available_time,
        }

    def to_record(self) -> dict[str, Any]:
        return {**self.semantic_payload(), "observation_id": self.observation_id}

    @classmethod
    def from_record(cls, record: Mapping[str, Any]) -> "CausalObservation":
        if not record.get("observation_id"):
            raise DiscoveryValidationError("loaded record is missing observation_id")
        try:
            return cls(**dict(record))
        except TypeError as exc:
            raise DiscoveryValidationError("malformed causal observation fields") from exc


def validate_input_availability(
    observation: CausalObservation,
    *,
    evaluation_time: str,
) -> None:
    if not isinstance(observation, CausalObservation):
        raise DiscoveryValidationError("observation must be a validated CausalObservation")
    evaluation = utc_datetime(evaluation_time, field="evaluation_time")
    if utc_datetime(observation.available_time, field="available_time") > evaluation:
        raise DiscoveryValidationError(
            f"input {observation.observation_id} is not available at evaluation_time"
        )


def derive_window_available_time(
    observations: Sequence[CausalObservation],
    *,
    processing_delay: timedelta = timedelta(0),
) -> str:
    if isinstance(observations, (str, bytes)) or not observations:
        raise DiscoveryValidationError("window feature requires at least one causal input")
    if any(not isinstance(value, CausalObservation) for value in observations):
        raise DiscoveryValidationError(
            "window feature inputs must be validated CausalObservation values"
        )
    if not isinstance(processing_delay, timedelta) or processing_delay < timedelta(0):
        raise DiscoveryValidationError("processing_delay must be a non-negative timedelta")
    latest = max(
        utc_datetime(observation.available_time, field="available_time")
        for observation in observations
    )
    return (latest + processing_delay).isoformat().replace("+00:00", "Z")


def validate_feature_evaluation(
    observations: Sequence[CausalObservation],
    *,
    feature_available_time: str,
    evaluation_time: str,
) -> None:
    if isinstance(observations, (str, bytes)) or not observations:
        raise DiscoveryValidationError("feature evaluation requires causal inputs")
    if any(not isinstance(value, CausalObservation) for value in observations):
        raise DiscoveryValidationError(
            "feature evaluation inputs must be validated CausalObservation values"
        )
    evaluation = utc_datetime(evaluation_time, field="evaluation_time")
    output_available = utc_datetime(feature_available_time, field="feature_available_time")
    for observation in observations:
        validate_input_availability(observation, evaluation_time=evaluation_time)
    latest_input = utc_datetime(
        derive_window_available_time(observations), field="latest_input_available_time"
    )
    if output_available < latest_input:
        raise DiscoveryValidationError(
            "feature available_time must not precede its latest contributing input"
        )
    if output_available > evaluation:
        raise DiscoveryValidationError(
            "feature output is not causally available at evaluation_time"
        )


@dataclass(frozen=True)
class FeatureAvailability:
    schema_version: int
    feature_id: str
    evaluation_time: str
    available_time: str
    contributing_inputs: tuple[CausalObservation, ...] | list[CausalObservation | Mapping[str, Any]]

    def __post_init__(self) -> None:
        validate_schema_version(self.schema_version)
        object.__setattr__(
            self,
            "feature_id",
            validate_semantic_id(self.feature_id, prefix="feature", field="feature_id"),
        )
        object.__setattr__(
            self, "evaluation_time", utc_text(self.evaluation_time, field="evaluation_time")
        )
        object.__setattr__(
            self, "available_time", utc_text(self.available_time, field="available_time")
        )
        if isinstance(self.contributing_inputs, (str, bytes)) or not self.contributing_inputs:
            raise DiscoveryValidationError("contributing_inputs must not be empty")
        inputs = tuple(
            value if isinstance(value, CausalObservation) else CausalObservation.from_record(value)
            for value in self.contributing_inputs
        )
        object.__setattr__(self, "contributing_inputs", inputs)
        validate_feature_evaluation(
            inputs,
            feature_available_time=self.available_time,
            evaluation_time=self.evaluation_time,
        )

    @classmethod
    def from_inputs(
        cls,
        *,
        schema_version: int,
        feature_id: str,
        evaluation_time: str,
        contributing_inputs: Sequence[CausalObservation],
        processing_delay: timedelta = timedelta(0),
    ) -> "FeatureAvailability":
        available_time = derive_window_available_time(
            contributing_inputs, processing_delay=processing_delay
        )
        return cls(
            schema_version=schema_version,
            feature_id=feature_id,
            evaluation_time=evaluation_time,
            available_time=available_time,
            contributing_inputs=tuple(contributing_inputs),
        )

    def to_record(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "feature_id": self.feature_id,
            "evaluation_time": self.evaluation_time,
            "available_time": self.available_time,
            "contributing_inputs": [value.to_record() for value in self.contributing_inputs],
        }

    @classmethod
    def from_record(cls, record: Mapping[str, Any]) -> "FeatureAvailability":
        try:
            return cls(**dict(record))
        except TypeError as exc:
            raise DiscoveryValidationError("malformed feature availability fields") from exc
