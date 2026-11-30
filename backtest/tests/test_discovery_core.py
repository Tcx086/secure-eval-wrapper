from __future__ import annotations

import json
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest

from backtest.discovery import (
    CausalObservation,
    CodeIdentity,
    ContaminationLedger,
    DatasetSnapshot,
    DatasetSourceFile,
    DiscoveryValidationError,
    EnvironmentIdentity,
    EvaluationUniverse,
    FROZEN_DISCOVERY_T0,
    FeatureAvailability,
    FeatureInput,
    FeatureSpec,
    HypothesisRecord,
    HypothesisRegistry,
    IdentityConflictError,
    InspectionRecord,
    JournalIntegrityError,
    StudyManifest,
    StudyManifestRegistry,
    TrialLedger,
    TrialStatus,
    canonical_sha256,
    derive_window_available_time,
    validate_input_availability,
)


def make_hypothesis(**overrides: object) -> HypothesisRecord:
    values: dict[str, object] = {
        "schema_version": 1,
        "title": "Open-interest changes may precede forced-flow pressure",
        "mechanism": "Position closures alter near-term order-flow composition.",
        "feature_family": "open-interest-change",
        "directional_expectation": "Large decreases precede lower buy-side pressure.",
        "economic_rationale": "Leveraged positions can be closed under stress.",
        "expected_observation": "Flow composition differs after large changes.",
        "falsification_criteria": "No stable directional difference under the frozen study.",
        "known_confounders": ["funding schedule", "venue outages"],
        "proposed_at_utc": "2026-08-12T12:00:00Z",
        "status": "PROPOSED",
    }
    values.update(overrides)
    return HypothesisRecord(**values)  # type: ignore[arg-type]


def make_feature(**overrides: object) -> FeatureSpec:
    values: dict[str, object] = {
        "schema_version": 1,
        "name": "five-minute open-interest change",
        "family": "open-interest-change",
        "description": "Relative open-interest change over a closed five-minute window.",
        "inputs": [FeatureInput(source="venue-open-interest", fields=["open_interest"])],
        "calculation": "current / value_at_window_start - 1, using exact decimal inputs",
        "lookback": "5 minutes ending at evaluation_time",
        "availability_rule": "available after every input in the closed window is available",
        "missing_data_policy": "missing if either endpoint is unavailable",
        "normalization_policy": "none",
        "version": "1.0.0",
    }
    values.update(overrides)
    return FeatureSpec(**values)  # type: ignore[arg-type]


def make_snapshot(**overrides: object) -> DatasetSnapshot:
    values: dict[str, object] = {
        "schema_version": 1,
        "dataset_name": "fixture-observations",
        "dataset_kind": "irregular-microstructure-events",
        "symbols": ["BTC-USDT-SWAP"],
        "venues": ["fixture-venue"],
        "market_type": "perpetual",
        "start_time": "2026-01-01T00:00:00Z",
        "end_time": "2026-01-02T00:00:00Z",
        "source_files": [
            DatasetSourceFile(reference="fixture/events.jsonl", byte_size=12, sha256="a" * 64)
        ],
        "schema_identity": "events-v1",
        "row_count": 2,
        "created_at_utc": "2026-01-02T00:01:00Z",
        "cataloged_at_utc": "2026-08-12T12:00:00Z",
        "data_quality_reference": "quality:fixture",
    }
    values.update(overrides)
    return DatasetSnapshot(**values)  # type: ignore[arg-type]


