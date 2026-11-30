from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any, Mapping, Sequence

from backtest.discovery.identity import semantic_id
from backtest.discovery.validation import DiscoveryValidationError, IdentityConflictError, utc_datetime

from .models import ObservationEnvelope, OrderBookSnapshotPayload


class QualityStatus(str, Enum):
    HEALTHY = "HEALTHY"
    DEGRADED = "DEGRADED"
    INVALID = "INVALID"


@dataclass(frozen=True)
class QualitySummary:
    rows: int
    duplicate_identical_events: int = 0
    retransmission_events: int = 0
    conflicting_event_identities: int = 0
    duplicate_sequences: int = 0
    sequence_gaps: int = 0
    missing_sequence_values: int = 0
    sequence_regressions: int = 0
    late_arrivals: int = 0
    invalid_rows_rejected: int = 0
    crossed_book_snapshots: int = 0
    time_order_violations: int = 0
    exchange_clock_ahead_events: int = 0
    missing_receive_times: int = 0
    latency_ineligible_observations: int = 0
    status: QualityStatus | str = QualityStatus.HEALTHY

    def __post_init__(self) -> None:
        for name, value in self.to_record(include_status=False).items():
            if type(value) is not int or value < 0:
                raise DiscoveryValidationError(f"quality {name} must be a non-negative integer")
        try:
            normalized = QualityStatus(self.status)
        except (TypeError, ValueError) as exc:
            raise DiscoveryValidationError("unknown quality status") from exc
        expected = QualityStatus.DEGRADED if self.quality_affecting_diagnostic_count else QualityStatus.HEALTHY
        if normalized is not QualityStatus.INVALID and normalized is not expected:
            raise DiscoveryValidationError("quality status does not match diagnostic counts")
        object.__setattr__(self, "status", normalized)

    @property
    def quality_report_id(self) -> str:
        return semantic_id("quality-report", {"schema_version": 1, **self.to_record()})

    @property
    def informational_diagnostics(self) -> dict[str, int]:
        return {
            "exchange_clock_ahead_events": self.exchange_clock_ahead_events,
            "retransmission_events": self.retransmission_events,
        }

    @property
    def quality_affecting_diagnostics(self) -> dict[str, int]:
        informational = set(self.informational_diagnostics)
        return {
            name: value
            for name, value in self.to_record(include_status=False).items()
            if name != "rows" and name not in informational
        }

    @property
    def informational_diagnostic_count(self) -> int:
        return sum(self.informational_diagnostics.values())

    @property
    def quality_affecting_diagnostic_count(self) -> int:
        return sum(self.quality_affecting_diagnostics.values())

    def to_record(self, *, include_status: bool = True) -> dict[str, Any]:
        result = {
            "rows": self.rows,
            "duplicate_identical_events": self.duplicate_identical_events,
            "retransmission_events": self.retransmission_events,
            "conflicting_event_identities": self.conflicting_event_identities,
            "duplicate_sequences": self.duplicate_sequences,
            "sequence_gaps": self.sequence_gaps,
            "missing_sequence_values": self.missing_sequence_values,
            "sequence_regressions": self.sequence_regressions,
            "late_arrivals": self.late_arrivals,
            "invalid_rows_rejected": self.invalid_rows_rejected,
            "crossed_book_snapshots": self.crossed_book_snapshots,
            "time_order_violations": self.time_order_violations,
            "exchange_clock_ahead_events": self.exchange_clock_ahead_events,
            "missing_receive_times": self.missing_receive_times,
            "latency_ineligible_observations": self.latency_ineligible_observations,
        }
        if include_status:
            result["status"] = self.status.value
        return result


@dataclass(frozen=True)
class QualityAnalysis:
    observations: tuple[ObservationEnvelope, ...]
    summary: QualitySummary
    lane_summaries: tuple["LaneQualitySummary", ...] = ()
    retransmission_audit: tuple["RetransmissionAudit", ...] = ()


@dataclass(frozen=True)
class RetransmissionAudit:
    source_identity: str
    immutable_market_semantic_fingerprint: str
    authoritative_receipt: Mapping[str, Any]
    retransmission_receipt: Mapping[str, Any]
    classification: str = "RETRANSMISSION_WITH_NEW_RECEIPT_PROVENANCE"

    def to_record(self) -> dict[str, Any]:
        return {
            "source_identity": self.source_identity,
            "immutable_market_semantic_fingerprint": self.immutable_market_semantic_fingerprint,
            "authoritative_receipt": dict(self.authoritative_receipt),
            "retransmission_receipt": dict(self.retransmission_receipt),
            "classification": self.classification,
        }


