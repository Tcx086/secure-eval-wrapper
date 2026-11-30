from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import Any, Mapping

from backtest.discovery.identity import semantic_id
from backtest.discovery.research.assumptions import AssumptionManifest
from backtest.discovery.validation import DiscoveryValidationError, require_mapping, utc_datetime, utc_text, validate_semantic_id
from backtest.discovery.volatility.implied_vol import implied_volatility
from backtest.discovery.volatility.options_math import OptionModel, european_greeks

from .chain import OptionChainEntry, PointInTimeOptionChain
from .facts import (
    ExerciseStyle,
    IvUnitConvention,
    OptionBboPayload,
    OptionInstrumentPayload,
    OptionPriceUnit,
    OptionReferencePayload,
    OptionReferenceType,
    SourceReportedOptionMetricsPayload,
)


class IvQuotePolicy(str, Enum):
    BID_IV = "BID_IV"
    ASK_IV = "ASK_IV"
    MID_PRICE_IV = "MID_PRICE_IV"
    MARK_PRICE_IV = "MARK_PRICE_IV"


class MoneynessConvention(str, Enum):
    STRIKE_OVER_SPOT = "STRIKE_OVER_SPOT"
    LOG_MONEYNESS = "LOG_MONEYNESS"
    FORWARD_MONEYNESS = "FORWARD_MONEYNESS"


class PremiumConversionPolicy(str, Enum):
    NONE = "NONE"
    SETTLEMENT_CURRENCY_TIMES_REFERENCE = "SETTLEMENT_CURRENCY_TIMES_REFERENCE"


class DerivedQuality(str, Enum):
    VALID = "VALID"
    INSUFFICIENT_DATA = "INSUFFICIENT_DATA"
    MODEL_INELIGIBLE = "MODEL_INELIGIBLE"


@dataclass(frozen=True)
class OptionValuationAssumptions:
    pricing_model: OptionModel | str
    reference_price_type: OptionReferenceType | str
    risk_free_rate: float
    carry_yield: float
    annualization_seconds: float
    iv_quote_policy: IvQuotePolicy | str
    moneyness_convention: MoneynessConvention | str
    delta_convention: str
    delta_bucket_width: float
    greek_unit_convention: str
    staleness_threshold_seconds: float
    surface_quality_policy: Mapping[str, Any]
    interpolation_policy: str
    premium_conversion_policy: PremiumConversionPolicy | str
    source_iv_tolerance: float
    source_greek_tolerance: float
    delta_wing_tolerance: float

    def __post_init__(self) -> None:
        object.__setattr__(self, "pricing_model", OptionModel(self.pricing_model))
        object.__setattr__(self, "reference_price_type", OptionReferenceType(self.reference_price_type))
        object.__setattr__(self, "iv_quote_policy", IvQuotePolicy(self.iv_quote_policy))
        object.__setattr__(self, "moneyness_convention", MoneynessConvention(self.moneyness_convention))
        object.__setattr__(self, "premium_conversion_policy", PremiumConversionPolicy(self.premium_conversion_policy))
        for name in ("risk_free_rate", "carry_yield"):
            if type(getattr(self, name)) not in (int, float) or not math.isfinite(float(getattr(self, name))):
                raise DiscoveryValidationError(f"{name} must be finite and explicit")
        for name in (
            "annualization_seconds", "delta_bucket_width", "staleness_threshold_seconds",
            "source_iv_tolerance", "source_greek_tolerance", "delta_wing_tolerance",
        ):
            value = getattr(self, name)
            if type(value) not in (int, float) or not math.isfinite(float(value)) or value <= 0:
                raise DiscoveryValidationError(f"{name} must be positive and explicit")
        if not self.delta_convention or not self.greek_unit_convention:
            raise DiscoveryValidationError("delta and Greek conventions must be explicit")
        if self.delta_convention != "MODEL_ABSOLUTE_DELTA_BUCKET":
            raise DiscoveryValidationError("D4 v1 supports explicit MODEL_ABSOLUTE_DELTA_BUCKET")
        if not 0 < self.delta_bucket_width <= 1:
            raise DiscoveryValidationError("delta_bucket_width must be within (0,1]")
        quality = require_mapping(self.surface_quality_policy, field="surface_quality_policy")
        if set(quality) != {"minimum_points"} or type(quality["minimum_points"]) is not int or quality["minimum_points"] <= 0:
            raise DiscoveryValidationError("surface_quality_policy requires positive integer minimum_points")
        object.__setattr__(self, "surface_quality_policy", quality)
        if self.interpolation_policy != "NONE":
            raise DiscoveryValidationError("D4 v1 permits only explicit interpolation_policy NONE")

    def to_record(self) -> dict[str, Any]:
        return {
            "pricing_model": self.pricing_model.value,
            "reference_price_type": self.reference_price_type.value,
            "risk_free_rate": float(self.risk_free_rate), "carry_yield": float(self.carry_yield),
            "annualization_seconds": float(self.annualization_seconds),
            "iv_quote_policy": self.iv_quote_policy.value,
            "moneyness_convention": self.moneyness_convention.value,
            "delta_convention": self.delta_convention, "delta_bucket_width": self.delta_bucket_width,
            "greek_unit_convention": self.greek_unit_convention,
            "staleness_threshold_seconds": self.staleness_threshold_seconds,
            "surface_quality_policy": dict(self.surface_quality_policy),
            "interpolation_policy": self.interpolation_policy,
            "premium_conversion_policy": self.premium_conversion_policy.value,
            "source_iv_tolerance": self.source_iv_tolerance,
            "source_greek_tolerance": self.source_greek_tolerance,
            "delta_wing_tolerance": self.delta_wing_tolerance,
        }


