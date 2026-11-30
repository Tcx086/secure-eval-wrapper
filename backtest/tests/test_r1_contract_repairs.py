from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor
from io import StringIO
import json

import numpy as np
import pytest

from backtest.discovery.causal_time import CausalObservation
from backtest.discovery.data import (
    LandingBatch,
    LandingCatalog,
    ObservationEnvelope,
    ParquetLandingLayer,
    SourceProvenance,
    TradePayload,
    analyze_observations,
    freeze_dataset_snapshot,
)
from backtest.discovery.data.snapshot import build_snapshot_evidence
from backtest.discovery.data.continuous_trade_spool import main as spool_bridge_main
from backtest.discovery.models import DatasetSnapshot, DatasetSourceFile
from backtest.discovery.research import (
    AlignedICObservation,
    CandidatePanelObservation,
    CandidateRedundancyConfig,
    CandidateRedundancyEngine,
    DiagnosticStatus,
    HorizonSpec,
    InformationCoefficientConfig,
    InformationCoefficientEngine,
    InformationDiagnosticsEvidenceRegistry,
    MarketCrowdingConfig,
    MarketDerivedCrowdingProxyEngine,
    MarketProxyObservation,
    NestedModelPolicy,
    OutcomeSpec,
    RegimeConstructionSpec,
    RegimeSpec,
    ResidualizationPolicy,
    StressStateSpec,
)
from backtest.discovery.research.candidate_redundancy import _split
from backtest.discovery.research.multiple_testing import summarize_multiple_testing
from backtest.discovery.research.loader import load_verified_snapshot
from backtest.discovery.research.splits import (
    PurgeEmbargoContract,
    purged_train_validation_oos,
)
from backtest.discovery.validation import DiscoveryValidationError
from backtest.discovery.validation import utc_datetime


START = datetime(2030, 1, 1, tzinfo=timezone.utc)
CREATED_AT = "2030-02-01T00:00:00Z"
SNAPSHOT_ID = "dataset-snapshot:" + "1" * 64


def _observation(
    *,
    venue: str,
    instrument: str,
    source_channel: str,
    key: str,
    ordinal: int,
    event_seconds: float,
) -> ObservationEnvelope:
    received = START + timedelta(seconds=ordinal)
    available = received + timedelta(milliseconds=1)
    return ObservationEnvelope(
        schema_version=1,
        observation_kind="TRADE",
        venue=venue,
        market_type="PERPETUAL",
        symbol="BTC/USDT",
        instrument_id=instrument,
        source_channel=source_channel,
        source_event_key=key,
        source_sequence=ordinal,
        source_ordinal=ordinal,
        exchange_event_time=START + timedelta(seconds=event_seconds),
        received_time=received,
        available_time=available,
        timing_provenance="OBSERVED_LIVE",
        latency_sensitive_eligible=True,
        availability_rule="receive plus deterministic fixture normalization",
        payload=TradePayload(price=100 + ordinal, size=1, trade_id=key),
    )


def _ic_config(**overrides: object) -> InformationCoefficientConfig:
    values: dict[str, object] = {
        "feature_spec_id": "feature:synthetic",
        "outcome_spec_id": "outcome:synthetic",
        "dataset_snapshot_ids": (SNAPSHOT_ID,),
        "ic_type": "PEARSON",
        "horizon_seconds": 60.0,
        "diagnostic_family_id": "r1-regression",
        "comparison_count": 1,
        "registered_dimensions": ("horizon",),
        "code_identity": {"git_head": "a" * 40, "dirty": False},
        "minimum_samples": 3,
    }
    values.update(overrides)
    return InformationCoefficientConfig(**values)


def _ic_rows(count: int = 6) -> tuple[AlignedICObservation, ...]:
    return tuple(
        AlignedICObservation(
            (at := START + timedelta(seconds=index * 30)).isoformat(),
            at.isoformat(),
            at.isoformat(),
            (at + timedelta(seconds=60)).isoformat(),
            float(index),
            float(index),
            feature_received_time=at.isoformat(),
            asset="BTC",
            venue="OKX",
            observation_key=f"row-{index}",
        )
        for index in range(count)
    )


