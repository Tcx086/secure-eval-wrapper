from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import Any, Mapping, Sequence

from backtest.discovery.data.quality import QualityStatus
from backtest.discovery.identity import semantic_id
from backtest.discovery.validation import DiscoveryValidationError, utc_datetime, utc_text, validate_semantic_id

from .facts import (
    InstrumentStatus,
    OptionBboPayload,
    OptionInstrumentPayload,
    OptionObservation,
    OptionObservationKind,
    OptionQualityFlag,
    OptionReferencePayload,
    SourceReportedOptionMetricsPayload,
)


class OptionResearchClock(str, Enum):
    AVAILABLE_TIME = "AVAILABLE_TIME"
    RECEIVED_TIME = "RECEIVED_TIME"
    EXCHANGE_EVENT_TIME = "EXCHANGE_EVENT_TIME"


@dataclass(frozen=True)
class OptionChainQualityPolicy:
    staleness_threshold_seconds: float
    timestamp_skew_threshold_seconds: float
    minimum_quote_density: float
    minimum_valid_quotes: int

    def __post_init__(self) -> None:
        if self.staleness_threshold_seconds <= 0 or self.timestamp_skew_threshold_seconds <= 0:
            raise DiscoveryValidationError("chain time thresholds must be positive")
        if not 0 <= self.minimum_quote_density <= 1:
            raise DiscoveryValidationError("minimum_quote_density must be within [0,1]")
        if type(self.minimum_valid_quotes) is not int or self.minimum_valid_quotes <= 0:
            raise DiscoveryValidationError("minimum_valid_quotes must be positive")

    def to_record(self) -> dict[str, Any]:
        return {
            "staleness_threshold_seconds": self.staleness_threshold_seconds,
            "timestamp_skew_threshold_seconds": self.timestamp_skew_threshold_seconds,
            "minimum_quote_density": self.minimum_quote_density,
            "minimum_valid_quotes": self.minimum_valid_quotes,
        }


@dataclass(frozen=True)
class OptionChainEntry:
    instrument: OptionObservation
    bbo: OptionObservation | None
    source_metrics: OptionObservation | None
    context_observations: tuple[OptionObservation, ...]

    def __post_init__(self) -> None:
        if self.instrument.observation_kind is not OptionObservationKind.OPTION_INSTRUMENT:
            raise DiscoveryValidationError("chain entry requires an option instrument fact")
        if self.bbo is not None and self.bbo.observation_kind is not OptionObservationKind.OPTION_BBO:
            raise DiscoveryValidationError("chain BBO has the wrong observation kind")
        if self.source_metrics is not None and self.source_metrics.observation_kind is not OptionObservationKind.SOURCE_REPORTED_OPTION_METRICS:
            raise DiscoveryValidationError("chain source metrics have the wrong observation kind")

    @property
    def instrument_payload(self) -> OptionInstrumentPayload:
        return self.instrument.payload  # type: ignore[return-value]

    @property
    def bbo_payload(self) -> OptionBboPayload | None:
        return None if self.bbo is None else self.bbo.payload  # type: ignore[return-value]

    @property
    def metrics_payload(self) -> SourceReportedOptionMetricsPayload | None:
        return None if self.source_metrics is None else self.source_metrics.payload  # type: ignore[return-value]

    def observation_ids(self) -> tuple[str, ...]:
        values = [self.instrument]
        if self.bbo:
            values.append(self.bbo)
        if self.source_metrics:
            values.append(self.source_metrics)
        values.extend(self.context_observations)
        return tuple(value.observation_id for value in values)


@dataclass(frozen=True)
class OptionChainQuality:
    status: QualityStatus | str
    flags: tuple[str, ...]
    valid_quote_count: int
    quote_density: float

    def __post_init__(self) -> None:
        object.__setattr__(self, "status", QualityStatus(self.status))
        if len(self.flags) != len(set(self.flags)) or tuple(sorted(self.flags)) != self.flags:
            raise DiscoveryValidationError("chain quality flags must be sorted and unique")
        if self.valid_quote_count < 0 or not 0 <= self.quote_density <= 1:
            raise DiscoveryValidationError("chain quality counts are invalid")

    def to_record(self) -> dict[str, Any]:
        return {"status": self.status.value, "flags": list(self.flags), "valid_quote_count": self.valid_quote_count, "quote_density": self.quote_density}