def option_assumptions_from_manifest(manifest: AssumptionManifest) -> OptionValuationAssumptions:
    if not isinstance(manifest, AssumptionManifest):
        raise DiscoveryValidationError("option assumptions require the D3 AssumptionManifest")
    options = manifest.model_assumptions.get("options")
    if not isinstance(options, Mapping):
        raise DiscoveryValidationError("AssumptionManifest.model_assumptions.options is required")
    expected = set(OptionValuationAssumptions.__dataclass_fields__)
    missing, unknown = expected - set(options), set(options) - expected
    if missing or unknown:
        raise DiscoveryValidationError(f"option assumptions fields mismatch; missing={sorted(missing)} unknown={sorted(unknown)}")
    return OptionValuationAssumptions(**dict(options))


@dataclass(frozen=True)
class OptionDerivedState:
    instrument_id: str
    chain_id: str
    calculation_time: str
    available_time: str
    pricing_model: OptionModel | str
    iv_quote_policy: IvQuotePolicy | str
    quote_price: float | None
    quote_price_is_derived_mid: bool
    underlying_or_forward_reference: float | None
    reference_observation_id: str | None
    time_to_expiry_seconds: float | None
    time_to_expiry_years: float | None
    strike_over_spot: float | None
    log_moneyness: float | None
    forward_moneyness: float | None
    moneyness: float | None
    moneyness_convention: MoneynessConvention | str
    calculated_iv: float | None
    calculated_delta: float | None
    calculated_gamma: float | None
    calculated_theta: float | None
    calculated_vega: float | None
    delta_bucket: str | None
    source_reported_iv: float | None
    source_reported_delta: float | None
    source_reported_gamma: float | None
    source_reported_theta: float | None
    source_reported_vega: float | None
    source_minus_calculated_iv: float | None
    source_minus_calculated_delta: float | None
    source_minus_calculated_gamma: float | None
    source_minus_calculated_theta: float | None
    source_minus_calculated_vega: float | None
    quality: DerivedQuality | str
    diagnostic_flags: tuple[str, ...]
    assumption_manifest_id: str
    derived_state_id: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "calculation_time", utc_text(self.calculation_time, field="calculation_time"))
        object.__setattr__(self, "available_time", utc_text(self.available_time, field="available_time"))
        if utc_datetime(self.available_time, field="available_time") > utc_datetime(self.calculation_time, field="calculation_time"):
            raise DiscoveryValidationError("derived option state cannot be available after calculation_time")
        object.__setattr__(self, "pricing_model", OptionModel(self.pricing_model))
        object.__setattr__(self, "iv_quote_policy", IvQuotePolicy(self.iv_quote_policy))
        object.__setattr__(self, "moneyness_convention", MoneynessConvention(self.moneyness_convention))
        object.__setattr__(self, "quality", DerivedQuality(self.quality))
        if tuple(sorted(set(self.diagnostic_flags))) != self.diagnostic_flags:
            raise DiscoveryValidationError("derived diagnostic flags must be sorted and unique")
        validate_semantic_id(self.chain_id, prefix="option-chain", field="chain_id")
        validate_semantic_id(self.assumption_manifest_id, prefix="assumption-manifest", field="assumption_manifest_id")
        expected = semantic_id("option-derived-state", self.semantic_payload())
        if self.derived_state_id and validate_semantic_id(self.derived_state_id, prefix="option-derived-state", field="derived_state_id") != expected:
            raise DiscoveryValidationError("derived option state identity mismatch")
        object.__setattr__(self, "derived_state_id", expected)

    def semantic_payload(self) -> dict[str, Any]:
        return {
            "schema_version": 1, "instrument_id": self.instrument_id, "chain_id": self.chain_id,
            "calculation_time": self.calculation_time, "available_time": self.available_time,
            "pricing_model": self.pricing_model.value, "iv_quote_policy": self.iv_quote_policy.value,
            "quote_price": self.quote_price, "quote_price_is_derived_mid": self.quote_price_is_derived_mid,
            "underlying_or_forward_reference": self.underlying_or_forward_reference,
            "reference_observation_id": self.reference_observation_id,
            "time_to_expiry_seconds": self.time_to_expiry_seconds,
            "time_to_expiry_years": self.time_to_expiry_years,
            "strike_over_spot": self.strike_over_spot, "log_moneyness": self.log_moneyness,
            "forward_moneyness": self.forward_moneyness, "moneyness": self.moneyness,
            "moneyness_convention": self.moneyness_convention.value,
            "calculated_iv": self.calculated_iv, "calculated_delta": self.calculated_delta,
            "calculated_gamma": self.calculated_gamma, "calculated_theta": self.calculated_theta,
            "calculated_vega": self.calculated_vega, "delta_bucket": self.delta_bucket,
            "source_reported_iv": self.source_reported_iv,
            "source_reported_delta": self.source_reported_delta,
            "source_reported_gamma": self.source_reported_gamma,
            "source_reported_theta": self.source_reported_theta,
            "source_reported_vega": self.source_reported_vega,
            "source_minus_calculated_iv": self.source_minus_calculated_iv,
            "source_minus_calculated_delta": self.source_minus_calculated_delta,
            "source_minus_calculated_gamma": self.source_minus_calculated_gamma,
            "source_minus_calculated_theta": self.source_minus_calculated_theta,
            "source_minus_calculated_vega": self.source_minus_calculated_vega,
            "quality": self.quality.value, "diagnostic_flags": list(self.diagnostic_flags),
            "assumption_manifest_id": self.assumption_manifest_id,
        }


