from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import duckdb
import pytest

from backtest.discovery.data.catalog import LandingCatalog
from backtest.discovery.data.models import SourceProvenance
from backtest.discovery.data.quality import QualityStatus
from backtest.discovery.data.snapshot import freeze_dataset_snapshot
from backtest.discovery.options.chain import (
    OptionChainQualityPolicy,
    build_point_in_time_option_chain,
    build_point_in_time_option_chain_from_snapshot,
)
from backtest.discovery.options.derived import (
    DerivedQuality,
    derive_option_states,
    option_assumptions_from_manifest,
)
from backtest.discovery.options.facts import (
    InstrumentStatus,
    OptionBboPayload,
    OptionObservation,
    OptionObservationKind,
    OptionOpenInterestPayload,
    OptionQualityFlag,
    OptionReferencePayload,
    SourceReportedOptionMetricsPayload,
    bbo_quality_flags,
)
from backtest.discovery.options.loader import load_verified_option_snapshot
from backtest.discovery.options.storage import (
    OptionsLandingBatch,
    OptionsParquetLandingLayer,
    publish_option_analytical_views,
    verify_option_landed_file,
)
from backtest.discovery.options.surface import SurfaceMetricStatus, build_option_surface
from backtest.discovery.research.assumptions import AssumptionManifest
from backtest.discovery.validation import DiscoveryValidationError


FIXTURE = Path(__file__).parent / "fixtures" / "options" / "synthetic-option-observations-v1.json"
CUTOFF = "2026-01-01T00:00:00.300000Z"
PROVENANCE = SourceProvenance("SYNTHETIC_TEST", "synthetic option fixture", "v1", "test:option-observations-v1")


def _records() -> tuple[OptionObservation, ...]:
    return tuple(OptionObservation(**value) for value in json.loads(FIXTURE.read_text(encoding="utf-8")))


def _policy(**changes) -> OptionChainQualityPolicy:
    values = dict(
        staleness_threshold_seconds=60,
        timestamp_skew_threshold_seconds=60,
        minimum_quote_density=1,
        minimum_valid_quotes=20,
    )
    values.update(changes)
    return OptionChainQualityPolicy(**values)


def _chain(records=None, *, cutoff=CUTOFF, policy=None):
    return build_point_in_time_option_chain(
        records or _records(),
        cutoff_time=cutoff,
        research_clock="AVAILABLE_TIME",
        quality_policy=policy or _policy(),
        underlying="BTC-USD",
    )


def _manifest(**option_changes) -> AssumptionManifest:
    options = {
        "pricing_model": "BLACK_SCHOLES_SPOT",
        "reference_price_type": "INDEX",
        "risk_free_rate": 0.0,
        "carry_yield": 0.0,
        "annualization_seconds": 31_536_000.0,
        "iv_quote_policy": "MID_PRICE_IV",
        "moneyness_convention": "STRIKE_OVER_SPOT",
        "delta_convention": "MODEL_ABSOLUTE_DELTA_BUCKET",
        "delta_bucket_width": 0.05,
        "greek_unit_convention": "MODEL_NATIVE_PER_UNIT",
        "staleness_threshold_seconds": 60.0,
        "surface_quality_policy": {"minimum_points": 8},
        "interpolation_policy": "NONE",
        "premium_conversion_policy": "NONE",
        "source_iv_tolerance": 0.03,
        "source_greek_tolerance": 0.03,
        "delta_wing_tolerance": 0.12,
    }
    options.update(option_changes)
    return AssumptionManifest(
        schema_version=1,
        research_clock="AVAILABLE_TIME",
        return_convention="NOT_APPLICABLE",
        timestamp_alignment_policy="POINT_IN_TIME_AT_OR_BEFORE",
        missing_outcome_policy="EXPLICIT_INSUFFICIENT_DATA",
        quality_policy={}, minimum_sample_policy={}, overlap_policy={},
        bootstrap_policy={}, multiple_testing_policy={},
        model_assumptions={"options": options}, market_structure_assumptions={},
        known_limitations=("synthetic options surface",), version="d4-test-v1",
        created_at_utc="2026-01-01T00:00:00Z",
    )