def test_clock_ahead_live_observation_is_valid_diagnostic_only() -> None:
    causal = CausalObservation(
        1,
        "fixture",
        "2030-01-01T00:00:02Z",
        "2030-01-01T00:00:01Z",
        "2030-01-01T00:00:01.001Z",
    )
    assert utc_datetime(causal.available_time, field="available") > utc_datetime(
        causal.received_time, field="received"
    )
    observation = _observation(
        venue="OKX", instrument="BTC-USDT-SWAP", source_channel="trades",
        key="ahead", ordinal=1, event_seconds=2,
    )
    report = analyze_observations((observation,)).summary
    assert report.exchange_clock_ahead_events == 1
    assert report.time_order_violations == 0


def test_quality_is_scoped_per_venue_instrument_channel() -> None:
    rows = (
        _observation(venue="OKX", instrument="BTC-USDT", source_channel="trades", key="b", ordinal=1, event_seconds=1),
        _observation(venue="BITGET", instrument="BTC-USDT", source_channel="trades", key="g1", ordinal=2, event_seconds=10),
        _observation(venue="BITGET", instrument="BTC-USDT", source_channel="trades", key="g2", ordinal=3, event_seconds=5),
    )
    analysis = analyze_observations(rows)
    by_venue = {lane.venue: lane.summary for lane in analysis.lane_summaries}
    assert by_venue["OKX"].status.value == "HEALTHY"
    assert by_venue["BITGET"].late_arrivals == 1
    assert analysis.summary.status.value == "DEGRADED"


def test_research_loader_consumes_only_frozen_file_lane_quality(tmp_path) -> None:
    rows = (
        _observation(venue="OKX", instrument="BTC-USDT", source_channel="trades", key="b", ordinal=1, event_seconds=1),
        _observation(venue="BITGET", instrument="BTC-USDT", source_channel="trades", key="g1", ordinal=2, event_seconds=10),
        _observation(venue="BITGET", instrument="BTC-USDT", source_channel="trades", key="g2", ordinal=3, event_seconds=5),
    )
    batch = LandingBatch(
        rows,
        SourceProvenance("OBSERVED_LIVE", "fixture", "1", "r1-test"),
        CREATED_AT,
    )
    catalog_path = tmp_path / "catalog.duckdb"
    landing_root = tmp_path / "facts"
    catalog = LandingCatalog(catalog_path)
    landed = ParquetLandingLayer(landing_root, catalog).land(
        batch, landed_at_utc=CREATED_AT
    )
    okx_file = next(value for value in landed.files if value.venues == ("OKX",))
    snapshot = freeze_dataset_snapshot(
        catalog,
        landing_root=landing_root,
        dataset_name="okx-only",
        file_ids=(okx_file.file_id,),
        cataloged_at_utc=CREATED_AT,
    )
    loaded = load_verified_snapshot(
        catalog_path=catalog_path,
        landing_root=landing_root,
        dataset_snapshot_id=snapshot.dataset_snapshot_id,
        quality_policy="HEALTHY_ONLY",
    )
    assert loaded.eligibility.inference_eligible
    assert {report.status.value for report in loaded.quality_reports} == {"HEALTHY"}
    assert loaded.snapshot_evidence.quality_evidence_ids
    snapshot_path = tmp_path / "snapshot.json"
    snapshot_path.write_text(json.dumps(snapshot.to_record()), encoding="utf-8")
    stdout = StringIO()
    assert spool_bridge_main([
        "monitor-observations", "--snapshot", str(snapshot_path),
        "--landing-root", str(landing_root), "--catalog", str(catalog_path),
    ], stdout=stdout) == 0
    monitor_input = json.loads(stdout.getvalue())
    assert monitor_input["aggregation"] == "FIVE_MINUTE_TRADE_COUNT_AND_LAST_FACTUAL_PRICE"
    assert monitor_input["observations"][0]["trade_count"] == 1
    aggregate = monitor_input["observations"][0]
    assert aggregate["bucket_start"] < aggregate["bucket_end"]
    assert aggregate["available_time"] != aggregate["bucket_start"]
    assert aggregate["feature_available_time"] <= aggregate["feature_evaluation_time"]