def make_study(
    hypothesis: HypothesisRecord | None = None,
    feature: FeatureSpec | None = None,
    snapshot: DatasetSnapshot | None = None,
    **overrides: object,
) -> StudyManifest:
    hypothesis = hypothesis or make_hypothesis()
    feature = feature or make_feature()
    snapshot = snapshot or make_snapshot()
    values: dict[str, object] = {
        "schema_version": 1,
        "hypothesis_id": hypothesis.hypothesis_id,
        "feature_id": feature.feature_id,
        "dataset_snapshot_id": snapshot.dataset_snapshot_id,
        "study_type": "pre-registered-event-description",
        "evaluation_universe": EvaluationUniverse(
            symbols=["BTC-USDT-SWAP"],
            venues=["fixture-venue"],
            start_time="2026-01-01T00:00:00Z",
            end_time="2026-01-02T00:00:00Z",
        ),
        "planned_split_policy": {"kind": "chronological", "folds": 2},
        "planned_regime_dimensions": ["volatility-state"],
        "planned_forward_horizons": ["1 minute", "5 minutes"],
        "planned_binning_policy": {"kind": "fixed-boundaries", "version": 1},
        "planned_missing_data_policy": "exclude incomplete causal windows",
        "planned_cost_reference": "informational-cost-schedule-v1",
        "created_at_utc": "2026-08-12T12:05:00Z",
        "discovery_t0_id": FROZEN_DISCOVERY_T0.t0_id,
    }
    values.update(overrides)
    return StudyManifest(**values)  # type: ignore[arg-type]


def clean_code_identity() -> CodeIdentity:
    return CodeIdentity(
        backtest_git_head="9c5cd64a0c804ae2d7e608a551dd1e43546d2d3a",
        dirty_state=False,
        discovery_t0_id=FROZEN_DISCOVERY_T0.t0_id,
    )


def environment_identity() -> EnvironmentIdentity:
    return EnvironmentIdentity(
        python_version="3.11.15",
        platform="fixture-platform",
        packages={"pytest": "9.1.1"},
    )


def observation(
    *,
    event: str = "2026-01-01T10:00:00Z",
    received: str = "2026-01-01T10:00:00.100Z",
    available: str = "2026-01-01T10:00:00.100Z",
    source: str = "fixture:event",
) -> CausalObservation:
    return CausalObservation(
        schema_version=1,
        source_reference=source,
        exchange_event_time=event,
        received_time=received,
        available_time=available,
    )


def test_canonical_identity_is_stable_across_mapping_key_order() -> None:
    left = canonical_sha256({"outer": {"b": 2, "a": 1}, "name": "café"})
    right = canonical_sha256({"name": "café", "outer": {"a": 1, "b": 2}})
    assert left == right


def test_hypothesis_identity_uses_semantics_not_registration_time() -> None:
    original = make_hypothesis()
    later = make_hypothesis(proposed_at_utc="2026-08-12T13:00:00+00:00")
    changed = make_hypothesis(mechanism="A materially different causal mechanism.")
    assert original.hypothesis_id == later.hypothesis_id
    assert original.hypothesis_id != changed.hypothesis_id


@pytest.mark.parametrize(
    "field",
    [
        "title",
        "mechanism",
        "feature_family",
        "directional_expectation",
        "economic_rationale",
        "expected_observation",
        "falsification_criteria",
    ],
)
def test_hypothesis_rejects_empty_core_fields(field: str) -> None:
    with pytest.raises(DiscoveryValidationError):
        make_hypothesis(**{field: " "})


def test_hypothesis_rejects_unknown_status() -> None:
    with pytest.raises(DiscoveryValidationError, match="unknown hypothesis status"):
        make_hypothesis(status="INTERESTING")


def test_feature_identity_is_deterministic_and_rejects_result_fields() -> None:
    assert make_feature().feature_id == make_feature().feature_id
    loaded = make_feature().to_record()
    loaded["best_threshold"] = 4.7
    with pytest.raises(DiscoveryValidationError):
        FeatureSpec.from_record(loaded)