def test_factual_models_preserve_bad_books_and_reject_raw_or_invented_fields() -> None:
    assert bbo_quality_flags(2, 1) == (OptionQualityFlag.CROSSED_BBO,)
    assert bbo_quality_flags(1, None) == (OptionQualityFlag.ONE_SIDED_MARKET,)
    crossed = OptionBboPayload(2, 1, 1, 1, "USD", "CONTRACTS", None, ["CROSSED_BBO"])
    assert crossed.bid_price == 2 and crossed.ask_price == 1
    with pytest.raises(DiscoveryValidationError, match="quality flags"):
        OptionBboPayload(2, 1, 1, 1, "USD", "CONTRACTS", None, [])
    record = _records()[0].to_record()
    record["raw_exchange_json"] = {}
    with pytest.raises(DiscoveryValidationError, match="prohibited"):
        OptionObservation.from_record(record)
    assert not any("calculated" in key for value in _records() for key in value.payload.to_record())


def test_instrument_call_put_expiry_units_metrics_and_reference_facts_are_explicit() -> None:
    records = _records()
    instruments = [value.payload for value in records if value.observation_kind is OptionObservationKind.OPTION_INSTRUMENT]
    assert {value.option_type.value for value in instruments} == {"CALL", "PUT"}
    assert all(value.expiry_time.endswith("Z") and value.listing_time.endswith("Z") for value in instruments)
    assert len({value.instrument_id for value in records if value.observation_kind is OptionObservationKind.OPTION_INSTRUMENT}) == 20
    oi = next(value.payload for value in records if value.observation_kind is OptionObservationKind.OPTION_OPEN_INTEREST)
    assert isinstance(oi, OptionOpenInterestPayload) and oi.unit.value == "CONTRACTS"
    metrics = next(value.payload for value in records if value.observation_kind is OptionObservationKind.SOURCE_REPORTED_OPTION_METRICS)
    assert isinstance(metrics, SourceReportedOptionMetricsPayload)
    assert metrics.source_reported_iv_mark is not None and metrics.source_reported_delta is not None
    references = [value.payload for value in records if value.observation_kind in {
        OptionObservationKind.INDEX_REFERENCE, OptionObservationKind.UNDERLYING_SPOT_REFERENCE,
        OptionObservationKind.FORWARD_REFERENCE,
    }]
    assert all(isinstance(value, OptionReferencePayload) for value in references)
    assert {value.reference_type.value for value in references} == {"INDEX", "UNDERLYING_SPOT", "FORWARD"}


def test_parquet_catalog_views_snapshot_loader_idempotency_and_tamper(tmp_path: Path) -> None:
    records = _records()
    root, catalog_path = tmp_path / "landing", tmp_path / "options.duckdb"
    catalog = LandingCatalog(catalog_path)
    batch = OptionsLandingBatch(records, PROVENANCE, CUTOFF)
    landing = OptionsParquetLandingLayer(root, catalog)
    landed = landing.land(batch, landed_at_utc=CUTOFF)
    repeated = landing.land(batch, landed_at_utc=CUTOFF)
    publish_option_analytical_views(catalog_path=catalog_path, landing_root=root)
    assert repeated.landing_batch_id == landed.landing_batch_id
    assert sum(value.row_count for value in landed.files) == 67
    with duckdb.connect(str(catalog_path), read_only=True) as connection:
        assert connection.execute("SELECT count(*) FROM option_factual_observations").fetchone()[0] == 67
        assert connection.execute("SELECT count(*) FROM option_observation_files").fetchone()[0] == len(landed.files)
    snapshot = freeze_dataset_snapshot(
        catalog, landing_root=root, dataset_name="synthetic-known-options-v1",
        file_ids=[value.file_id for value in landed.files], cataloged_at_utc=CUTOFF,
    )
    loaded = load_verified_option_snapshot(
        catalog_path=catalog_path, landing_root=root, dataset_snapshot_id=snapshot.dataset_snapshot_id,
    )
    assert loaded.verified and len(loaded.observations) == 67
    target = landed.files[0]
    assert verify_option_landed_file(target, landing_root=root)
    path = root / target.relative_path
    path.write_bytes(path.read_bytes() + b"tamper")
    with pytest.raises(DiscoveryValidationError, match="bytes mismatch"):
        load_verified_option_snapshot(
            catalog_path=catalog_path, landing_root=root,
            dataset_snapshot_id=snapshot.dataset_snapshot_id,
        )