def test_bh_preserves_registered_family_when_primary_tests_are_missing() -> None:
    summary = summarize_multiple_testing(
        registered_studies=4, p_values=(0.01, None, 0.04)
    )
    assert summary.measured_p_values == 2
    assert summary.missing_or_insufficient_tests == 2
    assert summary.bh_adjusted_p_values == pytest.approx((0.04, None, 0.08))


def test_purged_train_validation_oos_respects_forward_horizon() -> None:
    times = tuple(START + timedelta(minutes=index) for index in range(15))
    contract = PurgeEmbargoContract(forward_horizon_seconds=120)
    train, validation, oos = purged_train_validation_oos(
        times,
        validation_start=START + timedelta(minutes=6),
        oos_start=START + timedelta(minutes=11),
        contract=contract,
    )
    assert max(contract.outcome_window_end(times[index]) for index in train) < times[6]
    assert max(contract.outcome_window_end(times[index]) for index in validation) < times[11]
    assert min(times[index] for index in oos) == times[11]


def test_snapshot_evidence_identity_binds_quality_state() -> None:
    snapshot = DatasetSnapshot(
        1, "fixture", "events", ("BTC/USDT",), ("OKX",), "PERPETUAL",
        START.isoformat(), (START + timedelta(minutes=1)).isoformat(),
        (DatasetSourceFile("part.parquet", 10, "a" * 64),),
        "schema-v1", 5, START.isoformat(), START.isoformat(),
    )
    first = build_snapshot_evidence(snapshot, quality_evidence_ids=("lane-quality-report:" + "b" * 64,))
    changed = build_snapshot_evidence(snapshot, quality_evidence_ids=("lane-quality-report:" + "c" * 64,))
    assert first.snapshot_evidence_id != changed.snapshot_evidence_id


def test_outcome_contract_requires_explicit_absolute_semantics() -> None:
    with pytest.raises(DiscoveryValidationError, match="ambiguous"):
        OutcomeSpec("FORWARD_ABSOLUTE_RETURN", "TRADE_PRICE", "AVAILABLE_TIME", 60, "FIRST_AT_OR_AFTER", 1)
    simple = OutcomeSpec("FORWARD_ABSOLUTE_SIMPLE_RETURN", "TRADE_PRICE", "AVAILABLE_TIME", 60, "FIRST_AT_OR_AFTER", 1)
    log = OutcomeSpec("FORWARD_ABSOLUTE_LOG_RETURN", "TRADE_PRICE", "AVAILABLE_TIME", 60, "FIRST_AT_OR_AFTER", 1)
    assert simple.outcome_type != log.outcome_type
    assert simple.contract_version == log.contract_version == "OUTCOME_CONTRACT_V2"
    historical = OutcomeSpec.from_record({
        "outcome_type": "FORWARD_ABSOLUTE_RETURN",
        "price_source": "TRADE_PRICE",
        "clock": "AVAILABLE_TIME",
        "horizon_seconds": 60,
        "alignment_rule": "FIRST_AT_OR_AFTER",
        "maximum_alignment_gap_seconds": 1,
    })
    assert historical.contract_version == "OUTCOME_CONTRACT_V1"