@dataclass(frozen=True)
class LaneQualitySummary:
    venue: str
    instrument_identity: str
    source_channel: str
    summary: QualitySummary | Mapping[str, Any]

    def __post_init__(self) -> None:
        if isinstance(self.summary, Mapping):
            object.__setattr__(self, "summary", QualitySummary(**dict(self.summary)))
        if not all(isinstance(value, str) and value for value in self.lane_key):
            raise DiscoveryValidationError("quality lane identity fields must be non-empty")

    @property
    def lane_key(self) -> tuple[str, str, str]:
        return self.venue, self.instrument_identity, self.source_channel

    @property
    def quality_report_id(self) -> str:
        return semantic_id("lane-quality-report", self.to_record())

    def to_record(self) -> dict[str, Any]:
        return {
            "venue": self.venue,
            "instrument_identity": self.instrument_identity,
            "source_channel": self.source_channel,
            "summary": self.summary.to_record(),
        }


@dataclass(frozen=True)
class BatchQualityReport:
    transport: QualitySummary | Mapping[str, Any]
    lanes: tuple[LaneQualitySummary, ...] | Sequence[LaneQualitySummary | Mapping[str, Any]]

    def __post_init__(self) -> None:
        if isinstance(self.transport, Mapping):
            object.__setattr__(self, "transport", QualitySummary(**dict(self.transport)))
        lanes = tuple(
            value if isinstance(value, LaneQualitySummary) else LaneQualitySummary(**dict(value))
            for value in self.lanes
        )
        if len({value.lane_key for value in lanes}) != len(lanes):
            raise DiscoveryValidationError("batch quality report repeats a lane identity")
        object.__setattr__(self, "lanes", tuple(sorted(lanes, key=lambda value: value.lane_key)))

    @property
    def quality_report_id(self) -> str:
        return semantic_id("quality-report", self.to_record())

    def to_record(self) -> dict[str, Any]:
        return {
            "schema_version": 2,
            "transport": self.transport.to_record(),
            "lanes": [value.to_record() for value in self.lanes],
        }


def parse_quality_report(record: Mapping[str, Any]) -> BatchQualityReport:
    """Read v2 scoped reports and historical v1 batch-only summaries."""

    if record.get("schema_version") == 2:
        return BatchQualityReport(record["transport"], tuple(record.get("lanes", ())))
    return BatchQualityReport(QualitySummary(**dict(record)), ())


def _summarize_lane(
    group_values: list[tuple[int, ObservationEnvelope]], *, duplicate_identical: int = 0,
    retransmission_events: int = 0,
) -> QualitySummary:
    duplicate_sequences = sequence_gaps = missing_sequence_values = 0
    sequence_regressions = late_arrivals = crossed = time_violations = 0
    clock_ahead = missing_receive = latency_ineligible = 0
    group_values.sort(
        key=lambda item: (
            item[1].source_ordinal if item[1].source_ordinal is not None else item[0],
            item[0],
        )
    )
    previous_sequence: int | None = None
    latest_exchange = None
    for _, observation in group_values:
        exchange = utc_datetime(observation.exchange_event_time, field="exchange_event_time")
        received = None if observation.received_time is None else utc_datetime(observation.received_time, field="received_time")
        available = utc_datetime(observation.available_time, field="available_time")
        if latest_exchange is not None and exchange < latest_exchange:
            late_arrivals += 1
        latest_exchange = exchange if latest_exchange is None else max(latest_exchange, exchange)
        if observation.source_sequence is not None:
            if previous_sequence is not None:
                if observation.source_sequence == previous_sequence:
                    duplicate_sequences += 1
                elif observation.source_sequence < previous_sequence:
                    sequence_regressions += 1
                elif observation.source_sequence > previous_sequence + 1:
                    sequence_gaps += 1
                    missing_sequence_values += observation.source_sequence - previous_sequence - 1
            previous_sequence = observation.source_sequence
        if isinstance(observation.payload, OrderBookSnapshotPayload) and observation.payload.bids[0].price > observation.payload.asks[0].price:
            crossed += 1
        if received is None:
            missing_receive += 1
        else:
            if exchange > received:
                clock_ahead += 1
            if available < received:
                time_violations += 1
        if not observation.latency_sensitive_eligible:
            latency_ineligible += 1
    quality_affecting = (
        duplicate_identical + duplicate_sequences + sequence_gaps + sequence_regressions
        + late_arrivals + crossed + time_violations + missing_receive
        + latency_ineligible
    )
    return QualitySummary(
        rows=len(group_values),
        duplicate_identical_events=duplicate_identical,
        retransmission_events=retransmission_events,
        duplicate_sequences=duplicate_sequences,
        sequence_gaps=sequence_gaps,
        missing_sequence_values=missing_sequence_values,
        sequence_regressions=sequence_regressions,
        late_arrivals=late_arrivals,
        crossed_book_snapshots=crossed,
        time_order_violations=time_violations,
        exchange_clock_ahead_events=clock_ahead,
        missing_receive_times=missing_receive,
        latency_ineligible_observations=latency_ineligible,
        status=QualityStatus.DEGRADED if quality_affecting else QualityStatus.HEALTHY,
    )


