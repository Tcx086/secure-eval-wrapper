from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any, Sequence

from backtest.discovery.data.quality import QualityStatus
from backtest.discovery.identity import semantic_id
from backtest.discovery.validation import DiscoveryValidationError, utc_text, validate_semantic_id

from .chain import PointInTimeOptionChain
from .derived import DerivedQuality, OptionDerivedState, option_assumptions_from_manifest
from .facts import OptionType
from backtest.discovery.research.assumptions import AssumptionManifest


class SurfaceMetricStatus(str, Enum):
    AVAILABLE = "AVAILABLE"
    INSUFFICIENT_DATA = "INSUFFICIENT_DATA"


@dataclass(frozen=True)
class OptionSurfacePoint:
    instrument_id: str
    expiry_time: str
    strike: float
    option_type: OptionType | str
    calculated_iv: float
    calculated_delta: float
    moneyness: float | None
    source_reported_iv: float | None
    bid_ask_quality_flags: tuple[str, ...]
    liquidity_context_observation_ids: tuple[str, ...]
    derived_state_id: str
    available_time: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "option_type", OptionType(self.option_type))
        object.__setattr__(self, "expiry_time", utc_text(self.expiry_time, field="expiry_time"))
        object.__setattr__(self, "available_time", utc_text(self.available_time, field="available_time"))
        validate_semantic_id(self.derived_state_id, prefix="option-derived-state", field="derived_state_id")

    def to_record(self) -> dict[str, Any]:
        return {
            "instrument_id": self.instrument_id, "expiry_time": self.expiry_time,
            "strike": self.strike, "option_type": self.option_type.value,
            "calculated_iv": self.calculated_iv, "calculated_delta": self.calculated_delta,
            "moneyness": self.moneyness, "source_reported_iv": self.source_reported_iv,
            "bid_ask_quality_flags": list(self.bid_ask_quality_flags),
            "liquidity_context_observation_ids": list(self.liquidity_context_observation_ids),
            "derived_state_id": self.derived_state_id,
            "available_time": self.available_time,
        }


@dataclass(frozen=True)
class ExpirySurfaceSummary:
    expiry_time: str
    point_count: int
    atm_strike: float | None
    atm_iv: float | None
    call_wing_minus_atm: float | None
    put_wing_minus_atm: float | None
    risk_reversal_25d: float | None
    butterfly_25d: float | None
    delta_wing_status: SurfaceMetricStatus | str

    def __post_init__(self) -> None:
        object.__setattr__(self, "expiry_time", utc_text(self.expiry_time, field="expiry_time"))
        object.__setattr__(self, "delta_wing_status", SurfaceMetricStatus(self.delta_wing_status))
        if self.point_count <= 0:
            raise DiscoveryValidationError("expiry surface summary requires at least one point")

    def to_record(self) -> dict[str, Any]:
        return {
            "expiry_time": self.expiry_time, "point_count": self.point_count,
            "atm_strike": self.atm_strike, "atm_iv": self.atm_iv,
            "call_wing_minus_atm": self.call_wing_minus_atm,
            "put_wing_minus_atm": self.put_wing_minus_atm,
            "risk_reversal_25d": self.risk_reversal_25d,
            "butterfly_25d": self.butterfly_25d,
            "delta_wing_status": self.delta_wing_status.value,
        }