def test_dataset_file_digest_change_creates_new_snapshot_identity(tmp_path: Path) -> None:
    source = tmp_path / "events.jsonl"
    source.write_text("alpha\n", encoding="utf-8")
    first_file = DatasetSourceFile.from_path(source, reference="events.jsonl")
    first = make_snapshot(source_files=[first_file], row_count=1)
    source.write_text("omega\n", encoding="utf-8")
    second_file = DatasetSourceFile.from_path(source, reference="events.jsonl")
    second = make_snapshot(source_files=[second_file], row_count=1)
    assert first.dataset_snapshot_id != second.dataset_snapshot_id


def test_dataset_rejects_conflicting_duplicate_file_reference() -> None:
    with pytest.raises(DiscoveryValidationError, match="source file reference"):
        make_snapshot(
            source_files=[
                DatasetSourceFile(reference="same", byte_size=1, sha256="a" * 64),
                DatasetSourceFile(reference="same", byte_size=2, sha256="b" * 64),
            ]
        )


def test_study_identity_changes_with_horizon_and_dataset() -> None:
    baseline = make_study()
    changed_horizon = make_study(planned_forward_horizons=["1 minute", "10 minutes"])
    changed_dataset = make_study(snapshot=make_snapshot(source_files=[
        DatasetSourceFile(reference="fixture/events.jsonl", byte_size=13, sha256="b" * 64)
    ]))
    assert baseline.study_id != changed_horizon.study_id
    assert baseline.study_id != changed_dataset.study_id


def test_study_rejects_observed_result_fields() -> None:
    record = make_study().to_record()
    record["results"] = {"unexpected": True}
    with pytest.raises(DiscoveryValidationError):
        StudyManifest.from_record(record)


def test_registries_are_idempotent_and_reject_conflicting_duplicate(tmp_path: Path) -> None:
    registry = HypothesisRegistry(tmp_path / "hypotheses.jsonl")
    record = make_hypothesis()
    registry.register(record)
    registry.register(record)
    assert registry.records() == [record]
    conflict = replace(record, status="READY_FOR_STUDY")
    assert conflict.hypothesis_id == record.hypothesis_id
    with pytest.raises(IdentityConflictError):
        registry.register(conflict)


def test_semantic_identity_mismatch_is_rejected() -> None:
    record = make_hypothesis().to_record()
    record["title"] = "Changed after identity creation"
    with pytest.raises(DiscoveryValidationError, match="canonical semantic identity"):
        HypothesisRecord.from_record(record)


def test_hash_chain_detects_past_record_rewrite(tmp_path: Path) -> None:
    path = tmp_path / "studies.jsonl"
    registry = StudyManifestRegistry(path)
    registry.register(make_study())
    envelope = json.loads(path.read_text(encoding="utf-8"))
    envelope["record"]["study_type"] = "rewritten"
    path.write_text(json.dumps(envelope) + "\n", encoding="utf-8")
    with pytest.raises(JournalIntegrityError, match="digest mismatch"):
        registry.records()


def test_trial_repetition_gets_distinct_sequential_records(tmp_path: Path) -> None:
    ledger = TrialLedger(tmp_path / "trial-ledger")
    study = make_study()
    first = ledger.register_new(
        study=study,
        code_identity=clean_code_identity(),
        environment_identity=environment_identity(),
        registered_at_utc="2026-08-12T12:10:00Z",
    )
    assert ledger.append(first) == first
    assert len(ledger.records()) == 1
    second = ledger.register_new(
        study=study,
        code_identity=clean_code_identity(),
        environment_identity=environment_identity(),
        registered_at_utc="2026-08-12T12:11:00Z",
    )
    assert [first.trial_sequence, second.trial_sequence] == [1, 2]
    assert first.trial_id != second.trial_id
    assert [record.study_id for record in ledger.records()] == [study.study_id, study.study_id]