def derive_option_states(
    chain: PointInTimeOptionChain,
    manifest: AssumptionManifest,
    *,
    calculation_time: str | datetime | None = None,
) -> tuple[OptionDerivedState, ...]:
    if not isinstance(chain, PointInTimeOptionChain):
        raise DiscoveryValidationError("derived option state requires a point-in-time chain")
    assumptions = option_assumptions_from_manifest(manifest)
    calculation = utc_datetime(calculation_time or chain.cutoff_time, field="calculation_time")
    if calculation < utc_datetime(chain.available_time, field="chain.available_time"):
        raise DiscoveryValidationError("calculation_time precedes chain availability")
    return tuple(_derive_entry(entry, chain, manifest, assumptions, calculation) for entry in chain.entries)


def _derive_entry(
    entry: OptionChainEntry,
    chain: PointInTimeOptionChain,
    manifest: AssumptionManifest,
    assumptions: OptionValuationAssumptions,
    calculation: datetime,
) -> OptionDerivedState:
    instrument: OptionInstrumentPayload = entry.instrument_payload
    metrics: SourceReportedOptionMetricsPayload | None = entry.metrics_payload
    flags: set[str] = set()
    used_times = [entry.instrument.available_time, chain.available_time]
    reference = _reference_for_entry(entry, chain, assumptions)
    if reference is not None:
        used_times.append(reference.available_time)
    quote, derived_mid, quote_fact = _quote_for_entry(entry, chain, assumptions)
    if quote_fact is not None:
        used_times.append(quote_fact.available_time)
    if entry.source_metrics is not None:
        used_times.append(entry.source_metrics.available_time)
    source_iv = None if metrics is None else metrics.source_reported_iv_mark
    source_values = {
        "delta": None if metrics is None else metrics.source_reported_delta,
        "gamma": None if metrics is None else metrics.source_reported_gamma,
        "theta": None if metrics is None else metrics.source_reported_theta,
        "vega": None if metrics is None else metrics.source_reported_vega,
    }
    quality = DerivedQuality.VALID
    maturity_seconds = maturity_years = None
    reference_price = None if reference is None else reference.payload.price  # type: ignore[union-attr]
    strike_over_spot = log_moneyness = forward_moneyness = selected_moneyness = None
    calculated_iv = calculated_delta = calculated_gamma = calculated_theta = calculated_vega = None
    delta_bucket = None
    quote_converted = quote

    if instrument.exercise_style is not ExerciseStyle.EUROPEAN:
        flags.add("MODEL_INELIGIBLE_OPTION_STYLE")
        quality = DerivedQuality.MODEL_INELIGIBLE
    if instrument.expiry_time is None or instrument.strike is None:
        flags.add("MISSING_EXPIRY_OR_STRIKE")
        quality = DerivedQuality.INSUFFICIENT_DATA
    else:
        maturity_seconds = (utc_datetime(instrument.expiry_time, field="expiry_time") - calculation).total_seconds()
        maturity_years = maturity_seconds / assumptions.annualization_seconds
        if maturity_seconds <= 0:
            flags.add("NON_POSITIVE_TIME_TO_EXPIRY")
            quality = DerivedQuality.MODEL_INELIGIBLE
    if reference is None or reference_price is None or reference_price <= 0:
        flags.add("MISSING_REFERENCE_PRICE")
        quality = DerivedQuality.INSUFFICIENT_DATA
    if quote is None or quote <= 0:
        flags.add("MISSING_OR_INVALID_QUOTE")
        quality = DerivedQuality.INSUFFICIENT_DATA
    if quote_fact is not None and (calculation - utc_datetime(quote_fact.available_time, field="quote.available_time")).total_seconds() > assumptions.staleness_threshold_seconds:
        flags.add("STALE_BBO")
        quality = DerivedQuality.INSUFFICIENT_DATA
    if entry.bbo_payload is not None and entry.bbo_payload.quality_flags:
        flags.update(value.value for value in entry.bbo_payload.quality_flags)
        quality = DerivedQuality.INSUFFICIENT_DATA
    if quote is not None and entry.bbo_payload is not None and entry.bbo_payload.price_unit is OptionPriceUnit.SETTLEMENT_CURRENCY:
        if assumptions.premium_conversion_policy is PremiumConversionPolicy.SETTLEMENT_CURRENCY_TIMES_REFERENCE and reference_price is not None:
            quote_converted = quote * reference_price
        else:
            flags.add("UNIT_CONVENTION_UNKNOWN")
            quality = DerivedQuality.MODEL_INELIGIBLE

    forward_reference = _forward_reference(entry, chain)
    spot_reference = _spot_reference(chain)
    if instrument.strike is not None and spot_reference is not None:
        spot = spot_reference.payload.price  # type: ignore[union-attr]
        strike_over_spot = instrument.strike / spot
        log_moneyness = math.log(instrument.strike / spot)
    if instrument.strike is not None and forward_reference is not None:
        forward_moneyness = instrument.strike / forward_reference.payload.price  # type: ignore[union-attr]
    selected_moneyness = {
        MoneynessConvention.STRIKE_OVER_SPOT: strike_over_spot,
        MoneynessConvention.LOG_MONEYNESS: log_moneyness,
        MoneynessConvention.FORWARD_MONEYNESS: forward_moneyness,
    }[assumptions.moneyness_convention]
    if selected_moneyness is None:
        flags.add("MONEYNESS_REFERENCE_UNAVAILABLE")

    if quality is DerivedQuality.VALID:
        assert instrument.strike is not None and maturity_years is not None and reference_price is not None and quote_converted is not None
        try:
            calculated_iv = implied_volatility(
                market_price=quote_converted, model=assumptions.pricing_model,
                option_type=instrument.option_type.value, underlying=reference_price,
                strike=instrument.strike, maturity=maturity_years,
                rate=float(assumptions.risk_free_rate), carry=float(assumptions.carry_yield),
            )
            greeks = european_greeks(
                model=assumptions.pricing_model, option_type=instrument.option_type.value,
                underlying=reference_price, strike=instrument.strike, maturity=maturity_years,
                volatility=calculated_iv, rate=float(assumptions.risk_free_rate),
                carry=float(assumptions.carry_yield),
            )
            calculated_delta, calculated_gamma = greeks.delta, greeks.gamma
            calculated_theta, calculated_vega = greeks.theta, greeks.vega
            delta_bucket = _delta_bucket(calculated_delta, assumptions.delta_bucket_width)
        except DiscoveryValidationError:
            flags.add("IV_SOLVER_INELIGIBLE")
            quality = DerivedQuality.INSUFFICIENT_DATA

    difference = None if source_iv is None or calculated_iv is None else source_iv - calculated_iv
    greek_differences = {
        "delta": None if source_values["delta"] is None or calculated_delta is None else source_values["delta"] - calculated_delta,
        "gamma": None if source_values["gamma"] is None or calculated_gamma is None else source_values["gamma"] - calculated_gamma,
        "theta": None if source_values["theta"] is None or calculated_theta is None else source_values["theta"] - calculated_theta,
        "vega": None if source_values["vega"] is None or calculated_vega is None else source_values["vega"] - calculated_vega,
    }
    if metrics is not None and entry.source_metrics is not None:
        if (calculation - utc_datetime(entry.source_metrics.available_time, field="source_metrics.available_time")).total_seconds() > assumptions.staleness_threshold_seconds:
            flags.add("STALE_SOURCE_METRIC")
        if metrics.iv_unit_convention is not IvUnitConvention.DECIMAL or metrics.source_model_convention == "UNKNOWN":
            flags.add("UNIT_CONVENTION_UNKNOWN")
        elif difference is not None and abs(difference) > assumptions.source_iv_tolerance:
            flags.add("MODEL_CONVENTION_MISMATCH")
        if metrics.greek_unit_convention != assumptions.greek_unit_convention and any(value is not None for value in source_values.values()):
            flags.add("MODEL_CONVENTION_MISMATCH")
        comparisons = (
            (source_values["delta"], calculated_delta), (source_values["gamma"], calculated_gamma),
            (source_values["theta"], calculated_theta), (source_values["vega"], calculated_vega),
        )
        if any(left is not None and right is not None and abs(left - right) > assumptions.source_greek_tolerance for left, right in comparisons):
            flags.add("MODEL_CONVENTION_MISMATCH")

    available_time = max(used_times)
    return OptionDerivedState(
        instrument_id=entry.instrument.instrument_id, chain_id=chain.chain_id,
        calculation_time=utc_text(calculation, field="calculation_time"), available_time=available_time,
        pricing_model=assumptions.pricing_model, iv_quote_policy=assumptions.iv_quote_policy,
        quote_price=quote_converted, quote_price_is_derived_mid=derived_mid,
        underlying_or_forward_reference=reference_price,
        reference_observation_id=None if reference is None else reference.observation_id,
        time_to_expiry_seconds=maturity_seconds, time_to_expiry_years=maturity_years,
        strike_over_spot=strike_over_spot, log_moneyness=log_moneyness,
        forward_moneyness=forward_moneyness, moneyness=selected_moneyness,
        moneyness_convention=assumptions.moneyness_convention,
        calculated_iv=calculated_iv, calculated_delta=calculated_delta,
        calculated_gamma=calculated_gamma, calculated_theta=calculated_theta,
        calculated_vega=calculated_vega, delta_bucket=delta_bucket,
        source_reported_iv=source_iv, source_reported_delta=source_values["delta"],
        source_reported_gamma=source_values["gamma"], source_reported_theta=source_values["theta"],
        source_reported_vega=source_values["vega"], source_minus_calculated_iv=difference,
        source_minus_calculated_delta=greek_differences["delta"],
        source_minus_calculated_gamma=greek_differences["gamma"],
        source_minus_calculated_theta=greek_differences["theta"],
        source_minus_calculated_vega=greek_differences["vega"],
        quality=quality, diagnostic_flags=tuple(sorted(flags)),
        assumption_manifest_id=manifest.assumption_manifest_id,
    )