@dataclass(frozen=True)
class PointInTimeOptionChain:
    cutoff_time: str
    research_clock: OptionResearchClock | str
    underlying: str
    venue: str
    entries: tuple[OptionChainEntry, ...]
    references: tuple[OptionObservation, ...]
    input_observation_ids: tuple[str, ...]
    expiry_coverage: tuple[str, ...]
    strike_coverage: tuple[float, ...]
    quality: OptionChainQuality
    available_time: str
    chain_id: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "cutoff_time", utc_text(self.cutoff_time, field="cutoff_time"))
        object.__setattr__(self, "available_time", utc_text(self.available_time, field="available_time"))
        object.__setattr__(self, "research_clock", OptionResearchClock(self.research_clock))
        if utc_datetime(self.available_time, field="available_time") > utc_datetime(self.cutoff_time, field="cutoff_time"):
            raise DiscoveryValidationError("chain cannot become available after its cutoff")
        if not self.entries or not self.input_observation_ids:
            raise DiscoveryValidationError("point-in-time chain requires explicit factual inputs")
        expected = semantic_id("option-chain", self.semantic_payload())
        if self.chain_id and validate_semantic_id(self.chain_id, prefix="option-chain", field="chain_id") != expected:
            raise DiscoveryValidationError("option chain identity mismatch")
        object.__setattr__(self, "chain_id", expected)

    @property
    def instrument_count(self) -> int:
        return len(self.entries)

    def semantic_payload(self) -> dict[str, Any]:
        return {
            "schema_version": 1, "cutoff_time": self.cutoff_time,
            "research_clock": self.research_clock.value, "underlying": self.underlying,
            "venue": self.venue,
            "entries": [
                {"instrument_id": value.instrument.instrument_id, "observation_ids": list(value.observation_ids())}
                for value in self.entries
            ],
            "references": [value.observation_id for value in self.references],
            "input_observation_ids": list(self.input_observation_ids),
            "expiry_coverage": list(self.expiry_coverage), "strike_coverage": list(self.strike_coverage),
            "quality": self.quality.to_record(), "available_time": self.available_time,
        }


def build_point_in_time_option_chain(
    observations: Sequence[OptionObservation],
    *,
    cutoff_time: str | datetime,
    research_clock: OptionResearchClock | str,
    quality_policy: OptionChainQualityPolicy,
    underlying: str,
    venue: str = "OKX",
) -> PointInTimeOptionChain:
    cutoff = utc_datetime(cutoff_time, field="cutoff_time")
    clock = OptionResearchClock(research_clock)
    if not observations or any(not isinstance(value, OptionObservation) for value in observations):
        raise DiscoveryValidationError("chain builder requires verified normalized option observations")
    eligible = [
        value for value in observations
        if value.venue.value == venue and utc_datetime(value.available_time, field="available_time") <= cutoff
    ]
    instruments = _latest_by_instrument(
        [value for value in eligible if value.observation_kind is OptionObservationKind.OPTION_INSTRUMENT],
        clock,
    )
    selected_instruments: dict[str, OptionObservation] = {}
    excluded_future_listing = False
    for instrument_id, value in instruments.items():
        payload: OptionInstrumentPayload = value.payload  # type: ignore[assignment]
        if payload.underlying != underlying:
            continue
        if payload.listing_time is not None and utc_datetime(payload.listing_time, field="listing_time") > cutoff:
            excluded_future_listing = True
            continue
        selected_instruments[instrument_id] = value
    if not selected_instruments:
        raise DiscoveryValidationError("no option instrument configuration was causally available at cutoff")

    bbo = _latest_by_instrument([value for value in eligible if value.observation_kind is OptionObservationKind.OPTION_BBO], clock)
    metrics = _latest_by_instrument([value for value in eligible if value.observation_kind is OptionObservationKind.SOURCE_REPORTED_OPTION_METRICS], clock)
    context_kinds = {OptionObservationKind.OPTION_TRADE, OptionObservationKind.OPTION_OPEN_INTEREST, OptionObservationKind.OPTION_VOLUME}
    context = [value for value in eligible if value.observation_kind in context_kinds and value.instrument_id in selected_instruments]
    entries = tuple(
        OptionChainEntry(
            instrument=selected_instruments[instrument_id], bbo=bbo.get(instrument_id),
            source_metrics=metrics.get(instrument_id),
            context_observations=tuple(sorted((value for value in context if value.instrument_id == instrument_id), key=lambda value: value.observation_id)),
        )
        for instrument_id in sorted(selected_instruments)
    )
    references = _latest_references(eligible, clock, underlying)
    quality = _chain_quality(entries, references, cutoff, quality_policy, excluded_future_listing)
    used = [value.instrument for value in entries]
    used.extend(value.bbo for value in entries if value.bbo is not None)
    used.extend(value.source_metrics for value in entries if value.source_metrics is not None)
    used.extend(item for value in entries for item in value.context_observations)
    used.extend(references)
    used = sorted(used, key=lambda value: value.observation_id)
    input_ids = tuple(value.observation_id for value in used)
    available_time = max(value.available_time for value in used)
    expiries = tuple(sorted({value.instrument_payload.expiry_time for value in entries if value.instrument_payload.expiry_time is not None}))
    strikes = tuple(sorted({value.instrument_payload.strike for value in entries if value.instrument_payload.strike is not None}))
    return PointInTimeOptionChain(
        cutoff_time=utc_text(cutoff, field="cutoff_time"), research_clock=clock,
        underlying=underlying, venue=venue, entries=entries, references=references,
        input_observation_ids=input_ids, expiry_coverage=expiries, strike_coverage=strikes,
        quality=quality, available_time=available_time,
    )