def test_ic_canonical_order_valid_overlap_cross_section_gate_and_multiplicity() -> None:
    engine = InformationCoefficientEngine()
    rows = _ic_rows()
    first = engine.evaluate(rows, config=_ic_config(), created_at=CREATED_AT)
    permuted = engine.evaluate(tuple(reversed(rows)), config=_ic_config(), created_at=CREATED_AT)
    assert first.to_record() == permuted.to_record()
    missing = engine.evaluate(
        (replace(rows[0], feature_value=None), *rows[1:]),
        config=_ic_config(), created_at=CREATED_AT,
    )
    assert missing.n_effective <= missing.n_valid
    assert "raw_overlap" in missing.overlap_metadata
    assert "valid_pair_overlap" in missing.overlap_metadata
    future = replace(rows[0], feature_available_time=(START + timedelta(seconds=1)).isoformat())
    cross = engine.evaluate_cross_sectional(
        (future, *rows[1:]), config=_ic_config(), dimension="asset", created_at=CREATED_AT
    )
    assert cross.status is DiagnosticStatus.CAUSALITY_VIOLATION
    with pytest.raises(DiscoveryValidationError, match="under-reports"):
        engine.evaluate_decay(
            {60.0: rows, 120.0: tuple(replace(row, outcome_window_end=(datetime.fromisoformat(row.feature_evaluation_time) + timedelta(seconds=120)).isoformat()) for row in rows)},
            config=_ic_config(comparison_count=1),
            horizon_spec=HorizonSpec("two", (60.0, 120.0)),
            created_at=CREATED_AT,
        )


def test_governed_regime_requires_construction_provenance() -> None:
    engine = InformationCoefficientEngine()
    governed = _ic_config(
        comparison_count=2,
        study_manifest_id="study:" + "4" * 64,
        trial_id="trial:" + "5" * 64,
    )
    with pytest.raises(DiscoveryValidationError, match="RegimeConstructionSpec"):
        engine.evaluate_conditional(
            _ic_rows(), regime_spec=RegimeSpec("state", ("LOW", "HIGH")),
            config=governed, created_at=CREATED_AT,
        )
    construction = RegimeConstructionSpec(
        ("feature:" + "6" * 64,),
        ("2029-01-01T00:00:00Z", "2029-12-31T00:00:00Z"),
        {"kind": "FIXED_QUANTILES"},
        "available after source feature and frozen threshold are available",
        frozen_thresholds={"low_high": 1.5},
    )
    spec = RegimeSpec("state", ("LOW", "HIGH"), construction.construction_spec_id)
    assert spec.construction_spec_id == construction.construction_spec_id
    governed_rows = tuple(
        replace(row, regime="LOW" if index < 3 else "HIGH")
        for index, row in enumerate(_ic_rows())
    )
    conditional = engine.evaluate_conditional(
        governed_rows, regime_spec=spec, config=governed, created_at=CREATED_AT
    )
    assert conditional.regime_spec_id == spec.regime_spec_id
    assert {value.regime_spec_id for value in conditional.estimates} == {spec.regime_spec_id}


def test_nested_models_use_common_masks_and_purge_crossing_targets() -> None:
    policy = ResidualizationPolicy(
        ("RV",),
        (START + timedelta(minutes=4)).isoformat(),
        (START + timedelta(minutes=6)).isoformat(),
        minimum_train_samples=2,
        minimum_evaluation_samples=2,
    )
    observations = []
    for index in range(12):
        at = START + timedelta(minutes=index)
        end = at + timedelta(minutes=2)
        observations.append(CandidatePanelObservation(
            at.isoformat(), at.isoformat(),
            {"A": float(index), "B": float(index * 2) if index != 8 else None},
            {"RV": float(index % 3)}, target=float(index),
            target_window_start=at.isoformat(), target_window_end=end.isoformat(),
            target_horizon_seconds=120,
        ))
    config = CandidateRedundancyConfig(
        ("A", "B"), (SNAPSHOT_ID,), "nested-r1", 2, ("candidate_pair",),
        {"git_head": "7" * 40, "dirty": False},
        minimum_samples=2,
        residualization_policy=policy,
        nested_model_policy=NestedModelPolicy("A", "B"),
    )
    evidence = CandidateRedundancyEngine().evaluate(
        observations, config=config, created_at=CREATED_AT
    )
    nested = evidence.nested_model_evidence
    assert nested is not None and nested.purged_train_targets == 1
    assert {model.train_samples for model in nested.models} == {nested.common_train_samples}
    assert {model.evaluation_samples for model in nested.models} == {nested.common_evaluation_samples}