def test_trial_completion_appends_events_without_rewriting_registration(tmp_path: Path) -> None:
    ledger = TrialLedger(tmp_path / "trial-ledger")
    trial = ledger.register_new(
        study=make_study(),
        code_identity=clean_code_identity(),
        environment_identity=environment_identity(),
        registered_at_utc="2026-08-12T12:10:00Z",
    )
    registration_bytes = (ledger.root / "trials.jsonl").read_bytes()
    running = ledger.transition(
        trial.trial_id,
        to_status=TrialStatus.RUNNING,
        occurred_at_utc="2026-08-12T12:11:00Z",
    )
    completed = ledger.transition(
        trial.trial_id,
        to_status=TrialStatus.COMPLETED,
        occurred_at_utc="2026-08-12T12:12:00Z",
    )
    assert running.status is TrialStatus.RUNNING
    assert completed.status is TrialStatus.COMPLETED
    assert completed.started_at_utc == "2026-08-12T12:11:00Z"
    assert completed.completed_at_utc == "2026-08-12T12:12:00Z"
    assert (ledger.root / "trials.jsonl").read_bytes() == registration_bytes
    with pytest.raises(DiscoveryValidationError, match="invalid trial transition"):
        ledger.transition(
            trial.trial_id,
            to_status=TrialStatus.RUNNING,
            occurred_at_utc="2026-08-12T12:13:00Z",
        )


def test_trial_rejects_unknown_status_and_wrong_t0_reference(tmp_path: Path) -> None:
    ledger = TrialLedger(tmp_path / "trial-ledger")
    with pytest.raises(DiscoveryValidationError, match="unknown trial status"):
        ledger.register_new(
            study=make_study(),
            code_identity=clean_code_identity(),
            environment_identity=environment_identity(),
            registered_at_utc="2026-08-12T12:10:00Z",
            status="INTERESTING",
        )
    with pytest.raises(DiscoveryValidationError, match="T0 identity"):
        ledger.register_new(
            study=make_study(),
            code_identity=CodeIdentity(
                backtest_git_head="9c5cd64a0c804ae2d7e608a551dd1e43546d2d3a",
                dirty_state=False,
                discovery_t0_id=None,
            ),
            environment_identity=environment_identity(),
            registered_at_utc="2026-08-12T12:10:00Z",
        )


def test_contamination_ledger_records_and_queries_overlapping_exposure(tmp_path: Path) -> None:
    study = make_study()
    ledger = ContaminationLedger(tmp_path / "inspections.jsonl")
    ledger.record(
        InspectionRecord(
            schema_version=1,
            dataset_snapshot_id=study.dataset_snapshot_id,
            start_time="2026-01-01T06:00:00Z",
            end_time="2026-01-01T12:00:00Z",
            scope_family="open-interest-change",
            inspection_type="MANUAL_CHART_REVIEW",
            inspected_at_utc="2026-08-12T12:00:00Z",
            hypothesis_id=study.hypothesis_id,
            feature_id=study.feature_id,
            study_id=study.study_id,
        )
    )
    assert ledger.has_prior_inspection(
        dataset_snapshot_id=study.dataset_snapshot_id,
        start_time="2026-01-01T11:00:00Z",
        end_time="2026-01-01T13:00:00Z",
        scope_family="open-interest-change",
        hypothesis_id=study.hypothesis_id,
    )
    assert not ledger.has_prior_inspection(
        dataset_snapshot_id=study.dataset_snapshot_id,
        start_time="2026-01-01T13:00:01Z",
        end_time="2026-01-01T14:00:00Z",
        scope_family="open-interest-change",
        hypothesis_id=study.hypothesis_id,
    )


def test_causal_available_time_passes_when_input_is_observable() -> None:
    value = observation()
    validate_input_availability(value, evaluation_time="2026-01-01T10:00:01Z")
    feature = FeatureAvailability.from_inputs(
        schema_version=1,
        feature_id=make_feature().feature_id,
        evaluation_time="2026-01-01T10:00:01Z",
        contributing_inputs=[value],
    )
    assert feature.available_time == "2026-01-01T10:00:00.100000Z"