def _reference_for_entry(entry: OptionChainEntry, chain: PointInTimeOptionChain, assumptions: OptionValuationAssumptions):
    expected = OptionReferenceType.FORWARD if assumptions.pricing_model is OptionModel.BLACK_76_FORWARD else assumptions.reference_price_type
    candidates = [value for value in chain.references if value.payload.reference_type is expected]  # type: ignore[union-attr]
    if expected in (OptionReferenceType.MARK, OptionReferenceType.FORWARD):
        tied = [value for value in candidates if value.instrument_id == entry.instrument.instrument_id]
        if tied:
            return max(tied, key=lambda value: (value.available_time, value.observation_id))
        expiry = entry.instrument_payload.expiry_time
        matching = [value for value in candidates if value.payload.expiry_time == expiry]  # type: ignore[union-attr]
        if matching:
            return max(matching, key=lambda value: (value.available_time, value.observation_id))
    return max(candidates, key=lambda value: (value.available_time, value.observation_id)) if candidates else None


def _quote_for_entry(entry: OptionChainEntry, chain: PointInTimeOptionChain, assumptions: OptionValuationAssumptions):
    quote: OptionBboPayload | None = entry.bbo_payload
    if assumptions.iv_quote_policy is IvQuotePolicy.MARK_PRICE_IV:
        if quote is not None and quote.source_mark_price is not None:
            return quote.source_mark_price, False, entry.bbo
        marks = [value for value in chain.references if value.payload.reference_type is OptionReferenceType.MARK and value.instrument_id == entry.instrument.instrument_id]  # type: ignore[union-attr]
        selected = max(marks, key=lambda value: (value.available_time, value.observation_id)) if marks else None
        return (None, False, None) if selected is None else (selected.payload.price, False, selected)  # type: ignore[union-attr]
    if quote is None:
        return None, False, None
    if assumptions.iv_quote_policy is IvQuotePolicy.BID_IV:
        return quote.bid_price, False, entry.bbo
    if assumptions.iv_quote_policy is IvQuotePolicy.ASK_IV:
        return quote.ask_price, False, entry.bbo
    if quote.bid_price is None or quote.ask_price is None:
        return None, True, entry.bbo
    return (quote.bid_price + quote.ask_price) / 2, True, entry.bbo