def test_point_in_time_chain_is_deterministic_and_ignores_future_quote() -> None:
    records = list(_records())
    original = next(value for value in records if value.observation_kind is OptionObservationKind.OPTION_BBO)
    future = replace(
        original, source_event_key=original.source_event_key + ":future",
        exchange_event_time="2026-01-01T00:00:00.400000Z",
        received_time="2026-01-01T00:00:00.400000Z",
        available_time="2026-01-01T00:00:00.400000Z",
        payload=replace(original.payload, bid_price=999, ask_price=1000), observation_id="",
    )
    first = _chain(records + [future])
    second = _chain(list(reversed(records + [future])))
    assert first.chain_id == second.chain_id
    entry = next(value for value in first.entries if value.instrument.instrument_id == original.instrument_id)
    assert entry.bbo is not None and entry.bbo.observation_id == original.observation_id
    assert future.observation_id not in first.input_observation_ids


def test_future_metadata_is_excluded_and_expired_contracts_remain_historical() -> None:
    records = list(_records())
    instrument = next(value for value in records if value.observation_kind is OptionObservationKind.OPTION_INSTRUMENT)
    future = replace(
        instrument, source_event_key=instrument.source_event_key + ":future-listing",
        payload=replace(instrument.payload, listing_time="2026-01-02T00:00:00Z"), observation_id="",
    )
    without_original = [value for value in records if value.observation_id != instrument.observation_id]
    chain = _chain(without_original + [future], policy=_policy(minimum_valid_quotes=1, minimum_quote_density=0))
    assert future.instrument_id not in {value.instrument.instrument_id for value in chain.entries}
    assert "FUTURE_LISTED_INSTRUMENT_EXCLUDED" in chain.quality.flags

    expired = replace(
        instrument, source_event_key=instrument.source_event_key + ":expired",
        payload=replace(
            instrument.payload, expiry_time="2025-12-31T00:00:00Z",
            status=InstrumentStatus.EXPIRED,
        ), observation_id="",
    )
    historical = _chain(without_original + [expired], policy=_policy(minimum_valid_quotes=1, minimum_quote_density=0))
    assert expired.instrument_id in {value.instrument.instrument_id for value in historical.entries}
    assert "INSTRUMENT_LIFECYCLE_INCONSISTENCY" not in historical.quality.flags