@dataclass(frozen=True)
class VolatilitySurfaceSnapshot:
    dataset_snapshot_id: str
    chain_id: str
    assumption_manifest_id: str
    venue: str
    underlying: str
    cutoff_time: str
    calculation_time: str
    available_time: str
    points: tuple[OptionSurfacePoint, ...]
    expiry_summaries: tuple[ExpirySurfaceSummary, ...]
    atm_term_structure: tuple[tuple[str, float], ...]
    quality_status: QualityStatus | str
    quality_flags: tuple[str, ...]
    pricing_model: str
    iv_quote_policy: str
    interpolation_policy: str
    surface_id: str = ""

    def __post_init__(self) -> None:
        validate_semantic_id(self.dataset_snapshot_id, prefix="dataset-snapshot", field="dataset_snapshot_id")
        validate_semantic_id(self.chain_id, prefix="option-chain", field="chain_id")
        validate_semantic_id(self.assumption_manifest_id, prefix="assumption-manifest", field="assumption_manifest_id")
        object.__setattr__(self, "calculation_time", utc_text(self.calculation_time, field="calculation_time"))
        object.__setattr__(self, "cutoff_time", utc_text(self.cutoff_time, field="cutoff_time"))
        object.__setattr__(self, "available_time", utc_text(self.available_time, field="available_time"))
        object.__setattr__(self, "quality_status", QualityStatus(self.quality_status))
        if self.interpolation_policy != "NONE":
            raise DiscoveryValidationError("D4 v1 surfaces may not silently interpolate")
        if tuple(sorted(set(self.quality_flags))) != self.quality_flags:
            raise DiscoveryValidationError("surface quality flags must be sorted and unique")
        expected = semantic_id("option-surface", self.semantic_payload())
        if self.surface_id and validate_semantic_id(self.surface_id, prefix="option-surface", field="surface_id") != expected:
            raise DiscoveryValidationError("option surface identity mismatch")
        object.__setattr__(self, "surface_id", expected)

    def semantic_payload(self) -> dict[str, Any]:
        return {
            "schema_version": 1, "dataset_snapshot_id": self.dataset_snapshot_id,
            "chain_id": self.chain_id, "assumption_manifest_id": self.assumption_manifest_id,
            "venue": self.venue, "underlying": self.underlying, "cutoff_time": self.cutoff_time,
            "calculation_time": self.calculation_time, "available_time": self.available_time,
            "points": [value.to_record() for value in self.points],
            "expiry_summaries": [value.to_record() for value in self.expiry_summaries],
            "atm_term_structure": [list(value) for value in self.atm_term_structure],
            "quality_status": self.quality_status.value, "quality_flags": list(self.quality_flags),
            "pricing_model": self.pricing_model, "iv_quote_policy": self.iv_quote_policy,
            "interpolation_policy": self.interpolation_policy,
        }


def build_option_surface(
    *, dataset_snapshot_id: str, chain: PointInTimeOptionChain,
    derived_states: Sequence[OptionDerivedState], manifest: AssumptionManifest,
) -> VolatilitySurfaceSnapshot:
    assumptions = option_assumptions_from_manifest(manifest)
    if not derived_states or any(value.chain_id != chain.chain_id for value in derived_states):
        raise DiscoveryValidationError("surface requires non-empty derived states from exactly one chain")
    by_instrument = {value.instrument_id: value for value in derived_states}
    points: list[OptionSurfacePoint] = []
    flags: set[str] = {f"CHAIN_{value}" for value in chain.quality.flags}
    for entry in chain.entries:
        state = by_instrument.get(entry.instrument.instrument_id)
        instrument = entry.instrument_payload
        if (
            state is None or state.quality is not DerivedQuality.VALID or state.calculated_iv is None
            or state.calculated_delta is None or instrument.expiry_time is None or instrument.strike is None
        ):
            flags.add("EXCLUDED_INVALID_DERIVED_POINT")
            continue
        points.append(OptionSurfacePoint(
            instrument_id=state.instrument_id, expiry_time=instrument.expiry_time,
            strike=instrument.strike, option_type=instrument.option_type,
            calculated_iv=state.calculated_iv, calculated_delta=state.calculated_delta,
            moneyness=state.moneyness, source_reported_iv=state.source_reported_iv,
            bid_ask_quality_flags=tuple(
                value.value for value in (entry.bbo_payload.quality_flags if entry.bbo_payload else ())
            ),
            liquidity_context_observation_ids=tuple(
                value.observation_id for value in entry.context_observations
            ),
            derived_state_id=state.derived_state_id,
            available_time=state.available_time,
        ))
    points.sort(key=lambda value: (value.expiry_time, value.strike, value.option_type.value, value.instrument_id))
    summaries: list[ExpirySurfaceSummary] = []
    minimum = assumptions.surface_quality_policy["minimum_points"]
    for expiry in sorted({value.expiry_time for value in points}):
        expiry_points = [value for value in points if value.expiry_time == expiry]
        summary = _summarize_expiry(expiry_points, assumptions.delta_wing_tolerance)
        summaries.append(summary)
        if len(expiry_points) < minimum:
            flags.add("INSUFFICIENT_EXPIRY_POINT_DENSITY")
        if summary.delta_wing_status is SurfaceMetricStatus.INSUFFICIENT_DATA:
            flags.add("INSUFFICIENT_25D_WINGS")
    if not points:
        flags.add("NO_VALID_SURFACE_POINTS")
    term = tuple((value.expiry_time, value.atm_iv) for value in summaries if value.atm_iv is not None)
    status = QualityStatus.INVALID if not points or chain.quality.status is QualityStatus.INVALID else QualityStatus.DEGRADED if flags else QualityStatus.HEALTHY
    available = max([chain.available_time, *(value.available_time for value in points)])
    calculation = max(value.calculation_time for value in derived_states)
    return VolatilitySurfaceSnapshot(
        dataset_snapshot_id=dataset_snapshot_id, chain_id=chain.chain_id,
        assumption_manifest_id=manifest.assumption_manifest_id,
        venue=chain.venue, underlying=chain.underlying, cutoff_time=chain.cutoff_time,
        calculation_time=calculation, available_time=available, points=tuple(points),
        expiry_summaries=tuple(summaries), atm_term_structure=term,
        quality_status=status, quality_flags=tuple(sorted(flags)),
        pricing_model=assumptions.pricing_model.value,
        iv_quote_policy=assumptions.iv_quote_policy.value, interpolation_policy="NONE",
    )