def test_nested_oos_fails_closed_without_complete_target_window_provenance() -> None:
    policy = ResidualizationPolicy(
        ("RV",),
        (START + timedelta(minutes=4)).isoformat(),
        (START + timedelta(minutes=6)).isoformat(),
        minimum_train_samples=2,
        minimum_evaluation_samples=2,
    )
    observations = tuple(
        CandidatePanelObservation(
            (at := START + timedelta(minutes=index)).isoformat(),
            at.isoformat(),
            {"A": float(index), "B": float(index * 2)},
            {"RV": float(index % 3)},
            target=float(index),
        )
        for index in range(12)
    )
    config = CandidateRedundancyConfig(
        ("A", "B"), (SNAPSHOT_ID,), "nested-r1-provenance", 2,
        ("candidate_pair",), {"git_head": "8" * 40, "dirty": False},
        minimum_samples=2, residualization_policy=policy,
        nested_model_policy=NestedModelPolicy("A", "B"),
    )
    with pytest.raises(DiscoveryValidationError, match="target-window provenance"):
        CandidateRedundancyEngine().evaluate(
            observations, config=config, created_at=CREATED_AT
        )


def test_governed_split_itself_fails_closed_for_partial_target_provenance() -> None:
    policy = ResidualizationPolicy(
        ("RV",), START.isoformat(), (START + timedelta(minutes=1)).isoformat(),
        minimum_train_samples=2, minimum_evaluation_samples=2,
    )
    row = CandidatePanelObservation(
        START.isoformat(), START.isoformat(), {"A": 1.0}, {"RV": 1.0},
        target=1.0,
    )
    with pytest.raises(DiscoveryValidationError, match="target-window provenance"):
        _split((row,), policy, governed_target_oos=True)


def test_registry_rerun_timestamp_is_separate_audit_metadata(tmp_path) -> None:
    evidence = InformationCoefficientEngine().evaluate(
        _ic_rows(), config=_ic_config(), created_at=CREATED_AT
    )
    rerun = replace(evidence, created_at="2030-02-02T00:00:00Z", evidence_id="")
    assert rerun.evidence_id == evidence.evidence_id
    registry = InformationDiagnosticsEvidenceRegistry(tmp_path)
    with ThreadPoolExecutor(max_workers=2) as pool:
        paths = tuple(pool.map(registry.register, (evidence, rerun)))
    assert paths[0] == paths[1]
    assert len(tuple((tmp_path / "_audit").glob("*.json"))) == 2


def test_stress_delta_uses_and_discloses_common_pair_set() -> None:
    rows = []
    for index in range(20):
        at = START + timedelta(minutes=index)
        stress = index >= 10
        rows.append(MarketProxyObservation(
            at.isoformat(), at.isoformat(),
            {
                "A": float(index),
                "B": float(index) + (0.1 if stress else 1.0),
                "C": float(index * 2) if stress else None,
            },
            regime="STRESS" if stress else "REFERENCE",
        ))
    config = MarketCrowdingConfig(
        ("A", "B", "C"), (SNAPSHOT_ID,), "stress-r1", 2, ("regime",),
        {"git_head": "8" * 40, "dirty": False},
        minimum_samples=3,
        stress_state_spec=StressStateSpec("state", "STRESS", "REFERENCE"),
    )
    evidence = MarketDerivedCrowdingProxyEngine().evaluate(
        rows, config=config, created_at=CREATED_AT
    )
    delta = evidence.stress_correlation_delta
    assert delta is not None
    assert delta.stress_pair_set != delta.reference_pair_set
    assert delta.common_pair_set == ("A|B",)
    assert delta.delta is not None