def analyze_observations(observations: Sequence[ObservationEnvelope]) -> QualityAnalysis:
    if isinstance(observations, (str, bytes)) or not observations:
        raise DiscoveryValidationError("a landing batch requires at least one observation")
    if any(not isinstance(value, ObservationEnvelope) for value in observations):
        raise DiscoveryValidationError("quality analysis accepts normalized observations only")

    grouped_by_source: dict[str, list[tuple[int, ObservationEnvelope]]] = {}
    for input_ordinal, observation in enumerate(observations):
        grouped_by_source.setdefault(observation.source_identity, []).append(
            (input_ordinal, observation)
        )

    ordered_unique: list[tuple[int, ObservationEnvelope]] = []
    duplicate_identical = 0
    retransmission_events = 0
    retransmission_audit: list[RetransmissionAudit] = []
    duplicate_by_lane: dict[tuple[str, str, str], int] = {}
    retransmission_by_lane: dict[tuple[str, str, str], int] = {}
    for source_identity, source_values in grouped_by_source.items():
        fingerprints = {
            value.immutable_market_semantic_fingerprint for _, value in source_values
        }
        if len(fingerprints) != 1:
            raise IdentityConflictError(
                f"source identity {source_identity} has conflicting immutable market semantic content"
            )
        authoritative_ordinal, authoritative = min(
            source_values,
            key=lambda item: (
                item[1].received_time or item[1].available_time,
                item[1].available_time,
                item[1].observation_id,
                item[0],
            ),
        )
        ordered_unique.append((authoritative_ordinal, authoritative))
        lane_key = (
            authoritative.venue.value,
            authoritative.instrument_identity,
            authoritative.source_channel,
        )
        seen_observation_ids = {authoritative.observation_id}
        for input_ordinal, observation in source_values:
            if input_ordinal == authoritative_ordinal:
                continue
            if observation.observation_id in seen_observation_ids:
                duplicate_identical += 1
                duplicate_by_lane[lane_key] = duplicate_by_lane.get(lane_key, 0) + 1
                continue
            seen_observation_ids.add(observation.observation_id)
            retransmission_events += 1
            retransmission_by_lane[lane_key] = retransmission_by_lane.get(lane_key, 0) + 1
            retransmission_audit.append(
                RetransmissionAudit(
                    source_identity,
                    authoritative.immutable_market_semantic_fingerprint,
                    authoritative.receipt_provenance,
                    observation.receipt_provenance,
                )
            )

    groups: dict[tuple[str, str, str], list[tuple[int, ObservationEnvelope]]] = {}
    for input_ordinal, observation in ordered_unique:
        group = (observation.venue.value, observation.instrument_identity, observation.source_channel)
        groups.setdefault(group, []).append((input_ordinal, observation))

    lane_summaries = tuple(
        LaneQualitySummary(
            *key,
            _summarize_lane(
                values,
                duplicate_identical=duplicate_by_lane.get(key, 0),
                retransmission_events=retransmission_by_lane.get(key, 0),
            ),
        )
        for key, values in sorted(groups.items())
    )
    totals: dict[str, int] = {
        name: 0 for name in QualitySummary(rows=0).to_record(include_status=False)
    }
    for lane in lane_summaries:
        for name, value in lane.summary.to_record(include_status=False).items():
            totals[name] += value
    totals["duplicate_identical_events"] = duplicate_identical
    totals["retransmission_events"] = retransmission_events
    quality_affecting = sum(
        value
        for name, value in totals.items()
        if name not in {"rows", "exchange_clock_ahead_events", "retransmission_events"}
    )
    summary = QualitySummary(
        **totals,
        status=QualityStatus.DEGRADED if quality_affecting else QualityStatus.HEALTHY,
    )
    return QualityAnalysis(
        observations=tuple(value for _, value in ordered_unique),
        summary=summary,
        lane_summaries=lane_summaries,
        retransmission_audit=tuple(
            sorted(
                retransmission_audit,
                key=lambda value: (
                    value.source_identity,
                    str(value.retransmission_receipt.get("received_time")),
                ),
            )
        ),
    )