def build_point_in_time_option_chain_from_snapshot(
    loaded_snapshot: Any,
    *,
    cutoff_time: str | datetime,
    research_clock: OptionResearchClock | str,
    quality_policy: OptionChainQualityPolicy,
    underlying: str,
    venue: str = "OKX",
) -> PointInTimeOptionChain:
    from .loader import LoadedOptionSnapshot

    if not isinstance(loaded_snapshot, LoadedOptionSnapshot) or not loaded_snapshot.verified:
        raise DiscoveryValidationError("chain research requires a verified option DatasetSnapshot")
    return build_point_in_time_option_chain(
        loaded_snapshot.observations, cutoff_time=cutoff_time,
        research_clock=research_clock, quality_policy=quality_policy,
        underlying=underlying, venue=venue,
    )


def _clock_time(value: OptionObservation, clock: OptionResearchClock) -> datetime:
    if clock is OptionResearchClock.AVAILABLE_TIME:
        return utc_datetime(value.available_time, field="available_time")
    if clock is OptionResearchClock.RECEIVED_TIME:
        if value.received_time is None:
            raise DiscoveryValidationError("RECEIVED_TIME research clock requires received_time")
        return utc_datetime(value.received_time, field="received_time")
    return utc_datetime(value.exchange_event_time, field="exchange_event_time")


def _latest_by_instrument(values: Sequence[OptionObservation], clock: OptionResearchClock) -> dict[str, OptionObservation]:
    result: dict[str, OptionObservation] = {}
    for value in sorted(values, key=lambda item: (_clock_time(item, clock), item.available_time, item.observation_id)):
        result[value.instrument_id] = value
    return result


def _latest_references(values: Sequence[OptionObservation], clock: OptionResearchClock, underlying: str) -> tuple[OptionObservation, ...]:
    reference_kinds = {
        OptionObservationKind.UNDERLYING_SPOT_REFERENCE, OptionObservationKind.INDEX_REFERENCE,
        OptionObservationKind.MARK_REFERENCE, OptionObservationKind.SETTLEMENT_REFERENCE,
        OptionObservationKind.FORWARD_REFERENCE,
    }
    latest: dict[tuple[str, str, str | None], OptionObservation] = {}
    for value in sorted((item for item in values if item.observation_kind in reference_kinds), key=lambda item: (_clock_time(item, clock), item.available_time, item.observation_id)):
        payload: OptionReferencePayload = value.payload  # type: ignore[assignment]
        if underlying.split("-")[0] not in value.instrument_id and payload.reference_type.value not in {"INDEX", "UNDERLYING_SPOT"}:
            continue
        key = (payload.reference_type.value, value.instrument_id, payload.expiry_time)
        latest[key] = value
    return tuple(sorted(latest.values(), key=lambda value: value.observation_id))