def test_chain_quality_flags_stale_crossed_one_sided_missing_and_skewed_components() -> None:
    records = list(_records())
    bbo = next(value for value in records if value.observation_kind is OptionObservationKind.OPTION_BBO)
    crossed = replace(
        bbo, source_event_key=bbo.source_event_key + ":crossed",
        payload=OptionBboPayload(2, 1, 1, 1, "USD", "CONTRACTS", None, ["CROSSED_BBO"]),
        observation_id="",
    )
    records = [value for value in records if value.observation_id != bbo.observation_id] + [crossed]
    quality = _chain(records, policy=_policy(minimum_valid_quotes=1, minimum_quote_density=0)).quality
    assert "CROSSED_BBO" in quality.flags and quality.status is QualityStatus.DEGRADED
    stale = _chain(
        cutoff="2026-01-01T00:02:00.300000Z",
        policy=_policy(staleness_threshold_seconds=30, minimum_valid_quotes=1, minimum_quote_density=0),
    )
    assert "STALE_BBO" in stale.quality.flags
    skewed = _chain(policy=_policy(timestamp_skew_threshold_seconds=0.01))
    assert "TIMESTAMP_SKEW" in skewed.quality.flags
    calls_only = [
        value for value in _records()
        if not ("-P" in value.instrument_id and value.observation_kind not in {
            OptionObservationKind.INDEX_REFERENCE, OptionObservationKind.UNDERLYING_SPOT_REFERENCE,
        })
    ]
    missing = _chain(calls_only, policy=_policy(minimum_valid_quotes=1, minimum_quote_density=0))
    assert "MISSING_CALL_PUT_COUNTERPART" in missing.quality.flags


def test_chain_quality_reports_unknown_multiplier_and_missing_expiry_without_filling() -> None:
    records = list(_records())
    instrument = next(value for value in records if value.observation_kind is OptionObservationKind.OPTION_INSTRUMENT)
    unknown = replace(
        instrument, source_event_key=instrument.source_event_key + ":unknown-units",
        payload=replace(
            instrument.payload, contract_multiplier=None, contract_value=None,
            contract_unit=None, expiry_time=None,
        ), observation_id="",
    )
    records = [value for value in records if value.observation_id != instrument.observation_id] + [unknown]
    chain = _chain(records, policy=_policy(minimum_valid_quotes=1, minimum_quote_density=0))
    assert "UNKNOWN_MULTIPLIER_UNIT" in chain.quality.flags
    assert "MISSING_EXPIRY_METADATA" in chain.quality.flags
    selected = next(value for value in chain.entries if value.instrument.instrument_id == unknown.instrument_id)
    assert selected.instrument_payload.expiry_time is None


def test_option_assumptions_are_explicit_and_unknown_policies_fail_closed() -> None:
    assert option_assumptions_from_manifest(_manifest()).interpolation_policy == "NONE"
    with pytest.raises(DiscoveryValidationError, match="fields mismatch"):
        option_assumptions_from_manifest(_manifest(unexpected_policy="x"))
    with pytest.raises(DiscoveryValidationError, match="permits only"):
        option_assumptions_from_manifest(_manifest(interpolation_policy="LINEAR"))


@pytest.mark.parametrize(
    "pricing_model,reference_price_type",
    [("BLACK_SCHOLES_SPOT", "INDEX"), ("BLACK_76_FORWARD", "FORWARD")],
)
def test_own_iv_and_greeks_support_spot_and_forward_models(
    pricing_model: str, reference_price_type: str,
) -> None:
    states = derive_option_states(
        _chain(), _manifest(pricing_model=pricing_model, reference_price_type=reference_price_type),
        calculation_time=CUTOFF,
    )
    assert len(states) == 20 and all(value.quality is DerivedQuality.VALID for value in states)
    assert all(value.calculated_iv is not None and value.calculated_gamma > 0 for value in states)
    assert all(value.source_reported_iv is not None for value in states)
    assert all(value.quote_price_is_derived_mid for value in states)
    assert all(value.time_to_expiry_seconds > 0 and value.delta_bucket for value in states)


def test_bid_ask_mid_policies_are_labeled_and_source_values_remain_separate() -> None:
    chain = _chain()
    bid = derive_option_states(chain, _manifest(iv_quote_policy="BID_IV"), calculation_time=CUTOFF)
    mid = derive_option_states(chain, _manifest(iv_quote_policy="MID_PRICE_IV"), calculation_time=CUTOFF)
    ask = derive_option_states(chain, _manifest(iv_quote_policy="ASK_IV"), calculation_time=CUTOFF)
    assert all(not value.quote_price_is_derived_mid for value in bid + ask)
    assert all(value.quote_price_is_derived_mid for value in mid)
    for left, center, right in zip(bid, mid, ask, strict=True):
        assert left.calculated_iv < center.calculated_iv < right.calculated_iv
        assert center.source_reported_iv is not None
        assert center.source_minus_calculated_iv == pytest.approx(
            center.source_reported_iv - center.calculated_iv
        )
        assert center.strike_over_spot is not None and center.log_moneyness is not None