def test_future_available_time_fails_without_clamping() -> None:
    value = observation(available="2026-01-01T10:00:02Z", received="2026-01-01T10:00:00.100Z")
    with pytest.raises(DiscoveryValidationError, match="not available"):
        validate_input_availability(value, evaluation_time="2026-01-01T10:00:01Z")
    assert value.available_time == "2026-01-01T10:00:02Z"


def test_missing_available_time_fails_closed() -> None:
    with pytest.raises(DiscoveryValidationError, match="available_time"):
        CausalObservation(
            schema_version=1,
            source_reference="fixture:event",
            exchange_event_time="2026-01-01T10:00:00Z",
            received_time="2026-01-01T10:00:00.100Z",
            available_time=None,  # type: ignore[arg-type]
        )


def test_window_feature_availability_is_latest_input_plus_processing_delay() -> None:
    inputs = [
        observation(available="2026-01-01T10:00:00.100Z", source="fixture:one"),
        observation(
            event="2026-01-01T10:00:00.500Z",
            received="2026-01-01T10:00:00.700Z",
            available="2026-01-01T10:00:00.900Z",
            source="fixture:two",
        ),
    ]
    assert derive_window_available_time(inputs, processing_delay=timedelta(milliseconds=50)) == (
        "2026-01-01T10:00:00.950000Z"
    )


def test_feature_output_cannot_predate_latest_input() -> None:
    inputs = [observation(available="2026-01-01T10:00:00.900Z")]
    with pytest.raises(DiscoveryValidationError, match="latest contributing input"):
        FeatureAvailability(
            schema_version=1,
            feature_id=make_feature().feature_id,
            evaluation_time="2026-01-01T10:00:01Z",
            available_time="2026-01-01T10:00:00.800Z",
            contributing_inputs=inputs,
        )


def test_timezone_aware_timestamps_are_enforced() -> None:
    with pytest.raises(DiscoveryValidationError, match="timezone-aware"):
        observation(event="2026-01-01T10:00:00")
    with pytest.raises(DiscoveryValidationError, match="timezone-aware"):
        make_snapshot(start_time="2026-01-01T00:00:00")


def test_end_before_start_and_malformed_digest_are_rejected() -> None:
    with pytest.raises(DiscoveryValidationError, match="must not be before"):
        make_snapshot(
            start_time="2026-01-02T00:00:00Z",
            end_time="2026-01-01T00:00:00Z",
        )
    with pytest.raises(DiscoveryValidationError, match="SHA256"):
        DatasetSourceFile(reference="fixture", byte_size=1, sha256="not-a-digest")


def test_unknown_schema_version_and_missing_loaded_identity_are_rejected() -> None:
    with pytest.raises(DiscoveryValidationError, match="schema_version"):
        make_hypothesis(schema_version=2)
    loaded = make_hypothesis().to_record()
    del loaded["hypothesis_id"]
    with pytest.raises(DiscoveryValidationError, match="missing hypothesis_id"):
        HypothesisRecord.from_record(loaded)


def test_frozen_t0_contract_validates_all_source_identities() -> None:
    record = FROZEN_DISCOVERY_T0.to_record()
    assert record["workstation_upstream_head"] == "c0dd46699503af8da14f458a254408080d66dbc4"
    assert record["backtest_head"] == "9c5cd64a0c804ae2d7e608a551dd1e43546d2d3a"
    assert record["canonical_node_version"] == "22.23.2"
    assert record["accepted_platform_exception"] == (
        "windows-cross-language-fixture-eol-only"
    )
    assert FROZEN_DISCOVERY_T0.pointer() == {
        "t0_id": FROZEN_DISCOVERY_T0.t0_id,
        "audit_reference": "d0-r2.1-report",
        "audit_sha256": FROZEN_DISCOVERY_T0.audit_sha256,
    }
    damaged = dict(record)
    damaged["protected_patch_sha256"] = "short"
    with pytest.raises(DiscoveryValidationError, match="SHA256"):
        type(FROZEN_DISCOVERY_T0).from_record(damaged)