def _chain_quality(
    entries: tuple[OptionChainEntry, ...], references: tuple[OptionObservation, ...],
    cutoff: datetime, policy: OptionChainQualityPolicy, excluded_future_listing: bool,
) -> OptionChainQuality:
    flags: set[str] = set()
    if excluded_future_listing:
        flags.add("FUTURE_LISTED_INSTRUMENT_EXCLUDED")
    pairs: dict[tuple[str | None, float | None], set[str]] = {}
    valid_quotes = 0
    for entry in entries:
        instrument = entry.instrument_payload
        pairs.setdefault((instrument.expiry_time, instrument.strike), set()).add(instrument.option_type.value)
        if instrument.expiry_time is None:
            flags.add("MISSING_EXPIRY_METADATA")
        if instrument.strike is None:
            flags.add("MISSING_STRIKES")
        if instrument.contract_multiplier is None or instrument.contract_value is None or instrument.contract_unit is None:
            flags.add("UNKNOWN_MULTIPLIER_UNIT")
        if instrument.listing_time and instrument.expiry_time and utc_datetime(instrument.listing_time, field="listing_time") >= utc_datetime(instrument.expiry_time, field="expiry_time"):
            flags.add("INSTRUMENT_LIFECYCLE_INCONSISTENCY")
        if instrument.delisting_time and instrument.listing_time and utc_datetime(instrument.delisting_time, field="delisting_time") < utc_datetime(instrument.listing_time, field="listing_time"):
            flags.add("INSTRUMENT_LIFECYCLE_INCONSISTENCY")
        if instrument.expiry_time and utc_datetime(instrument.expiry_time, field="expiry_time") <= cutoff and instrument.status is InstrumentStatus.LIVE:
            flags.add("INSTRUMENT_LIFECYCLE_INCONSISTENCY")
        if entry.bbo is None:
            flags.add("MISSING_BBO")
        else:
            quote = entry.bbo_payload
            assert quote is not None
            flags.update(value.value for value in quote.quality_flags)
            age = (cutoff - utc_datetime(entry.bbo.available_time, field="available_time")).total_seconds()
            if age > policy.staleness_threshold_seconds:
                flags.add("STALE_BBO")
            if not quote.quality_flags and quote.bid_price is not None and quote.ask_price is not None and quote.ask_price > quote.bid_price:
                valid_quotes += 1
            _timestamp_skew_flag(entry.bbo, policy, flags)
        metrics = entry.metrics_payload
        if metrics is None or all(getattr(metrics, name) is None for name in (
            "source_reported_iv_bid", "source_reported_iv_ask", "source_reported_iv_mark",
            "source_reported_delta", "source_reported_gamma", "source_reported_theta", "source_reported_vega",
        )):
            flags.add("MISSING_SOURCE_IV_GREEKS")
        elif entry.source_metrics:
            _timestamp_skew_flag(entry.source_metrics, policy, flags)
    if any(types != {"CALL", "PUT"} for types in pairs.values()):
        flags.add("MISSING_CALL_PUT_COUNTERPART")
    reference_types = {value.payload.reference_type.value for value in references}  # type: ignore[union-attr]
    if not reference_types.intersection({"INDEX", "UNDERLYING_SPOT", "FORWARD"}):
        flags.add("MISSING_REFERENCE_PRICE")
    quote_density = valid_quotes / len(entries)
    if quote_density < policy.minimum_quote_density or valid_quotes < policy.minimum_valid_quotes:
        flags.add("INSUFFICIENT_QUOTE_DENSITY")
    invalid = not entries or valid_quotes == 0 or "INSTRUMENT_LIFECYCLE_INCONSISTENCY" in flags
    status = QualityStatus.INVALID if invalid else QualityStatus.DEGRADED if flags else QualityStatus.HEALTHY
    return OptionChainQuality(status, tuple(sorted(flags)), valid_quotes, quote_density)


def _timestamp_skew_flag(value: OptionObservation, policy: OptionChainQualityPolicy, flags: set[str]) -> None:
    if value.received_time is None:
        return
    skew = abs((utc_datetime(value.received_time, field="received_time") - utc_datetime(value.exchange_event_time, field="exchange_event_time")).total_seconds())
    if skew > policy.timestamp_skew_threshold_seconds:
        flags.add("TIMESTAMP_SKEW")