def test_surface_atm_term_wings_and_deterministic_identity() -> None:
    chain, manifest = _chain(), _manifest()
    states = derive_option_states(chain, manifest, calculation_time=CUTOFF)
    snapshot_id = "dataset-snapshot:" + "a" * 64
    first = build_option_surface(
        dataset_snapshot_id=snapshot_id, chain=chain, derived_states=states, manifest=manifest
    )
    second = build_option_surface(
        dataset_snapshot_id=snapshot_id, chain=chain,
        derived_states=tuple(reversed(states)), manifest=manifest,
    )
    assert first.surface_id == second.surface_id and len(first.points) == 20
    assert len(first.expiry_summaries) == 2 and len(first.atm_term_structure) == 2
    assert all(value.atm_strike == 10_000 for value in first.expiry_summaries)
    assert all(value.call_wing_minus_atm is not None for value in first.expiry_summaries)
    assert all(value.delta_wing_status is SurfaceMetricStatus.AVAILABLE for value in first.expiry_summaries)
    assert first.available_time == max(value.available_time for value in states)


def test_surface_marks_25_delta_metrics_insufficient_without_interpolation() -> None:
    chain, manifest = _chain(), _manifest(delta_wing_tolerance=1e-9)
    states = derive_option_states(chain, manifest, calculation_time=CUTOFF)
    surface = build_option_surface(
        dataset_snapshot_id="dataset-snapshot:" + "b" * 64,
        chain=chain, derived_states=states, manifest=manifest,
    )
    assert surface.interpolation_policy == "NONE"
    assert "INSUFFICIENT_25D_WINGS" in surface.quality_flags
    assert all(value.risk_reversal_25d is None for value in surface.expiry_summaries)


def test_full_synthetic_import_snapshot_chain_derived_surface_e2e(tmp_path: Path) -> None:
    records = _records()
    root, catalog_path = tmp_path / "facts", tmp_path / "catalog.duckdb"
    catalog = LandingCatalog(catalog_path)
    landed = OptionsParquetLandingLayer(root, catalog).land(
        OptionsLandingBatch(records, PROVENANCE, CUTOFF), landed_at_utc=CUTOFF,
    )
    snapshot = freeze_dataset_snapshot(
        catalog, landing_root=root, dataset_name="d4-synthetic-e2e",
        file_ids=[value.file_id for value in landed.files], cataloged_at_utc=CUTOFF,
    )
    loaded = load_verified_option_snapshot(
        catalog_path=catalog_path, landing_root=root, dataset_snapshot_id=snapshot.dataset_snapshot_id,
    )
    chain = build_point_in_time_option_chain_from_snapshot(
        loaded, cutoff_time=CUTOFF, research_clock="AVAILABLE_TIME",
        quality_policy=_policy(), underlying="BTC-USD",
    )
    manifest = _manifest()
    states = derive_option_states(chain, manifest, calculation_time=CUTOFF)
    surface = build_option_surface(
        dataset_snapshot_id=snapshot.dataset_snapshot_id,
        chain=chain, derived_states=states, manifest=manifest,
    )
    assert snapshot.row_count == 67
    assert chain.quality.status is QualityStatus.HEALTHY
    assert len(surface.points) == 20 and surface.quality_status is QualityStatus.HEALTHY
    assert surface.expiry_summaries[0].atm_iv == pytest.approx(0.4993720988, rel=1e-8)