def _summarize_expiry(points: Sequence[OptionSurfacePoint], tolerance: float) -> ExpirySurfaceSummary:
    strikes = sorted({value.strike for value in points})
    strike_scores = []
    for strike in strikes:
        at_strike = [value for value in points if value.strike == strike]
        score = min(abs(value.moneyness - 1.0) for value in at_strike if value.moneyness is not None) if any(value.moneyness is not None for value in at_strike) else abs(strike)
        strike_scores.append((score, strike))
    atm_strike = min(strike_scores)[1]
    atm_points = [value for value in points if value.strike == atm_strike]
    atm_iv = sum(value.calculated_iv for value in atm_points) / len(atm_points)
    calls = [value for value in points if value.option_type is OptionType.CALL]
    puts = [value for value in points if value.option_type is OptionType.PUT]
    call_wing = max(calls, key=lambda value: value.strike).calculated_iv - atm_iv if calls else None
    put_wing = min(puts, key=lambda value: value.strike).calculated_iv - atm_iv if puts else None
    call25 = min(calls, key=lambda value: abs(value.calculated_delta - 0.25)) if calls else None
    put25 = min(puts, key=lambda value: abs(value.calculated_delta + 0.25)) if puts else None
    sufficient = (
        call25 is not None and put25 is not None
        and abs(call25.calculated_delta - 0.25) <= tolerance
        and abs(put25.calculated_delta + 0.25) <= tolerance
    )
    rr = call25.calculated_iv - put25.calculated_iv if sufficient else None
    butterfly = (call25.calculated_iv + put25.calculated_iv) / 2 - atm_iv if sufficient else None
    return ExpirySurfaceSummary(
        expiry_time=points[0].expiry_time, point_count=len(points), atm_strike=atm_strike,
        atm_iv=atm_iv, call_wing_minus_atm=call_wing, put_wing_minus_atm=put_wing,
        risk_reversal_25d=rr, butterfly_25d=butterfly,
        delta_wing_status=SurfaceMetricStatus.AVAILABLE if sufficient else SurfaceMetricStatus.INSUFFICIENT_DATA,
    )


# Compatibility alias while the public D4 name remains VolatilitySurfaceSnapshot.
OptionSurfaceSnapshot = VolatilitySurfaceSnapshot