def _spot_reference(chain: PointInTimeOptionChain):
    candidates = [value for value in chain.references if value.payload.reference_type in (OptionReferenceType.INDEX, OptionReferenceType.UNDERLYING_SPOT)]  # type: ignore[union-attr]
    indexes = [value for value in candidates if value.payload.reference_type is OptionReferenceType.INDEX]  # type: ignore[union-attr]
    values = indexes or candidates
    return max(values, key=lambda value: (value.available_time, value.observation_id)) if values else None


def _forward_reference(entry: OptionChainEntry, chain: PointInTimeOptionChain):
    values = [value for value in chain.references if value.payload.reference_type is OptionReferenceType.FORWARD]  # type: ignore[union-attr]
    tied = [value for value in values if value.instrument_id == entry.instrument.instrument_id]
    if tied:
        return max(tied, key=lambda value: (value.available_time, value.observation_id))
    expiry = entry.instrument_payload.expiry_time
    matching = [value for value in values if value.payload.expiry_time == expiry]  # type: ignore[union-attr]
    return max(matching, key=lambda value: (value.available_time, value.observation_id)) if matching else None


def _delta_bucket(delta: float, width: float) -> str:
    absolute = min(abs(delta), 1.0)
    lower = min(math.floor(absolute / width) * width, 1.0 - width)
    upper = min(lower + width, 1.0)
    return f"{lower:.2f}-{upper:.2f}"
